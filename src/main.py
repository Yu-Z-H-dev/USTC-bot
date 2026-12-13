"""USTC_bot — 统一服务机器人入口。"""

import asyncio
import os
import signal
import sys
import time
from pathlib import Path

# ── 显式固定时区（必须在任何 datetime 使用前） ──
# 全代码库用「裸 datetime」表示北京时间墙上时钟：pyustc 的
# TimePeriod.parse_time 返回无 tzinfo 的 datetime，业务侧一律用
# datetime.now() 与之比较，日历 payload 也用裸时间戳 + timezone 字段标注。
# 这套逻辑只在 CST 下正确；若部署到 UTC 容器会整体差 8 小时
# （提醒窗口错位、「已结束」判断错误、日历事件时间戳偏移）。
# 因此在进程入口强制固定，避免依赖宿主机时区这一隐式前提。
os.environ["TZ"] = "Asia/Shanghai"
if hasattr(time, "tzset"):
    time.tzset()
# 记录实际生效的偏移（如 +0800），启动时打日志，便于核对是否真的固定成功。
_EFFECTIVE_TZ_OFFSET = time.strftime("%z")

# ── 统一环境清理（必须在任何 httpx/pyustc 导入前） ──
# 本机常驻 socks 代理（all_proxy=socks://127.0.0.1:7897）会被 httpx 拒绝
# （Unknown scheme for proxy URL），导致 CAS/EAMS/场馆等链路全线报错。
# bot 的全部目标服务（CAS/EAMS/young/飞书）都不依赖系统代理，直接忽略。
for _proxy_name in (
    "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy",
    "HTTPS_PROXY", "https_proxy", "SOCKS_PROXY", "socks_proxy",
    "SOCKS5_PROXY", "socks5_proxy",
):
    os.environ.pop(_proxy_name, None)

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.pyustc_compat import apply_pyustc_compat
from src.bot.client import BotClient
from src.config.settings import Settings as BotSettings
from src.config import settings as config_settings
from src.context import AppContext, init_context
from src.health import health
from src.module_loader import discover_and_register
from src.router import Router
from src.scheduler import SchedulerService
from src.utils.logger import get_logger, setup_logging

logger = get_logger("main")

# 只有这几条命令会挂「正在处理」表情（飞书表情回复）。
# 依据：日志实测首条输出延迟 —— /get_grade、/ping 基本 1 秒内出结果，
# 闪一下表情纯属干扰；/sc info、/sc valid（尤其带 all/rescan 跑 AI 判定时）
# 常见的要十几秒到分钟级，期间用户看不到任何反馈。
# 匹配口径与 Router.route 一致：命令词去掉前导 / 并转小写，两段式命令
# /sc valid 会被 Router 拼成 sc_valid 再查表，这里同口径判断。
_PROCESSING_REACTION_ARGS: dict[str, set[str]] = {
    "sc": {"info", "valid"},
}
_PROCESSING_REACTION_COMMANDS: set[str] = {"sc_info", "sc_valid", "sc_refresh", "sc_scan"}


def wants_processing_reaction(text: str) -> bool:
    """/sc info、/sc valid [all] 及其一体写法（/sc_info、/sc_valid all）→ True。"""
    parts = text.strip().split()
    if not parts:
        return False
    cmd = parts[0].lower().lstrip("/")
    if cmd in _PROCESSING_REACTION_COMMANDS:
        return True
    sub_args = _PROCESSING_REACTION_ARGS.get(cmd)
    if not sub_args or len(parts) < 2:
        return False
    return parts[1].lower() in sub_args


