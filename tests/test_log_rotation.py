"""日志滚动与目录清理的回归测试。

背景：改造前用裸 FileHandler，单个 run 日志无上限（VM 上实测 57 MB），
而机器磁盘余量只有 1.3 GB。这里锁住三条契约：

1. 单文件超过 max_bytes 就滚动，备份数不超过 backup_count；
2. logs/ 目录按「份数」和「总量」双重上限淘汰最旧的文件；
3. 正在写的（最新的）文件永不删除，哪怕它单独就超过总量上限。
"""

from __future__ import annotations

import logging
import os
import tempfile
import unittest
from pathlib import Path

from src.utils.logger import _prune_old_logs, setup_logging


class LogRotationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self._tmp.name)
        root = logging.getLogger()
        self._saved_handlers = root.handlers[:]
        self._saved_level = root.level

    def tearDown(self) -> None:
        root = logging.getLogger()
        for handler in root.handlers[:]:
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001 — 清理阶段不应抛错
                pass
        for handler in self._saved_handlers:
            root.addHandler(handler)
        root.setLevel(self._saved_level)
        self._tmp.cleanup()

    # ── 1) 单文件滚动 ────────────────────────────────────────────────

    def test_rotates_when_exceeding_max_bytes(self) -> None:
        setup_logging(
            level="INFO", log_dir=self.log_dir, console=False,
            max_bytes=512, backup_count=2,
        )
        log = logging.getLogger("test.rotate")
        for i in range(200):
            log.info("x" * 60 + " %d", i)

        files = sorted(self.log_dir.glob("run_*.log*"))
        self.assertGreaterEqual(len(files), 2, "没有发生滚动")
        self.assertLessEqual(len(files), 3, "备份数超过 backup_count=2")
        self.assertTrue(
            any(p.name.endswith(".1") for p in files),
            f"缺少 .1 备份：{[p.name for p in files]}",
        )

    def test_single_log_file_stays_under_limit(self) -> None:
        """滚动后当前文件不应显著超过 max_bytes。"""
        limit = 2048
        setup_logging(
            level="INFO", log_dir=self.log_dir, console=False,
            max_bytes=limit, backup_count=1,
        )
        log = logging.getLogger("test.size")
        for i in range(400):
            log.info("y" * 80 + " %d", i)

        current = max(self.log_dir.glob("run_*.log"), key=lambda p: p.stat().st_mtime)
        # RotatingFileHandler 在单条记录写入后才判断，故允许一条记录的余量
        self.assertLess(current.stat().st_size, limit + 200)

    # ── 2) 目录淘汰 ──────────────────────────────────────────────────

    def test_prune_respects_file_cap(self) -> None:
        paths = []
        for i in range(6):
            p = self.log_dir / f"run_2026010{i}_000000.log"
            p.write_text("x" * 100, encoding="utf-8")
            os.utime(p, (i, i))  # 序号越大越新
            paths.append(p)

        _prune_old_logs(self.log_dir, max_files=3, max_total_bytes=10**9)

        remaining = sorted(p.name for p in self.log_dir.glob("run_*.log*"))
        self.assertEqual(len(remaining), 3)
        self.assertIn(paths[-1].name, remaining, "最新文件被误删")
        self.assertNotIn(paths[0].name, remaining, "最旧文件未被淘汰")

    def test_prune_respects_total_bytes(self) -> None:
        for i in range(5):
            p = self.log_dir / f"run_2026010{i}_000000.log"
            p.write_text("x" * 1000, encoding="utf-8")
            os.utime(p, (i, i))

        _prune_old_logs(self.log_dir, max_files=10, max_total_bytes=2500)

        remaining = list(self.log_dir.glob("run_*.log*"))
        # 每个 1000 字节，2500 上限 → 最多留 2 个
        self.assertLessEqual(len(remaining), 2)

    def test_never_deletes_active_file(self) -> None:
        newest = self.log_dir / "run_20260101_000000.log"
        newest.write_text("x" * 5000, encoding="utf-8")
        old = self.log_dir / "run_20251231_000000.log"
        old.write_text("x" * 10, encoding="utf-8")
        os.utime(old, (1, 1))
        os.utime(newest, (2, 2))

        # 总量上限比最新文件本身还小 —— 也不能删它
        _prune_old_logs(self.log_dir, max_files=10, max_total_bytes=100)

        self.assertTrue(newest.exists(), "正在写的日志文件被误删")
        self.assertFalse(old.exists(), "旧文件应被淘汰")

    def test_prune_also_matches_rotated_backups(self) -> None:
        """滚动产生的 .1/.2 也要纳入淘汰范围。"""
        p = self.log_dir / "run_20260101_000000.log.1"
        p.write_text("x" * 10, encoding="utf-8")
        os.utime(p, (1, 1))
        new = self.log_dir / "run_20260102_000000.log"
        new.write_text("x", encoding="utf-8")
        os.utime(new, (2, 2))

        _prune_old_logs(self.log_dir, max_files=1, max_total_bytes=10**9)

        self.assertFalse(p.exists(), ".1 备份没有被淘汰")
        self.assertTrue(new.exists())

    # ── 3) setup_logging 行为 ────────────────────────────────────────

    def test_console_can_be_disabled(self) -> None:
        setup_logging(level="INFO", log_dir=self.log_dir, console=False)
        handlers = logging.getLogger().handlers
        self.assertEqual(len(handlers), 1, "console=False 时不应挂控制台 handler")
        self.assertIsInstance(handlers[0], logging.FileHandler)

    def test_writes_to_created_log_file(self) -> None:
        setup_logging(level="INFO", log_dir=self.log_dir, console=False)
        logging.getLogger("test.write").info("hello-from-test")

        files = list(self.log_dir.glob("run_*.log"))
        self.assertEqual(len(files), 1)
        self.assertIn("hello-from-test", files[0].read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
