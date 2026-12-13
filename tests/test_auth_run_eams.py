"""
AuthService.run_eams / create_eams 测试 — 查询期会话失效检测 + 自愈重试。

不依赖真实 EAMS 网络：可编程假 EAMSClient（create）
mock _ensure_cas / _is_eams_dead / _refresh_eams_session 验证守卫决策。
"""
import tempfile
import time
import unittest
from pathlib import Path

import httpx
from unittest.mock import AsyncMock, MagicMock, patch

from src.auth import AuthService, _CachedEAMSClient


class _FakeEAMSFailures:
    failures = 0
    message = "Failed to get student id"

    @classmethod
    def reset(cls):
        cls.failures = 0
        cls.message = "Failed to get student id"


class _FakeEAMSInstance:
    def __init__(self):
        self.gm = MagicMock()
        self.exited = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.exited = True

    def get_grade_manager(self):
        return self.gm


class _FakeEAMSClass:
    created = 0

    @classmethod
    def reset(cls):
        cls.created = 0

    @classmethod
    async def create(cls, cas, client_count=1, user_agent=None):
        cls.created += 1
        if _FakeEAMSFailures.failures > 0:
            _FakeEAMSFailures.failures -= 1
            raise RuntimeError(_FakeEAMSFailures.message)
        return _FakeEAMSInstance()



class _DeadSig(object):
    @staticmethod
    def __call__(exc):
        return (
            isinstance(exc, httpx.TimeoutException)
            or isinstance(exc, httpx.TransportError)
            or 'Failed to get course table' in str(exc)
            or 'Failed to get student id' in str(exc)
            or 'Failed to get ticket' in str(exc)
        )


class RunEamsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _FakeEAMSFailures.reset()
        _FakeEAMSClass.reset()
        self.auth = AuthService('PB00000064', 'pw')
        # 预置缓存会话（TTL 内），让 run_eams 直接执行 fn
        f = _FakeEAMSInstance()
        self.auth._cached_eams = f
        self.auth._cached_eams_expires = time.monotonic() + 600
        self.auth._ensure_cas = AsyncMock(return_value=MagicMock())
        self.patchers = [
            patch('src.auth.EAMSClient', _FakeEAMSClass),
            patch('src.auth._eams_dead_signature', _DeadSig()),
        ]
        for p in self.patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patchers])

    async def test_query_success_no_refresh(self):
        async def fn(eams):
            return 'OK'

        self.auth._refresh_eams_session = AsyncMock(return_value=True)
        self.auth._is_eams_dead = AsyncMock(return_value=True)

        result = await self.auth.run_eams(fn)
        self.assertEqual(result, 'OK')
        self.auth._refresh_eams_session.assert_not_awaited()
        self.auth._is_eams_dead.assert_not_awaited()

    async def test_query_dead_session_refresh_and_retry(self):
        calls = {'n': 0}

        async def fn(eams):
            calls['n'] += 1
            if calls['n'] == 1:
                raise RuntimeError('boom')
            return 'RETRIED-OK'

        self.auth._is_eams_dead = AsyncMock(return_value=True)
        self.auth._refresh_eams_session = AsyncMock(return_value=True)

        result = await self.auth.run_eams(fn)
        self.assertEqual(calls['n'], 2)
        self.assertEqual(result, 'RETRIED-OK')
        self.auth._refresh_eams_session.assert_awaited_once()
        self.auth._is_eams_dead.assert_awaited_once()

    async def test_query_failure_with_alive_probe_reraises(self):
        async def fn(eams):
            raise RuntimeError('boom')

        self.auth._is_eams_dead = AsyncMock(return_value=False)
        self.auth._refresh_eams_session = AsyncMock(return_value=True)

        with self.assertRaisesRegex(RuntimeError, 'boom'):
            await self.auth.run_eams(fn)
        self.auth._refresh_eams_session.assert_not_awaited()

    async def test_query_dead_but_refresh_fails_raises_actionable(self):
        async def fn(eams):
            raise RuntimeError('boom')

        self.auth._is_eams_dead = AsyncMock(return_value=True)
        self.auth._refresh_eams_session = AsyncMock(return_value=False)

        with self.assertRaisesRegex(RuntimeError, '自动刷新失败'):
            await self.auth.run_eams(fn)

    async def test_create_time_dead_then_force_cas_retry(self):
        # 首次 create 失败（Failed to get student id=死签名）→ force_cas 重建成功后进入缓存
        _FakeEAMSFailures.failures = 1
        # 本组用例验证构建期重试：先把预置缓存清空，让 create_eams 真正走构建
        self.auth._cached_eams = None
        self.auth._cached_eams_expires = 0
        wrapped = await self.auth.create_eams()
        self.assertIsInstance(wrapped, _CachedEAMSClient)
        self.assertIsNotNone(self.auth._cached_eams)
        self.assertEqual(_FakeEAMSClass.created, 2)  # 失败一次 + 再试一次
        # force 重试意味着重建了 CAS
        self.auth._ensure_cas.assert_awaited()

    async def test_create_time_timeout_then_force_cas_retry(self):
        self.auth._cached_eams = None
        self.auth._cached_eams_expires = 0
        original_create = _FakeEAMSClass.create
        calls = 0

        async def timeout_once(cas, client_count=1, user_agent=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ReadTimeout("EAMS gateway timeout")
            return await original_create(cas, client_count, user_agent)

        with patch.object(_FakeEAMSClass, "create", timeout_once):
            wrapped = await self.auth.create_eams()
        self.assertIsInstance(wrapped, _CachedEAMSClient)
        self.assertEqual(calls, 2)
        self.auth._ensure_cas.assert_awaited()

    async def test_create_time_dead_twice_raises(self):
        _FakeEAMSFailures.failures = 2
        self.auth._cached_eams = None
        self.auth._cached_eams_expires = 0
        with self.assertRaisesRegex(RuntimeError, 'Failed to get student id'):
            await self.auth.create_eams()

    async def test_cache_reused_within_ttl(self):
        await self.auth.create_eams()
        first = self.auth._cached_eams
        wrapped = await self.auth.create_eams()
        self.assertIs(wrapped._eams, first)


class TicketFailureRecoveryTest(unittest.IsolatedAsyncioTestCase):
    """CAS 的 TGC 过期时 `get_ticket` 抛 "Failed to get ticket"。

    2026-11-08 的真实故障：这条错误不在 `_eams_dead_signature` 里，于是
    `_build_eams` 不重建 CAS 直接上抛 —— /get_grade 报"教务系统暂时不可用"，
    而 keepalive 同时还在打 "EAMS:健康"，完全看不到问题。
    """

    def setUp(self):
        _FakeEAMSFailures.reset()
        _FakeEAMSClass.reset()
        self.auth = AuthService('PB00000064', 'pw')
        self.auth._ensure_cas = AsyncMock(return_value=MagicMock())
        self.auth._notify_progress = AsyncMock()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tgc = Path(self._tmpdir.name) / "master.json"
        self.tgc.write_text('{"tgc": "stale"}', encoding="utf-8")
        self.patchers = [
            patch('src.auth.EAMSClient', _FakeEAMSClass),
            patch('src.auth._TGC_FILE', self.tgc),
        ]
        for p in self.patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patchers])

    # ── 判定函数本身 ──────────────────────────────────────

    def test_ticket_error_counts_as_cas_rejected(self):
        from src.auth import _cas_rejected

        self.assertTrue(_cas_rejected(RuntimeError("Failed to get ticket")))
        self.assertTrue(_cas_rejected(RuntimeError("Failed to login with the token")))
        # 网络抖动不是 CAS 拒绝，不该丢票
        self.assertFalse(_cas_rejected(httpx.ReadTimeout("timeout")))
        self.assertFalse(_cas_rejected(RuntimeError("Failed to get course table")))

    def test_ticket_error_is_eams_dead(self):
        from src.auth import _eams_dead_signature

        self.assertTrue(_eams_dead_signature(RuntimeError("Failed to get ticket")))

    # ── 构建期自愈 ────────────────────────────────────────

    async def test_ticket_failure_drops_tgc_and_retries(self):
        """CAS 拒绝 → 删掉失效 TGC → 用账密重建 → 成功。"""
        _FakeEAMSFailures.failures = 1
        _FakeEAMSFailures.message = "Failed to get ticket"

        wrapped = await self.auth.create_eams()

        self.assertIsInstance(wrapped, _CachedEAMSClient)
        self.assertEqual(_FakeEAMSClass.created, 2, "失败一次 + 重建一次")
        self.assertFalse(self.tgc.exists(), "失效的 TGC 必须被删掉，否则重建还会用它")
        # 第二次必须带 force
        self.assertEqual(
            self.auth._ensure_cas.await_args_list[-1].kwargs.get('force'), True
        )

    async def test_network_error_keeps_tgc(self):
        """网络抖一下不该丢掉还能用的票。"""
        _FakeEAMSFailures.failures = 1
        _FakeEAMSFailures.message = "Failed to get student id"

        await self.auth.create_eams()

        self.assertTrue(self.tgc.exists(), "非 CAS 拒绝的失败不应删票")

    async def test_ticket_failure_twice_raises(self):
        _FakeEAMSFailures.failures = 2
        _FakeEAMSFailures.message = "Failed to get ticket"

        with self.assertRaisesRegex(RuntimeError, 'Failed to get ticket'):
            await self.auth.create_eams()


if __name__ == '__main__':
    unittest.main()
