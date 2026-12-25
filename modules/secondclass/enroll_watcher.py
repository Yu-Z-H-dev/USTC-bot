"""仅处理用户明确授权的空位提醒或自动候补。

规格见 docs/secondclass_behavior_spec.md §7。

与旧空位监测的区别：
  - 只处理当前账号明确选择的活动；没有授权标记的旧记录不执行；
  - 状态落库（`enroll_queue`），重启不丢；
  - 出现空位后按所选模式处理：只提醒，或尝试自动报名；
  - 目标是活动的 `apply_time.end`，到点即停止；
  - 同一原因只提醒一次（`mark_notified` 去重）。

依赖全部注入，便于单测：
  fetch_activity(id) -> SecondClass | None
  service.attempt(activity) -> EnrollOutcome
  notify(text) -> None
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from typing import AsyncContextManager, Awaitable, Callable, Optional

from pyustc.young import SecondClass

from src.utils.logger import get_logger

from .enroll_queue import (
    AUTO,
    CONFIRMED,
    DEAD,
    EXPIRED,
    REMIND,
    WAITING,
    EnrollQueueStore,
    QueueItem,
)
from .enroll_service import EnrollStatus, EnrollmentService, is_full

logger = get_logger("module.secondclass.enroll_watcher")

DEFAULT_INTERVAL = 300  # 5 分钟

# 连续多少次拉不到活动才判定它真的消失了。
# 单次拉取失败（接口超时、网络抖动）很常见，一次就判 dead 会让补位监控
# 悄悄永久退出 —— 实测出现过：活动还好好躺在快照里，队列却已经是 dead。
MISSING_TOLERANCE = 3

FetchActivity = Callable[[str], Awaitable[Optional[SecondClass]]]
Notify = Callable[[str], Awaitable[bool | None]]
ActivityLock = Callable[[str], AsyncContextManager[bool]]


@asynccontextmanager
async def _unlocked(_activity_id: str):
    yield True


class EnrollWatcher:
    """补位队列的执行者。"""

    def __init__(
        self,
        queue: EnrollQueueStore,
        fetch_activity: FetchActivity,
        service: EnrollmentService,
        notify: Notify,
        *,
        interval: int = DEFAULT_INTERVAL,
        now_fn: Callable[[], datetime] = datetime.now,
        missing_tolerance: int = MISSING_TOLERANCE,
        owner: str = "",
        activity_lock: ActivityLock = _unlocked,
        on_success: Callable[[SecondClass], Awaitable[None]] | None = None,
        on_schedule_conflict: Callable[[SecondClass, str], Awaitable[bool]] | None = None,
    ):
        self._queue = queue
        self._fetch = fetch_activity
        self._service = service
        self._notify = notify
        self._interval = max(60, int(interval))
        self._now = now_fn
        self._task: Optional[asyncio.Task] = None
        self._missing_tolerance = max(1, int(missing_tolerance))
        # 连续拉取失败计数：activity_id -> 次数。成功拉到就清零。
        self._missing: dict[str, int] = {}
        self._owner = owner
        self._activity_lock = activity_lock
        self._on_success = on_success
        self._on_schedule_conflict = on_schedule_conflict

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    # ── 生命周期 ──────────────────────────────────────────────────────

    def start(self):
        """启动轮询（由调用方用 health.spawn 托管亦可）。"""
        if self.is_running:
            return self._task
        self._task = asyncio.create_task(self.run_forever())
        return self._task

    def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    async def run_forever(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — 单轮异常不能打死轮询
                logger.warning(f"补位轮询异常: {e}", exc_info=True)
            await asyncio.sleep(self._interval)

    # ── 单轮 ──────────────────────────────────────────────────────────

    async def poll_once(self) -> list[str]:
        """检查所有等待中的活动，返回本轮要发送的消息。"""
        now = self._now()
        messages: list[str] = []

        for item in await self._queue.list_waiting():
            if item.owner != self._owner or item.mode not in (AUTO, REMIND):
                continue
            try:
                async with self._activity_lock(item.activity_id) as acquired:
                    if not acquired:
                        continue
                    # 授权可能在读取列表后撤销或改成只提醒，持锁后以最新记录为准。
                    current = await self._queue.get(item.activity_id)
                    if (not current or current.state != WAITING or current.owner != self._owner
                            or current.mode not in (AUTO, REMIND)):
                        continue
                    message = await self._check_one(current, now)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — 单个活动失败不影响其他
                logger.warning(f"补位检查 {item.activity_id} 失败: {e}")
                continue
            if message:
                messages.append(message)

        for text in messages:
            try:
                await self._notify(text)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"补位消息发送失败: {e}")
        return messages

    async def _check_one(self, item: QueueItem, now: datetime) -> Optional[str]:
        activity_id = item.activity_id
        activity = await self._fetch(activity_id)
        if activity is None:
            # 单次拉取失败不代表活动没了：接口超时、网络抖动都会返回 None。
            # 连续失败到阈值才判 dead，否则只跳过本轮。
            misses = self._missing.get(activity_id, 0) + 1
            self._missing[activity_id] = misses
            if misses >= self._missing_tolerance:
                self._missing.pop(activity_id, None)
                logger.warning(
                    f"补位监控 {activity_id}: 连续 {misses} 次拉不到活动，判定已消失"
                )
                await self._queue.update_state(
                    activity_id, DEAD, f"连续 {misses} 次不可见"
                )
            else:
                logger.info(
                    f"补位监控 {activity_id}: 本轮拉取失败"
                    f"（第 {misses}/{self._missing_tolerance} 次），下轮再试"
                )
            return None

        # 拉到了 → 连续失败计数清零
        self._missing.pop(activity_id, None)

        name = activity.name or activity_id

        # 已经报上了（可能是补位成功，也可能是用户自己报的）→ 静默收尾
        if activity.applied:
            await self._queue.update_state(activity_id, CONFIRMED)
            return None

        # 过了报名截止时间 → 停止监控，只提醒一次
        deadline = _apply_deadline(activity) or _hold_start(activity)
        if deadline is not None and now > deadline:
            await self._queue.update_state(activity_id, EXPIRED, "deadline")
            if await self._queue.mark_notified(activity_id, "expired"):
                return f"⌛《{name}》报名已截止，补位监控结束"
            return None

        # 还是满的 → 继续等，不做任何请求
        if is_full(activity):
            return None

        if item.mode == REMIND:
            text = f"🎯《{name}》出现空位，未自动报名；请到活动页确认。"
            if await self._notify(text) is not False:
                await self._queue.update_state(activity_id, CONFIRMED, "reminded")
            return None

        # 出现空位 → 尝试报名
        outcome = await self._service.attempt(activity)
        await self._queue.record_try(activity_id)

        if outcome.ok:
            await self._queue.update_state(activity_id, CONFIRMED, "enrolled")
            if self._on_success is not None:
                try:
                    await self._on_success(activity)
                    return None
                except Exception as e:
                    logger.warning(f"自动报名成功后的收尾失败: {e}")
            return f"🎉《{name}》出现空位，已自动报名成功"

        if outcome.is_full:
            # 刚好被别人抢走了，下轮继续
            return None

        if outcome.status is EnrollStatus.NETWORK_ERROR:
            # 请求可能已经被服务端受理，不能把未知结果当成未报名而连续重发。
            await self._queue.update_state(activity_id, DEAD, "result_unknown")
            return f"⚠️《{name}》自动报名结果未能确认，已停止自动尝试。请先核对官方报名记录。"

        if outcome.status is EnrollStatus.CONFLICT and outcome.conflict is not None:
            key = f"conflict:{outcome.conflict.activity_id}"
            if await self._queue.mark_notified(activity_id, key):
                return (
                    f"⚠️《{name}》出现空位，但与《{outcome.conflict.activity_name}》"
                    f"时间冲突，未自动报名"
                )
            return None

        if outcome.status is EnrollStatus.SCHEDULE_CONFLICT:
            if self._on_schedule_conflict is not None:
                if item.notice_key != "schedule" and await self._on_schedule_conflict(activity, outcome.detail):
                    await self._queue.mark_notified(activity_id, "schedule")
                return None
            if await self._queue.mark_notified(activity_id, "schedule"):
                return outcome.message
            return None

        # 其他失败（需签署 / 服务端拒绝）：同类只提醒一次，继续等
        key = f"error:{outcome.status.value}"
        if await self._queue.mark_notified(activity_id, key):
            return outcome.message
        return None


# ── 辅助 ──────────────────────────────────────────────────────────────


def _parse_time(raw: str | None) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _apply_deadline(activity: SecondClass) -> Optional[datetime]:
    try:
        period = activity.apply_time
    except (KeyError, TypeError):
        return None
    if period is None:
        return None
    return period.end or period.start


def _hold_start(activity: SecondClass) -> Optional[datetime]:
    try:
        period = activity.hold_time
    except (KeyError, TypeError):
        return None
    return period.start if period else None
