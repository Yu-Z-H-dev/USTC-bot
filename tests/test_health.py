"""运行时健康监控的测试：任务看门狗、异常告警、/health 报告。

背景：全仓几十处 `asyncio.create_task` 没有 done 回调，任务因异常退出时只在
进程回收时打一行 `Task exception was never retrieved`，功能静默停摆。这里锁住
看门狗的三条契约：

1. 托管的常驻任务会被登记，正常运行时可见；
2. 异常退出的任务会被记录成 error 并推送一次告警；
3. 正常结束的一次性任务不进报告（否则报告会被启动引导类任务刷屏）。
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from src.health import HealthMonitor, _fmt_duration


class HealthMonitorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.monitor = HealthMonitor()

    # ── 看门狗基本行为 ────────────────────────────────────────────────

    async def test_spawn_tracks_running_task(self) -> None:
        started = asyncio.Event()

        async def loop():
            started.set()
            await asyncio.Event().wait()

        task = self.monitor.spawn("常驻循环", loop())
        await asyncio.wait_for(started.wait(), timeout=2)

        snapshot = {item["name"]: item for item in self.monitor.snapshot()}
        self.assertIn("常驻循环", snapshot)
        self.assertTrue(snapshot["常驻循环"]["alive"])
        self.assertIsNone(snapshot["常驻循环"]["error"])

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)

        snapshot = {item["name"]: item for item in self.monitor.snapshot()}
        self.assertFalse(snapshot["常驻循环"]["alive"])
        self.assertTrue(snapshot["常驻循环"]["cancelled"])
        self.assertIsNone(snapshot["常驻循环"]["error"], "主动取消不算故障")

    async def test_crashed_task_records_error_and_notifies(self) -> None:
        received: list[str] = []

        async def notifier(text: str) -> None:
            received.append(text)

        self.monitor.set_notifier(notifier)

        async def boom():
            raise RuntimeError("连接被重置")

        task = self.monitor.spawn("会崩的任务", boom())
        with self.assertRaises(RuntimeError):
            await task
        await asyncio.sleep(0.05)  # 让告警任务跑完

        snapshot = {item["name"]: item for item in self.monitor.snapshot()}
        self.assertFalse(snapshot["会崩的任务"]["alive"])
        self.assertIn("RuntimeError", snapshot["会崩的任务"]["error"])
        self.assertIn("连接被重置", snapshot["会崩的任务"]["error"])

        self.assertEqual(len(received), 1, f"应推送一次告警，实际: {received}")
        self.assertIn("会崩的任务", received[0])
        self.assertIn("连接被重置", received[0])

    async def test_notifier_failure_does_not_propagate(self) -> None:
        async def broken_notifier(text: str) -> None:
            raise RuntimeError("飞书挂了")

        self.monitor.set_notifier(broken_notifier)

        async def boom():
            raise ValueError("x")

        task = self.monitor.spawn("任务", boom())
        with self.assertRaises(ValueError):
            await task
        # 告警失败只应打日志，不能把异常抛回事件循环
        await asyncio.sleep(0.05)

    # ── 报告内容 ──────────────────────────────────────────────────────

    async def test_report_lists_alive_and_failed_tasks_only(self) -> None:
        async def resident():
            await asyncio.Event().wait()

        async def quick():
            return "done"

        async def boom():
            raise RuntimeError("炸了")

        resident_task = self.monitor.spawn("常驻任务", resident())
        quick_task = self.monitor.spawn("一次性任务", quick())
        boom_task = self.monitor.spawn("崩溃任务", boom())

        with self.assertRaises(RuntimeError):
            await boom_task
        await quick_task
        await asyncio.sleep(0)

        report = self.monitor.build_report()

        self.assertIn("常驻任务", report)
        self.assertIn("崩溃任务", report)
        self.assertIn("炸了", report)
        self.assertNotIn("一次性任务", report, "正常结束的一次性任务不应出现在报告里")
        self.assertIn("1 个任务异常退出", report)

        resident_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await resident_task

    async def test_report_includes_provider_output(self) -> None:
        self.monitor.register_provider("第二课堂", lambda: "扫描中，已跑 3 轮")
        report = self.monitor.build_report()
        self.assertIn("【模块状态】", report)
        self.assertIn("第二课堂", report)
        self.assertIn("扫描中，已跑 3 轮", report)

    async def test_provider_returning_none_is_skipped(self) -> None:
        self.monitor.register_provider("未启用模块", lambda: None)
        self.assertNotIn("未启用模块", self.monitor.build_report())

    async def test_provider_exception_does_not_break_report(self) -> None:
        def broken():
            raise RuntimeError("状态取不到")

        self.monitor.register_provider("坏模块", broken)
        report = self.monitor.build_report()
        self.assertIn("坏模块", report)
        self.assertIn("状态获取失败", report)

    async def test_report_includes_storage_when_root_given(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = root / "data" / "secondclass"
            snap.mkdir(parents=True)
            (snap / "secondclass_1.db").write_bytes(b"x" * 2048)
            (snap / "preferences.db").write_bytes(b"y" * 1024)
            (root / "logs").mkdir()
            (root / "logs" / "run_1.log").write_bytes(b"z" * 1024)

            report = self.monitor.build_report(project_root=root)

        self.assertIn("【存储】", report)
        self.assertIn("活动快照 1 个", report)
        self.assertIn("偏好库", report)
        self.assertIn("日志", report)
        self.assertIn("磁盘", report)

    async def test_bot_connection_line(self) -> None:
        self.assertIn("已连接", self.monitor.build_report(bot_connected=True))
        self.assertIn("未连接", self.monitor.build_report(bot_connected=False))
        self.assertNotIn("飞书连接", self.monitor.build_report(bot_connected=None))


class HealthHandlerTest(unittest.IsolatedAsyncioTestCase):
    async def test_handler_returns_report_without_bot(self) -> None:
        from modules.base import HealthHandler
        from src.context import AppContext

        ctx = AppContext()  # 所有依赖为空：不应崩，只是少了连接状态
        text = await HealthHandler(ctx).handle([])

        self.assertIn("健康报告", text)
        self.assertIn("【后台任务】", text)


class DurationFormatTest(unittest.TestCase):
    def test_formats(self) -> None:
        self.assertEqual(_fmt_duration(0), "0秒")
        self.assertEqual(_fmt_duration(59), "59秒")
        self.assertEqual(_fmt_duration(60), "1分钟")
        self.assertEqual(_fmt_duration(3600), "1小时")
        self.assertEqual(_fmt_duration(3900), "1小时5分")


if __name__ == "__main__":
    unittest.main()
