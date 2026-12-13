"""
成绩查询模块 — 飞书卡片交互式成绩查询。

流程: /get_grade → 学期选择卡片 → 点击学期 → 成绩展示卡片
"""

import asyncio
import uuid

from src.config.settings import get_settings
from src.context import AppContext
from src.health import health
from src.router import CommandHandler, RouteRegistry
from src.sessions import FeatureNotAvailable, SessionAuthError
from src.utils.logger import get_logger

from .card_builder import (
    build_semester_selection_card,
    build_grade_cards,
    build_all_semesters_card,
)
from .grade_service import GradeService
from .monitor import check_grades_changed
from .scheduler import DEFAULT_INTERVAL_HOURS, GradeMonitorScheduler

logger = get_logger("module.grade")

GRADE_SESSION_TTL_SECONDS = 2 * 60 * 60  # 卡片 2 小时内未响应则过期并清理凭据

_bot = None
_auth = None

# 成绩卡片会话登记：session_id → (username, password) | None，仅存内存；
# 带参卡片存账密（回调经 TGC 缓存命中免重登），默认账号卡片存 None，
# 查询完成或超时后清理。用于区分「默认卡片」与「已过期卡片」。
_grade_sessions: dict[str, tuple[str, str] | None] = {}
# 带账密卡片建立会话后保活的连接句柄（卡回调直接复用，不重新登录）
_grade_session_handles: dict[str, object] = {}
_grade_session_timers: dict[str, "asyncio.Task[None]"] = {}
_grade_monitor: GradeMonitorScheduler | None = None


async def _expire_grade_session(session_id: str, seconds: float) -> None:
    """卡片会话到期：清理内存登记与保活连接；带账密卡片额外提示用户。"""
    await asyncio.sleep(seconds)
    if session_id not in _grade_sessions:
        return
    had_creds = _grade_sessions.pop(session_id, None) is not None
    handle = _grade_session_handles.pop(session_id, None)
    _grade_session_timers.pop(session_id, None)
    if handle is not None and hasattr(handle, "close"):
        try:
            await handle.close()
        except Exception:
            logger.debug("关闭成绩卡片保活会话失败", exc_info=True)
    logger.info("成绩选择卡片会话已过期（%ss 未响应），登记已从内存清除", int(seconds))
    if had_creds and _bot:
        try:
            await _bot.send_text(
                "⏰ 成绩选择卡片已超时（2 小时未操作），若仍需查询请重新发送 /get_grade"
            )
        except Exception:
            logger.debug("发送卡片过期提示失败", exc_info=True)


def _cancel_grade_session_timer(session_id: str) -> None:
    """取消指定 session 的过期定时器（查询完成/注册替换时调用，幂等）。"""
    task = _grade_session_timers.pop(session_id, None)
    if task is not None and not task.done():
        task.cancel()


def _register_grade_session(
    session_id: str,
    creds: tuple[str, str] | None,
    handle: object | None = None,
) -> None:
    """登记卡片会话（默认账号 creds 为 None）并在 TTL 后自动过期清理。"""
    _grade_sessions[session_id] = creds
    if handle is None:
        _grade_session_handles.pop(session_id, None)
    else:
        _grade_session_handles[session_id] = handle
    _cancel_grade_session_timer(session_id)
    _grade_session_timers[session_id] = asyncio.create_task(
        _expire_grade_session(session_id, GRADE_SESSION_TTL_SECONDS)
    )


def set_bot(bot) -> None:
    global _bot
    _bot = bot

def set_auth(auth) -> None:
    global _auth
    _auth = auth


def _init_from_ctx(ctx: AppContext = None) -> None:
    """从 AppContext 设置 _auth（bot 在 bot 创建后通过 set_bot 注入）。"""
    global _auth
    if ctx is None:
        from src.context import get_context
        ctx = get_context()
    if ctx.auth:
        _auth = ctx.auth


def _get_monitor() -> GradeMonitorScheduler:
    """获取或创建成绩监控调度器（使用默认账号）。"""
    global _grade_monitor
    if _grade_monitor is None:

        async def _check_and_notify():
            msg = await check_grades_changed(_auth)
            if msg and _bot:
                card = {
                    "config": {"wide_screen_mode": True},
                    "header": {
                        "title": {"tag": "plain_text", "content": "📊 成绩变动通知"},
                        "template": "blue",
                    },
                    "elements": [
                        {
                            "tag": "div",
                            "text": {"tag": "lark_md", "content": msg},
                        },
                    ],
                }
                await _bot.send_card(card)
            return msg

        _grade_monitor = GradeMonitorScheduler(_check_and_notify)
    return _grade_monitor


def get_card_action_handler():
    """返回卡片交互处理器，供 main.py 注册到 BotClient。"""
    return _on_grade_card_action


