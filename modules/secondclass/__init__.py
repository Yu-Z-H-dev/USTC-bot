"""
第二课堂模块 — USTC 第二课堂活动监控与辅助报名。

命令列表：
  /sc_refresh [full]                        — 立即刷新我的参与/学时缓存（full 同时扫描）
  /sc_check [深度] [推送] [对比差异]        — 更新数据库并检查差异
  /sc_valid [all] [rescan] [refresh]          — 查看可报名的活动
  /sc_search <关键词>                       — 搜索活动
  /sc_info                                   — 查看已报名活动
  /sc_join <序号>                            — 预览报名，按提示确认
  /sc_cancel <序号>                          — 预览取消报名，按提示确认
  /sc_queue [list|remove <活动ID>]            — 查看或停止空位跟踪
  /sc_ignore <序号|all|AI>                    — 标记不感兴趣
  /sc_interested <ai|db|time> <序号> — 恢复被筛选的活动
  /sc_preference [感兴趣|不感兴趣]           — 查看偏好与活动库的交集
  /sc_check start|stop|status                — 管理后台定时扫描
  /sc_sign [on|off|status]                    — 科气值签到 + 每日自动签到开关；on 启用每日自动签到、off 停用、status 查询
  /sc_sign                                    — 立即手动签到一次（无参）
    /sc_stats [on/off/status]                   — 学习统计卡片（学时/科气值/参与项目）+ 每日定时汇报开关（缺省 22:30）

筛选模式（config 的 secondclass.mode）：
  normal  — AI 判定 + 感兴趣/不感兴趣 + 态度隐藏 + 课表时段，全部生效
  overlap — 只按平台规则推送：仅去重已报名，时间重叠只打【重】；
            扫描推送、/sc_valid、报名前课表确认都跟随该模式
"""

from __future__ import annotations

import asyncio
import secrets
import time
import traceback
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

# pyustc 官方版兼容垫片（幂等）：必须在任何 pyustc import 之前生效，
# 补全 Status.ABNORMAL/PUBLISHED 等官方发布版缺失的成员。
from src.pyustc_compat import apply_pyustc_compat  # noqa: E402

apply_pyustc_compat()

from pyustc.young import SecondClass  # noqa: E402
from pyustc.young.second_class import Status  # noqa: E402

from src.config.settings import get_settings
from src.context import AppContext
from src.health import health
from src.router import CommandHandler, RouteRegistry
from src.utils.logger import get_logger

from .ai_filter import build_ai_filter
from .card_builder import ActivityCardBuilder, ActivityListRequest, CardButtonConfig, CardDisplayConfig
from .filters import ActivityFilterPipeline, FilterContext, TimeFilter
from .attitude import MAYBE, SKIP, WANT, VERDICT_LABELS
from .conflict import ENDED_GRACE, Occupied, find_conflict, load_occupancy_async, occupancy_from_enrollment
from .enroll_queue import AUTO, REMIND, WAITING, EnrollQueueStore
from .enroll_service import EnrollStatus, EnrollmentService, is_full
from .enroll_watcher import EnrollWatcher
from .models import FilteredActivity
from .policy import OVERLAP, current_policy
from .preferences import UserPreferenceManager, load_time_filter_config
from . import my_hours as sc_my_hours
from .scanner import ScanCoordinator, SecondClassScanner
from .vacancy_monitor import VacancyMonitor
from .view import format_change_value
from . import sign as sc_sign
from . import stats as sc_stats
from . import reminder as sc_reminder
from . import sign_watch as sc_sign_watch

logger = get_logger("module.secondclass")

# ── 全局依赖注入 ──────────────────────────

_bot = None
_auth = None
_scanner: SecondClassScanner | None = None
_preference_manager: UserPreferenceManager | None = None
_filter_pipeline: ActivityFilterPipeline | None = None
_vacancy_monitor: VacancyMonitor | None = None
_card_builder = ActivityCardBuilder()
_card_config = CardDisplayConfig()
_scanning = False  # 标记是否正在扫描/generating活动列表
_join_locks: dict[str, asyncio.Lock] = {}
_enroll_queue: EnrollQueueStore | None = None
_enroll_watcher: EnrollWatcher | None = None
_CONFIRM_TTL = 300
_CONFIRM_LIMIT = 256


@dataclass(frozen=True)
class _Confirmation:
    kind: str
    activity_id: str
    activity_name: str
    owner: str
    operator: str
    expires: float


_confirmations: dict[str, _Confirmation] = {}


def _account_owner() -> str:
    return getattr(_auth, "username", "") or ""


@dataclass
class _EnrollmentGate:
    lock: asyncio.Lock
    users: int = 0


_account_gates: dict[str, _EnrollmentGate] = {}
_confirmed_occupancy: dict[str, dict[str, Occupied]] = {}


@asynccontextmanager
async def _account_write_gate(owner: str):
    """Serialize enrollment mutations for one account inside this Bot process."""
    gate = _account_gates.get(owner)
    if gate is None:
        gate = _account_gates[owner] = _EnrollmentGate(asyncio.Lock())
    gate.users += 1
    try:
        async with gate.lock:
            yield
    finally:
        gate.users -= 1
        if not gate.users:
            del _account_gates[owner]


@asynccontextmanager
async def _lock_enrollment_activity(activity_id: str):
    """Do not hold the item's revocation lock while waiting for another activity."""
    owner = _account_owner()
    async with _account_write_gate(owner):
        if owner != _account_owner():
            yield False
            return
        async with _per_activity_lock(_join_locks, activity_id) as acquired:
            yield acquired


def _issue_confirmation(kind: str, activity: SecondClass, operator: str = "") -> str:
    now = time.monotonic()
    for token, record in list(_confirmations.items()):
        if record.expires <= now:
            del _confirmations[token]
    if len(_confirmations) >= _CONFIRM_LIMIT:
        del _confirmations[next(iter(_confirmations))]
    token = secrets.token_urlsafe(12)
    _confirmations[token] = _Confirmation(
        kind, activity.id, activity.name or activity.id, _account_owner(), operator, now + _CONFIRM_TTL,
    )
    return token


def _take_confirmation(
    token: str, kind: str, operator: str = "", activity_id: str = "",
) -> _Confirmation | None:
    if not isinstance(token, str):
        return None
    record = _confirmations.get(token)
    if record is None:
        return None
    if record.expires <= time.monotonic():
        del _confirmations[token]
        return None
    if (record.kind != kind or record.owner != _account_owner()
            or (record.operator and record.operator != operator)
            or (activity_id and record.activity_id != activity_id)):
        return None
    return _confirmations.pop(token)


def _invalidate_tracking_choices(activity_id: str, *, include_schedule: bool = False) -> None:
    kinds = {"vacancy", "schedule"} if include_schedule else {"vacancy"}
    for token, record in list(_confirmations.items()):
        if record.activity_id == activity_id and record.kind in kinds:
            del _confirmations[token]


def _expired_confirmation() -> dict:
    return {"toast": {"type": "error", "content": "确认已失效或已使用，请重新发起操作"}}


@asynccontextmanager
async def _per_activity_lock(registry: dict[str, asyncio.Lock], activity_id: str):
    """按活动 id 提供互斥，并在释放后清理字典条目。

    用法::

        async with _per_activity_lock(_join_locks, activity_id) as acquired:
            if not acquired:
                return {"toast": ...}   # 已有同类操作在处理中

    为什么需要清理：registry 以 activity_id 为键，原先只 setdefault 从不删除，
    每操作一个活动就永久留下一个 Lock，属无界增长。

    为什么不用 WeakValueDictionary：锁若只被字典强引用，一旦没有其他强引用
    就会被立即回收，互斥随之失效。故采用「释放后、确认无人等待再 pop」。
    """
    lock = registry.setdefault(activity_id, asyncio.Lock())
    if lock.locked():
        yield False          # 已在处理中，不进入临界区
        return
    # 注意：清理必须放在 async with 之外。若写在 with 体内的 finally，
    # 那时锁仍被自己持有（locked() 为 True），条目永远不会被移除。
    try:
        async with lock:
            yield True
    finally:
        if not lock.locked():
            registry.pop(activity_id, None)
# 扫描回调里跑 AI 筛选的上限。每个活动最坏 = 单请求超时 × (重试次数+1) + 退避，
# 若不封顶，首批 30 个新活动可能把扫描循环单飞阻塞 20 分钟以上。
SCAN_AI_FILTER_TIMEOUT_SECONDS = 300
# 方案 A：AI 筛选失败/超时不再未过滤推送，新活动进待审队列，下轮补判后再推。
AI_PENDING_REVIEW_MAX_ATTEMPTS = 4
AI_PENDING_REVIEW_COOLDOWN_SECONDS = 300


def set_bot(bot) -> None:
    global _bot
    _bot = bot
    sc_sign.set_bot(bot)      # 科气签到模块共用 bot 引用
    sc_stats.set_bot(bot)     # 学习统计模块共用 bot 引用
    sc_reminder.set_bot(bot)  # 参加提醒模块共用 bot 引用
    sc_sign_watch.set_bot(bot)  # 签退守望模块共用 bot 引用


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
    sc_sign.set_ctx(ctx)     # 科气签到模块注入项目根路径
    sc_stats.set_ctx(ctx)    # 学习统计模块注入项目根路径
    sc_reminder.set_ctx(ctx) # 参加提醒模块注入项目根路径


def get_card_action_handler():
    """返回卡片交互处理器，供 main.py 注册。"""
    return _on_sc_card_action


# ── 模块初始化（懒加载） ──────────────────

def _ensure_db_dir() -> Path:
    cfg = get_settings()
    data_dir = Path(cfg.database.data_dir) if hasattr(cfg, 'database') else Path("./data")
    return data_dir / "secondclass"


_calendar_store = None


def _ensure_calendar_store():
    """懒加载日历映射表（单例）。"""
    global _calendar_store
    if _calendar_store is None:
        from .calendar_store import CalendarStore
        _calendar_store = CalendarStore(_ensure_db_dir())
    return _calendar_store


def _calendar_user_id(operator_open_id: str | None = None) -> str | None:
    """取日历邀请对象：优先点击者 open_id，其次配置的 feishu.user_id。"""
    cfg = get_settings()
    if operator_open_id:
        return operator_open_id
    uid = getattr(cfg.feishu, "user_id", "") or ""
    return uid or None


def _calendar_enabled() -> bool:
    cfg = get_settings()
    return bool(getattr(cfg.secondclass, "calendar_sync_enabled", True))


def _calendar_feishu_creds() -> tuple[str, str] | None:
    cfg = get_settings()
    if not (cfg.feishu.app_id and cfg.feishu.app_secret):
        return None
    return cfg.feishu.app_id, cfg.feishu.app_secret


def _ensure_scanner() -> SecondClassScanner:
    global _scanner
    if _scanner is None:
        data_dir = _ensure_db_dir()
        coordinator = ScanCoordinator(auth=_auth, db_dir=data_dir)
        _scanner = SecondClassScanner(coordinator)
        _scanner.set_on_scan_complete(_on_scan_complete)
    return _scanner


