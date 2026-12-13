"""网络通模块：/net status | policy | once | start | stop。

订阅动作固定为国内、预约中止、只预约到当天；何时执行由策略决定
（默认每 2 天一次，最小单位是自然日），策略保存在 config/net/policy.json。
"""
from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

from src.config.settings import get_settings
from src.context import AppContext
from src.health import health
from src.router import CommandHandler
from src.utils.logger import get_logger

from .client import NetError, NetState
from .policy import NetPolicy
from .scheduler import DailyRunner
from .service import NetService, today

logger = get_logger("module.net")

_ctx: AppContext | None = None
_runner: DailyRunner | None = None
_service: NetService | None = None


def _init_from_ctx(ctx: AppContext) -> None:
    global _ctx, _service
    _ctx = ctx
    _service = None


def _root() -> Path:
    if _ctx is not None and _ctx.project_root is not None:
        return Path(_ctx.project_root)
    return Path(__file__).resolve().parents[2]


def _policy_path() -> Path:
    return _root() / "config" / "net" / "policy.json"


def _state_path() -> Path:
    return _root() / "config" / "net" / "state.json"


def _policy() -> NetPolicy:
    cfg = get_settings().net
    return NetPolicy.load(
        _policy_path(),
        cycle_days=cfg.cycle_days,
        scope="domestic",
        account_status="3",
        check_time=cfg.check_time,
    )


def _service_instance() -> NetService:
    global _service
    if _service is None:
        if _ctx is None:
            raise RuntimeError("网络通模块尚未初始化")
        cfg = get_settings().net
        _service = NetService(
            _ctx.auth,
            account_id=cfg.account_id,
            policy=_policy(),
            state_file=_state_path(),
        )
    return _service


def _format_state(state: NetState, policy: NetPolicy) -> str:
    lines = [f"账户 {state.account_id}", f"当前：{state.describe()}"]
    day = today()
    if state.is_scheduled_stop and state.end_date is not None:
        end = state.end_date
        if end >= day:
            label = f"已覆盖（预约到 {end:%Y-%m-%d}）"
        elif policy.cycle_days > 1 and (day - end).days < policy.cycle_days:
            label = f"空档日（预约到 {end:%Y-%m-%d}，按策略今天不订）"
        else:
            label = f"未覆盖（预约到 {end:%Y-%m-%d}）"
        lines.append(f"今天 {day:%Y-%m-%d}：{label}")
    return "\n".join(lines)


def _policy_text(policy: NetPolicy | None = None) -> str:
    policy = policy or _policy()
    day = today()
    lines = [f"策略：{policy.describe()}"]
    if policy.last_subscribed_on is not None:
        lines.append(f"上次订阅：{policy.last_subscribed_on:%Y-%m-%d}")
    else:
        lines.append("上次订阅：无（下次检查即订阅）")
    nxt = policy.next_due(day)
    suffix = "（今天）" if nxt == day else ""
    lines.append(f"下次订阅：{nxt:%Y-%m-%d}{suffix}")
    return "\n".join(lines)


async def _status_text() -> str:
    try:
        state = await _service_instance().status()
    except NetError as exc:
        return f"❌ 查询失败：{exc}"
    except Exception as exc:
        logger.error("网络通状态查询失败", exc_info=True)
        return f"❌ 查询失败：{type(exc).__name__}: {exc}"

    cfg = get_settings().net
    policy = _service_instance().policy
    day = today()
    running = (_runner is not None and _runner.running
               and _runner.next_at is not None)
    enabled = policy.enabled
    due = policy.is_due(day)

    lines = [_format_state(state, policy), "", _policy_text(policy)]
    if running:
        state_label = "生效中"
    elif enabled:
        state_label = "已开启但巡检未运行（异常，可 /net start 重启巡检）"
    else:
        state_label = "未生效（用 /net start 开启）"
    lines.append("策略状态：" + state_label)
    lines.append(
        "到期判断：" + ("今天到期，下一个检查点会提交"
                        if due else f"空档日，下次 {policy.next_due(day):%Y-%m-%d}")
    )
    if running:
        lines.append(
            f"巡检：运行中，下次 {_runner.next_at:%Y-%m-%d %H:%M}"
            f"（每天 {cfg.check_time} 检查一次）"
        )
    else:
        lines.append("巡检：已停止（/net start 开启，/net stop 停止）")

    last = _service_instance().load_last()
    if last:
        stamp = last.get("last_run_time", "")
        action = last.get("action", "")
        message = last.get("message", "")
        lines.append(f"最近一次：{stamp} {action} — {message}")
    return "\n".join(lines)


