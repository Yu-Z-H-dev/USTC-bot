"""session_guard 测试 — 统一守卫的并发合并/重试/进度桥接。

mock 底层 src.session_refresher_http.refresh_sessions_http，
验证守卫自身协调（in-flight 合并、independent retry、only_eams pass-through）。
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import src.session_guard as guard


class _FakeRes:
    def __init__(self, ok=True):
        self.ok = ok
        self.eams = ok
        self.young = ok
        self.details = []


class RefreshGuardedTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        guard.reset_guard()

    async def test_concurrent_calls_merge_into_single_refresh(self):
        calls = 0

        async def fake_http(**kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return _FakeRes(True)

        with patch("src.session_refresher_http.refresh_sessions_http",
                new=fake_http):
            r1, r2 = await asyncio.gather(
                guard.refresh_sessions_guarded(reason="t1"),
                guard.refresh_sessions_guarded(reason="t2"),
            )
        self.assertEqual([r1, r2], [True, True])
        self.assertEqual(calls, 1)  # 只执行了一次真实刷新

    async def test_sequential_calls_each_refresh(self):
        calls = 0

        async def fake_http(**kwargs):
            nonlocal calls
            calls += 1
            return _FakeRes(True)

        with patch("src.session_refresher_http.refresh_sessions_http",
                new=fake_http):
            self.assertTrue(await guard.refresh_sessions_guarded(reason="a"))
            self.assertTrue(await guard.refresh_sessions_guarded(reason="b"))
        self.assertEqual(calls, 2)  # 两次独立触发 → 两次真实刷新

    async def test_retry_after_first_http_failure_succeeds(self):
        calls = 0

        async def fake_http(**kwargs):
            nonlocal calls
            calls += 1
            return _FakeRes(calls > 1)

        with (
            patch("src.session_refresher_http.refresh_sessions_http", new=fake_http),
            patch.object(guard.asyncio, "sleep", AsyncMock(return_value=None)),
        ):
            ok = await guard.refresh_sessions_guarded(reason="retry")
        self.assertTrue(ok)
        self.assertEqual(calls, 2)  # 第一次失败→退出重试 →第二次成功

    async def test_retries_exhaust_return_single_http(self):
        calls = 0

        async def fake_http(**kwargs):
            nonlocal calls
            calls += 1
            return _FakeRes(False)

        with (
            patch("src.session_refresher_http.refresh_sessions_http", new=fake_http),
            patch.object(guard.asyncio, "sleep", AsyncMock(return_value=None)),
        ):
            ok = await guard.refresh_sessions_guarded(reason="fail")
        self.assertFalse(ok)
        self.assertEqual(calls, 2)  # httplayers. RETRY_MAX=2

    async def test_only_eams_passed_through_args(self):
        captured = {}

        async def fake_http(**kwargs):
            captured.update(kwargs)
            return _FakeRes(True)

        with patch("src.session_refresher_http.refresh_sessions_http", new=fake_http):
            ok = await guard.refresh_sessions_guarded(only_eams=True, reason="x")
        self.assertTrue(ok)
        self.assertTrue(captured["refresh_eams"])
        self.assertFalse(captured["refresh_young"])

    async def test_progress_bridge_receives_messages(self):
        delivered = []

        async def fake_http(**kwargs):
            return _FakeRes(True)

        async def progress(msg):
            delivered.append(msg)

        with patch("src.session_refresher_http.refresh_sessions_http", new=fake_http):
            ok = await guard.refresh_sessions_guarded(progress=progress)

        self.assertTrue(delivered)
        self.assertTrue(any("完成" in m for m in delivered))