async def _on_grade_card_action(action_value: dict, open_message_id: str, operator_open_id: str = "") -> dict:
    """处理成绩查询相关的卡片交互。"""
    action = action_value.get("action")
    if action != "grade_select":
        return {"toast": {"type": "info", "content": "未知操作"}}

    session_id = action_value.get("session_id")
    semester_id = action_value.get("semester_id")
    mode = action_value.get("mode", "single")
    semester_name = action_value.get("semester_name", "")
    if not session_id:
        return {"toast": {"type": "error", "content": "会话已过期，请重新发送 /get_grade"}}

    if session_id not in _grade_sessions:
        return {"toast": {"type": "error", "content": "卡片会话已过期，请重新发送 /get_grade"}}
    creds = _grade_sessions.get(session_id)
    handle = _grade_session_handles.get(session_id)

    # 在后台执行成绩查询并发送（不阻塞卡片响应）
    import asyncio
    if _bot:
        asyncio.create_task(
            _query_and_send_grades(
                semester_id,
                mode,
                semester_name,
                session_id,
                creds,
                handle,
            )
        )

    if mode == "all":
        return {"toast": {"type": "info", "content": "正在查询全部学期成绩..."}}
    else:
        return {"toast": {"type": "info", "content": f"正在查询 {semester_name} 成绩..."}}


async def _send_auth_status(message: str) -> None:
    if _bot:
        await _bot.send_text(message)


def _auth_error_message(error: SessionAuthError) -> str:
    if error.category == "invalid_credentials":
        return "❌ CAS 登录失败：用户名或密码错误，请检查学号密码后重试。"
    if error.category == "antibot_params":
        return "⚠️ 暂时无法完成成绩登录。系统已自动重试，但 CAS 未返回正常登录参数；这不表示密码错误，请稍后再试。"
    if error.category == "cas_network":
        return "❌ 无法连接 CAS 登录服务，请检查网络后重试。"
    if error.category == "eams_sso":
        return "⚠️ 登录成功但未能稳定建立教务系统会话（多次重试后仍失败）。这不表示密码错误，请稍后重试。"
    if error.category == "eams_session":
        return "❌ CAS 登录完成，但无法建立教务系统会话，请稍后重试。"
    return "❌ 成绩登录失败，请稍后重试。"


def _session_remediation_hint(error: BaseException) -> str | None:
    """会话自愈失败时给出可操作提示，否则返回 None（走通用文案）。"""
    msg = str(error)
    if "自动刷新失败" in msg or "刷新后仍无效" in msg:
        return ("⚠️ 教务会话已失效，自动刷新未成功。请稍后重试；"
                "若持续失败，请稍后重试或检查 CAS 网络状态。")
    return None


async def _query_and_send_grades(
    semester_id: str = "",
    mode: str = "single",
    semester_name: str = "",
    session_id: str = "",
    creds: tuple[str, str] | None = None,
    handle: object | None = None,
) -> None:
    """查询成绩并通过 bot 发送卡片。失败时通知用户可重试。

    - handle 非 None：复用首次登录建立的保活连接（不重新登录）；
      - 否则 creds 为 (username, password) → 该账号路线②（TGC 命中免重登）；
      - 否则 None → 默认账号路线①。
    """
    if not _bot:
        logger.error("bot 未就绪，无法发送成绩卡片")
        return

    try:
        if handle is not None:
            # 卡回调：直接用保活连接，不再账密/TGC 重建
            service = GradeService(auth=_auth, reuse_cm=handle)
        elif creds is not None:
            username, password = creds
            service = GradeService(
                auth=_auth,
                username=username,
                password=password,
                status_callback=_send_auth_status,
            )
        else:
            service = GradeService(auth=_auth)

        if mode == "all":
            all_grades = await service.get_all_grades()
            if not all_grades:
                await _bot.send_text("📊 未查询到任何成绩记录")
                return
            cards = build_all_semesters_card(all_grades)
        else:
            sid = int(semester_id)
            sem_grades = await service.get_grade_by_semester(sid)
            if not sem_grades.courses:
                await _bot.send_text(f"📊 {semester_name} 无成绩记录")
                return
            cards = build_grade_cards([sem_grades])

        # 发送卡片（多学期时带间隔）
        for i, card in enumerate(cards):
            await _bot.send_card(card)
            if i < len(cards) - 1:
                import asyncio
                await asyncio.sleep(0.5)

    except FeatureNotAvailable as error:
        logger.warning("账号密码登录不可用: %s", error)
        await _bot.send_text(f"❌ {error}")
    except SessionAuthError as error:
        logger.error("成绩查询认证失败 category=%s", error.category, exc_info=True)
        await _bot.send_text(_auth_error_message(error))
    except Exception as e:
        logger.error(f"成绩查询失败: {e}", exc_info=True)
        hint = _session_remediation_hint(e)
        await _bot.send_text(
            hint or "❌ 成绩查询失败，教务系统数据暂时不可用，请稍后重试。"
        )
    finally:
        # 查询完成：关闭保活连接，清理内存登记与过期定时器
        handle = _grade_session_handles.pop(session_id, None)
        if handle is not None and hasattr(handle, "close"):
            try:
                await handle.close()
            except Exception:
                logger.debug("关闭成绩卡片保活会话失败", exc_info=True)
        _grade_sessions.pop(session_id, None)
        _cancel_grade_session_timer(session_id)