async def _on_scan_complete(result):
    """扫描完成回调：发现新增活动或已报名活动变化时推送飞书通知。

    - 新增活动 → 文本摘要 + 活动卡片（带感兴趣/忽略按钮）
    - 已报名活动变化（新报名/取消/状态或时长变更）→ 文本摘要
    无任何变化时静默不发，避免定时扫描刷屏。
    """
    if not _bot or not result.success:
        return

    # 推送口径由全局筛选模式决定（normal=AI；overlap=规则内全推、重叠只打【重】）
    policy = current_policy()

    # 每次成功扫描都刷新「我的参与 + 学时公示」缓存：即使活动目录没有差异，
    # 报名状态、参与记录和学时结论也可能变化（/sc_info 读这里）。
    # 以前这行在 diff 判断之后，导致「活动没变 → 参与缓存永远是旧的」。
    await _refresh_my_hours_cache()

    diff = result.diff
    if diff is None or not diff.has_changes():
        return

    # ── 新增活动 → 文本摘要 + 卡片 ──
    if diff.added:
        added_ids = [c.activity_id for c in diff.added]
        try:
            from .db import ActivityRepository
            repo = ActivityRepository()
            activities = await repo.get_by_ids(result.new_db_path, added_ids)
            if activities:
                # 区分新活动（无 parent_id）和新子活动（有 parent_id）
                new_parents = [a for a in activities if not a.data.get("parentId")]
                new_children = [a for a in activities if a.data.get("parentId")]

                if new_parents:
                    # 经过过滤管道（AI 筛选 + 忽略列表 + 重叠检测）
                    filtered_ok = True
                    try:
                        pm = _ensure_preferences()
                        await pm.initialize()
                        pipeline = _ensure_pipeline()
                        # 与 repo.list_valid() 的语义对齐：diff.added 只按 id 差集取，
                        # 本身不带状态约束，这里补上安全网，避免非可报名状态被当作新活动推送。
                        ctx = _filter_context(
                            result.new_db_path,
                            source="scan",
                            allowed_statuses=(Status.APPLYING, Status.PUBLISHED),
                        )
                        filter_result = await asyncio.wait_for(
                            pipeline.apply(new_parents, ctx),
                            timeout=SCAN_AI_FILTER_TIMEOUT_SECONDS,
                        )
                        kept_parents = filter_result.kept
                        overlap_reasons = filter_result.overlap_reasons or {}
                        ai_reasons = filter_result.ai_keep_reasons or {}
                    except Exception as e:
                        logger.error(f"AI 筛选失败，本批 {len(new_parents)} 个新活动暂不推送，已加入待审队列: {e}", exc_info=True)
                        filtered_ok = False
                        kept_parents = []
                        overlap_reasons = {}
                        ai_reasons = {}
                        if new_parents and policy.ai:
                            try:
                                _pm = _ensure_preferences()
                                await _pm.initialize()
                                await _pm.add_pending_ai_review(
                                    [(a.id, None) for a in new_parents]
                                )
                            except Exception as _e:
                                logger.error(f"待审队列写入失败: {_e}", exc_info=True)

                    if kept_parents:
                        if filtered_ok:
                            suffix = "经 AI 筛选" if policy.ai else "规则内全部推送"
                            header = (
                                f"📡 第二课堂发现 {len(kept_parents)} 个新活动"
                                f"（共 {len(new_parents)} 个，{suffix}）："
                            )
                        else:
                            header = (
                                f"📡 第二课堂发现 {len(kept_parents)} 个新活动"
                                f"（⚠️ 筛选未生效，未经 AI 过滤）："
                            )
                        await _bot.send_text(header)
                        await _send_activity_cards(
                            kept_parents, title="🆕 新活动",
                            ai_reasons=ai_reasons or None,
                            overlap_reasons=overlap_reasons or None,
                        )

                if new_children:
                    # 首次启用 expand_series 时旧快照无子活动，跳过通知避免洪水
                    old_has_children = (
                        await repo.has_children(result.old_db_path)
                        if result.old_db_path else False
                    )
                    if not old_has_children:
                        logger.info(
                            f"首次展开子活动基线入库 {len(new_children)} 个，跳过通知"
                        )
                    else:
                        # 与 new_parents 完全对齐：每个子活动独立过过滤管道
                        # （状态安全网 + 忽略列表 + 重叠标记 + AI 筛选）。
                        filtered_ok = True
                        try:
                            pm = _ensure_preferences()
                            await pm.initialize()
                            pipeline = _ensure_pipeline()
                            ctx = _filter_context(
                                result.new_db_path,
                                source="scan",
                                allowed_statuses=(Status.APPLYING, Status.PUBLISHED),
                            )
                            filter_result = await asyncio.wait_for(
                                pipeline.apply(new_children, ctx),
                                timeout=SCAN_AI_FILTER_TIMEOUT_SECONDS,
                            )
                            kept_children = filter_result.kept
                            overlap_reasons = filter_result.overlap_reasons or {}
                            ai_reasons = filter_result.ai_keep_reasons or {}
                        except Exception as e:
                            logger.error(f"子活动 AI 筛选失败，本批 {len(new_children)} 个子活动暂不推送，已加入待审队列: {e}", exc_info=True)
                            filtered_ok = False
                            kept_children = []
                            overlap_reasons = {}
                            ai_reasons = {}
                            if new_children and policy.ai:
                                try:
                                    _pm = _ensure_preferences()
                                    await _pm.initialize()
                                    await _pm.add_pending_ai_review(
                                        [(a.id, str(a.data.get("parentId")) or None) for a in new_children]
                                    )
                                except Exception as _e:
                                    logger.error(f"待审队列写入失败: {_e}", exc_info=True)

                        if not kept_children:
                            logger.info(
                                f"新增子活动 {len(new_children)} 个，经筛选后无保留，跳过通知"
                            )
                        else:
                            # 按父活动分组，逐组通知并标明所属系列活动名称
                            parent_ids = list(dict.fromkeys(
                                str(a.data.get("parentId")) for a in kept_children
                                if a.data.get("parentId")
                            ))
                            parent_names = {}
                            if parent_ids:
                                parents = await repo.get_by_ids(
                                    result.new_db_path, parent_ids
                                )
                                parent_names = {p.id: p.name for p in parents}
                            grouped: dict[str, list] = {}
                            for child in kept_children:
                                pid = str(child.data.get("parentId"))
                                grouped.setdefault(pid, []).append(child)
                            for pid, children in grouped.items():
                                parent_name = parent_names.get(
                                    pid, f"未知系列活动({pid})"
                                )
                                if filtered_ok:
                                    if policy.ai:
                                        note = (
                                            f"（共 {len(new_children)} 个，"
                                            f"经 AI 筛选保留 {len(kept_children)} 个）"
                                        )
                                    else:
                                        note = f"（共 {len(new_children)} 个，规则内全部推送）"
                                else:
                                    note = "（⚠️ 筛选未生效，未经 AI 过滤）"
                                await _bot.send_text(
                                    f"📡 系列活动「{parent_name}」新增 "
                                    f"{len(children)} 个子活动{note}"
                                )
                                await _send_activity_cards(
                                    children,
                                    title=f"🆕 「{parent_name}」的新子活动",
                                    ai_reasons=ai_reasons or None,
                                    overlap_reasons=overlap_reasons or None,
                                )
        except Exception as e:
            logger.error(f"发送新活动通知失败: {e}", exc_info=True)

    # ── 已报名活动时间/地点变化 → 文本摘要 ──
    location_fields = {"hold_time", "place_info"}
    visible_changes = []
    for change in result.enrolled_changes:
        fields = [field for field in change.field_changes if field.field_name in location_fields]
        if fields:
            visible_changes.append((change, fields))
    if visible_changes:
        lines = [f"📋 已报名活动时间/地点有变化（{len(visible_changes)} 项）："]
        for change, fields in visible_changes:
            details = []
            for field in fields:
                old_value, new_value = field.old_value, field.new_value
                if field.field_name == "hold_time":
                    label = "举办时间"
                else:
                    label = "地点"
                old_value = format_change_value(field.field_name, field.old_value)
                new_value = format_change_value(field.field_name, field.new_value)
                details.append(f"{label}: {old_value} → {new_value}")
            lines.append(f"  📝 {change.activity_name}（{'；'.join(details)}）")
        try:
            await _bot.send_text("\n".join(lines))
        except Exception as e:
            logger.error(f"发送已报名时间地点变化通知失败: {e}", exc_info=True)

    # ── 日历：差异驱动（applied 翻转）增/删日程 ──
    await _sync_calendar_on_scan(result)

    # ── 待审队列：补判此前 AI 失败暂缓推送的新活动 ──
    await _process_pending_ai_review(result)


# 参与缓存刷新互斥：后台扫描和 /sc_refresh 同时触发时只拉一次
_my_hours_refresh_lock = asyncio.Lock()


async def _refresh_my_hours_cache() -> int:
    """刷新「我的参与」与「学时公示」缓存，返回缓存中的参与活动数。

    放在扫描之后而不是 /sc_info 里：拉一次参与列表要 ~10s（服务端单次请求
    固定开销就有 8.5s），放在用户命令路径上就是十几秒的白屏。放后台，
    /sc_info 只读库。

    不抛异常，任何失败只记日志并返回 0 —— 缓存陈旧总比扫描失败好。
    """
    if not _auth:
        return 0
    async with _my_hours_refresh_lock:
        try:
            db_path = _ensure_preferences().db_path
            await sc_my_hours.initialize(db_path)
            n = await sc_my_hours.refresh_participations(db_path, _auth)
            if not n:
                logger.warning("本轮未刷新参与列表（接口失败），沿用上次缓存")
                return 0
            activities, _ = await sc_my_hours.load_participations(db_path)
            # 报名人数：参与记录的 applyNum 恒为 0（实测 288/288），必须从活动详情补
            await sc_my_hours.enrich_apply_stats(
                db_path, _auth, skip_status_codes=_INFO_HIDDEN_STATUSES
            )
            activities, _ = await sc_my_hours.load_participations(db_path)
            await sc_my_hours.refresh_hours(db_path, _auth, activities)
            return len(activities)
        except Exception as e:  # noqa: BLE001
            logger.error(f"刷新我的参与/学时缓存失败: {e}", exc_info=True)
            return 0


async def _process_pending_ai_review(result) -> None:
    """补判此前 AI 失败暂缓推送的新活动，判定成功后才推送。

    方案 A 兜底：AI 审核失败/超时的新活动不再未过滤直接推送，而是进
    待审队列；此后每轮扫描尝试补判，保留的被推送，再次失败累计次数，
    超过上限则放弃（避免对失效模型无限重试）。
    """
    latest = result.new_db_path
    if not latest or not _bot:
        return

    # overlap 模式不跑 AI：队列里的积压都是 Normal 时代因 AI 失败留下的，
    # 直接清空而不是补推 —— 它们可能已过期，一次性补推只会变成轰炸。
    if not current_policy().ai:
        try:
            _pm = _ensure_preferences()
            await _pm.initialize()
            pending = await _pm.get_pending_ai_review()
            if pending:
                await _pm.remove_pending_ai_review([p["activity_id"] for p in pending])
                logger.info(f"overlap 模式：已清空 {len(pending)} 条 AI 待审积压")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"清空 AI 待审队列失败: {e}")
        return

    pm = None
    due: list[dict] = []
    try:
        pm = _ensure_preferences()
        await pm.initialize()
        pending = await pm.get_pending_ai_review()
        if not pending:
            return
        now = int(datetime.now().timestamp())
        due = [
            p for p in pending
            if p["last_attempt_at"] is None
            or now - p["last_attempt_at"] >= AI_PENDING_REVIEW_COOLDOWN_SECONDS
        ]
        if not due:
            return

        from .db import ActivityRepository
        repo = ActivityRepository()
        ids = [p["activity_id"] for p in due]
        activities = await repo.get_by_ids(latest, ids)
        by_id = {a.id for a in activities}
        still_present = activities
        gone = [aid for aid in ids if aid not in by_id]
        if gone:
            await pm.remove_pending_ai_review(gone)

        pipeline = _ensure_pipeline()
        ctx = _filter_context(
            latest,
            source="scan",
            allowed_statuses=(Status.APPLYING, Status.PUBLISHED),
        )
        filter_result = await asyncio.wait_for(
            pipeline.apply(still_present, ctx),
            timeout=SCAN_AI_FILTER_TIMEOUT_SECONDS,
        )
        kept = filter_result.kept
        overlap_reasons = filter_result.overlap_reasons or {}
        ai_reasons = filter_result.ai_keep_reasons or {}

        # 判定成功：整批出队
        await pm.remove_pending_ai_review(ids)
        if not kept:
            logger.info(f"待审队列补判完成：{len(still_present)} 个活动已判定，无保留，跳过推送")
            return

        new_parents = [a for a in kept if not a.data.get("parentId")]
        new_children = [a for a in kept if a.data.get("parentId")]
        if new_parents:
            await _bot.send_text(
                f"📡 补推：{len(new_parents)} 个此前暂缓的新活动（已通过 AI 筛选）："
            )
            await _send_activity_cards(
                new_parents, title="🆕 新活动（补推）",
                ai_reasons=ai_reasons or None,
                overlap_reasons=overlap_reasons or None,
            )
        if new_children:
            parent_ids = list(dict.fromkeys(
                str(a.data.get("parentId")) for a in new_children
                if a.data.get("parentId")
            ))
            parent_names = {}
            if parent_ids:
                parents = await repo.get_by_ids(latest, parent_ids)
                parent_names = {p.id: p.name for p in parents}
            grouped: dict[str, list] = {}
            for child in new_children:
                pid = str(child.data.get("parentId"))
                grouped.setdefault(pid, []).append(child)
            for pid, children in grouped.items():
                parent_name = parent_names.get(pid, f"未知系列活动({pid})")
                await _bot.send_text(
                    f"📡 补推：系列活动「{parent_name}」新增 {len(children)} 个子活动（已通过 AI 筛选）："
                )
                await _send_activity_cards(
                    children,
                    title=f"🆕 「{parent_name}」的新子活动（补推）",
                    ai_reasons=ai_reasons or None,
                    overlap_reasons=overlap_reasons or None,
                )
    except asyncio.TimeoutError:
        if pm is not None and due:
            await _bump_pending_review(pm, due)
        logger.error(f"待审队列补判超时：{len(due)} 个暂缓，下轮再试")
    except Exception as e:
        if pm is not None and due:
            await _bump_pending_review(pm, due)
        logger.error(f"待审队列补判失败: {e}", exc_info=True)


