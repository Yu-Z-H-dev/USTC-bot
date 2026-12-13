"""运行时健康监控：后台任务看门狗 + `/health` 自检报告。

为什么需要它
------------
全仓有几十处 `asyncio.create_task`，绝大多数没有 done 回调。任务一旦因异常退出，
Python 只在垃圾回收时打一行 `Task exception was never retrieved`，功能就静默停了 ——
用户只会觉得「最近怎么没推送」。第二课堂扫描、场馆提醒、会话巡检长期处于这种状态，
2026-11-01 排查线上问题时还发现过 68 条无人处理的取消日志。

用法
----
    from src.health import health

    # 常驻循环统一托管（替代 asyncio.create_task）
    self._task = health.spawn("第二课堂扫描", self._run_loop())

    # 模块自报状态（会出现在 /health 的「模块状态」段）
    health.register_provider("第二课堂", lambda: scanner.get_status() if scanner else None)

    # 崩溃时推飞书（main.py 在 bot 连上后设置）
    health.set_notifier(bot.send_text)

设计取舍
--------
只托管「值得一直活着」的循环与启动引导，不接那些一次性的发送/查询任务：
后者失败有各自的调用点兜底，接进来只会让报告变吵。
正常结束的一次性任务不会出现在报告里，只有「还活着」和「异常退出」才展示。
"""

from __future__ import annotations

import asyncio
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from src.utils.logger import get_logger

logger = get_logger("health")


def _fmt_duration(seconds: float) -> str:
    """把秒数格式化成中文可读时长。"""
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}秒"
    if seconds < 3600:
        return f"{seconds // 60}分钟"
    hours, rest = divmod(seconds, 3600)
    return f"{hours}小时{rest // 60}分" if rest >= 60 else f"{hours}小时"


@dataclass
class TaskRecord:
    """一个被托管的后台任务。"""

    name: str
    task: Optional[asyncio.Task] = None
    started_at: datetime = field(default_factory=datetime.now)
    ended_at: Optional[datetime] = None
    error: Optional[str] = None
    cancelled: bool = False

    @property
    def alive(self) -> bool:
        return self.task is not None and not self.task.done()

    @property
    def duration(self) -> float:
        end = self.ended_at or datetime.now()
        return max(0.0, (end - self.started_at).total_seconds())


