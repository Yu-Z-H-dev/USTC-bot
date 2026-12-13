"""调度服务 — 基于 APScheduler 的中央定时任务管理器。"""

from datetime import datetime
from typing import Any, Callable, Coroutine, Optional

from apscheduler.job import Job
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from src.utils.logger import get_logger

logger = get_logger("scheduler")


class SchedulerService:
    """中央调度服务。

    所有模块的定时任务统一注册到此服务管理，避免各自用 asyncio.create_task。
    基于 APScheduler AsyncIOScheduler，完美融入 asyncio 事件循环。
    """

    def __init__(self):
        self._scheduler = AsyncIOScheduler()
        self._started = False

    @property
    def started(self) -> bool:
        return self._started

    def start(self) -> None:
        if self._started:
            return
        self._scheduler.start()
        self._started = True
        logger.info("调度服务已启动")

    def shutdown(self) -> None:
        if not self._started:
            return
        self._scheduler.shutdown(wait=False)
        self._started = False
        logger.info("调度服务已停止")

    def add_interval_job(
        self,
        func: Callable[..., Coroutine[Any, Any, Any]],
        *,
        job_id: str,
        days: int = 0,
        hours: int = 0,
        minutes: int = 0,
        start_at: Optional[datetime] = None,
        replace_existing: bool = True,
        **kwargs,
    ) -> Job:
        """添加一个间隔触发的定时任务。

        Args:
            func: 异步回调函数。
            job_id: 任务唯一 ID，用于后续查询/移除。
            days/hours/minutes: 间隔时间。
            start_at: 首次执行时间（默认立即执行）。
            replace_existing: 若同名 job 已存在是否替换。
        """
        trigger = IntervalTrigger(
            days=days,
            hours=hours,
            minutes=minutes,
            start_date=start_at,
        )
        job = self._scheduler.add_job(
            func,
            trigger=trigger,
            id=job_id,
            replace_existing=replace_existing,
            **kwargs,
        )
        next_str = (
            f"{job.next_run_time:%Y-%m-%d %H:%M}" if job.next_run_time else "立即"
        )
        logger.info(
            f"定时任务已添加: {job_id}, 首次={next_str}, 间隔={days}天{hours}小时{minutes}分"
        )
        return job

    def remove_job(self, job_id: str) -> bool:
        """移除一个定时任务。返回是否成功。"""
        try:
            self._scheduler.remove_job(job_id)
            logger.info(f"定时任务已移除: {job_id}")
            return True
        except Exception:
            return False

    def get_job(self, job_id: str) -> Optional[Job]:
        """查询一个定时任务。"""
        return self._scheduler.get_job(job_id)

    def job_exists(self, job_id: str) -> bool:
        """任务是否存在。"""
        return self._scheduler.get_job(job_id) is not None
