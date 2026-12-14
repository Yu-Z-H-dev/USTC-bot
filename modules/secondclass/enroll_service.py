"""报名服务 —— 把「报名/补位时会发生什么」收在一个地方。

规格见 docs/secondclass_behavior_spec.md §5。检查顺序是**固定**的：

    1 已报名 → 2 状态不可报名 → 3 需签署 → 4 满员 → 5 活动冲突
    → 6 课表冲突 → 7 接口异常 → 8 发起报名

为什么顺序重要：旧实现把 4/5/7 揉成一句「报名失败：活动不可报名或名额已满」，
用户分不清该等空位、该改时间、还是该去签信息。这里每个分支都给出独立结论，
调用方据此决定是否加入补位队列。

`EnrollOutcome.should_monitor` 是唯一决定「要不要进补位队列」的开关，
由本服务按规格判断，调用方不要自己猜。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Optional

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

from src.utils.logger import get_logger

logger = get_logger("module.secondclass.enroll")

# 允许发起报名的状态（与既有卡片路径保持一致： APPLYING / PUBLISHED）
_ALLOWED_STATUSES = (Status.APPLYING, Status.PUBLISHED)


class EnrollStatus(str, Enum):
    OK = "ok"
    ALREADY = "already"
    NO_INFO = "no_info"
    NOT_APPLYABLE = "not_applyable"
    NEED_SIGN_INFO = "need_sign_info"
    FULL = "full"
    FULL_CONFLICT = "full_conflict"
    CONFLICT = "conflict"
    SCHEDULE_CONFLICT = "schedule_conflict"
    SERVER_REJECTED = "server_rejected"
    NETWORK_ERROR = "network_error"


@dataclass
class Conflict:
    """与某个活动的冲突。"""

    activity_id: str
    activity_name: str
    window: str = ""      # 例：11-05 18:00~20:00


@dataclass
class EnrollOutcome:
    status: EnrollStatus
    activity_name: str
    message: str
    conflict: Optional[Conflict] = None
    detail: str = ""
    should_monitor: bool = False

    @property
    def ok(self) -> bool:
        return self.status is EnrollStatus.OK

    @property
    def is_full(self) -> bool:
        return self.status in (EnrollStatus.FULL, EnrollStatus.FULL_CONFLICT)


# 依赖注入类型
Refresher = Callable[[str], Awaitable[Optional[SecondClass]]]
ConflictFinder = Callable[[SecondClass], Awaitable[Optional[Conflict]]]
ScheduleChecker = Callable[[SecondClass], Optional[str]]


class EnrollmentService:
    """把一次报名尝试跑完，返回结构化结论。"""

    def __init__(
        self,
        auth: Any,
        *,
        refresher: Optional[Refresher] = None,
        conflict_finder: Optional[ConflictFinder] = None,
        schedule_checker: Optional[ScheduleChecker] = None,
    ):
        self._auth = auth
        self._refresher = refresher
        self._conflict_finder = conflict_finder
        self._schedule_checker = schedule_checker

    # ── 主流程 ────────────────────────────────────────────────────────

    async def attempt(
        self,
        activity: SecondClass,
        *,
        confirm_schedule: bool = False,
    ) -> EnrollOutcome:
        """尝试报名。`confirm_schedule=True` 表示用户已在课表冲突提示上确认过。"""
        name = activity.name or activity.id

        # 拉一次最新数据，避免用几分钟前的快照下判断
        if self._refresher is not None:
            fresh = await self._refresher(activity.id)
            if fresh is not None:
                activity = fresh
                name = activity.name or name
            else:
                return EnrollOutcome(
                    EnrollStatus.NO_INFO, name, f"❌ 获取《{name}》的最新信息失败，请稍后重试"
                )

        # 1 已报名
        if activity.applied:
            return EnrollOutcome(EnrollStatus.ALREADY, name, f"✅ 你已报名《{name}》")

        # 2 状态不可报名
        if activity.status not in _ALLOWED_STATUSES:
            from .view import get_status_text
            return EnrollOutcome(
                EnrollStatus.NOT_APPLYABLE,
                name,
                f"❌《{name}》当前不可报名：{get_status_text(activity)}",
            )

        # 3 需要签署信息（我们没法代替用户签）
        if getattr(activity, "need_sign_info", False):
            return EnrollOutcome(
                EnrollStatus.NEED_SIGN_INFO,
                name,
                f"📝《{name}》报名前需签署信息，请先在二课 App 内完成签署后重试",
            )

        # 4 / 5 满员与活动冲突
        conflict = await self._find_conflict(activity)
        full = is_full(activity)
        if full:
            if conflict is not None:
                return EnrollOutcome(
                    EnrollStatus.FULL_CONFLICT,
                    name,
                    f"⏳《{name}》名额已满，且与《{conflict.activity_name}》时间冲突"
                    + (f"（{conflict.window}）" if conflict.window else "")
                    + "。已加入补位监控；若届时仍冲突，会提醒你",
                    conflict=conflict,
                    should_monitor=True,
                )
            return EnrollOutcome(
                EnrollStatus.FULL,
                name,
                f"⏳《{name}》名额已满（{_progress(activity)}），已加入补位监控，有空位会自动报名",
                should_monitor=True,
            )

        if conflict is not None:
            return EnrollOutcome(
                EnrollStatus.CONFLICT,
                name,
                f"⚠️《{name}》与《{conflict.activity_name}》时间冲突"
                + (f"（{conflict.window}）" if conflict.window else "")
                + "，未报名",
                conflict=conflict,
            )

        # 6 课表冲突：需要用户确认，不自动报
        if self._schedule_checker is not None and not confirm_schedule:
            schedule_desc = self._schedule_checker(activity)
            if schedule_desc:
                return EnrollOutcome(
                    EnrollStatus.SCHEDULE_CONFLICT,
                    name,
                    f"⚠️《{name}》与你的上课时段重叠（{schedule_desc}），确认仍要报名？",
                    detail=schedule_desc,
                )

        # 7 / 8 真正发起报名
        return await self._apply(activity, name)

    # ── 内部 ──────────────────────────────────────────────────────────

    async def _find_conflict(self, activity: SecondClass) -> Optional[Conflict]:
        if self._conflict_finder is None:
            return None
        try:
            return await self._conflict_finder(activity)
        except Exception as e:  # noqa: BLE001 — 冲突查询失败不应阻断报名
            logger.warning(f"查询冲突失败: {e}")
            return None

    async def _apply(self, activity: SecondClass, name: str) -> EnrollOutcome:
        ys = None
        try:
            # 报名与 SignInfo 依赖 pyustc 的 ContextVar，必须在同一个
            # 已进入的 YouthService 上下文里执行。
            ys = await self._auth.create_youth_service()
            try:
                applied = await activity.apply(force=False, auto_cancel=False)
            finally:
                await ys.__aexit__(None, None, None)
        except asyncio.CancelledError:
            raise
        except RuntimeError as e:
            return self._classify_server_error(str(e), name)
        except Exception as e:  # noqa: BLE001 — 网络/超时/协议异常统一兜底
            logger.warning(f"报名接口异常: {type(e).__name__}: {e}")
            return EnrollOutcome(
                EnrollStatus.NETWORK_ERROR,
                name,
                f"❌ 报名失败：接口异常（{type(e).__name__}），请稍后重试",
                detail=str(e),
            )

        if applied:
            return EnrollOutcome(
                EnrollStatus.OK, name, f"✅ 已报名《{name}》{_hold_text(activity)}"
            )
        return EnrollOutcome(
            EnrollStatus.SERVER_REJECTED, name, f"❌ 报名失败：服务端未接受《{name}》"
        )

    @staticmethod
    def _classify_server_error(message: str, name: str) -> EnrollOutcome:
        """把服务端拒绝归类：名额满 → 进监控；时间冲突 → 冲突；其余原样透出。"""
        text = message or ""
        if any(key in text for key in ("名额", "已满", "上限", "人数")):
            return EnrollOutcome(
                EnrollStatus.FULL,
                name,
                f"⏳《{name}》名额已满，已加入补位监控，有空位会自动报名",
                detail=text,
                should_monitor=True,
            )
        return EnrollOutcome(
            EnrollStatus.SERVER_REJECTED,
            name,
            f"❌ 报名失败：{text or '服务端拒绝'}",
            detail=text,
        )


# ── 辅助 ──────────────────────────────────────────────────────────────


def is_full(activity: SecondClass) -> bool:
    apply_num = getattr(activity, "apply_num", None)
    try:
        limit = activity.apply_limit or 0
    except (KeyError, TypeError):
        limit = 0
    if limit <= 0 or apply_num is None:
        return False   # 不限名额或数据缺失 → 不当作满员
    return apply_num >= limit


def _progress(activity: SecondClass) -> str:
    apply_num = getattr(activity, "apply_num", None) or 0
    try:
        limit = activity.apply_limit or 0
    except (KeyError, TypeError):
        limit = 0
    return f"{apply_num}/{limit}" if limit else f"{apply_num}"


def _hold_text(activity: SecondClass) -> str:
    try:
        hold = activity.hold_time
    except (KeyError, TypeError):
        return ""
    if not hold or not hold.start:
        return ""
    if hold.end:
        return f"（{hold.start:%m-%d %H:%M}-{hold.end:%H:%M}）"
    return f"（{hold.start:%m-%d %H:%M}）"
