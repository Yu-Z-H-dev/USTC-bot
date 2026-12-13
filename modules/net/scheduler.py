"""网络通每日巡检：到点判断是否需要续订，默认每天 00:05。"""
from __future__ import annotations

import asyncio
import datetime as dt

from src.utils.logger import get_logger

from .client import CAMPUS_TZ

logger = get_logger("module.net.scheduler")


def parse_time(value: str) -> tuple[int, int]:
    try:
        hour, minute = (int(part) for part in str(value).split(":"))
    except (TypeError, ValueError):
        return 0, 5
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return 0, 5
    return hour, minute


def next_run(now: dt.datetime, hhmm: str) -> dt.datetime:
    hour, minute = parse_time(hhmm)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += dt.timedelta(days=1)
    return target


class DailyRunner:
    """按本地时刻每天跑一次的回调；stop 后不再调度。"""

    def __init__(self, run, hhmm: str) -> None:
        self._run = run
        self.time_str = hhmm
        self._task: asyncio.Task | None = None
        self.next_at: dt.datetime | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> dt.datetime:
        self.next_at = next_run(dt.datetime.now(CAMPUS_TZ), self.time_str)
        self._task = asyncio.create_task(self._loop(), name="net-daily")
        return self.next_at

    def stop(self) -> bool:
        if not self.running:
            self._task = None
            return False
        self._task.cancel()
        self._task = None
        self.next_at = None
        return True

    async def _loop(self) -> None:
        while True:
            delay = (self.next_at - dt.datetime.now(CAMPUS_TZ)).total_seconds()
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                await self._run()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("网络通每日巡检异常", exc_info=True)
            self.next_at = next_run(dt.datetime.now(CAMPUS_TZ), self.time_str)