async def _bump_pending_review(pm, due: list[dict]) -> None:
    """补判失败：累计尝试次数，超过上限放弃并清出队列。"""
    try:
        ids = [p["activity_id"] for p in due]
        await pm.bump_pending_ai_review(ids)
        exceeded = [
            p["activity_id"]
            for p in due
            if (p["attempts"] or 0) + 1 >= AI_PENDING_REVIEW_MAX_ATTEMPTS
        ]
        if exceeded:
            await pm.remove_pending_ai_review(exceeded)
            logger.warning(f"待审队列：{len(exceeded)} 个活动补判多次失败，放弃推送")
    except Exception as e:
        logger.error(f"待审队列次数更新失败: {e}", exc_info=True)


async def _calendar_enrolled_ids_from_db(db_path: Path) -> set[str]:
    """读最新快照里 applied=True 的活动 id 集合。"""
    from .db import ActivityRepository
    return await ActivityRepository().list_enrolled_ids(db_path) if db_path else set()


async def _sync_calendar_on_scan(result) -> None:
    """扫描完成后按 diff 差异同步日历（增/删），并做全量对账。

    不抛异常，任何失败只记日志，不干扰扫描主流程。
    """
    if not _calendar_enabled():
        return
    creds = _calendar_feishu_creds()
    if not creds or not result.success:
        return
    user_id = _calendar_user_id()
    if not user_id:
        logger.debug("未配置日历邀请 user_id，跳过日历同步")
        return

    from .calendar import (
        activity_not_ended,
        ensure_calendar_event,
        reconcile_calendar,
        remove_calendar_event,
        update_calendar_event,
    )
    from .db import ActivityRepository
    store = _ensure_calendar_store()
    app_id, app_secret = creds

    try:
        # 1) applied 翻转 → 精确增/删
        enrolled_ids = await _calendar_enrolled_ids_from_db(result.new_db_path)
        repo = ActivityRepository()
        for ch in (result.enrolled_changes or []):
            applied_fc = next((fc for fc in ch.field_changes if fc.field_name == "applied"), None)
            if not applied_fc:
                continue
            old_v, new_v = bool(applied_fc.old_value), bool(applied_fc.new_value)
            if not old_v and new_v:
                # 新报名 → 建日程
                acts = await repo.get_by_ids(result.new_db_path, [ch.activity_id])
                if acts:
                    await ensure_calendar_event(app_id, app_secret, user_id, acts[0], store)
            elif old_v and not new_v:
                # 取消 → 删日程；但活动还没结束时不删：报名状态可能是平台抖动
                # （活动被移出「我参与的」），删了用户就丢掉还没参加的活动。
                # 用户主动取消走取消命令，那条路径仍会立刻删除日程。
                if await activity_not_ended(result.new_db_path, ch.activity_id):
                    logger.info(f"跳过删除未结束活动的日程: {ch.activity_name}")
                else:
                    await remove_calendar_event(
                        app_id, app_secret, ch.activity_id, ch.activity_name, store,
                    )

        # 2) 时间/地点变化 → 更新已有日程（仅仍处于已报名状态的活动）
        location_fields = {"hold_time", "place_info"}
        for ch in (result.enrolled_changes or []):
            has_loc_change = any(fc.field_name in location_fields for fc in ch.field_changes)
            if not has_loc_change:
                continue
            if ch.activity_id not in enrolled_ids:
                continue  # 已取消报名，不更新
            acts = await repo.get_by_ids(result.new_db_path, [ch.activity_id])
            if acts:
                await update_calendar_event(app_id, app_secret, user_id, acts[0], store)

        # 3) 全量对账（按配置频率）
        every = getattr(get_settings().secondclass, "calendar_sync_reconcile_every_scans", 1)
        scanner = _scanner
        run_count = getattr(scanner, "run_count", 0) if scanner else 0
        if every > 0 and run_count % every == 0:
            enrolled = await repo.get_by_ids(result.new_db_path, list(enrolled_ids))
            enrolled_map = {a.id: a for a in enrolled}
            stats = await reconcile_calendar(
                app_id, app_secret, user_id, enrolled_map, store,
                db_path=result.new_db_path,
            )
            if stats.get("created") or stats.get("removed"):
                logger.info(f"日历对账完成: 新建 {stats.get('created')} 删除 {stats.get('removed')}")
    except Exception as e:
        logger.error(f"扫描日历同步失败: {e}", exc_info=True)