class HealthMonitor:
    """托管后台任务，并在任务异常退出时告警。"""

    def __init__(self) -> None:
        self._tasks: dict[str, TaskRecord] = {}
        self._providers: dict[str, Callable[[], Any]] = {}
        self._notifier: Optional[Callable[[str], Any]] = None
        self.started_at: datetime = datetime.now()

    # ── 看门狗 ────────────────────────────────────────────────────────

    def spawn(self, name: str, coro: Any, *, alert: bool = True) -> asyncio.Task:
        """托管一个后台任务。

        与 `asyncio.create_task` 等价，但任务异常退出时会记 ERROR 并按需推送飞书，
        而不是等到进程回收时才被 Python 默默丢弃。
        """
        task = asyncio.create_task(coro)
        record = TaskRecord(name=name, task=task)
        self._tasks[name] = record
        task.add_done_callback(lambda t: self._on_done(record, t, alert))
        return task

    def _on_done(self, record: TaskRecord, task: asyncio.Task, alert: bool) -> None:
        record.ended_at = datetime.now()

        if task.cancelled():
            record.cancelled = True
            logger.info(f"后台任务已取消: {record.name}")
            return

        exc = task.exception()
        if exc is None:
            logger.info(
                f"后台任务正常结束: {record.name}（运行 {_fmt_duration(record.duration)}）"
            )
            return

        record.error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        logger.error(
            f"后台任务异常退出: {record.name} — {record.error}", exc_info=exc
        )
        if alert:
            self._notify(
                f"🚨 后台任务异常退出\n"
                f"「{record.name}」已停止：{record.error}\n"
                f"相关功能不会自己恢复，发 /health 查看整体状态"
            )

    # ── 告警推送 ──────────────────────────────────────────────────────

    def set_notifier(self, notifier: Callable[[str], Any]) -> None:
        """设置告警投递函数（通常是 bot.send_text）。"""
        self._notifier = notifier

    def _notify(self, text: str) -> None:
        if self._notifier is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._deliver(text))

    async def _deliver(self, text: str) -> None:
        try:
            await self._notifier(text)
        except Exception as e:  # noqa: BLE001 — 告警失败不应影响主流程
            logger.warning(f"健康告警推送失败: {e}")

    # ── 状态提供者 ────────────────────────────────────────────────────

    def register_provider(self, name: str, fn: Callable[[], Any]) -> None:
        """注册一个同步的状态提供者，返回值会出现在 /health 里。"""
        self._providers[name] = fn

    def _provider_lines(self) -> list[str]:
        lines: list[str] = []
        for name, fn in self._providers.items():
            try:
                value = fn()
            except Exception as e:  # noqa: BLE001 — 单个模块异常不影响整体报告
                lines.append(f"  【{name}】状态获取失败: {e}")
                continue
            if value is None:
                continue
            text = str(value).strip()
            if not text:
                continue
            lines.append(f"  【{name}】")
            lines.extend(f"    {ln}" for ln in text.splitlines())
        return lines

    # ── 报告 ──────────────────────────────────────────────────────────

    def snapshot(self) -> list[dict]:
        """结构化快照（测试与调试用）。"""
        return [
            {
                "name": r.name,
                "alive": r.alive,
                "started_at": r.started_at,
                "ended_at": r.ended_at,
                "error": r.error,
                "cancelled": r.cancelled,
                "duration": r.duration,
            }
            for r in self._tasks.values()
        ]

    def _task_lines(self) -> list[str]:
        lines: list[str] = []
        for record in self._tasks.values():
            if record.alive:
                lines.append(
                    f"  ✅ {record.name}：运行中（{_fmt_duration(record.duration)}）"
                )
            elif record.error:
                stamp = f"{record.ended_at:%m-%d %H:%M}" if record.ended_at else "?"
                lines.append(f"  ❌ {record.name}：{stamp} 异常退出 — {record.error}")
            # 主动取消与正常结束的一次性任务不展示，避免报告噪音
        return lines or ["  （没有需要关注的任务）"]

    def build_report(
        self,
        project_root: Optional[Path] = None,
        bot_connected: Optional[bool] = None,
    ) -> str:
        """生成给人看的纯文本报告。"""
        uptime = (datetime.now() - self.started_at).total_seconds()
        lines = [
            "🩺 USTC_bot 健康报告",
            "",
            f"运行 {_fmt_duration(uptime)}（启动于 {self.started_at:%m-%d %H:%M}）",
        ]

        head = f"PID {os.getpid()}"
        rss = _read_rss_mb()
        if rss:
            head += f"  内存 {rss:.0f} MB"
        lines.append(head)
        if bot_connected is not None:
            lines.append("飞书连接：" + ("已连接 ✅" if bot_connected else "未连接 ❌"))

        lines += ["", "【后台任务】"]
        lines += self._task_lines()

        provider_lines = self._provider_lines()
        if provider_lines:
            lines += ["", "【模块状态】"]
            lines += provider_lines

        storage = _storage_lines(project_root)
        if storage:
            lines += ["", "【存储】"]
            lines += storage

        failed = [r for r in self._tasks.values() if r.error]
        if failed:
            lines += ["", f"⚠️ {len(failed)} 个任务异常退出，相关功能已停止"]

        return "\n".join(lines)


def _read_rss_mb() -> Optional[float]:
    """当前进程常驻内存（MB）；非 Linux 或读取失败时返回 None。"""
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _fmt_bytes(n: int) -> str:
    """字节数转可读体积（小的用 KB，大的用 MB）。"""
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def _storage_lines(project_root: Optional[Path]) -> list[str]:
    if project_root is None:
        return []
    root = Path(project_root)
    lines: list[str] = []

    try:
        snap_dir = root / "data" / "secondclass"
        if snap_dir.is_dir():
            # 只数活动快照；preferences.db 是同目录下的偏好库，不算快照
            dbs = list(snap_dir.glob("secondclass_*.db"))
            total = sum(p.stat().st_size for p in dbs)
            lines.append(f"  活动快照 {len(dbs)} 个 / {_fmt_bytes(total)}")
            pref = snap_dir / "preferences.db"
            if pref.exists():
                lines.append(f"  偏好库 {_fmt_bytes(pref.stat().st_size)}")
    except OSError:
        pass

    try:
        log_dir = root / "logs"
        if log_dir.is_dir():
            total = sum(p.stat().st_size for p in log_dir.glob("*.log*"))
            lines.append(f"  日志 {_fmt_bytes(total)}")
    except OSError:
        pass

    try:
        usage = shutil.disk_usage(root)
        used_pct = usage.used / usage.total * 100 if usage.total else 0
        lines.append(
            f"  磁盘 {usage.free / 1024 / 1024 / 1024:.1f} GB 可用（{used_pct:.0f}% 已用）"
        )
    except OSError:
        pass

    return lines


# 进程级单例：模块之间共享同一份任务登记表
health = HealthMonitor()