def _policy_set_text(value: str) -> str:
    global _service
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError):
        return "❌ 周期应为正整数天数：1=每天，2=隔天，3=每三天…"
    if not 1 <= days <= 60:
        return "❌ 周期应在 1–60 天之间"
    policy = _policy()
    policy.cycle_days = days
    policy.save()
    _service = None  # 让下次调用重新加载策略
    return f"✅ 策略已更新：{policy.describe()}\n下次订阅：{policy.next_due(today()):%Y-%m-%d}"


async def _once_text() -> str:
    record = await _service_instance().run(force=True)
    icon = {"subscribed": "✅", "already": "ℹ️", "skipped": "ℹ️", "failed": "❌"}.get(
        record["action"], "❓"
    )
    return f"{icon} {record['message']}"


async def _start_text() -> str:
    global _runner
    cfg = get_settings().net
    policy = _policy()
    policy.enabled = True
    policy.save()  # 首次 start 时把策略落盘，之后可 /net policy 调整
    already_running = (_runner is not None and _runner.running
                       and _runner.next_at is not None)
    if not already_running:
        _runner = DailyRunner(_daily_job, cfg.check_time)
        _runner.start()

    # 立即按策略检查一次，并把结果写进回复；否则用户看到的是「检查前」的
    # 下次订阅日期（永远是今天），与实际不符。
    record = await _service_instance().run(force=False)
    logger.info(f"网络通首次检查：{record['action']} — {record['message']}")
    policy = _service_instance().policy
    icon = {"subscribed": "✅", "already": "ℹ️", "skipped": "ℹ️",
            "failed": "❌"}.get(record["action"], "❓")

    head = ("ℹ️ 每日巡检已在运行" if already_running else "✅ 已开启每日巡检")
    lines = [
        f"{head}：每天 {cfg.check_time} 检查一次"
        + (f"，下次 {_runner.next_at:%Y-%m-%d %H:%M}" if _runner and _runner.next_at else ""),
        f"当前策略：{policy.describe()}",
        f"本次检查：{icon} {record['message']}",
        f"下次订阅：{policy.next_due(today()):%Y-%m-%d}",
    ]
    return "\n".join(lines)


def _stop_text() -> str:
    global _runner
    # 记住「用户主动停止」，重启后不再自动恢复巡检
    policy = _policy()
    policy.enabled = False
    policy.save()
    if _runner is None or not _runner.stop():
        _runner = None
        return "✅ 已停止每日巡检（重启后也不会自动恢复）"
    _runner = None
    return "✅ 已停止每日巡检（重启后也不会自动恢复）"


async def _daily_job() -> None:
    record = await _service_instance().run(force=False)
    logger.info(f"网络通巡检：{record['action']} — {record['message']}")
    cfg = get_settings().net
    bot = _ctx.bot if _ctx else None
    if not cfg.notify or bot is None:
        return
    if record["action"] == "failed":
        await bot.send_text(f"⚠️ 网络通巡检失败：{record['message']}")
    elif record["action"] == "subscribed":
        await bot.send_text(f"✅ 网络通已续订：{record['message']}")


async def _auto_start() -> None:
    await asyncio.sleep(3)
    logger.info(await _start_text())


class NetHandler(CommandHandler):
    """`/net` 的子命令。"""

    async def handle(self, args: list[str]) -> str:
        sub = args[0].lower() if args else "status"
        if sub in ("help", "-h", "--help"):
            return self.get_usage()
        if sub == "status":
            return await _status_text()
        if sub == "policy":
            return _policy_set_text(args[1]) if len(args) > 1 else _policy_text()
        if sub == "once":
            return await _once_text()
        if sub == "start":
            return await _start_text()
        if sub == "stop":
            return _stop_text()
        return f"❌ 未知子命令：{sub}\n{self.get_usage_simple()}"

    def get_usage(self) -> str:
        return "\n".join([
            "网络通出校访问（固定国内、预约中止、只订到当天）",
            "/net status        订阅状态 + 当前策略 + 巡检计划",
            "/net policy        只看策略",
            "/net policy 2      设为每 2 天订阅一次（1=每天）",
            "/net once          立即预约今天，已覆盖则跳过",
            "/net start         按策略开启每日巡检（默认 00:05）",
            "/net stop          停止每日巡检",
        ])

    def get_usage_simple(self) -> str:
        return "/net status|policy [天数]|once|start|stop"


def register(ctx: AppContext) -> None:
    _init_from_ctx(ctx)
    ctx.registry.register("net", NetHandler(), module_name="网络通")
    # 用户开过巡检（policy.enabled）就随进程恢复，避免重启后静默失效
    policy = _policy()
    if get_settings().net.auto_start or policy.enabled:
        health.spawn("引导·网络通巡检", _auto_start())
