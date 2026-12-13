"""成绩变动监控调度器 — 后台定期检测成绩变更。"""

import asyncio
from datetime import datetime
from typing import Callable, Coroutine

from src.health import health
from src.utils.logger import get_logger

logger = get_logger("module.grade.monitor.scheduler")

DEFAULT_INTERVAL_HOURS = 0.5


class GradeMonitorScheduler:
    """成绩监控调度器，管理后台定时检测任务。"""

    def __init__(self, check_fn: Callable[[], Coroutine]):
        self._check_fn = check_fn
        self._task: asyncio.Task | None = None
        self._interval_hours: float = DEFAULT_INTERVAL_HOURS
        self._run_count: int = 0
        self._change_count: int = 0
        self._last_run_time: datetime | None = None
        self._last_message: str = ""

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def interval_hours(self) -> float:
        return self._interval_hours

    def start(self, interval_hours: float = DEFAULT_INTERVAL_HOURS) -> str:
        """启动监控。"""
        if self.is_running:
            self._task.cancel()
            self._task = None

        self._interval_hours = max(0.5, interval_hours)
        self._run_count = 0
        self._change_count = 0
        self._task = health.spawn("成绩监控", self._run_loop())
        logger.info(
            f"成绩监控已启动: 间隔 {self._interval_hours} 小时"
        )
        return (
            f"📊 成绩监控已启动\n"
            f"间隔: 每 {self._interval_hours} 小时检测一次\n"
            f"检测对象: 最新学期成绩\n"
            f"仅在成绩有变化时通知"
        )

    def stop(self) -> str:
        """停止监控。"""
        if not self.is_running:
            return "成绩监控未在运行"

        self._task.cancel()
        self._task = None
        logger.info(f"成绩监控已停止（共检测 {self._run_count} 次，{self._change_count} 次变化）")
        return (
            f"📊 成绩监控已停止\n"
            f"共检测: {self._run_count} 次\n"
            f"发现变化: {self._change_count} 次"
        )

    def get_status(self) -> str:
        if not self.is_running:
            return "📊 成绩监控: 未启动"

        lines = ["📊 成绩监控: 运行中"]
        lines.append(f"  检测间隔: 每 {self._interval_hours} 小时")
        lines.append(f"  已检测: {self._run_count} 次")
        lines.append(f"  发现变化: {self._change_count} 次")
        if self._last_run_time:
            lines.append(f"  上次检测: {self._last_run_time:%H:%M}")
        if self._last_message:
            lines.append(f"  上次结果: {self._last_message}")
        return "\n".join(lines)

    async def _run_loop(self) -> None:
        """调度主循环。启动后立即执行第一次，之后按间隔执行。"""
        # 启动后立即执行第一次
        await self._run_check()

        while True:
            await asyncio.sleep(self._interval_hours * 3600)
            await self._run_check()

    async def _run_check(self) -> None:
        self._run_count += 1
        logger.info(f"第 {self._run_count} 次成绩检测开始...")

        try:
            message = await self._check_fn()
            self._last_run_time = datetime.now()

            if message:
                self._change_count += 1
                self._last_message = f"✅ 检测到变化（第 {self._change_count} 次）"
                logger.info(f"✅ 第 {self._run_count} 次检测: 成绩有变化")
                # message 由外面的回调负责发送
            else:
                self._last_message = "✅ 无变化"
                logger.info(f"第 {self._run_count} 次检测: 无变化")

        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._last_message = f"❌ 检测失败: {str(e)[:50]}"
            logger.error(f"第 {self._run_count} 次检测异常: {e}")

    @property
    def last_message(self) -> str:
        return self._last_message

    @property
    def last_run_time(self) -> datetime | None:
        return self._last_run_time
