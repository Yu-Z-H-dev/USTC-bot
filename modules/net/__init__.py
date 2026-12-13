"""网络通模块：/net start | stop。

策略只来自 config.yaml 的 net 段（周期、范围、检查时刻、是否随启动开启）；
运行时记录写在 config/net/state.json（上次订阅日期与最近一次结果），不是配置。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import Path

from src.config.settings import get_settings
from src.context import AppContext
from src.health import health
from src.router import CommandHandler
from src.utils.logger import get_logger

from .policy import NetPolicy
from .scheduler import DailyRunner
from .service import NetService, _write_private, today

logger = get_logger('module.net')

_ctx: AppContext | None = None
_runner: DailyRunner | None = None
_service: NetService | None = None

_ICONS = {'subscribed': '✅', 'already': 'ℹ️', 'skipped': 'ℹ️', 'failed': '⚠️'}


def _init_from_ctx(ctx: AppContext) -> None:
    global _ctx, _service
    _ctx = ctx
    _service = None


def _root() -> Path:
    if _ctx is not None and _ctx.project_root is not None:
        return Path(_ctx.project_root)
    return Path(__file__).resolve().parents[2]


def _state_path() -> Path:
    return _root() / 'config' / 'net' / 'state.json'


def _policy() -> NetPolicy:
    return NetPolicy.from_config(get_settings().net)


def _migrate_legacy_policy(state_file: Path) -> None:
    """旧版把上次订阅日期放在 policy.json；配置收敛后只认 state.json。

    只在 state.json 里还没有上次订阅日期时搬运一次，不删除原文件。
    """
    legacy = state_file.with_name('policy.json')
    if not legacy.exists():
        return
    state: dict = {}
    if state_file.exists():
        try:
            loaded = json.loads(state_file.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                state = loaded
        except (OSError, json.JSONDecodeError):
            state = {}
    if state.get('last_subscribed_on'):
        return
    try:
        data = json.loads(legacy.read_text(encoding='utf-8'))
        day = dt.date.fromisoformat(str(data.get('last_subscribed_on') or ''))
    except (OSError, ValueError, AttributeError, json.JSONDecodeError):
        return
    state['last_subscribed_on'] = day.isoformat()
    try:
        _write_private(state_file, json.dumps(state, ensure_ascii=False, indent=2))
    except OSError:
        return
    logger.warning(
        '网络通：已把上次订阅日期 %s 从 policy.json 搬到 state.json；'
        'policy.json 不再被读取，可自行删除。', day.isoformat())
    if isinstance(data, dict) and data.get('enabled') and not get_settings().net.auto_start:
        logger.warning(
            '网络通：旧策略是开启的，但 config.yaml 的 net.auto_start 为 false，'
            '重启后不会自动巡检；要保留请把 net.auto_start 设为 true。')


def _service_instance() -> NetService:
    global _service
    if _service is None:
        if _ctx is None:
            raise RuntimeError('网络通模块尚未初始化')
        _migrate_legacy_policy(_state_path())
        cfg = get_settings().net
        _service = NetService(
            _ctx.auth,
            policy=_policy(),
            state_file=_state_path(),
        )
    return _service


def _notice(record: dict, previous: dict) -> str:
    """按结果生成飞书文案；空档日与已覆盖不打扰。"""
    action = record['action']
    msg = record['message']
    if action == 'subscribed':
        return f'✅ 网络通已续订：{msg}'
    if action == 'failed':
        count = int(record.get('consecutive_failures', 1))
        return f'⚠️ 网络通巡检失败（连续第 {count} 次）：{msg}'
    if action == 'skipped' and record.get('reason') == 'other_status':
        # 状态没变就只在第一次提醒，避免每天重复同一句。
        if previous.get('reason') == 'other_status' and previous.get('message') == msg:
            return ''
        return f'ℹ️ 网络通未改动：{msg}'
    return ''


async def _daily_job() -> None:
    service = _service_instance()
    previous = service.load_last()
    record = await service.run()
    action = record['action']
    logger.info(f'网络通巡检：{action} — {record["message"]}')
    if not get_settings().net.notify:
        return
    bot = _ctx.bot if _ctx else None
    if bot is None:
        return
    text = _notice(record, previous)
    if text:
        await bot.send_text(text)


async def _start_text() -> str:
    global _runner
    cfg = get_settings().net
    already_running = (_runner is not None and _runner.running
                       and _runner.next_at is not None)
    if not already_running:
        _runner = DailyRunner(_daily_job, cfg.check_time)
        _runner.start()

    service = _service_instance()
    try:
        # 立即按策略检查一次并把结果写进回复，否则用户看到的永远是「检查前」的日期。
        record = await service.run()
    except Exception as exc:  # 巡检本身已启动，这里只把失败原因回给用户
        logger.error('网络通首次检查异常', exc_info=True)
        record = {'action': 'failed', 'message': f'{type(exc).__name__}: {exc}'}
    logger.info(f'网络通首次检查：{record["action"]} — {record["message"]}')

    policy = service.policy
    head = 'ℹ️ 每日巡检已在运行' if already_running else '✅ 已开启每日巡检'
    next_at = _runner.next_at if _runner else None
    when = f'，下次 {next_at:%Y-%m-%d %H:%M}' if next_at else ''
    icon = _ICONS.get(record['action'], '❓')
    nxt = policy.next_due(today(), service.last_subscribed_on())
    lines = [
        f'{head}：每天 {cfg.check_time} 检查一次{when}',
        f'策略：{policy.describe()}（来自 config.yaml 的 net 段）',
        f'本次检查：{icon} {record["message"]}',
        f'下次订阅：{nxt:%Y-%m-%d}',
    ]
    if not cfg.auto_start:
        lines.append('提示：本次运行有效；重启后要自动开启，请把 config.yaml 的 '
                     'net.auto_start 设为 true。')
    return '\n'.join(lines)


def _stop_text() -> str:
    global _runner
    was_running = _runner is not None and _runner.stop()
    _runner = None
    if not was_running:
        return 'ℹ️ 每日巡检本来就没有在运行'
    if get_settings().net.auto_start:
        tail = '；重启后仍会自动开启（config.yaml 的 net.auto_start 为 true）'
    else:
        tail = '；重启后不会自动开启'
    return f'✅ 已停止每日巡检（本次运行）{tail}'


async def _auto_start() -> None:
    await asyncio.sleep(3)
    logger.info(await _start_text())


class NetHandler(CommandHandler):
    """「/net」的子命令：只负责开关巡检，策略在 config.yaml 里改。"""

    async def handle(self, args: list[str]) -> str:
        sub = args[0].lower() if args else ''
        if sub in ('help', '-h', '--help'):
            return self.get_usage()
        if sub == 'start':
            return await _start_text()
        if sub == 'stop':
            return _stop_text()
        if sub:
            return f'❌ 未知子命令：{sub}\n{self.get_usage_simple()}'
        return self.get_usage()

    def get_usage(self) -> str:
        return '\n'.join([
            '网络通出校访问巡检（周期、范围、检查时刻见 config.yaml 的 net 段）',
            '/net start - 开启每日巡检并立即检查一次',
            '/net stop - 停止本次运行的每日巡检',
        ])

    def get_usage_simple(self) -> str:
        return '/net start|stop'


def register(ctx: AppContext) -> None:
    _init_from_ctx(ctx)
    ctx.registry.register('net', NetHandler(), module_name='网络通')
    # 是否随启动开启只由 config.yaml 的 net.auto_start 决定。
    if get_settings().net.auto_start:
        health.spawn('引导·网络通巡检', _auto_start())