async def _reconcile_calendar_on_start() -> None:
    """启动时全量对账：补齐历史已报名日程、清理过期日程。"""
    try:
        await asyncio.sleep(5)  # 等 bot / auth 就绪
        if not _calendar_enabled() or not getattr(get_settings().secondclass, "calendar_sync_reconcile_on_start", True):
            return
        creds = _calendar_feishu_creds()
        user_id = _calendar_user_id()
        if not creds or not user_id:
            return
        latest = _get_latest_db()
        if latest is None:
            return
        from .calendar import reconcile_calendar
        from .db import ActivityRepository
        repo = ActivityRepository()
        enrolled = await repo.get_by_ids(latest, list(await repo.list_enrolled_ids(latest)))
        enrolled_map = {a.id: a for a in enrolled}
        store = _ensure_calendar_store()
        # 启动早期快照可能未同步完整，只补建不删除；删除交给扫描后的对账。
        stats = await reconcile_calendar(
            creds[0], creds[1], user_id, enrolled_map, store,
            allow_delete=False, db_path=latest,
        )
        logger.info(f"启动日历对账完成: 新建 {stats.get('created')} 删除 {stats.get('removed')}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"启动日历对账失败: {e}", exc_info=True)


def _ai_status_text() -> str:
    """供 /health 读取当前 AI 筛选状态；首次调用时按需初始化。"""
    pm = _preference_manager
    ai = getattr(pm, "_ai_instance", None) if pm is not None else None
    if ai is None:
        try:
            _ensure_pipeline()
        except Exception as e:  # noqa: BLE001 — /health 不能因 AI 初始化失败而整体报错
            return f"初始化失败：{e}"
        pm = _preference_manager
        ai = getattr(pm, "_ai_instance", None) if pm is not None else None
    if ai is None:
        return "未启用"
    return ai.status_text()


def _ensure_preferences() -> UserPreferenceManager:
    global _preference_manager
    if _preference_manager is None:
        data_dir = _ensure_db_dir()
        db_path = data_dir / "preferences.db"
        _preference_manager = UserPreferenceManager(db_path)
    return _preference_manager


def _ensure_pipeline() -> ActivityFilterPipeline:
    global _filter_pipeline
    if _filter_pipeline is None:
        pm = _ensure_preferences()
        # 加载时间筛选 + AI 筛选配置（config.yaml 的 secondclass 段）
        project_root = Path(__file__).resolve().parent.parent.parent
        config_path = project_root / "config" / "config.yaml"

        config: dict = {}
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                import yaml
                config = yaml.safe_load(f) or {}
        except OSError:
            logger.warning(f"读取配置失败: {config_path}")

        sc_cfg = config.get("secondclass", {})

        tf_cfg = sc_cfg.get("time_filter") or {}
        busy_schedule = load_time_filter_config(tf_cfg)
        schedule = None
        timetable_cfg = tf_cfg.get("timetable") or {}
        if tf_cfg.get("enabled") and timetable_cfg.get("enabled"):
            try:
                from .timetable import TimetableSchedule
                schedule = TimetableSchedule(project_root)
            except ImportError:
                logger.warning("课表时间筛选不可用：当前版本未包含 timetable 模块")
        time_filter = (
            TimeFilter(
                busy_schedule,
                schedule=schedule,
                buffer_minutes=int(timetable_cfg.get("buffer_minutes", 0) or 0),
            )
            if (busy_schedule or schedule is not None)
            else None
        )

        # 构建并注入 AI 筛选器
        ai_filter = build_ai_filter(sc_cfg)
        user_info = (sc_cfg.get("ai") or {}).get("user_info", "")
        sample_limit = int(sc_cfg.get("preference_sample_limit", 30) or 30)
        pm.configure_ai(ai_filter, user_info=user_info, preference_sample_limit=sample_limit)

        _filter_pipeline = ActivityFilterPipeline(
            preference_manager=pm,
            time_filter=time_filter,
            use_time_filter=time_filter is not None,
        )
    return _filter_pipeline


def _filter_context(
    latest_db: Path,
    *,
    source: str,
    allowed_statuses=None,
    apply_time: bool = True,
    master: bool = True,
    enrolled: bool | None = None,
    use_ai_cache: bool = True,
    force_ai_review: bool = False,
    ai_push_only: bool | None = None,
) -> FilterContext:
    """构造筛选上下文 —— **唯一**把模式翻译成能力开关的地方。

    所有筛选入口（扫描推送、待审补推、/sc_valid）都必须走这里：新增推送面时
    只要复用本函数，就不会漏掉 overlap 模式。

    :param master: False = 全量视图（/sc_valid all），跳过所有软筛选
    :param enrolled: 覆盖「已报名去重」；None 表示按当前模式（两种模式都去重）
    :param apply_time: /sc_valid 恒为 False（用户主动查看不按课表裁）
    """
    policy = current_policy()
    return FilterContext(
        latest_db=latest_db,
        enable_filters=master,
        policy=policy,
        apply_enrolled_filter=policy.enrolled if enrolled is None else enrolled,
        include_interested_restore=policy.interest,
        apply_time_filter=apply_time,
        allowed_statuses=allowed_statuses,
        use_ai_cache=use_ai_cache,
        force_ai_review=force_ai_review,
        ai_push_only=(source == "scan") if ai_push_only is None else ai_push_only,
        source=source,
    )


def _get_latest_db() -> Path | None:
    data_dir = _ensure_db_dir()
    if not data_dir.exists():
        return None
    dbs = sorted(data_dir.glob("secondclass_*.db"), reverse=True)
    # 跳过 0 字节文件：孤儿 WAL 可能把已删除的快照"复活"成无表的空壳，
    # 选到它会让 /sc valid、/sc info、空位监测同时查不到活动。
    for path in dbs:
        try:
            if path.stat().st_size > 0:
                return path
        except OSError:
            continue
    return None


# ── 辅助：不感兴趣上下文的显示活动列表 ──

async def _save_displayed(activities: list[SecondClass], filtered: dict | None = None, source: str = ""):
    """保存最近显示的活动列表到 context（暂存于模块全局变量）。"""
    global _displayed_activities, _filtered_activities, _displayed_source
    _displayed_activities = activities
    _filtered_activities = filtered or {}
    _displayed_source = source


_displayed_activities: list[SecondClass] = []
_filtered_activities: dict[str, list[FilteredActivity]] = {}
_displayed_source: str = ""


def _get_displayed() -> tuple[list[SecondClass], dict]:
    return _displayed_activities, _filtered_activities


# ── 卡片交互处理器 ──────────────────────


# ── 三档态度 / 自动报名 / 补位 ──────────────


def _ensure_enroll_queue() -> EnrollQueueStore:
    global _enroll_queue
    if _enroll_queue is None:
        _enroll_queue = EnrollQueueStore(_ensure_preferences().db_path)
    return _enroll_queue


async def _fetch_activity(activity_id: str) -> SecondClass | None:
    """按 id 拉一次最新活动信息。"""
    if not _auth:
        return None
    from .service import update_activities_batch
    base = SecondClass(activity_id, {})
    updated = await update_activities_batch(_auth, [base])
    return updated[0] if updated else None


async def _find_conflict_for(activity: SecondClass):
    """与占位集合比较：只认**真实已报名**的活动。

    “想去”只是兴趣态度，不绑定报名，也不占位；否则会把其他本可报名的活动挡回去。
    """
    owner = _account_owner()
    local = _confirmed_occupancy.get(owner, {})
    cutoff = datetime.now() - ENDED_GRACE
    for activity_id, item in list(local.items()):
        if item.end < cutoff:
            del local[activity_id]
    latest = _get_latest_db()
    occupied = await load_occupancy_async(latest) if latest is not None else []
    # A scan may publish an older snapshot; keep confirmed Bot writes visible.
    return find_conflict(activity, [*local.values(), *(item for item in occupied if item.activity_id not in local)])


def _record_confirmed_enrollment(owner: str, activity: SecondClass) -> None:
    activity.data["booleanRegistration"] = 1
    item = occupancy_from_enrollment(activity, datetime.now())
    if item is not None:
        _confirmed_occupancy.setdefault(owner, {})[activity.id] = item


def _schedule_desc(activity: SecondClass) -> str | None:
    """课表冲突描述；未启用课表判断时返回 None。"""
    # overlap 模式不启用课表规则：报名时也不该再弹「与上课时段重叠」的确认卡
    if not current_policy().time:
        return None
    try:
        pipeline = _ensure_pipeline()
    except Exception:
        return None
    time_filter = getattr(pipeline, "time_filter", None)
    if time_filter is None:
        return None
    return time_filter.busy_reason(activity)


def _build_enroll_service(*, with_refresh: bool = False) -> EnrollmentService:
    owner = _account_owner()
    return EnrollmentService(
        _auth,
        refresher=_fetch_activity if with_refresh else None,
        conflict_finder=_find_conflict_for,
        schedule_checker=_schedule_desc,
        on_applied=lambda activity: _record_confirmed_enrollment(owner, activity),
    )


async def _attempt_enroll(activity: SecondClass, *, confirm_schedule: bool = False):
    """只尝试本次报名，不修改跟踪队列。"""
    return await _build_enroll_service().attempt(activity, confirm_schedule=confirm_schedule)


async def _after_enroll_success(
    activity: SecondClass, operator_open_id: str = "", *, automatic: bool = False,
) -> None:
    """报名成功后的收尾：快照标记、重叠重算、日历同步、成功消息。

    下一轮扫描也会补齐这些（applied 会从服务端拉回来、日历由
    `_sync_calendar_on_scan` 对齐），但扫盘间隔 15 分钟——当场做掉，
    用户马上发 /sc_info 才看得到，日历也不会漏建。
    """
    activity.data["booleanRegistration"] = 1
    _invalidate_tracking_choices(activity.id, include_schedule=True)
    if not automatic:
        await _finish_manual_tracking(activity.id)

    try:
        from .db import SecondClassDB
        latest = _get_latest_db()
        if latest:
            db = SecondClassDB(latest)
            await db.upsert_all_batch([activity])
            try:
                await db.update_overlap_marks()
            except Exception as e:
                logger.error(f"更新重叠标记失败: {e}", exc_info=True)
    except Exception as e:
        logger.error(f"报名后更新快照失败: {e}", exc_info=True)

    cal_msg = ""
    if _calendar_enabled():
        creds = _calendar_feishu_creds()
        user_id = _calendar_user_id(operator_open_id)
        if creds and user_id:
            try:
                from .calendar import ensure_calendar_event
                store = _ensure_calendar_store()
                cal_msg = await ensure_calendar_event(
                    creds[0], creds[1], user_id, activity, store,
                    notify_on_reuse=True,
                )
            except Exception as e:
                logger.error(f"报名后日历同步失败: {e}", exc_info=True)

    ht = activity.hold_time
    time_line = ""
    if ht and ht.start:
        from datetime import timedelta
        end = ht.end or (ht.start + timedelta(hours=2))
        time_line = f"时间：{ht.start.strftime('%m-%d(%a) %H:%M')}~{end.strftime('%H:%M')}\n"

    if _bot:
        title = "出现空位，已自动报名成功" if automatic else "报名成功"
        await _bot.send_text(f"{title}\n\n活动：{activity.name}\n{time_line}{cal_msg}")


async def _finish_manual_tracking(activity_id: str) -> None:
    """手动报名或取消后不应留候补任务在下一轮重新报名。"""
    from .enroll_queue import CONFIRMED

    try:
        queue = _ensure_enroll_queue()
        item = await queue.get(activity_id)
        if item is not None and item.state == WAITING:
            await queue.update_state(activity_id, CONFIRMED, "manual_operation")
    except Exception as e:
        logger.warning(f"结束空位跟踪失败: {e}")


async def _handle_enroll_outcome(
    activity: SecondClass, outcome, operator_open_id: str = ""
) -> dict:
    """报名结果 → 正文消息 + toast。

    去报名 / 课表冲突确认共用，避免同一个结论出现三套文案。
    """
    if outcome.ok:
        try:
            await _after_enroll_success(activity, operator_open_id)
        except Exception as e:
            logger.error(f"报名成功后的收尾失败: {e}", exc_info=True)
        return {"toast": {"type": "success", "content": "报名成功"}}

    # 课表冲突：只发确认卡片，不再额外发一条文字。
    # outcome.message 与卡片正文说的是同一件事（"与上课时段重叠…确认仍要报名？"），
    # 两条都发就是重复。
    if outcome.status is EnrollStatus.SCHEDULE_CONFLICT:
        sent = await _send_schedule_confirm_card(activity, outcome.detail, operator_open_id)
        content = "与上课时段冲突，请在卡片上确认" if sent else "与上课时段冲突，确认卡未送达，未报名"
        if not sent and _bot:
            await _bot.send_text(f"《{activity.name or activity.id}》：{content}")
        return {"toast": {"type": "warning", "content": content}}

    if outcome.is_full:
        sent = await _send_vacancy_choice(activity, outcome.message, operator_open_id)
        content = "名额已满，请选择跟踪方式" if sent else "名额已满，选择卡未送达；未更改跟踪设置"
        if not sent and _bot:
            await _bot.send_text(f"《{activity.name or activity.id}》：{content}")
        return {"toast": {"type": "info", "content": content}}

    if _bot and outcome.message:
        try:
            await _bot.send_text(outcome.message)
        except Exception as e:
            logger.warning(f"发送报名结果失败: {e}")

    if outcome.status is EnrollStatus.CONFLICT:
        return {"toast": {"type": "warning", "content": "时间冲突，未报名"}}
    if outcome.status is EnrollStatus.ALREADY:
        return {"toast": {"type": "info", "content": "您已报名该活动"}}
    if outcome.status is EnrollStatus.NOT_APPLYABLE:
        return {"toast": {"type": "error", "content": "当前状态不可报名"}}
    return {"toast": {"type": "error", "content": "报名未成功"}}


async def _sync_legacy_ignore(activity_id: str, verdict: str) -> None:
    """把三档态度同步回旧的「不感兴趣」表，消除两套存储的打架。

    历史包袱：态度改造前用 `ignored_activities` / `interested_activities`
    两张表，「不感兴趣」由筛选管道里的 IgnoreFilter 生效；改造后卡片改走
    `activity_attitude`，但旧表**仍然参与筛选**（filters.py 第 4 步），
    于是出现双向不一致：

      - 在卡片上点「再去看看」→ 态度改了，但 id 还在 ignored_activities，
        列表里照样被 IgnoreFilter 滤掉 → 看着像没生效
      - 用 `/sc_interested` 恢复 → 只写 interested_activities，态度仍是
        skip，被 `_filter_hidden_by_attitude` 隐藏 → 同样看着没生效

    这里只做一件事：**非「别推了」的态度要把 id 从旧忽略表里摘掉**。
    反方向（旧命令写表、卡片读态度）由 `/sc_interested` 自己补态度。
    """
    if verdict == SKIP:
        return
    try:
        pm = _ensure_preferences()
        await pm.initialize()
        await pm.remove_ignored(activity_id)
    except Exception as e:  # noqa: BLE001 — 旧表清理失败不该让按钮报错
        logger.warning(f"清理旧忽略表失败 {activity_id}: {e}")


async def _card_set_attitude(
    activity_id: str, activity_name: str, verdict: str, operator_open_id: str = ""
) -> dict:
    """只写态度和推荐偏好，不查询名额或更改报名/跟踪。"""
    pm = _ensure_preferences()
    await pm.initialize()
    await pm.attitude_store.set_user(activity_id, verdict)
    # 旧忽略表还参与筛选，必须同步摘掉，否则「再去看看」不会真的显示出来
    await _sync_legacy_ignore(activity_id, verdict)
    label = VERDICT_LABELS.get(verdict, verdict)

    suffix = "；如需报名请另点「去报名」" if verdict == WANT else ""
    return {"toast": {"type": "success", "content": f"已标记为「{label}」{suffix}"}}


async def _send_confirmation_card(card: dict, token: str) -> bool:
    try:
        if _bot and await _bot.send_card(card):
            return True
    except Exception as e:
        logger.warning(f"发送确认卡片失败: {e}")
    _confirmations.pop(token, None)
    return False


async def _send_vacancy_choice(activity: SecondClass, message: str, operator: str = "") -> bool:
    from .card_builder import build_vacancy_choice_card

    token = _issue_confirmation("vacancy", activity, operator)
    return await _send_confirmation_card(build_vacancy_choice_card(activity, message, token), token)


async def _set_vacancy_choice(record: _Confirmation, mode: str) -> dict:
    async with _per_activity_lock(_join_locks, record.activity_id) as acquired:
        if not acquired:
            return {"toast": {"type": "info", "content": "操作正在处理中，设置未更改，请稍后重试"}}
        queue = _ensure_enroll_queue()
        if mode == "off":
            await queue.remove(record.activity_id)
            text = "已停止空位跟踪，不影响「想去」标记或已有报名"
        else:
            # 票据证明用户确实见过满员结果；授权后由轮询读取最新状态。
            await queue.add(record.activity_id, mode=mode, owner=record.owner,
                            activity_name=record.activity_name)
            text = "有空位时只提醒，不会自动报名" if mode == REMIND else "已授权自动候补，有空位时将尝试报名"
        _invalidate_tracking_choices(record.activity_id, include_schedule=mode != AUTO)
    if _bot:
        await _bot.send_text(f"《{record.activity_name}》：{text}")
    return {"toast": {"type": "success", "content": text}}


async def _send_schedule_confirm_card(
    activity: SecondClass, schedule_desc: str, operator: str = "",
) -> bool:
    """课表冲突可以明确确认；已报名活动冲突仍不可覆盖。"""
    from .card_builder import _build_simple_notification_card

    token = _issue_confirmation("schedule", activity, operator)
    card = _build_simple_notification_card(
        "⚠️ 与上课时段冲突",
        activity.name or activity.id,
        f"该活动与你的上课时段重叠（{schedule_desc or '已知时段'}）。\n"
        "确认仍要报名吗？确认后会重新检查活动状态（5 分钟内有效）。",
        activity.id,
        action_label="确认报名",
        action_type="sc_confirm_schedule",
        ticket=token,
    )
    return await _send_confirmation_card(card, token)


async def _card_confirm_schedule(record: _Confirmation, operator: str) -> dict:
    return await _card_join(record.activity_id, record.activity_name, operator, confirm_schedule=True)


async def _filter_hidden_by_attitude(
    activities: list[SecondClass], *, hide_skip: bool = True,
    hide_ai_skip: bool = True,
) -> list[SecondClass]:
    """默认列表过滤：有效值=别推了 不显示；系列被标别推了时子活动一并隐藏。

    子活动自己被明确表过态时优先（规格 §9）。
    """
    pm = _ensure_preferences()
    store = pm.attitude_store
    ids = [a.id for a in activities]
    effective = await store.effective_map(ids)
    records = await store.get_many(ids)

    parent_ids = [a.data.get("parentId") for a in activities if a.data.get("parentId")]
    parent_eff = await store.effective_map(parent_ids) if parent_ids else {}

    out: list[SecondClass] = []
    for activity in activities:
        if hide_skip and effective.get(activity.id) == SKIP:
            record = records.get(activity.id)
            # /sc_valid 需要能看到 AI 判为 skip 的活动；用户亲手标“别推了”的仍隐藏。
            if record is not None and record.user_verdict == SKIP:
                continue
            if hide_ai_skip or record is None or record.ai_verdict != SKIP:
                continue
        parent_id = activity.data.get("parentId")
        if parent_id and parent_eff.get(parent_id) == SKIP:
            record = records.get(activity.id)
            if record is None or record.user_verdict is None:
                continue
        out.append(activity)
    return out


async def _notify_user(text: str) -> bool:
    return bool(_bot and await _bot.send_text(text))


def _ensure_watcher() -> EnrollWatcher:
    global _enroll_watcher
    if _enroll_watcher is None:
        _enroll_watcher = EnrollWatcher(
            _ensure_enroll_queue(),
            _fetch_activity,
            _build_enroll_service(),
            _notify_user,
            owner=_account_owner(),
            activity_lock=_lock_enrollment_activity,
            on_success=lambda activity: _after_enroll_success(activity, automatic=True),
            on_schedule_conflict=_send_schedule_confirm_card,
        )
    return _enroll_watcher


async def _on_sc_card_action(action_value: dict, open_message_id: str, operator_open_id: str = "") -> dict:
    action = action_value.get("action")
    activity_id = action_value.get("activity_id")
    activity_name = action_value.get("activity_name", "未知活动")

    if not action or (action not in ("sc_check_start", "sc_check_stop") and not activity_id):
        return {"toast": {"type": "error", "content": "无效的操作参数"}}

    logger.info(f"卡片交互: action={action}, activity_id={activity_id}")

    if action == "sc_ignore":
        return await _card_toggle_ignore(activity_id, activity_name)
    elif action == "sc_interested":
        return await _card_toggle_interested(activity_id, activity_name)
    elif action == "sc_join":
        return await _card_join(activity_id, activity_name, operator_open_id)
    elif action == "sc_cancel":
        return await _card_cancel(activity_id, activity_name, operator_open_id)
    elif action == "sc_confirm_schedule":
        record = _take_confirmation(action_value.get("ticket", ""), "schedule", operator_open_id, activity_id)
        if record is None:
            return _expired_confirmation()
        return await _card_confirm_schedule(record, operator_open_id)
    elif action in ("sc_want", "sc_maybe", "sc_skip"):
        return await _card_set_attitude(
            activity_id, activity_name, action[3:], operator_open_id
        )
    elif action in ("sc_want_queue", "sc_want_remind", "sc_want_decline"):
        record = _take_confirmation(action_value.get("ticket", ""), "vacancy", operator_open_id, activity_id)
        if record is None:
            return _expired_confirmation()
        mode = {"sc_want_queue": AUTO, "sc_want_remind": REMIND, "sc_want_decline": "off"}[action]
        return await _set_vacancy_choice(record, mode)
    elif action == "sc_children":
        return await _card_children(activity_id, activity_name)
    elif action == "sc_check_start":
        return await _card_check_start()
    elif action == "sc_check_stop":
        return await _card_check_stop()

    return {"toast": {"type": "error", "content": f"未知操作: {action}"}}


def _extract_activity_meta(sc: SecondClass | None) -> dict[str, str] | None:
    """从 SecondClass 活动提取偏好冻结元数据。

    注意：不要用 sc.data["module"/"department"/"labels"]——那三个是**数据库列名**，
    并不是 data 的键。data 里 module 存的是 value（如 "5"）而非可读文本，
    department 存的是 businessDeptId / ...Name，labels 则没有对应键。
    直接按列名读会恒为空串（module 还会拿到数字），使冻结的偏好样本缺字段，
    进而拉低 AI 偏好归纳与筛选质量。这里统一走属性访问拿可读值。
    """

    def _safe(getter, default: str = "") -> str:
        try:
            value = getter()
        except Exception:
            return default
        return default if value is None else str(value)

    if sc is None or not sc.data:
        return None
    return {
        "name": _safe(lambda: sc.data.get("itemName") or sc.name),
        "module": _safe(lambda: sc.module.text if sc.module else ""),
        "department": _safe(lambda: sc.department.name if sc.department else ""),
        "labels": _safe(lambda: ",".join(label.name for label in (sc.labels or []))),
        "conceive": _safe(lambda: sc.data.get("conceive")),
    }


async def _card_toggle_ignore(activity_id: str, activity_name: str) -> dict:
    pm = _ensure_preferences()
    await pm.initialize()
    # 从快照表取活动元数据用于冻结
    meta = await _get_activity_meta_from_db(activity_id)
    try:
        success, now_ignored = await pm.toggle_ignored(activity_id, meta)
        if not success:
            return {"toast": {"type": "error", "content": "操作失败"}}
        msg = f"已将「{activity_name}」加入不感兴趣列表" if now_ignored else f"已将「{activity_name}」移出不感兴趣列表"
        return {"toast": {"type": "success", "content": msg}}
    except Exception as e:
        logger.error(f"切换不感兴趣失败: {e}")
        return {"toast": {"type": "error", "content": "操作失败"}}


async def _card_toggle_interested(activity_id: str, activity_name: str) -> dict:
    pm = _ensure_preferences()
    await pm.initialize()
    meta = await _get_activity_meta_from_db(activity_id)
    try:
        success, now = await pm.toggle_interested(activity_id, meta)
        if not success:
            return {"toast": {"type": "error", "content": "操作失败"}}
        msg = f"已将「{activity_name}」标记为感兴趣" if now else f"已将「{activity_name}」移出感兴趣列表"
        return {"toast": {"type": "success", "content": msg}}
    except Exception as e:
        logger.error(f"切换感兴趣失败: {e}")
        return {"toast": {"type": "error", "content": "操作失败"}}


async def _get_activity_meta_from_db(activity_id: str) -> dict[str, str] | None:
    """从快照表取单个活动的元数据（用于偏好冻结）。"""
    latest_db = _get_latest_db()
    if latest_db is None or not latest_db.exists():
        return None
    from .db import ActivityRepository
    repo = ActivityRepository()
    activities = await repo.get_by_ids(latest_db, [activity_id])
    if not activities:
        return None
    return _extract_activity_meta(activities[0])


async def _card_join(
    activity_id: str, activity_name: str, operator_open_id: str = "", *, confirm_schedule: bool = False,
) -> dict:
    """手动报名入口：只尝试一次，不改态度，也不自动入队。"""
    async with _lock_enrollment_activity(activity_id) as acquired:
        if not acquired:
            return {"toast": {"type": "info", "content": "正在处理中，请勿重复点击"}}
        if not _auth or not _bot:
            return {"toast": {"type": "error", "content": "服务未就绪"}}

        activity = await _fetch_activity(activity_id)
        if activity is None:
            return {"toast": {"type": "error", "content": "获取活动信息失败"}}

        outcome = await _attempt_enroll(activity, confirm_schedule=confirm_schedule)
        return await _handle_enroll_outcome(activity, outcome, operator_open_id)


async def _card_cancel(activity_id: str, activity_name: str, operator_open_id: str = "") -> dict:
    async with _lock_enrollment_activity(activity_id) as acquired:
        if not acquired:
            return {"toast": {"type": "info", "content": "正在处理中，请勿重复点击"}}
        if not _auth or not _bot:
            return {"toast": {"type": "error", "content": "服务未就绪"}}
        try:
            sc = SecondClass(activity_id, {})
            ys = await _auth.create_youth_service()
            try:
                result = await sc.cancel_apply()
            finally:
                await ys.__aexit__(None, None, None)
            if not result:
                return {"toast": {"type": "error", "content": "取消报名失败"}}
            _confirmed_occupancy.get(_account_owner(), {}).pop(activity_id, None)
            _invalidate_tracking_choices(activity_id, include_schedule=True)
            await _finish_manual_tracking(activity_id)
            from .db import SecondClassDB
            latest = _get_latest_db()
            if latest:
                db = SecondClassDB(latest)
                await db.set_applied(activity_id, False)
                # 取消报名后重算重叠标记
                try:
                    await db.update_overlap_marks()
                except Exception as e:
                    logger.error(f"更新重叠标记失败: {e}", exc_info=True)
            await _bot.send_text(f"已成功取消报名「{activity_name}」")

            # 日历同步：删除对应日程
            cal_msg = ""
            if _calendar_enabled() and getattr(get_settings().secondclass, "calendar_sync_delete_on_cancel", True):
                creds = _calendar_feishu_creds()
                if creds:
                    from .calendar import remove_calendar_event
                    store = _ensure_calendar_store()
                    cal_msg = await remove_calendar_event(
                        creds[0], creds[1], activity_id, activity_name, store,
                    )
                    if cal_msg:
                        await _bot.send_text(cal_msg.strip())

            return {"toast": {"type": "success", "content": "取消报名成功"}}
        except Exception as e:
            logger.error(f"取消报名失败: {e}")
            return {"toast": {"type": "error", "content": f"取消报名失败: {str(e)[:50]}"}}


async def _card_children(activity_id: str, activity_name: str) -> dict:
    if not _auth or not _bot:
        return {"toast": {"type": "error", "content": "服务未就绪"}}
    try:
        # 用一个 YouthService 会话完成全部操作（update + get_children + update）
        ys = await _auth.create_youth_service()
        try:
            parent = SecondClass(activity_id, {})
            await parent.update()
            if not parent.is_series:
                return {"toast": {"type": "error", "content": "该活动不是系列活动"}}

            children = await parent.get_children()
            valid_children = [
                c for c in children
                if c.status not in (Status.ABNORMAL, Status.APPLY_ENDED, Status.HOUR_PUBLIC,
                                    Status.HOUR_APPEND_PUBLIC, Status.PUBLIC_ENDED,
                                    Status.HOUR_APPLYING, Status.HOUR_APPROVED,
                                    Status.HOUR_REJECTED, Status.FINISHED)
            ]
            if not valid_children:
                await _bot.send_text(f'系列活动「{activity_name}」暂无可报名的子活动')
                return {"toast": {"type": "info", "content": "无可报名子活动"}}

            # 在同一个会话中深度更新子活动
            import asyncio
            sem = asyncio.Semaphore(5)
            async def _upd(sc):
                async with sem:
                    try:
                        await sc.update()
                    except Exception:
                        pass
            tasks = [_upd(c) for c in valid_children]
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await ys.__aexit__(None, None, None)

        pm = _ensure_preferences()
        await pm.initialize()
        ignored = await pm.get_all_ignored_ids()
        cards = _card_builder.build_cards(
            ActivityListRequest(
                activities=valid_children,
                title=f'「{activity_name}」的子活动',
                ignored_ids=ignored,
            ),
            _card_config,
        )
        for card in cards:
            await _bot.send_card(card)
            await asyncio.sleep(0.3)
        return {"toast": {"type": "success", "content": f"已发送 {len(valid_children)} 个子活动"}}
    except Exception as e:
        logger.error(f"查看子活动失败: {e}", exc_info=True)
        return {"toast": {"type": "error", "content": f"查看子活动失败: {str(e)[:50]}"}}


async def _card_check_start() -> dict:
    scanner = _ensure_scanner()
    msg = scanner.start()
    if _bot:
        await _bot.send_text(msg)
    return {"toast": {"type": "success", "content": "扫描已启动"}}


async def _card_check_stop() -> dict:
    scanner = _ensure_scanner()
    msg = scanner.stop()
    if _bot:
        await _bot.send_text(msg)
    return {"toast": {"type": "success", "content": "扫描已停止"}}


# ── 发送活动卡片辅助 ──────────────────────

# /sc_info 的已报名分段：(段名, 该段包含的状态)。
# 顺序即展示顺序；「正在报名」和「报名结束」排在最前，因为这两类
# 是"活动还没发生、还需要你去"的，其余都在等学时流程。
_INFO_SEGMENTS: tuple[tuple[str, frozenset], ...] = (
    ("正在报名", frozenset({Status.APPLYING})),
    ("报名结束（待参加）", frozenset({Status.APPLY_ENDED})),
    ("学时公示", frozenset({Status.HOUR_PUBLIC})),
    ("追加学时公示", frozenset({Status.HOUR_APPEND_PUBLIC})),
    ("学时申请中", frozenset({Status.HOUR_APPLYING})),
    ("公示结束", frozenset({Status.PUBLIC_ENDED})),
    ("学时驳回", frozenset({Status.HOUR_REJECTED})),
    ("其他", frozenset({Status.ABNORMAL, Status.PUBLISHED})),
)

# 已彻底完成、不再需要跟进的状态：「已结项」和「学时已通过」。
# /sc_info 是全量视图，这两类不显示（学时统计卡片仍能看到总数）。
_INFO_HIDDEN_STATUSES: frozenset = frozenset({Status.FINISHED, Status.HOUR_APPROVED})


def _info_segment_name(status) -> str:
    """把一个状态映射到 /sc_info 的分段名；未知状态归入「其他」。"""
    for name, statuses in _INFO_SEGMENTS:
        if status in statuses:
            return name
    return "其他"


def _group_enrolled_by_status(
    activities: list[SecondClass],
) -> list[tuple[str, list[SecondClass]]]:
    """按 :data:`_INFO_SEGMENTS` 的顺序把已报名活动切段，空段不返回。"""
    buckets: dict[str, list[SecondClass]] = {}
    for activity in activities:
        buckets.setdefault(_info_segment_name(activity.status), []).append(activity)
    return [(name, buckets[name]) for name, _ in _INFO_SEGMENTS if buckets.get(name)]


async def _fetch_my_participations() -> list[SecondClass]:
    """实时拉「我的参与」列表（缓存层不可用时的兜底）。

    主要路径已改为读 preferences.db 缓存（见 my_hours 模块）：实时拉一次要
    ~10s，直接挡在用户命令上就是十几秒白屏。这里只在上层缓存整体抛异常时
    才会走到。

    返回的每个对象都显式标记 `booleanRegistration=1`（平台这个字段恒为 0，
    不能用来判断报名状态，但卡片靠它显示【已报名】）。
    """
    if not _auth:
        return []
    return await sc_my_hours._fetch_all_participations(_auth)


async def _fetch_hours_notes(activities: list[SecondClass]) -> dict[str, str]:
    """给进入学时流程的项目查「我是否在公示名单里」，返回 {活动 id: 结论}。

    现已改为**读库优先**：学时结论由扫描后的后台任务刷新进 preferences.db，
    这里只补查过期/缺失的部分，正常情况下不发请求。-- 见 my_hours 模块。
    """
    from .item_hours import describe

    if not _auth or not activities:
        return {}
    db_path = _ensure_preferences().db_path
    try:
        await sc_my_hours.initialize(db_path)
        await sc_my_hours.refresh_hours(db_path, _auth, activities)
    except Exception as e:  # noqa: BLE001 — 刷新失败不应阻断列表
        logger.warning(f"刷新学时公示缓存失败: {e}")

    try:
        records = await sc_my_hours.load_hours(db_path, [a.id for a in activities])
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取学时公示缓存失败: {e}")
        return {}

    notes: dict[str, str] = {}
    for activity in activities:
        rec = records.get(activity.id)
        if rec is None:
            continue
        note = describe(activity.status, rec.hours, activity.valid_hour)
        if note:
            notes[activity.id] = note
    return notes


async def _send_activity_cards(
    activities: list[SecondClass],
    title: str,
    button_cfg: CardButtonConfig | None = None,
    ai_reasons: dict | None = None,
    overlap_reasons: dict | None = None,
    group_by_day: bool = False,
):
    if not _bot or not activities:
        return
    pm = _ensure_preferences()
    await pm.initialize()
    ignored = await pm.get_all_ignored_ids()
    attitudes = await pm.attitude_store.effective_map([a.id for a in activities])
    request = ActivityListRequest(
        activities=activities,
        title=title,
        ignored_ids=ignored,
        button_config=button_cfg or CardButtonConfig(),
        ai_reasons=ai_reasons or {},
        overlap_reasons=overlap_reasons or {},
        group_by_day=group_by_day,
        attitudes=attitudes,
    )
    cards = _card_builder.build_cards(request, _card_config)
    for card in cards:
        await _bot.send_card(card)
        await asyncio.sleep(0.3)


# ── 命令处理器 ──────────────────────────

class ScRefreshHandler(CommandHandler):
    """立即刷新「我的参与 + 学时公示」缓存。

    默认只刷新参与信息（约 10s，不重新扫描活动目录）；
    `full` 会先扫描活动快照，再刷新参与信息（较慢）。
    """

    async def handle(self, args: list[str]) -> str:
        if not _auth:
            return "❌ 认证服务未就绪"

        sub = args[0].lower() if args else ""
        if sub in ("full", "all", "scan"):
            if not _bot:
                return "❌ 机器人未就绪"
            await _bot.send_text("⏳ 正在扫描活动并刷新参与信息，请稍候...")
            started = time.monotonic()
            result = await _ensure_scanner().scan_once()
            if not result.success:
                return f"❌ 刷新失败: {result.error}"

            # scan_once 的完成回调已刷新参与缓存
            db_path = _ensure_preferences().db_path
            activities, _ = await sc_my_hours.load_participations(db_path)
            elapsed = time.monotonic() - started
            lines = [
                f"✅ 第二课堂已刷新（{elapsed:.1f}s）",
                f"活动 {result.activity_count} 个 · 已报名 {result.enrolled_count} 个",
                f"我的参与 {len(activities)} 个",
            ]
            if result.diff is not None:
                lines.append(f"差异: {result.diff.get_summary()}")
            lines.append("用 /sc_info 查看已报名活动")
            return "\n".join(lines)

        if sub:
            return f"未知参数: {sub}\n{self.get_usage()}"

        if _bot:
            await _bot.send_text("⏳ 正在刷新我的参与信息，请稍候...")
        started = time.monotonic()
        n = await _refresh_my_hours_cache()
        elapsed = time.monotonic() - started
        if not n:
            return "⚠️ 没有刷新到参与记录（接口失败或确实没有参与活动），稍后再试"
        return (
            f"✅ 已刷新我的参与信息（{elapsed:.1f}s）\n"
            f"参与活动 {n} 个\n"
            f"用 /sc_info 查看详情"
        )

    def get_usage(self) -> str:
        return (
            "/sc_refresh        - 立即刷新我的参与/学时缓存（约 10s）\n"
            "/sc_refresh full   - 同时扫描活动列表并刷新（较慢）"
        )

    def get_usage_simple(self) -> str:
        return "/sc_refresh [full]  - 立即刷新我的参与/学时缓存"


class ScCheckHandler(CommandHandler):
    """扫描/检查差异命令。"""

    async def handle(self, args: list[str]) -> str:
        if not args:
            # 不带参数 = 查看状态（含未启动时的状态提示）
            scanner = _ensure_scanner()
            return scanner.get_status()
        sub = args[0]
        scanner = _ensure_scanner()
        if sub == "start":
            cfg = get_settings()
            return scanner.start(cfg.secondclass.scan_interval_minutes)
        elif sub == "stop":
            return scanner.stop()
        elif sub == "once":
            if not _bot:
                return "❌ 机器人未就绪"
            await _bot.send_text("⏳ 正在执行扫描，请稍候...")
            result = await scanner.scan_once()
            diff = result.diff
            lines = [f"✅ 扫描完成" if result.success else f"❌ 扫描失败: {result.error}"]
            if result.success:
                lines.append(f"活动: {result.activity_count} 个")
                lines.append(f"已报名: {result.enrolled_count} 个")
                if diff:
                    lines.append(f"差异: {diff.get_summary()}")
            return "\n".join(lines)
        elif sub == "status":
            return scanner.get_status()
        else:
            return f"未知子命令: {sub}"

    def get_usage(self) -> str:
        return (
            "/sc_check start        - 启动后台定时扫描\n"
            "/sc_check stop         - 停止定时扫描\n"
            "/sc_check status       - 查看扫描状态\n"
            "/sc_check once         - 立即执行一次手动扫描"
        )


    def get_usage_simple(self) -> str:
        return "/sc_check [start|stop|status|once]  - 管理二课扫描"

class ScValidHandler(CommandHandler):
    """查看可报名活动。"""

    async def handle(self, args: list[str]) -> str:
        if not _bot:
            return "❌ 机器人未就绪"
        if not _auth:
            return "❌ 认证服务未就绪"

        args_lower = [a.lower() for a in args]
        show_all = "all" in args_lower
        deep = "deep" in args_lower
        rescan = "rescan" in args_lower or "scan" in args_lower
        re_filter = "refresh" in args_lower

        policy = current_policy()
        # overlap 模式下 /sc valid 与 /sc valid all 必须完全一致：两者都只去重
        # 已报名并打【重】。normal 模式下 all 仍是「连已报名一起列」的全量视图。
        full_view = show_all and not policy.only_overlap

        latest = _get_latest_db()
        if rescan or latest is None:
            await _bot.send_text("⏳ 正在扫描数据库...")
            scanner = _ensure_scanner()
            # 注：deep 参数只影响下面的 update_activities_batch 深度更新，
            # 与扫描本身无关（原 ScanOptions.deep_update 是死字段，已删）。
            result = await scanner.scan_once()
            if not result.success:
                return f"❌ 扫描失败: {result.error}"
            latest = result.new_db_path

        from .db import ActivityRepository
        repo = ActivityRepository()
        activities = await repo.list_valid(latest)

        if deep:
            await _bot.send_text("⏳ 正在深度更新活动信息...")
            from .service import update_activities_batch
            activities = await update_activities_batch(_auth, activities)

        pm = _ensure_preferences()
        await pm.initialize()
        pipeline = _ensure_pipeline()

        if policy.ai:
            await _bot.send_text("⏳ 正在筛选活动...")

        # 动态进度：/sc_valid refresh 等长耗时 AI 筛选期间，每隔几秒回一条
        # 进度，避免长时间静默；全部完成时必回最后一条。
        progress_state = {"last_ts": 0.0}

        async def _ai_progress(done: int, total: int) -> None:
            now = time.monotonic()
            if done >= total or now - progress_state["last_ts"] >= 3.0:
                progress_state["last_ts"] = now
                await _bot.send_text(f"📊 AI 筛选进度：{done}/{total} ...")

        if full_view:
            # 全量视图：只要状态安全网，连已报名也不去重（normal 模式的历史行为）
            ctx = FilterContext(
                latest_db=latest,
                enable_filters=False,
                apply_enrolled_filter=False,
                source="valid",
                apply_time_filter=False,
            )
        else:
            # normal / overlap 都走同一构造器，差别只在 policy 的能力开关；
            # 用户主动查看，不按课表时段裁（时间筛选仅用于自动提醒）
            ctx = _filter_context(
                latest,
                source="valid",
                apply_time=False,
                use_ai_cache=not re_filter,
                force_ai_review=re_filter,
                # 默认 /sc_valid 只显示 want；/sc_valid all 走上面的全量视图。
                ai_push_only=True,
            )

        result = await pipeline.apply(activities, ctx, progress_cb=_ai_progress)

        # 默认列表按「有效值」过滤：别推了的不显示；all 模式与 overlap 模式看全量
        if not show_all and policy.attitude:
            before = len(result.kept)
            result.kept = await _filter_hidden_by_attitude(
                result.kept, hide_ai_skip=False
            )
            if len(result.kept) != before:
                logger.info(f"按态度隐藏 {before - len(result.kept)} 个活动")

        # 全量视图不跑管线软筛选步骤，重叠标记读扫描时预算好的列；
        # 其余路径（含 overlap 模式）都由管线当场计算，保证【重】是最新的。
        overlap_reasons = result.overlap_reasons or {}
        if full_view:
            try:
                overlap_reasons = await repo.get_overlap_reasons(latest)
            except Exception as e:
                logger.error(f"读取重叠标记失败: {e}", exc_info=True)

        # all 视图不跑 AI 筛选，但把已有缓存分数带出来，方便对照。
        ai_reasons = result.ai_keep_reasons if result.ai_keep_reasons else {}
        if full_view and result.kept:
            try:
                records = await pm.attitude_store.get_many([a.id for a in result.kept])
                for activity in result.kept:
                    record = records.get(activity.id)
                    if record is not None and record.ai_reason:
                        ai_reasons[activity.id] = record.ai_reason
            except Exception as e:  # noqa: BLE001 — 查看视图不能因缓存读取失败而整体报错
                logger.warning(f"读取 AI 缓存失败: {e}")

        await _save_displayed(result.kept, result.non_empty_filtered(), "valid")

        if not result.kept and not result.filtered:
            return "📡 当前没有可报名的活动"

        if result.summaries:
            await _bot.send_text("📊 " + " | ".join(result.summaries))

        if result.kept:
            await _send_activity_cards(
                result.kept, f"可报名活动（{len(result.kept)} 个）",
                ai_reasons=ai_reasons if ai_reasons else None,
                overlap_reasons=overlap_reasons if overlap_reasons else None,
                # 默认视图与 all 视图统一走分类输出（提交作品 / 按天 / 待定 / 系列）
                group_by_day=True,
            )

        return ""

    def get_usage(self) -> str:
        return (
            "/sc_valid                    - 只显示 AI 判为 want 的可报名活动\n"
            "/sc_valid all                - 显示全部（含 maybe/skip，normal 下连已报名也列出；\n"
            "                               overlap 模式下与 /sc_valid 完全一致）\n"
            "/sc_valid deep               - 深度更新活动详情后显示\n"
            "/sc_valid rescan             - 先扫描更新数据库再显示\n"
            "/sc_valid refresh            - 绕过AI缓存重新判断"
        )

    def get_usage_simple(self) -> str:
        return "/sc_valid [all|deep|rescan|refresh]  - 查看 AI want；all 查看全部"

class ScSearchHandler(CommandHandler):
    """搜索活动。"""

    async def handle(self, args: list[str]) -> str:
        if not _bot:
            return "❌ 机器人未就绪"
        if not args:
            return "❌ 请提供搜索关键词\n用法: /sc_search <关键词>"

        keyword = " ".join(args)
        latest = _get_latest_db()
        if latest is None:
            return "❌ 数据库为空，请先执行 /sc_check once"

        from .db import ActivityRepository
        repo = ActivityRepository()
        activities = await repo.search(latest, keyword)

        if not activities:
            return f"📡 未找到与「{keyword}」相关的活动"

        activities = await _filter_hidden_by_attitude(activities, hide_skip=False)
        if not activities:
            return f"📡 与「{keyword}」相关的活动都被系列偏好隐藏了（可发 /sc_valid all 查看）"
        await _save_displayed(activities, source="search")

        pm = _ensure_preferences()
        await pm.initialize()
        ignored = await pm.get_all_ignored_ids()

        # 深度更新
        await _bot.send_text(f"🔍 找到 {len(activities)} 个活动，正在获取详情...")
        from .service import update_activities_batch
        activities = await update_activities_batch(_auth, activities)

        # 传 attitudes：否则三档态度按钮永远显示未选中态（即使已经是「别推了」）
        attitudes = await pm.attitude_store.effective_map([a.id for a in activities])
        request = ActivityListRequest(
            activities=activities,
            title=f"搜索「{keyword}」的结果（{len(activities)} 个）",
            ignored_ids=ignored,
            button_config=CardButtonConfig(),
            attitudes=attitudes,
        )
        cards = _card_builder.build_cards(request, _card_config)
        for card in cards:
            await _bot.send_card(card)
            await asyncio.sleep(0.3)
        return ""

    def get_usage(self) -> str:
        return "/sc_search <关键词>  - 搜索第二课堂活动"


    def get_usage_simple(self) -> str:
        return "/sc_search <关键词>  - 搜索活动"

class ScInfoHandler(CommandHandler):
    """查看已报名活动。"""

    async def handle(self, args: list[str]) -> str:
        if not _bot:
            return "❌ 机器人未就绪"

        latest = _get_latest_db()
        if latest is None:
            return "❌ 数据库为空"

        from .db import ActivityRepository
        repo = ActivityRepository()

        # 主源用平台「我的参与」列表，而不是快照。
        # 原因：快照里的 status 是**活动目录**的状态（活动还在报名中就是 26），
        # 而学时流程的状态（学时公示中/驳回/审核通过）只有参与记录才准；
        # 而且快照会按「举办结束超 24 小时」清理已报名项目，正好把
        # 学时公示中的项目删掉 —— 那恰恰是最需要看的一批。
        #
        # 数据走 preferences.db 缓存（见 my_hours 模块）：实时拉一次要 10s，
        # 缓存后 /sc_info 是毫秒级，刷新由扫描后的后台任务负责。
        db_path = _ensure_preferences().db_path
        activities: list[SecondClass] = []
        source = ""
        try:
            await sc_my_hours.initialize(db_path)
            activities, _, source, _ = await sc_my_hours.build_info_view(
                db_path, _auth, hide_statuses=_INFO_HIDDEN_STATUSES
            )
        except Exception as e:  # noqa: BLE001 — 缓存层坏了就退回旧路径
            logger.error(f"读取我的参与缓存失败，退回实时拉取: {e}", exc_info=True)

        if not activities:
            activities = await _fetch_my_participations()
            source = "平台参与列表"
            if not activities:
                enrolled = await repo.list_enrolled(latest)
                activities = [a for a in enrolled if a.status not in _INFO_HIDDEN_STATUSES]
                source = "本地快照（平台接口不可用）"
                logger.warning("获取平台参与列表失败，/sc_info 退回本地快照")
            else:
                activities = [
                    a for a in activities if a.status not in _INFO_HIDDEN_STATUSES
                ]

        if not activities:
            return "📡 暂无已报名活动（已结项/学时已通过的项目不计入）"

        await _save_displayed(activities, source="info")

        pm = _ensure_preferences()
        await pm.initialize()
        ignored = await pm.get_all_ignored_ids()
        attitudes = await pm.attitude_store.effective_map([a.id for a in activities])

        button_cfg = CardButtonConfig(
            show_join=False, show_cancel=True, show_children=True,
        )

        segments = _group_enrolled_by_status(activities)

        # 学时结论：只有进入学时流程的项目才去查公示名单，其余状态查了也是 null。
        # 串行查询（每个 ~0.3s），当前需查的项目通常十几个。
        hours_notes = await _fetch_hours_notes(activities)

        summary = f"📋 已报名活动（{source}）" + " · ".join(
            f"{name} {len(items)}" for name, items in segments
        )
        appeals = [a for a in activities
                   if "申诉" in hours_notes.get(a.id, "")
                   or "驳回" in hours_notes.get(a.id, "")]
        if appeals:
            summary += f"\n⚠️ 其中 {len(appeals)} 个需要申诉"

        abnormal = [a for a in activities if a.status is Status.ABNORMAL]
        if abnormal:
            summary += f"\n⚠️ 其中 {len(abnormal)} 个异常结项，部分操作可能不可用"
        await _bot.send_text(summary)

        for name, items in segments:
            request = ActivityListRequest(
                activities=items,
                title=f"{name}（{len(items)} 个）",
                ignored_ids=ignored,
                button_config=button_cfg,
                attitudes=attitudes,
                hours_notes=hours_notes,
            )
            for card in _card_builder.build_cards(request, _card_config):
                await _bot.send_card(card)
                await asyncio.sleep(0.3)
        return ""

    def get_usage(self) -> str:
        return (
            "/sc_info                    - 查看全部已报名活动（除已结项/学时已通过）\n"
            "                              按 正在报名 → 报名结束 → 学时公示 → 追加公示\n"
            "                              → 学时申请中 → 公示结束 → 学时驳回 分段\n"
            "                              学时流程中的项目会标注你是否在公示名单里"
        )

    def get_usage_simple(self) -> str:
        return "/sc_info  - 查看已报名活动（按状态分段，含学时结论）"

def _displayed_activity(value: str) -> SecondClass | None:
    if not value.isdecimal():
        return None
    try:
        index = int(value)
    except ValueError:
        return None
    activities, _ = _get_displayed()
    return activities[index - 1] if 1 <= index <= len(activities) else None


class ScJoinHandler(CommandHandler):
    """用序号预览，确认后只操作预览时的活动。"""

    async def handle(self, args: list[str]) -> str:
        if not _auth or not _bot:
            return "❌ 服务未就绪"
        if len(args) != 1:
            return self.get_usage()
        activity = _displayed_activity(args[0])
        if activity is None:
            return "❌ 序号无效，请先用 /sc_valid 或 /sc_search 查看活动"
        token = _issue_confirmation("join", activity)
        return f"确定要报名「{activity.name}」吗？\n回复 /sc_confirm_join {token}（5 分钟内有效）"

    @property
    def is_low_level(self) -> bool:
        return True

    def get_usage(self) -> str:
        return "/sc_join <序号>  - 预览报名"


class ScConfirmJoinHandler(CommandHandler):
    """确认后走与活动卡片相同的报名检查。"""

    async def handle(self, args: list[str]) -> str:
        if not _auth or not _bot:
            return "❌ 服务未就绪"
        if len(args) != 1:
            return self.get_usage()
        record = _take_confirmation(args[0], "join")
        if record is None:
            return _expired_confirmation()["toast"]["content"]
        result = await _card_join(record.activity_id, record.activity_name)
        return result["toast"]["content"]

    @property
    def is_low_level(self) -> bool:
        return True

    def get_usage(self) -> str:
        return "/sc_confirm_join <确认码>  - 确认报名（先用 /sc_join）"


class ScCancelHandler(CommandHandler):
    """预览或确认取消实际报名，与停止候补分开。"""

    async def handle(self, args: list[str]) -> str:
        if not _auth or not _bot:
            return "❌ 服务未就绪"
        if len(args) == 2 and args[0] == "confirm":
            record = _take_confirmation(args[1], "cancel")
            if record is None:
                return _expired_confirmation()["toast"]["content"]
            result = await _card_cancel(record.activity_id, record.activity_name)
            return result["toast"]["content"]
        if len(args) != 1:
            return self.get_usage()
        activity = _displayed_activity(args[0])
        if activity is None:
            return "❌ 序号无效，请先查看已报名活动"
        token = _issue_confirmation("cancel", activity)
        return f"确定要取消报名「{activity.name}」吗？\n回复 /sc_cancel confirm {token}（5 分钟内有效）"

    @property
    def is_low_level(self) -> bool:
        return True

    def get_usage(self) -> str:
        return "/sc_cancel <序号>  - 预览取消报名；按提示确认"


class ScQueueHandler(CommandHandler):
    """查看或撤销跟踪，不修改平台报名。"""

    async def handle(self, args: list[str]) -> str:
        if not args or args == ["list"]:
            items = await _ensure_enroll_queue().list_waiting()
            owner = _account_owner()
            modes = {AUTO: "自动候补", REMIND: "只提醒"}
            lines = ["二课空位跟踪（仅列等待中的活动）："]
            for item in items:
                if item.owner == owner and item.mode in modes:
                    label = modes[item.mode]
                else:
                    label = "未启用（旧记录或账号已变更）"
                lines.append(f"- {item.activity_name or item.activity_id} [{label}] ID: {item.activity_id}")
            if len(lines) == 1:
                return "没有等待中的空位跟踪。"
            return "\n".join(lines + ["停止跟踪：/sc_queue remove <活动ID>（不取消已报名）"])
        if len(args) == 2 and args[0] == "remove":
            activity_id = args[1]
            async with _per_activity_lock(_join_locks, activity_id) as acquired:
                if not acquired:
                    return "活动正在处理；停止请求未执行，请稍后重试并核对报名状态。"
                queue = _ensure_enroll_queue()
                item = await queue.get(activity_id)
                if item is None or item.state != WAITING:
                    return "没有这条等待中的跟踪；如刚完成报名，请核对官方记录。"
                await queue.remove(activity_id)
                _invalidate_tracking_choices(activity_id, include_schedule=True)
            return "已停止空位跟踪；不影响已有报名。"
        return self.get_usage()

    def get_usage(self) -> str:
        return "/sc_queue [list|remove <活动ID>]  - 查看或停止空位跟踪"


class ScIgnoreHandler(CommandHandler):
    """标记不感兴趣。"""

    async def handle(self, args: list[str]) -> str:
        if not args:
            return "❌ 请提供参数\n用法: /sc_ignore <序号|all|AI>"
        pm = _ensure_preferences()
        await pm.initialize()
        sub = args[0]
        if sub.lower() == "all":
            activities, _ = _get_displayed()
            if not activities:
                return "❌ 没有可操作的最近活动列表"
            ids = [a.id for a in activities]
            meta = {a.id: _extract_activity_meta(a) for a in activities}
            ok, failed = await pm.add_ignored_batch(ids, meta)
            return f"已将 {ok} 个活动加入不感兴趣列表{f'（{failed} 个失败）' if failed else ''}"
        elif sub == "AI":
            _, filtered = _get_displayed()
            ai_filtered = filtered.get("ai", [])
            if not ai_filtered:
                return "当前没有 AI 筛选掉的活动"
            ids = [f.activity_id for f in ai_filtered]
            meta = {f.activity_id: _extract_activity_meta(f.activity) for f in ai_filtered}
            ok, failed = await pm.add_ignored_batch(ids, meta)
            return f"已将 {ok} 个 AI 筛选掉的活动加入不感兴趣列表{f'（{failed} 个失败）' if failed else ''}"
        else:
            activities, _ = _get_displayed()
            if not activities:
                return "❌ 没有可操作的最近活动列表"
            try:
                indices = [int(x) for x in sub.split(",")]
                ids = []
                names = []
                selected = []
                for idx in indices:
                    if 1 <= idx <= len(activities):
                        selected.append(activities[idx - 1])
                        ids.append(activities[idx - 1].id)
                        names.append(activities[idx - 1].name)
                if not ids:
                    return "❌ 无效的序号"
                meta = {a.id: _extract_activity_meta(a) for a in selected}
                ok, failed = await pm.add_ignored_batch(ids, meta)
                return f"已将 {ok} 个活动加入不感兴趣列表：\n" + "\n".join(f"  [{i}] {n}" for i, n in zip(indices, names))
            except ValueError:
                return "❌ 请提供有效的序号，多个序号用逗号分隔"

    @property
    def is_low_level(self) -> bool:
        return True

    def get_usage(self) -> str:
        return "/sc_ignore <序号,多个用逗号|all|AI>  - 标记为不感兴趣"


async def _revive_attitudes(pm, ids: list[str]) -> int:
    """把有效值为「别推了」的活动改成「再看看」，返回改动个数。

    只动 skip 的：已经是想去/再看看的不碰 —— 用户的既有选择不该被命令覆盖。
    选「再看看」而不是「想去」，是因为恢复的语义只是"让它重新可见"，
    不该顺带把态度升级为「想去」。
    """
    changed = 0
    for activity_id in ids:
        try:
            record = await pm.attitude_store.get(activity_id)
            effective = record.effective if record is not None else None
            if effective != SKIP:
                continue
            await pm.attitude_store.set_user(activity_id, MAYBE)
            changed += 1
        except Exception as e:  # noqa: BLE001 — 单个失败不影响其余
            logger.warning(f"恢复态度失败 {activity_id}: {e}")
    return changed


class ScInterestedHandler(CommandHandler):
    """恢复被筛选的活动。"""

    async def handle(self, args: list[str]) -> str:
        if len(args) < 2:
            return "❌ 请提供筛选类型和序号\n用法: /sc_interested <ai|db|time> <序号|all>"
        filter_type = args[0]
        indices_str = args[1]
        type_map = {"ai": "ai", "db": "db", "ignore": "db", "time": "time"}
        ft = type_map.get(filter_type)
        if not ft:
            return f"❌ 未知筛选类型: {filter_type}\n可用: ai, db, time"

        policy = current_policy()
        if not policy.soft:
            return (
                "当前为 overlap 模式：只做已报名去重与【重】标记，"
                "不产生 AI/黑名单/课表筛选结果，没有可恢复的活动"
            )

        _, filtered = _get_displayed()
        items = filtered.get(ft, [])
        if not items:
            return f"当前没有「{filter_type}」筛选掉的活动"

        pm = _ensure_preferences()
        await pm.initialize()

        if indices_str.lower() == "all":
            ids = [f.activity_id for f in items]
        else:
            try:
                idx = int(indices_str)
                if idx < 1 or idx > len(items):
                    return f"❌ 序号 {idx} 超出范围（1-{len(items)}）"
                ids = [items[idx - 1].activity_id]
            except ValueError:
                return "❌ 请提供有效的序号"

        ok, failed = await pm.add_interested_batch(ids)
        # 光写旧白名单不够：卡片上点过「别推了」的活动态度是 skip，
        # /sc_valid 默认列表按态度隐藏，恢复后会"看起来成功但依然看不到"。
        # 把有效值为 skip 的改成「再看看」——可见，且不像「想去」那样
        # 立刻占位/触发报名。
        revived = await _revive_attitudes(pm, ids)
        msg = f"已将 {ok} 个活动恢复{f'（{failed} 个失败）' if failed else ''}"
        if revived:
            msg += f"\n其中 {revived} 个此前标为「别推了」，已改回「再看看」"
        return msg

    @property
    def is_low_level(self) -> bool:
        return True

    def get_usage(self) -> str:
        return "/sc_interested <ai|db|time> <序号|all>  - 恢复被筛选的活动"


    def get_usage_simple(self) -> str:
        return "/sc_preference [感兴趣|不感兴趣]  - 查看偏好交集"

class ScPreferenceHandler(CommandHandler):
    """查看三档态度（想去 / 再看看 / 别推了），区分你设定的与 AI 判定的。"""

    _KIND = {
        "想去": WANT, "want": WANT, "感兴趣": WANT, "interested": WANT,
        "再看看": MAYBE, "maybe": MAYBE,
        "别推了": SKIP, "skip": SKIP, "不感兴趣": SKIP, "ignored": SKIP,
    }

    async def handle(self, args: list[str]) -> str:
        latest = _get_latest_db()
        if latest is None:
            return "❌ 数据库为空，请先执行 /sc_check once"

        pm = _ensure_preferences()
        await pm.initialize()
        store = pm.attitude_store

        if not args:
            return await self._summary(store, latest)

        verdict = self._KIND.get(args[0].strip().lower())
        if verdict is None:
            return (
                "❌ 请指定要查看的态度\n"
                "用法: /sc_preference [想去|再看看|别推了]"
            )
        return await self._list(store, latest, verdict)

    # ── 概览 ──────────────────────────────────────────────────────────

    async def _summary(self, store, latest) -> str:
        from .db import ActivityRepository

        repo = ActivityRepository()
        rows: list[str] = []
        present_total = 0
        for verdict in (WANT, MAYBE, SKIP):
            eff_ids = set(await store.ids_with_effective(verdict))
            if not eff_ids:
                rows.append(f"  {VERDICT_LABELS[verdict]} 0")
                continue
            user_ids = set(await store.user_set_ids(verdict))
            acts = await repo.get_by_ids(latest, list(eff_ids))
            present = {a.id for a in acts}
            present_total += len(present)
            user_n = len(present & user_ids)
            ai_n = len(present) - user_n
            rows.append(
                f"  {VERDICT_LABELS[verdict]} {len(present)}"
                f"（你设 {user_n} / AI {ai_n}）"
            )

        if not present_total:
            return (
                "📡 当前活动库里还没有任何带态度的活动\n"
                "先发 /sc_valid 看列表，或等首轮 AI 判定完成"
            )

        return "\n".join(
            ["🎯 当前活动库中的态度分布：", *rows, ""]
            + ["查看明细：/sc_preference 想去 ｜ 再看看 ｜ 别推了"]
        )

    # ── 明细 ──────────────────────────────────────────────────────────

    async def _list(self, store, latest, verdict: str) -> str:
        from .db import ActivityRepository

        label = VERDICT_LABELS[verdict]
        ids = await store.ids_with_effective(verdict)
        if not ids:
            return f"📡 没有标记为「{label}」的活动"

        repo = ActivityRepository()
        activities = await repo.get_by_ids(latest, ids)
        if not activities:
            return f"📡 标为「{label}」的活动都不在当前活动库里（可能已过期）"

        records = await store.get_many([a.id for a in activities])
        reasons: dict[str, str] = {}
        user_n = 0
        for activity in activities:
            record = records.get(activity.id)
            ai_reason = (record.ai_reason or "") if record else ""
            if record is not None and record.user_verdict is not None:
                user_n += 1
                text = f"你手动设为「{label}」"
                if ai_reason:
                    text += f"（AI 原判：{ai_reason}）"
                reasons[activity.id] = text
            elif ai_reason:
                reasons[activity.id] = f"AI 判定：{ai_reason}"

        ai_n = len(activities) - user_n
        await _save_displayed(activities, source="preference")

        pm = _ensure_preferences()
        await pm.initialize()
        ignored = await pm.get_all_ignored_ids()
        request = ActivityListRequest(
            activities=activities,
            title=f"{label}（{len(activities)} 个｜你设 {user_n} / AI {ai_n}）",
            ignored_ids=ignored,
            ai_reasons=reasons,
            attitudes={a.id: verdict for a in activities},
        )
        cards = _card_builder.build_cards(request, _card_config)
        for card in cards:
            await _bot.send_card(card)
            await asyncio.sleep(0.3)
        return ""

    def get_usage(self) -> str:
        return (
            "/sc_preference              - 查看三档态度的数量分布\n"
            "/sc_preference 想去          - 列出标为想去的活动\n"
            "/sc_preference 再看看        - 列出标为再看看的活动\n"
            "/sc_preference 别推了        - 列出标为别推了的活动"
        )

    def get_usage_simple(self) -> str:
        return "/sc_preference [想去|再看看|别推了]  - 查看态度明细"


# ── 模块注册 ──────────────────────────

def register(ctx: AppContext) -> None:
    _init_from_ctx(ctx)

    # 注册卡片交互处理器
    for action in ["sc_want", "sc_maybe", "sc_skip", "sc_want_queue", "sc_want_remind", "sc_want_decline",
                    "sc_confirm_schedule", "sc_ignore", "sc_interested", "sc_join",
                    "sc_cancel", "sc_children", "sc_check_start", "sc_check_stop"]:
        ctx.register_card_handler(action, get_card_action_handler())

    registry = ctx.registry
    registry.register(
        "sc_refresh",
        ScRefreshHandler(),
        module_name="第二课堂",
        aliases=("sc_scan",),
    )
    registry.register("sc_check", ScCheckHandler(), module_name="第二课堂")
    registry.register("sc_valid", ScValidHandler(), module_name="第二课堂")
    registry.register("sc_search", ScSearchHandler(), module_name="第二课堂")
    registry.register("sc_info", ScInfoHandler(), module_name="第二课堂")
    registry.register("sc_join", ScJoinHandler(), module_name="第二课堂")
    registry.register("sc_confirm_join", ScConfirmJoinHandler(), module_name="第二课堂")
    registry.register("sc_cancel", ScCancelHandler(), module_name="第二课堂")
    registry.register("sc_queue", ScQueueHandler(), module_name="第二课堂")
    registry.register("sc_ignore", ScIgnoreHandler(), module_name="第二课堂")
    registry.register("sc_interested", ScInterestedHandler(), module_name="第二课堂")
    registry.register("sc_preference", ScPreferenceHandler(), module_name="第二课堂")
    registry.register("sc_sign", sc_sign.ScSignHandler(), module_name="第二课堂")
    registry.register("sc_stats", sc_stats.ScStatsHandler(), module_name="第二课堂")

    # 自动启动扫描（根据配置）
    cfg = get_settings()
    if cfg.secondclass.scan_on_start and _auth:
        health.spawn("引导·第二课堂扫描", _auto_start_scan())

    # 自动启用每日科气值签到（根据配置）
    if cfg.secondclass.sign_on_start:
        health.spawn("引导·科气值签到", _auto_start_daily_sign())

    # 自动启用每日学习统计汇报（根据配置）
    if cfg.secondclass.stats_on_start:
        health.spawn("引导·每日学习统计", _auto_start_daily_stats())

    # 启动全量日历对账（根据配置）
    if cfg.secondclass.calendar_sync_enabled:
        health.spawn("引导·日历对账", _reconcile_calendar_on_start())

    # 启动签到/签退提醒与检测（统一开关，默认关）
    if cfg.secondclass.reminders_enabled:
        health.spawn("引导·参加提醒", _auto_start_reminder())

    # 启动签到/签退检测守望（与提醒共用 reminders.enabled）
    if cfg.secondclass.reminders_enabled and _auth:
        health.spawn("引导·签退守望", _auto_start_watch())

    # 启动感兴趣活动空位监测（独立轮询，默认开）
    if cfg.secondclass.vacancy_monitor_enabled and _auth:
        health.spawn("引导·空位监测", _auto_start_vacancy_monitor())

    # 空位跟踪：只轮询明确选择了仅提醒或自动候补的活动。
    if _auth:
        health.spawn("二课补位轮询", _ensure_watcher().run_forever())

    # 供 /health 展示；扫描器可能尚未创建，故延迟到报告时再取
    health.register_provider(
        "第二课堂", lambda: _scanner.get_status() if _scanner is not None else None
    )
    health.register_provider("AI筛选", _ai_status_text)

    logger.info("第二课堂模块已注册")


async def _auto_start_vacancy_monitor():
    """根据配置自动启动空位监测。"""
    global _vacancy_monitor
    try:
        await asyncio.sleep(5)  # 等 bot 和偏好管理器就绪
        pm = _ensure_preferences()
        cfg = get_settings()
        interval = max(1, cfg.secondclass.vacancy_monitor_interval_minutes) * 60
        _vacancy_monitor = VacancyMonitor(_auth, pm, _bot, interval_seconds=interval)
        msg = _vacancy_monitor.start()
        if _bot:
            await _bot.send_text(msg)
        logger.info("空位监测已自动启动（配置 vacancy_monitor.enabled=true）")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"自动启动空位监测失败: {e}", exc_info=True)


