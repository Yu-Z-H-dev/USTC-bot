"""session_keepalive 测试 — 周期性会话保鲜巡检的决策逻辑。

不依赖真实会话：FakeAuth 驱动 EAMS 探活，patch YOUNG_TOKEN_FILE 控制 young
新鲜度，patch 统一守卫验证"失效才刷、健康不刷"。
"""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import src.session_keepalive as keepalive_mod
from src.session_keepalive import SessionKeepalive


class _FakeAuth:
    def __init__(self, dead: bool = False):
        self._is_eams_dead = AsyncMock(return_value=dead)


class SessionKeepaliveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.guard = AsyncMock(return_value=True)
        self.guard_patch = patch(
            "src.session_guard.refresh_sessions_guarded", self.guard
        )
        self.guard_patch.start()
        self.addCleanup(self.guard_patch.stop)

    def _make(self, auth, **kw):
        return SessionKeepalive(
            auth,
            interval_minutes=kw.get("interval_minutes", 30),
            auto_refresh=kw.get("auto_refresh", True),
        )

    async def test_eams_dead_and_young_stale_triggers_refresh(self):
        auth = _FakeAuth(dead=True)
        kp = self._make(auth)
        # young 文件缺失 → 视为过期
        with patch.object(keepalive_mod, "YOUNG_TOKEN_FILE",
                          self.tmp_path / "young_token.json"):
            summary = await kp.patrol_once()

        # EAMS 失效 → 一次 only_eams 刷新；young 过期 → 一次全量刷新
        self.assertEqual(self.guard.await_count, 2)
        calls = [c.kwargs.get("only_eams") for c in self.guard.await_args_list]
        self.assertEqual(calls, [True, False])
        self.assertIn("EAMS:已续命", summary)
        self.assertIn("young:已刷新", summary)
        self.assertIsNotNone(kp._last_patrol)

    async def test_eams_healthy_and_young_fresh_no_refresh(self):
        auth = _FakeAuth(dead=False)
        kp = self._make(auth)
        young_file = self.tmp_path / "young_token.json"
        young_file.write_text('{"token": "t"}', encoding="utf-8")  # mtime 现在 → 新鲜
        with patch.object(keepalive_mod, "YOUNG_TOKEN_FILE", young_file):
            summary = await kp.patrol_once()

        self.guard.assert_not_awaited()
        self.assertIn("EAMS:健康", summary)
        self.assertIn("young:新鲜", summary)

    async def test_auto_refresh_off_only_probes(self):
        auth = _FakeAuth(dead=True)
        kp = self._make(auth, auto_refresh=False)
        summary = await kp.patrol_once()
        self.assertIn("关闭", summary)
        self.guard.assert_not_awaited()

    async def test_refresh_failure_recorded(self):
        auth = _FakeAuth(dead=True)
        self.guard.return_value = False
        kp = self._make(auth)
        with patch.object(keepalive_mod, "YOUNG_TOKEN_FILE",
                          self.tmp_path / "young_token.json"):
            summary = await kp.patrol_once()
        self.assertIn("EAMS:刷新失败", summary)

    async def test_only_last_result_pushed(self):
        """一次巡检只推一条：开始 / 完成两条播报丢弃，只留刷新结果。"""
        auth = _FakeAuth(dead=True)
        kp = self._make(auth)
        sent: list[str] = []
        kp._progress = AsyncMock(side_effect=sent.append)
        young_file = self.tmp_path / "young_token.json"
        young_file.write_text('{"token": "t"}', encoding="utf-8")  # 新鲜 → 只刷 EAMS

        async def fake_guard(**kw):
            await kw["progress"]("🔄 会话保鲜巡检 EAMS...")
            await kw["progress"]("✅ EAMS 会话已更新")
            await kw["progress"]("✅ 会话保鲜巡检 EAMS完成")
            return True

        self.guard.side_effect = fake_guard
        with patch.object(keepalive_mod, "YOUNG_TOKEN_FILE", young_file):
            await kp.patrol_once()

        self.assertEqual(sent, ["✅ EAMS 会话已更新"])

    async def test_failure_keeps_error_line(self):
        """失败时保留失败行（❌ 不行、✗ 也不行），同样只推一条。"""
        auth = _FakeAuth(dead=True)
        kp = self._make(auth)
        sent: list[str] = []
        kp._progress = AsyncMock(side_effect=sent.append)
        young_file = self.tmp_path / "young_token.json"
        young_file.write_text('{"token": "t"}', encoding="utf-8")

        async def fake_guard(**kw):
            await kw["progress"]("🔄 会话保鲜巡检 EAMS...")
            await kw["progress"]("✗ EAMS 换票失败")
            await kw["progress"]("❌ 会话保鲜巡检 EAMS失败（timeout）")
            return False

        self.guard.side_effect = fake_guard
        with patch.object(keepalive_mod, "YOUNG_TOKEN_FILE", young_file):
            await kp.patrol_once()

        self.assertEqual(sent, ["❌ 会话保鲜巡检 EAMS失败（timeout）"])

    async def test_no_push_when_all_fresh(self):
        """会话都新鲜、本轮没刷新 → 一条都不推。"""
        auth = _FakeAuth(dead=False)
        kp = self._make(auth)
        sent: list[str] = []
        kp._progress = AsyncMock(side_effect=sent.append)
        young_file = self.tmp_path / "young_token.json"
        young_file.write_text('{"token": "t"}', encoding="utf-8")

        with patch.object(keepalive_mod, "YOUNG_TOKEN_FILE", young_file):
            await kp.patrol_once()

        self.guard.assert_not_awaited()
        self.assertEqual(sent, [])

    async def test_interval_zero_does_not_start(self):
        auth = _FakeAuth(dead=True)
        kp = self._make(auth, interval_minutes=0)
        kp.start()
        self.assertIsNone(kp._task)
        self.assertIn("已关闭", kp.status())

    async def test_start_and_stop(self):
        auth = _FakeAuth(dead=True)
        kp = self._make(auth, interval_minutes=30)
        kp.start()
        self.assertIsNotNone(kp._task)
        self.assertIn("运行中", kp.status())
        await kp.stop()
        self.assertTrue(kp._task is None or kp._task.done())


if __name__ == "__main__":
    unittest.main()