class GetGradeHandler(CommandHandler):
    """成绩查询命令。"""

    async def handle(self, args: list[str]) -> str:
        from src.accounts import split_account_arg

        account, rest, err = split_account_arg(args)
        if err:
            return err
        if rest:
            return "用法: /get_grade [学号]\n（密码从 config.yaml 读取，无需输入）"

        import asyncio

        if account is not None:
            asyncio.create_task(_do_get_grade(account.username, account.password))
            return f"⏳ 正在查询 {account.username} 的学期信息，请稍候..."

        cfg = get_settings()
        if not cfg.ustc.username or not cfg.ustc.password:
            return "❌ 未配置 USTC 账号密码，请在 config.yaml 中配置"

        asyncio.create_task(_do_get_grade())
        return "⏳ 正在查询学期信息，请稍候..."

    def get_usage(self) -> str:
        return (
            "/get_grade [学号]  - 查询成绩（带学号查指定账号，密码从配置读取；"
            "不带则用默认账号）"
        )


async def _do_get_grade(username: str | None = None, password: str | None = None) -> None:
    """查询学期列表并发送选择卡片。

    带账密时成功后在内存注册 session_id → (username, password) 与
    保活会话句柄，供卡片回调直接复用（不重新登录）；回调完成后由
    _query_and_send_grades 清理。凭据不写入磁盘。
    """
    if not _bot:
        return

    try:
        if username is None:
            service = GradeService(auth=_auth)
        else:
            service = GradeService(
                auth=_auth,
                username=username,
                password=password,
                status_callback=_send_auth_status,
            )
        semesters = await service.get_semesters()

        if not semesters:
            await _bot.send_text("📊 未查询到任何学期记录")
            return

        session_id = str(uuid.uuid4())
        # 默认账号与带账密卡片都登记，区分「默认卡片」与「已过期卡片」；
        # 带账密卡片同时保活已建立的会话连接，回调时不再重新登录。
        _register_grade_session(
            session_id,
            (username, password) if username is not None else None,
            service.persistent_cm if username is not None else None,
        )

        card = build_semester_selection_card(semesters, session_id)

        await _bot.send_card(card)

    except FeatureNotAvailable as error:
        logger.warning("账号密码登录不可用: %s", error)
        await _bot.send_text(f"❌ {error}")
    except SessionAuthError as error:
        logger.error("获取成绩学期认证失败 category=%s", error.category, exc_info=True)
        await _bot.send_text(_auth_error_message(error))
    except Exception as e:
        logger.error(f"获取学期信息失败: {e}", exc_info=True)
        hint = _session_remediation_hint(e)
        await _bot.send_text(
            hint or "❌ 获取学期信息失败，教务系统暂时不可用，请稍后重试。"
        )


class GradeMonitorHandler(CommandHandler):
    """成绩变动监控命令。"""

    async def handle(self, args: list[str]) -> str:
        monitor = _get_monitor()

        if not args:
            return monitor.get_status() + "\n\n用法:\n  /grade_monitor start [小时数]  - 启动监控\n  /grade_monitor stop            - 停止监控\n  /grade_monitor status          - 查看状态"

        sub = args[0].lower()

        if sub == "start":
            interval = float(args[1]) if len(args) >= 2 else DEFAULT_INTERVAL_HOURS
            return monitor.start(interval)

        if sub == "stop":
            return monitor.stop()

        if sub == "status":
            return monitor.get_status()

        return f"未知子命令: {sub}"

    def get_usage(self) -> str:
        return (
            "/grade_monitor start [小时数]  - 启动成绩变动监控（默认0.5小时）\n"
            "/grade_monitor stop            - 停止监控\n"
            "/grade_monitor status          - 查看监控状态"
        )
    def get_usage_simple(self) -> str:
        return "/grade_monitor [start|stop|status]  - 管理成绩变动监控"


def register(ctx: AppContext) -> None:
    _init_from_ctx(ctx)

    # 注册卡片交互处理器
    ctx.register_card_handler("grade_select", get_card_action_handler())

    registry = ctx.registry
    registry.register(
        "get_grade",
        GetGradeHandler(),
        module_name="成绩查询",
        aliases=("成绩查询",),
    )
    registry.register("grade_monitor", GradeMonitorHandler(), module_name="成绩查询")

    # 供 /health 展示（监控器可能尚未创建，延迟到报告时再取）
    health.register_provider(
        "成绩监控",
        lambda: _grade_monitor.get_status() if _grade_monitor is not None else None,
    )

    logger.info("成绩查询模块已注册")