async def _auto_start_daily_stats():
    """根据配置自动启用每日学习统计汇报。"""
    try:
        logger.info(sc_stats.start_daily_task())
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"自动启用每日统计失败: {e}", exc_info=True)


async def _auto_start_daily_sign():
    """根据配置自动启用每日科气值签到。"""
    try:
        logger.info(sc_sign.start_daily_task())
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"自动启用每日签到失败: {e}", exc_info=True)


_sign_watcher = None


async def _auto_start_watch():
    """启动签退窗口守望（60 秒级，只盯临场项目）。"""
    global _sign_watcher
    try:
        await asyncio.sleep(8)  # 等 bot 与扫描器就绪
        cfg = get_settings()
        project_root = Path(__file__).resolve().parents[2]
        _sign_watcher = sc_sign_watch.SignWatcher(
            _auth,
            latest_db_fn=_get_latest_db,
            preferences_db_fn=lambda: _ensure_preferences().db_path,
            state_path=project_root / "config" / "secondclass" / "sign_watch_state.json",
            interval_seconds=cfg.secondclass.watch_interval_seconds,
            pre_minutes=cfg.secondclass.watch_pre_start_minutes,
            post_minutes=cfg.secondclass.watch_post_end_minutes,
            max_items=cfg.secondclass.watch_max_items,
            notify=cfg.secondclass.watch_notify,
        )
        msg = _sign_watcher.start()
        logger.info("签到/签退检测守望已自动启动（配置 reminders.enabled=true）: %s", msg)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.error(f"自动启动签退守望失败: {e}", exc_info=True)


