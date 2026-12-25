"""飞书机器人客户端 — WebSocket 长连接 + 消息收发。"""

import asyncio
import json
import threading
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any, Callable, Coroutine, Optional

from lark_oapi import Client as LarkClient
from lark_oapi.api.im.v1 import (
            CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger
from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
from lark_oapi.ws import Client as WSClient

from src.utils.logger import get_logger

logger = get_logger("bot")

# 飞书要求卡片回调 3 秒内返回，超过就判超时。这里留 1 秒余量等「快动作」
# （改态度这类一次 DB 写入）把真实 toast 带回；等不到就转后台，不再干等。
CARD_ACTION_GRACE = 1.0

# 后台动作的硬上限：超过就放弃并告知用户。
# 报名要调 2~3 次接口，正常 3~10 秒；2 分钟还没结束说明接口卡死了，
# 继续挂着只会占住 _per_activity_lock，让后续点击全部"正在处理中"。
CARD_ACTION_MAX_RUNTIME = 120.0

# 后台动作在 2 分钟内没跑完时发给用户的提示。报名是唯一可能"其实成功了
# 但没来得及回报"的动作（服务端已受理、本地还没记录），所以提示里点明
# 下次扫描会自动同步，避免用户重复点。
_ABANDON_NOTICE = (
    "⏱ 处理超过 {secs:.0f} 秒仍未完成，已放弃本次操作。\n"
    "活动：{name}\n"
    "若实际已经报名成功，下一次扫描（最多 15 分钟）会自动同步状态；"
    "担心的话可以发 /sc_info 确认。"
)


def _log_background_card_result(future) -> None:
    """后台卡片动作结束后的回调：只负责把异常记下来，不让它静默消失。

    超时的卡片动作会继续在事件循环里跑完（见 _on_card_action_trigger），
    这里在它结束时把结果捞出来 —— 没有这个回调，后台抛的异常会被
    concurrent.futures 默默丢掉。
    """
    try:
        future.result()
    except asyncio.CancelledError:
        logger.warning("后台卡片动作被取消")
    except Exception as e:  # noqa: BLE001 — 后台动作的任何异常都只记日志
        logger.error(f"后台卡片动作失败: {e}", exc_info=True)

# ── 消息日志脱敏 ───────────────────────────────────
# 只对「学号 + 密码」参数脱敏（学号保留前 2 / 末 3 位，密码只留前 2 / 末 3 位），
# 其他参数原样记录，避免把正常消息日志也全打成星号。


def _mask_token(token: str) -> str:
    """脱敏单个 token：保留前 2 位与后 3 位，中间全部掩码。"""
    if len(token) <= 5:
        return "*****"
    return token[:2] + "*" * (len(token) - 5) + token[-3:]


_STUDENT_ID_RE = None


def _student_id_re():
    import re
    global _STUDENT_ID_RE
    if _STUDENT_ID_RE is None:
        _STUDENT_ID_RE = re.compile(r"^[A-Za-z]{1,3}\d+$")
    return _STUDENT_ID_RE


def _mask_message_text(text: str, limit: int = 50) -> str:
    """从消息日志中隐藏报名确认码及旧式凭据参数。"""
    parts = text.strip().split()
    if not parts:
        return ""
    cmd = parts[0].lower().lstrip("/").rsplit(":", 1)[-1]
    if cmd in ("sc_confirm_join", "sc_cancel") or (
        cmd == "sc" and len(parts) > 1 and parts[1].lower() in ("confirm_join", "cancel")
    ):
        prefix = " ".join(parts[:2] if cmd == "sc" else parts[:1])
        return f"{prefix} [参数已隐藏]"[:limit]
    out = [parts[0]]
    i = 1
    while i < len(parts):
        token = parts[i]
        if _student_id_re().match(token) and i + 1 < len(parts):
            # 学号 + 紧随其后的口令一起打码
            out.append(_mask_token(token))
            out.append(_mask_token(parts[i + 1]))
            i += 2
            continue
        out.append(token)
        i += 1
    return " ".join(out)[:limit]


class BotClient:
    """飞书机器人底层连接与消息收发。"""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        message_handler: Optional[Callable[[str, str], Coroutine]] = None,
        chat_id: Optional[str] = None,
    ):
        self.app_id = app_id
        self.app_secret = app_secret
        self.message_handler = message_handler
        self._card_action_handler: Optional[Callable[[dict, str], Coroutine[Any, Any, dict]]] = None
        self._connected = False
        self._chat_id: Optional[str] = chat_id
        self._main_loop: Optional[asyncio.AbstractEventLoop] = None
        self._client: Optional[WSClient] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        # 「处理中」表情：message_id → reaction_id（删除时要用，飞书只认这个句柄）
        self._pending_reactions: dict[str, str] = {}
        self._api_client: Optional[LarkClient] = None

    def set_card_action_handler(
        self,
        handler: Callable[[dict, str, str], Coroutine[Any, Any, dict]],
    ) -> None:
        """注册卡片交互事件处理器。

        :param handler: 接受 (action_value, open_message_id, operator_open_id) 返回响应字典的异步函数
        """
        self._card_action_handler = handler

    # ── 事件注册 ─────────────────────────────────────

    def _create_event_handler(self) -> EventDispatcherHandler:
        builder = EventDispatcherHandler.builder("", "")

        builder.register_p2_im_message_receive_v1(self._on_message_receive)
        builder.register_p2_card_action_trigger(self._on_card_action_trigger)

        return builder.build()

    def _on_message_receive(self, event: P2ImMessageReceiveV1) -> None:
        try:
            if not event.event or not event.event.message:
                return

            message = event.event.message
            if not self._chat_id or message.chat_id != self._chat_id or message.chat_type != "p2p":
                return

            if message.message_type == "text" and self._main_loop and self.message_handler:
                content = json.loads(message.content)
                text = content.get("text", "").strip()
                logger.debug("收到私聊文本消息")
                asyncio.run_coroutine_threadsafe(
                    self._async_handle_message(text, message.message_id or ""),
                    self._main_loop,
                )
        except Exception as e:
            logger.error(f"处理消息事件失败: {e}")

    def _on_card_action_trigger(self, event: P2CardActionTrigger) -> dict:
        logger.info("收到卡片交互事件")
        try:
            event_data = event.event if event.event else None
            if not event_data:
                return {"toast": {"type": "error", "content": "无效的事件"}}

            if (not self._chat_id or not event_data.context
                    or event_data.context.open_chat_id != self._chat_id):
                return {"toast": {"type": "error", "content": "未授权的会话"}}
            action = event_data.action
            if not action:
                return {"toast": {"type": "error", "content": "无效的操作"}}

            action_value = action.value or {}
            open_message_id = (event_data.context.open_message_id
                               if event_data.context else "") or ""
            open_id = (event_data.operator.open_id
                       if event_data.operator else "") or ""

            if self._card_action_handler and self._main_loop:
                future = asyncio.run_coroutine_threadsafe(
                    self._run_card_action(action_value, open_message_id, open_id),
                    self._main_loop,
                )
                try:
                    return future.result(timeout=CARD_ACTION_GRACE)
                except FutureTimeoutError:
                    # 等不到就转后台，**不取消**。
                    #
                    # 两段时间是有意分开的：
                    #   CARD_ACTION_GRACE（1s）—— 决定这次回调怎么应答。
                    #     快动作（改态度）在这一秒内就能给出真实 toast；
                    #     报名/查子活动这类要调几次接口，必然超，
                    #     直接转后台，不让用户对着按钮干等。
                    #   CARD_ACTION_MAX_RUNTIME（120s）—— 后台动作的硬上限，
                    #     由 _run_card_action 自己用 asyncio.wait_for 兜底。
                    #
                    # 以前这里用 2.5s + future.cancel()：既慢（用户要等 2.5 秒
                    # 才看到"处理中"），又把跑到一半的报名直接掐掉，什么提示
                    # 都没有。2026-11-02 16:44 就因此丢了一次报名。
                    future.add_done_callback(_log_background_card_result)
                    logger.info(
                        f"卡片动作超过 {CARD_ACTION_GRACE}s，转后台继续"
                        f"（action={action_value.get('action')}）"
                    )
                    return {"toast": {"type": "info", "content": "已收到，处理完会推送结果"}}
                except Exception as e:
                    logger.error(f"卡片交互处理失败: {e}")
                    return {"toast": {"type": "error", "content": "处理失败"}}
        except Exception as e:
            logger.error(f"卡片事件处理异常: {e}", exc_info=True)

        return {"toast": {"type": "info", "content": "处理完成"}}

    async def _run_card_action(
        self, action_value: dict, open_message_id: str, open_id: str
    ) -> Optional[dict]:
        """跑一次卡片动作，并给后台执行加上硬上限。

        超过 :data:`CARD_ACTION_MAX_RUNTIME` 仍未结束就放弃：取消协程并给
        用户发一条说明。取消有风险 —— 报名请求可能已经在服务端生效、本地
        却没来得及记 —— 所以提示里明确写了"下次扫描会自动同步"。
        """
        if not self._card_action_handler:
            return None
        action = action_value.get("action")
        name = action_value.get("activity_name") or action_value.get("activity_id") or ""
        try:
            return await asyncio.wait_for(
                self._card_action_handler(action_value, open_message_id, open_id),
                timeout=CARD_ACTION_MAX_RUNTIME,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"卡片动作超过 {CARD_ACTION_MAX_RUNTIME:.0f}s 未完成，已放弃"
                f"（action={action}, activity={name}）"
            )
            try:
                await self.send_text(
                    _ABANDON_NOTICE.format(
                        secs=CARD_ACTION_MAX_RUNTIME, name=name or "（未知）"
                    )
                )
            except Exception as e:  # noqa: BLE001 — 通知失败不能影响事件循环
                logger.warning(f"发送超时提示失败: {e}")
            return None

    async def _async_handle_message(self, text: str, message_id: str = "") -> None:
        try:
            if self.message_handler:
                reply = await self.message_handler(text, message_id)
                if reply:
                    await self.send_text(reply)
        except Exception as e:
            logger.error(f"处理消息失败: {e}")
        finally:
            # 兜底清理「处理中」表情：谁加谁删，这里统一在**回复发出之后**删，
            # 让表情一直挂到答案落地为止。没挂过（或加失败）就是空操作。
            await self.remove_processing_reaction(message_id)

    # ── 「处理中」表情回复 ──────────────────────────
    #
    # 慢命令跑起来几十秒都没有输出，用户在飞书那头看不到任何反馈。
    # 用飞书的表情回复（im/v1/messages/:message_id/reactions）在**用户那条消息**
    # 上挂一个 Typing，答案发出后再摘掉 —— 与本机 Hermes 的飞书网关同一套做法。
    # 表情只是提示，任何一步失败都只记 debug 日志，绝不影响命令本身的回复。

    def _api(self) -> LarkClient:
        """复用一个 LarkClient（它自带 tenant_access_token 缓存，别每次新建）。"""
        if self._api_client is None:
            self._api_client = (
                LarkClient.builder()
                .app_id(self.app_id)
                .app_secret(self.app_secret)
                .build()
            )
        return self._api_client

    async def add_processing_reaction(
        self, message_id: str, emoji: str = "Typing"
    ) -> Optional[str]:
        """给用户消息挂一个「正在处理」表情，返回 reaction_id（删除时要用）。"""
        if not message_id:
            return None
        try:
            from lark_oapi.api.im.v1 import (
                CreateMessageReactionRequest,
                CreateMessageReactionRequestBody,
            )

            body = (
                CreateMessageReactionRequestBody.builder()
                .reaction_type({"emoji_type": emoji})
                .build()
            )
            request = (
                CreateMessageReactionRequest.builder()
                .message_id(message_id)
                .request_body(body)
                .build()
            )
            response = await self._api().im.v1.message_reaction.acreate(request)
            if not response.success():
                logger.debug(f"加表情失败: {response.code} {response.msg}")
                return None
            reaction_id = getattr(response.data, "reaction_id", None)
            if reaction_id:
                self._pending_reactions[message_id] = reaction_id
                # 兜底防泄漏：进程被 kill 过几次后 dict 里可能留下旧句柄
                while len(self._pending_reactions) > 200:
                    self._pending_reactions.pop(next(iter(self._pending_reactions)))
            return reaction_id
        except Exception as e:  # noqa: BLE001 — 表情失败不能影响命令
            logger.debug(f"加表情异常: {e}")
            return None

    async def remove_processing_reaction(self, message_id: str) -> bool:
        """摘掉之前挂上的表情；没有挂过（或已摘过）直接返回 False。"""
        reaction_id = self._pending_reactions.pop(message_id, None)
        if not message_id or not reaction_id:
            return False
        try:
            from lark_oapi.api.im.v1 import DeleteMessageReactionRequest

            request = (
                DeleteMessageReactionRequest.builder()
                .message_id(message_id)
                .reaction_id(reaction_id)
                .build()
            )
            response = await self._api().im.v1.message_reaction.adelete(request)
            if not response.success():
                logger.debug(f"删表情失败: {response.code} {response.msg}")
                return False
            return True
        except Exception as e:  # noqa: BLE001
            logger.debug(f"删表情异常: {e}")
            return False

    # ── WebSocket 生命周期 ──────────────────────────

    def _create_ws_client(self) -> WSClient:
        return WSClient(
            app_id=self.app_id,
            app_secret=self.app_secret,
            event_handler=self._create_event_handler(),
        )

    def _run_client(self) -> None:
        try:
            logger.debug("WebSocket 线程启动")
            self._client.start()
        except Exception as e:
            if not self._stop_event.is_set():
                self._connected = False
                logger.error(f"WebSocket 运行错误，线程退出: {e}", exc_info=True)

    async def start(self) -> None:
        logger.info("正在启动飞书机器人...")
        self._main_loop = asyncio.get_event_loop()
        self._client = self._create_ws_client()
        self._stop_event.clear()

        try:
            self._thread = threading.Thread(target=self._run_client, daemon=True)
            self._thread.start()
            await asyncio.sleep(2)

            if not self._thread or not self._thread.is_alive():
                self._connected = False
                logger.error(
                    "WebSocket 线程启动后立即退出，请检查飞书凭据和网络连接"
                )
                return

            if not self._validate_credentials():
                self._connected = False
                logger.warning(
                    "飞书凭据为空或无效，机器人将以离线模式运行。\n"
                    "请填写 config/config.yaml 中的 feishu.app_id 和 feishu.app_secret"
                )
                return

            self._connected = True
            logger.info("飞书机器人已启动，正在监听消息...")
        except Exception as e:
            logger.error(f"启动失败: {e}")
            raise

    def _validate_credentials(self) -> bool:
        return bool(self.app_id and self.app_secret)

    async def stop(self) -> None:
        if self._thread and self._thread.is_alive():
            logger.info("正在关闭机器人...")
            self._stop_event.set()
            self._connected = False
            self._thread.join(timeout=3)
            logger.info("机器人已关闭")

    def is_connected(self) -> bool:
        return self._connected and self._thread and self._thread.is_alive()

    # ── 消息发送 ─────────────────────────────────────

    async def send_text(self, content: str) -> bool:
        if not self._chat_id:
            logger.error("无法发送消息：未获取到 chat_id")
            return False

        try:
            client = (
                LarkClient.builder()
                .app_id(self.app_id)
                .app_secret(self.app_secret)
                .build()
            )
            body = (
                CreateMessageRequestBody.builder()
                .receive_id(self._chat_id)
                .content(json.dumps({"text": content}))
                .msg_type("text")
                .build()
            )
            request = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(body)
                .build()
            )
            response = await client.im.v1.message.acreate(request)
            if response.success():
                logger.debug("消息发送成功")
                return True
            else:
                logger.error(f"消息发送失败: {response.msg}")
                return False
        except Exception as e:
            logger.error(f"发送消息异常: {e}")
            return False

    async def send_card(self, card_content: dict) -> bool:
        if not self._chat_id:
            logger.error("无法发送卡片：未获取到 chat_id")
            return False

        try:
            client = (
                LarkClient.builder()
                .app_id(self.app_id)
                .app_secret(self.app_secret)
                .build()
            )
            body = (
                CreateMessageRequestBody.builder()
                .receive_id(self._chat_id)
                .content(json.dumps(card_content, ensure_ascii=False))
                .msg_type("interactive")
                .build()
            )
            request = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(body)
                .build()
            )
            response = await client.im.v1.message.acreate(request)
            if response.success():
                logger.debug("卡片发送成功")
                return True
            else:
                logger.error(f"卡片发送失败: {response.msg}")
                return False
        except Exception as e:
            logger.error(f"发送卡片异常: {e}")
            return False

    async def send_startup_message(self, message: str) -> bool:
        if not self._chat_id:
            logger.warning("未配置 chat_id，无法发送启动消息")
            return False
        return await self.send_text(message)