class USTCBotApp:
    """USTC_bot 应用主类，管理生命周期。"""

    def __init__(self):
        self.settings: BotSettings | None = None
        self.auth_service = None
        self.bot: BotClient | None = None
        self.router: Router | None = None
        self.scheduler: SchedulerService = SchedulerService()
        self.ctx: AppContext | None = None
        self._shutdown_event = asyncio.Event()
        self._session_refreshed = False
        self.keepalive = None  # 会话保鲜巡检（periodic keepalive）

    async def initialize(self) -> bool:
        try:
            config_path = project_root / "config" / "config.yaml"
            self.settings = BotSettings.from_yaml(config_path)

            feishu = self.settings.feishu
            if not (feishu.app_id and feishu.app_secret and (feishu.chat_id or "").startswith("oc_")
                    and len(feishu.chat_id) > 3):
                raise ValueError("请填写 feishu.app_id、app_secret 和本人私聊的 chat_id（oc_ 开头）")
            setup_logging(level=self.settings.logging.level)

            # 时区核对：必须在 setup_logging 之后打，否则没有 handler 会被丢弃。
            # 全代码库按北京时间裸 datetime 计算，偏移不是 +0800 就说明固定失败。
            logger.info(
                f"时区已固定: TZ={os.environ.get('TZ')} (UTC{_EFFECTIVE_TZ_OFFSET})"
            )
            if _EFFECTIVE_TZ_OFFSET != "+0800":
                logger.warning(
                    f"时区偏移异常: 期望 +0800，实际 UTC{_EFFECTIVE_TZ_OFFSET}。"
                    f"提醒窗口/结束判断/日历时间戳都会偏移，请检查系统 tzdata。"
                )

            # 全局配置初始化
            config_settings.init(self.settings)

            logger.info("=" * 50)
            logger.info("USTC_bot 启动中...")
            logger.info("=" * 50)

            # 创建 AppContext（注入容器）
            self.ctx = AppContext(
                settings=self.settings,
                project_root=project_root,
                scheduler=self.scheduler,
            )
            init_context(self.ctx)
            logger.info("AppContext 已创建")

            # 先建立唯一的认证服务与会话门面。旧版启动流程也不在飞书连接前
            # 强制登录；这样 CAS 临时失败不会被“预热失败后继续”掩盖，后续业务请求
            # 始终经同一 AuthService 复用 TGC/CAS/EAMS 缓存。
            apply_pyustc_compat()
            self._session_refreshed = False

            # 初始化统一认证服务
            from src.auth import AuthService
            self.auth_service = AuthService(
                username=self.settings.ustc.username,
                password=self.settings.ustc.password,
            )
            self.ctx.auth = self.auth_service
            # 让认证服务能推送 EAMS 续命进度到飞书（bot 连接后生效）
            self.auth_service.set_progress_sender(self._send_progress)
            logger.info("统一认证服务已创建")

            # 会话保鲜巡检（Phase C）：周期探活 + HTTP 优先续命，替代手动刷新
            try:
                from src.session_keepalive import SessionKeepalive

                self.keepalive = SessionKeepalive(
                    self.auth_service,
                    interval_minutes=self.settings.session.keepalive_interval_minutes,
                    auto_refresh=self.settings.session.auto_refresh,
                )
            except Exception as e:
                logger.warning(f"会话保鲜巡检初始化失败（{e}），跳过")

            # 初始化会话门面：按有无账密参数分派到
            # 路线① AuthService（缓存 token）/ 路线② credential_auth（账密登录）
            from src.sessions import init_facade
            init_facade(self.auth_service)
            logger.info("会话门面已初始化（默认按需认证）")

            # 可选预热是性能优化而不是启动前置条件，默认关闭。
            if self.settings.session.preheat_on_start:
                try:
                    from src.session_guard import refresh_sessions_guarded
                    self._session_refreshed = await refresh_sessions_guarded(
                        reason="启动会话预热",
                    )
                    if not self._session_refreshed:
                        logger.warning("会话预热未完成；首次业务请求将重新认证")
                except Exception as e:
                    logger.warning("会话预热异常：%s；首次业务请求将重新认证", e)
            else:
                logger.info("会话预热已关闭；将在首次业务请求时认证")

            # 初始化消息路由器 + 加载模块（此时 bot 还未创建，bot 引用稍后注入）
            self.router = Router()
            self.ctx.registry = self.router.registry
            modules_dir = project_root / "modules"
            discover_and_register(self.ctx, modules_dir)
            logger.info(f"已注册 {len(self.router.registry.list_commands())} 个指令")

            # 创建飞书机器人
            self.bot = BotClient(
                app_id=self.settings.feishu.app_id,
                app_secret=self.settings.feishu.app_secret,
                message_handler=self._handle_message,
                chat_id=self.settings.feishu.chat_id or None,
            )
            self.ctx.bot = self.bot

            # 为需要主动发消息的模块注入 bot 引用（延迟注入，模块已加载但 bot 刚创建）
            self._inject_bot_to_modules()

            # 启动调度服务
            self.scheduler.start()

            # 注册卡片交互处理器
            self._register_card_handlers()

            logger.info("USTC_bot 初始化完成")
            return True

        except Exception as e:
            logger.error(f"初始化失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def _handle_message(self, text: str, message_id: str = "") -> str:
        """消息处理入口 — 路由到模块指令处理器。

        :param message_id: 触发这条回复的用户消息 id，仅用于慢命令挂「处理中」
            表情（摘除由 BotClient 在回复发出后统一兜底，不在这里做）。
        """
        if not wants_processing_reaction(text):
            return await self.router.route(text)

        if self.bot:
            await self.bot.add_processing_reaction(message_id)
        return await self.router.route(text)

    async def _send_progress(self, msg: str) -> None:
        """进度推送：bot 已连接飞书时发一条消息，否则静默（仅日志）。

        供 AuthService 的 EAMS 续命等运行中刷新场景调用。
        """
        if self.bot and self.bot.is_connected():
            try:
                await self.bot.send_text(msg)
            except Exception as e:
                logger.debug(f"进度推送失败: {e}")

    def _inject_bot_to_modules(self) -> None:
        """为需要主动发消息的模块延迟注入 bot 引用（bot 创建后调用）。"""
        injects = [
            ("base", "基础指令"),
            ("grade", "成绩查询"),
            ("course_assist", "选课辅助"),
            ("venue_booking", "场馆运动"),
            ("secondclass", "第二课堂"),
        ]
        for module_name, display_name in injects:
            try:
                mod = __import__(f"modules.{module_name}", fromlist=["set_bot"])
                if hasattr(mod, "set_bot"):
                    mod.set_bot(self.bot)
                    logger.info(f"已为 {display_name} 模块注入 bot 引用")
            except (ImportError, AttributeError):
                logger.debug(f"{display_name} 模块未实现 set_bot")

    def _register_card_handlers(self) -> None:
        """从各模块注册的卡片处理器构建统一分发器。"""
        if not self.ctx or not self.bot:
            return

        handlers = self.ctx.card_action_handlers
        if not handlers:
            logger.warning("未注册任何卡片处理器")
            return

        async def _dispatcher(action_value: dict, open_message_id: str, operator_open_id: str = "") -> dict:
            action = action_value.get("action", "")
            handler_fn = handlers.get(action)
            if handler_fn:
                return await handler_fn(action_value, open_message_id, operator_open_id)
            logger.warning(f"未注册的卡片 action: {action}")
            return {"toast": {"type": "info", "content": "未知操作"}}

        self.bot.set_card_action_handler(_dispatcher)
        logger.info(f"已注册卡片交互分发器（{len(handlers)} 个处理器）")

    async def run(self) -> None:
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._signal_handler)

        try:
            if self.bot:
                await self.bot.start()
                # 后台任务崩溃时主动推飞书（/health 之外的第二道提醒）
                health.set_notifier(self.bot.send_text)

                if self.bot.is_connected():
                    refresh_line = (
                        "✅ 会话已预热" if self._session_refreshed
                        else "认证按需进行（首次业务请求时登录）"
                    )
                    startup_msg = (
                        "USTC_bot 已启动！\n\n"
                        f"{refresh_line}\n\n"
                        "发送 /help 查看可用指令\n"
                        "发送 /ping 测试连通性"
                    )
                    await self.bot.send_startup_message(startup_msg)

                # bot 就绪后启动会话保鲜巡检（进度可推飞书）
                if self.keepalive is not None:
                    self.keepalive.start(progress=self._send_progress)

            logger.info("应用运行中，按 Ctrl+C 停止...")
            await self._shutdown_event.wait()

        except Exception as e:
            logger.error(f"运行时错误: {e}")
            import traceback
            traceback.print_exc()
            raise
        finally:
            await self.shutdown()

    def _signal_handler(self) -> None:
        logger.info("收到关闭信号...")
        self._shutdown_event.set()

    async def shutdown(self) -> None:
        logger.info("正在关闭应用...")
        # 停止会话保鲜巡检（避免退出时巡检任务仍在刷新）
        if self.keepalive is not None:
            try:
                await self.keepalive.stop()
            except Exception as e:
                logger.debug(f"停止会话保鲜巡检失败: {e}")
        self.scheduler.shutdown()
        if self.auth_service:
            await self.auth_service.close()
        if self.bot:
            await self.bot.stop()
        # 关闭场馆模块的线程池，避免解释器退出时卡在 worker 线程 join
        try:
            from modules.venue_booking.client_wrapper import shutdown_executor
            shutdown_executor()
        except Exception:
            pass
        logger.info("应用已关闭")


async def main():
    print("=" * 50)
    print("USTC_bot - 统一服务机器人")
    print("=" * 50)
    print()

    if sys.version_info < (3, 11):
        print("错误：需要 Python 3.11 或更高版本")
        sys.exit(1)

    app = USTCBotApp()
    if not await app.initialize():
        print("初始化失败，请检查配置")
        sys.exit(1)

    try:
        await app.run()
    except KeyboardInterrupt:
        print("\n用户中断")
    except Exception as e:
        print(f"\n发生错误: {e}")
        import traceback
        traceback.print_exc()

    print("\n程序已退出")


if __name__ == "__main__":
    asyncio.run(main())