_reminder_scheduler = None


def _ensure_reminder():
    """懒加载参加提醒调度器单例。"""
    global _reminder_scheduler
    if _reminder_scheduler is None:
        project_root = Path(__file__).resolve().parents[2]
        state_path = project_root / "config" / "secondclass" / "reminder_state.json"
        _reminder_scheduler = sc_reminder.ReminderScheduler(
            state_path=state_path,
            latest_db_fn=_get_latest_db,
            fresh_time_fn=sc_sign_watch.fresh_hold_time,
        )
    return _reminder_scheduler


async def _auto_start_reminder():
    """根据配置自动启动参加提醒。"""
    try:
        await asyncio.sleep(5)  # 等 bot 就绪
        cfg = get_settings()
        scheduler = _ensure_reminder()
        msg = scheduler.start()
        logger.info("二课参加提醒已自动启动（配置 reminders.enabled=true）: %s", msg)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"自动启动参加提醒失败: {e}", exc_info=True)


async def _auto_start_scan():
    """根据配置自动启动扫描。"""
    try:
        await asyncio.sleep(3)  # 等 bot 就绪
        cfg = get_settings()
        scanner = _ensure_scanner()
        msg = scanner.start(cfg.secondclass.scan_interval_minutes)
        if _bot:
            await _bot.send_text(msg)
        logger.info("第二课堂扫描已自动启动（配置 scan_on_start=true）")
    except Exception as e:
        logger.error(f"自动启动扫描失败: {e}", exc_info=True)
