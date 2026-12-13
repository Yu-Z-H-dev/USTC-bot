"""第二课堂模块 — 数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from pyustc.young import SecondClass


class FilterType(str, Enum):
    """筛选器类型。

    原有一个 OVERLAY 类型，用于「因时间重叠被丢弃」的活动；但重叠功能已改为
    只标记不丢弃，该类型不再产生任何实例，已删除。
    """
    STATUS = "status"
    ENROLLED = "enrolled"
    IGNORE = "ignore"
    TIME = "time"
    AI = "ai"


@dataclass
class FilteredActivity:
    """被筛选掉的活动记录。"""

    activity: SecondClass
    reason: str
    filter_type: str
    extra_data: dict[str, Any] | None = None

    @property
    def activity_id(self) -> str:
        return self.activity.id

    @property
    def activity_name(self) -> str:
        return self.activity.name


@dataclass
class FieldChange:
    """单个字段的变化。"""
    field_name: str
    old_value: Any
    new_value: Any


@dataclass
class ActivityChange:
    """一个活动的变化。"""
    activity_id: str
    activity_name: str
    change_type: str  # added / removed / modified
    field_changes: list[FieldChange] = field(default_factory=list)


@dataclass
class DiffResult:
    """两次快照之间的差异结果。"""
    added: list[ActivityChange] = field(default_factory=list)
    removed: list[ActivityChange] = field(default_factory=list)
    modified: list[ActivityChange] = field(default_factory=list)
    old_scan_time: datetime | None = None
    new_scan_time: datetime | None = None

    def has_changes(self) -> bool:
        return bool(self.added or self.removed or self.modified)

    def get_summary(self) -> str:
        return f"新增 {len(self.added)} 个，删除 {len(self.removed)} 个，修改 {len(self.modified)} 个"

    def get_enrolled_changes(self, enrolled_ids: set[str]) -> list[ActivityChange]:
        """筛出与"已报名"相关的变化，用于推送通知。

        保留报名状态翻转供日历同步，同时保留时间/地点变化供用户提醒。
        报名人数等普通字段会频繁变化，不属于用户需要实时接收的状态。

        ⚠️ 归属校验（2026-10-14 修复）：
        只有「当前已报名」(activity_id ∈ enrolled_ids) 的活动，其时间/地点
        变化才是用户需要接收的提醒；未报名的活动改时间与用户无关。
        例外：`applied` 报名状态翻转必须放行 —— 无论 0→1（新报名，需建日程）
        还是 1→0（取消，需删日程），该活动在两份快照中至少有一侧不在
        enrolled_ids 里，只靠归属校验会漏掉，日历同步会失效。
        修复前此处漏了归属校验，导致任意活动改 hold_time/place_info 都会
        被当成「已报名活动变化」推送（0 报名也会刷提醒）。
        """
        relevant = {"applied", "hold_time", "place_info"}
        return [
            change
            for change in self.modified
            if (
                change.activity_id in enrolled_ids
                or any(
                    field.field_name == "applied"
                    for field in change.field_changes
                )
            )
            and any(field.field_name in relevant for field in change.field_changes)
        ]


@dataclass
class EnrolledActivityTime:
    """已报名活动的时间段。"""
    start: datetime
    end: datetime | None
    name: str
