"""第二课堂筛选管线 — 6 层筛选 + 统一管线。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, time as dtime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

from src.utils.logger import get_logger

from .db import ActivityRepository
from .models import EnrolledActivityTime, FilteredActivity, FilterType
from .policy import FilterPolicy
from .view import get_status_text

if TYPE_CHECKING:
    from .preferences import UserPreferenceManager

logger = get_logger("module.secondclass.filters")


# ── 筛选上下文 ──────────────────────────

@dataclass
class FilterContext:
    """一次筛选运行的显式配置。"""

    latest_db: Path
    enable_filters: bool = True
    include_interested_restore: bool = True
    use_ai_cache: bool = True
    force_ai_review: bool = False
    # 推送路径只保留 want；/sc_valid 主动查看保留全部分数档。
    ai_push_only: bool = False
    # 注：曾有一个 drop_overlapping 开关（True = 重叠者直接过滤掉），但没有任何
    # 调用方设置它，导致 /sc_interested overlay 成为不可达死命令，已整体移除。
    # 现在重叠恒为「保留并打【重】标签」。
    source: str = "unknown"
    allowed_statuses: Iterable[Status | int] | None = None
    apply_enrolled_filter: bool = True
    # 时间筛选只用于「自动提醒/推荐」拦截；用户主动查看/报名（/sc_valid）时
    # 设为 False，避免把自己可能想报的活动裁掉。
    apply_time_filter: bool = True
    # 全局筛选模式（normal / overlap）。为 None 表示未注入（旧调用方/单测），
    # 此时按「所有能力都启用」处理，行为与改造前一致。
    policy: FilterPolicy | None = None

    def allows(self, capability: str) -> bool:
        """本次运行是否启用某一项软筛选能力。

        两层开关：
        - `enable_filters=False` 是总闸（/sc_valid all 这类全量视图）；
        - `policy` 决定 normal/overlap 各能力是否打开。

        能力名与 `policy.FilterPolicy` 字段一致：ai / interest / ignore /
        attitude / time / enrolled。未知能力按启用处理，避免拼错名字导致
        筛选悄悄失效。
        """
        if not self.enable_filters:
            return False
        if self.policy is None:
            return True
        return bool(getattr(self.policy, capability, True))


# ── 筛选管线结果 ──────────────────────────

@dataclass
class FilterPipelineResult:
    """统一筛选管线输出。"""

    kept: list[SecondClass] = field(default_factory=list)
    filtered: dict[str, list[FilteredActivity]] = field(default_factory=dict)
    restored: list[SecondClass] = field(default_factory=list)
    ai_keep_reasons: dict[str, str] = field(default_factory=dict)
    overlap_reasons: dict[str, str] = field(default_factory=dict)
    summaries: list[str] = field(default_factory=list)

    def non_empty_filtered(self) -> dict[str, list[FilteredActivity]]:
        return {k: v for k, v in self.filtered.items() if v}


# ── 单个筛选器 ──────────────────────────

class StatusFilter:
    """按活动状态筛选（硬约束）。"""

    def filter(self, activities: list[SecondClass], allowed: Iterable[Status | int] | None) -> tuple[list[SecondClass], list[FilteredActivity]]:
        if allowed is None:
            return activities, []
        allowed_codes = {int(getattr(s, "code", s)) for s in allowed}
        kept, filtered = [], []
        for a in activities:
            code = getattr(a.status, "code", a.status) if a.status else None
            try:
                code = int(code)
            except (TypeError, ValueError, TypeError):
                code = None
            if code in allowed_codes:
                kept.append(a)
            else:
                filtered.append(FilteredActivity(a, f"状态不可展示：{get_status_text(a)}", FilterType.STATUS))
        return kept, filtered


class EnrolledFilter:
    """过滤已报名的活动。"""

    def __init__(self, enrolled_ids: set[str] | None = None):
        self.enrolled_ids = enrolled_ids or set()

    def filter(self, activities: list[SecondClass]) -> tuple[list[SecondClass], list[FilteredActivity]]:
        if not self.enrolled_ids:
            return activities, []
        kept, filtered = [], []
        for a in activities:
            if a.id in self.enrolled_ids:
                filtered.append(FilteredActivity(a, "已报名该活动", FilterType.ENROLLED))
            else:
                kept.append(a)
        return kept, filtered


class IgnoreFilter:
    """过滤用户标记为不感兴趣的活动。"""

    def __init__(self, ignored_ids: set[str] | None = None):
        self.ignored_ids = ignored_ids or set()

    def filter(self, activities: list[SecondClass]) -> tuple[list[SecondClass], list[FilteredActivity]]:
        if not self.ignored_ids:
            return activities, []
        kept, filtered = [], []
        for a in activities:
            if a.id in self.ignored_ids:
                filtered.append(FilteredActivity(a, "用户已标记为不感兴趣", FilterType.IGNORE))
            else:
                kept.append(a)
        return kept, filtered


class OverlayFilter:
    """标记与已报名活动时间重叠的单次活动。

    只**标记**（记入 overlap_reasons 供卡片打【重】标签），从不丢弃活动。
    原有一个 drop_overlapping 开关可把重叠者过滤掉，但没有任何调用方传 True，
    导致 /sc_interested overlay 成为不可达的死命令，已整体移除。
    """

    def __init__(self, enrolled_times: list[EnrolledActivityTime] | None = None):
        self.enrolled_times = enrolled_times or []
        self.overlap_reasons: dict[str, str] = {}

    def mark(self, activities: list[SecondClass]) -> dict[str, str]:
        """填充并返回 {activity_id: 重叠理由}，不修改传入列表。"""
        if not self.enrolled_times or not activities:
            return {}

        self.overlap_reasons = {}
        for a in activities:
            if getattr(a, "is_series", False):
                continue
            reason = self._check(a)
            if reason is not None:
                self.overlap_reasons[a.id] = reason
        return self.overlap_reasons

    def _check(self, a: SecondClass) -> str | None:
        """返回重叠理由文本；无重叠/不参与判定时返回 None。"""
        # 提交作品类（form=1）没有固定现场时间，不参与重叠判定。
        # 与 db._update_overlap_marks_sync、reminder、calendar 口径一致。
        if str(a.data.get("form", "")) == "1":
            return None

        ht = a.hold_time
        if ht is None or ht.start is None:
            return None

        act_end = ht.end or (ht.start + timedelta(hours=2))
        if act_end.date() != ht.start.date():
            return None

        overlaps: list[EnrolledActivityTime] = []
        for e in self.enrolled_times:
            e_end = e.end or (e.start + timedelta(hours=2))
            if e_end.date() != e.start.date():
                continue
            if ht.start < e_end and act_end > e.start:
                overlaps.append(e)

        if not overlaps:
            return None

        reason = "与已报名活动时间重叠：\n" + "\n".join(
            f"• {e.name}（{e.start.strftime('%m-%d %H:%M')}~{e_end.strftime('%H:%M') if e.end else ''}）"
            for e in overlaps
        )
        return reason


class TimeFilter:
    """根据没空时间段过滤活动。

    busy_schedule 是手工兜底表；schedule 是可选的日期数据源（开发版课表）。
    schedule(day) 返回 list[(start_time, end_time)] 表示明确课表，
    返回 None 表示不知道、回退手工表；返回 [] 表示明确没课。
    """

    def __init__(
        self,
        busy_schedule: dict[int, list[tuple[str, str]]] | None = None,
        *,
        schedule=None,
        buffer_minutes: int = 0,
    ):
        """:param busy_schedule: {weekday: [("08:00", "10:00"), ...]}"""
        self.busy_schedule = busy_schedule or {}
        self._schedule = schedule
        self._buffer = timedelta(minutes=max(0, int(buffer_minutes)))
        self._enabled = bool(busy_schedule) or schedule is not None

    @property
    def enabled(self) -> bool:
        return self._enabled

    def filter(self, activities: list[SecondClass]) -> tuple[list[SecondClass], list[FilteredActivity]]:
        if not self._enabled or not activities:
            return activities, []

        passed, filtered = [], []
        for a in activities:
            r = self._check(a)
            if r is None:
                passed.append(a)
            else:
                filtered.append(r)
        return passed, filtered

    def busy_reason(self, activity: SecondClass) -> str | None:
        """与上课时段冲突时返回描述，否则 None。供「想去」报名前的课表检查使用。"""
        if not self._enabled:
            return None
        result = self._check(activity)
        return result.reason if result is not None else None

    def _check(self, a: SecondClass) -> FilteredActivity | None:
        # 只判断「最小的现场参与活动」的时间关系：
        # - 系列活动（is_series）的时段是各子活动的并集，不代表实际到场时间，
        #   其子活动会各自作为叶子活动单独判定；
        # - 提交作品类（form=1）没有固定现场时间，多天持续也无需判定。
        # 这两条与 db._update_overlap_marks_sync / reminder / calendar 口径一致。
        if getattr(a, "is_series", False):
            return None
        if str(a.data.get("form", "")) == "1":
            return None

        ht = a.hold_time
        if ht is None or ht.start is None:
            return None

        act_end_dt = ht.end or (ht.start + timedelta(hours=2))

        # 跨天活动不判：接口只给首尾时刻，拿不到每天的实际上课时段，任何结论都是猜测。
        # 原实现会把它压成「开始那天的时段」，导致同一类活动仅因起始星期几不同就得到
        # 相反结论，且跨午夜时 act_end > bs_t 恒为 False 而永远判不出来。
        # 与 OverlayFilter、update_overlap_marks 一样拒绝跨天比较（实测跨天叶子活动
        # 极少：180 个叶子活动里仅 1 个）。
        if act_end_dt.date() != ht.start.date():
            return None

        act_start = ht.start.time()
        act_end = act_end_dt.time()
        weekday = ht.start.weekday()

        busy = self.busy_schedule.get(weekday, [])
        if self._schedule is not None:
            try:
                ranges = self._schedule(ht.start.date())
            except Exception:  # noqa: BLE001 — 课表异常时回退手工表
                ranges = None
            if ranges is not None:
                busy = []
                for start_t, end_t in ranges:
                    start_dt = datetime.combine(ht.start.date(), start_t) - self._buffer
                    end_dt = datetime.combine(ht.start.date(), end_t) + self._buffer
                    busy.append((
                        start_dt.strftime("%H:%M"),
                        end_dt.strftime("%H:%M"),
                    ))
        if not busy:
            return None

        day_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
        conflicts = []
        for bs, be in busy:
            bs_t = datetime.strptime(bs, "%H:%M").time()
            be_t = datetime.strptime(be, "%H:%M").time()
            if act_start < be_t and act_end > bs_t:
                conflicts.append(f"{bs}-{be}")

        if not conflicts:
            return None

        reason = f"与{day_names[weekday]}的配置时间冲突 ({', '.join(conflicts)})"
        return FilteredActivity(a, reason, FilterType.TIME)


# ── 统一筛选管线 ──────────────────────────

class ActivityFilterPipeline:
    """统一活动筛选管线，同时服务于扫描通知和 /sc_valid 命令。

    管线顺序：
      1. 状态筛选（硬约束）
      2. 已报名过滤
      3. 感兴趣白名单恢复
      4. 不感兴趣黑名单
      5. 时间重叠筛选
      6. 空闲时间筛选
      7. AI 筛选
    """

    def __init__(
        self,
        repository: ActivityRepository | None = None,
        preference_manager: UserPreferenceManager | None = None,
        time_filter: TimeFilter | None = None,
        use_time_filter: bool = False,
    ):
        self.repository = repository or ActivityRepository()
        self.preference_manager = preference_manager
        # 注：曾有一个 ai_filter_module 参数，但从未被读取（AI 步骤只依据
        # preference_manager.ai_filter）。留着会让人以为可以单独注入 AI 筛选器、
        # 传了却静默不生效，故删除。
        self.time_filter = time_filter
        self.use_time_filter = use_time_filter

    async def apply(
        self,
        activities: list[SecondClass],
        context: FilterContext,
        progress_cb=None,
    ) -> FilterPipelineResult:
        filtered: dict[str, list[FilteredActivity]] = {
            "status": [], "enrolled": [], "db": [],
            "time": [], "ai": [],
        }
        summaries: list[str] = []
        restored: list[SecondClass] = []
        ai_keep_reasons: dict[str, str] = {}
        overlap_reasons: dict[str, str] = {}

        # 1. 状态筛选
        activities, filtered["status"] = StatusFilter().filter(activities, context.allowed_statuses)

        # 2. 已报名过滤
        if context.apply_enrolled_filter:
            enrolled_ids = await self.repository.list_enrolled_ids(context.latest_db)
            if enrolled_ids:
                activities, filtered["enrolled"] = EnrolledFilter(enrolled_ids).filter(activities)

        if not context.enable_filters:
            return FilterPipelineResult(
                kept=activities, filtered=filtered,
                restored=restored, summaries=self._summaries(filtered, overlap_reasons, restored),
            )

        # 3. 感兴趣白名单恢复（overlap 模式关闭：没有任何活动会被 AI 判掉）
        if context.allows("interest") and context.include_interested_restore and self.preference_manager:
            activities, restored = await self.preference_manager.restore_interested(activities)

        # 4. 不感兴趣黑名单（overlap 模式默认关闭，可在 filters.ignore 单独打开）
        if context.allows("ignore") and self.preference_manager:
            ignored = await self.preference_manager.get_all_ignored_ids()
            if ignored:
                activities, filtered["db"] = IgnoreFilter(ignored).filter(activities)

        # 5. 时间重叠标记（只标记不丢弃，供卡片打【重】标签）
        enrolled_times = await self.repository.list_enrolled_time_ranges(context.latest_db)
        if enrolled_times:
            overlap_reasons = OverlayFilter(enrolled_times).mark(activities)

        # 6. 空闲时间筛选（仅自动提醒/推荐路径开启；用户主动查看/报名时跳过）
        if context.allows("time") and self.use_time_filter and self.time_filter and context.apply_time_filter:
            activities, filtered["time"] = self.time_filter.filter(activities)

        # 7. AI 筛选（经 UserPreferenceManager 转发给 AIFilter；未配置时全部保留）
        if context.allows("ai") and self.preference_manager and hasattr(self.preference_manager, 'ai_filter'):
            activities, filtered["ai"], ai_keep_reasons = await self.preference_manager.ai_filter(
                activities, context, progress_cb=progress_cb,
            )

        kept = restored + activities
        summaries = self._summaries(filtered, overlap_reasons, restored)
        return FilterPipelineResult(
            kept=kept, filtered=filtered, restored=restored,
            ai_keep_reasons=ai_keep_reasons, overlap_reasons=overlap_reasons,
            summaries=summaries,
        )

    def _summaries(self, filtered: dict, overlap_reasons: dict, restored: list) -> list[str]:
        s = []
        if filtered.get("status"): s.append(f"状态筛选已过滤 {len(filtered['status'])} 个")
        if filtered.get("enrolled"): s.append(f"已报名筛选已过滤 {len(filtered['enrolled'])} 个")
        if restored: s.append(f"感兴趣白名单已恢复 {len(restored)} 个")
        if filtered.get("db"): s.append(f"已过滤 {len(filtered['db'])} 个不感兴趣的活动")
        if overlap_reasons: s.append(f"重叠筛选标记了 {len(overlap_reasons)} 个但仍保留")
        if filtered.get("time"): s.append(f"时间筛选已过滤 {len(filtered['time'])} 个")
        if filtered.get("ai"): s.append(f"AI 筛选已过滤 {len(filtered['ai'])} 个")
        return s
