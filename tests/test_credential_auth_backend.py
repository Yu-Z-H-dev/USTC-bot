"""账密登录后端测试 — TGC 复用 / 分类重试 / 成功缓存 / 分锁。

mock pyustc.CASClient，不发起真实网络请求。
发布版（无 src/credential_auth 包）自动跳过。
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from src.credential_auth import CredentialAuthBackend
    from src.credential_auth import _classify_login_error
    CREDENTIAL_AUTH_AVAILABLE = True
except ImportError:
    CREDENTIAL_AUTH_AVAILABLE = False

from src.sessions import SessionAuthError


def _fake_cas():
    cas = MagicMock()
    cas.__aenter__ = AsyncMock(return_value=cas)
    cas.__aexit__ = AsyncMock(return_value=None)
    cas.save_token = MagicMock()
    cas.get_ticket = AsyncMock(return_value="ST-xxx")
    return cas


@unittest.skipUnless(CREDENTIAL_AUTH_AVAILABLE, "src/credential_auth 未打包")
class ClassifyLoginErrorTest(unittest.TestCase):
    def test_antibot_params(self):
        self.assertEqual(
            _classify_login_error(RuntimeError("Failed to get login parameters")),
            "antibot_params",
        )

    def test_invalid_credentials(self):
        self.assertEqual(
            _classify_login_error(RuntimeError("login-error-msg 用户名或密码错误")),
            "invalid_credentials",
        )

    def test_eams_sso(self):
        self.assertEqual(
            _classify_login_error(RuntimeError("Failed to get course table")),
            "eams_sso",
        )

    def test_network(self):
        self.assertEqual(_classify_login_error(TimeoutError("boom")), "cas_network")

    def test_unknown(self):
        self.assertEqual(_classify_login_error(RuntimeError("莫名其妙")), "unknown")


@unittest.skipUnless(CREDENTIAL_AUTH_AVAILABLE, "src/credential_auth 未打包")
class CredentialAuthBackendTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backend = CredentialAuthBackend(token_dir=Path(self._tmp.name))
        self.build_session = AsyncMock(return_value=object())

    def tearDown(self):
        self._tmp.cleanup()

    async def test_token_reuse_skips_password_login(self):
        """票据缓存命中 → 不调 login_by_pwd。"""
        token_file = self.backend._token_path("PB00000025")
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text('{"domain": "id.ustc.edu.cn", "tgc": "TGC-123"}')

        cas = _fake_cas()
        with patch(
            "src.credential_auth.CASClient.load_token",
            return_value=cas,
        ) as load_token, patch(
            "src.credential_auth.CASClient.login_by_pwd",
            side_effect=AssertionError("不应走账密登录"),
        ):
            r_cas, session = await self.backend.login_with_retry(
                "PB00000025", "secret", build_session=self.build_session)

        load_token.assert_called_once()
        self.assertIs(r_cas, cas)
        self.assertIs(session, self.build_session.return_value)
        self.build_session.assert_awaited_once_with(cas)
        await self.backend.close_cas(cas)

    async def test_invalid_credentials_fails_fast(self):
        """账密被拒 → 不重试，抛 SessionAuthError(invalid_credentials)。"""
        def _reject(*a, **k):
            raise RuntimeError("login-error-msg 用户名或密码错误")

        with patch(
            "src.credential_auth.CASClient.login_by_pwd",
            new_callable=MagicMock,
        ) as login_pwd, patch("asyncio.sleep") as sleep:
            login_pwd.return_value.__aenter__ = AsyncMock(side_effect=_reject)
            with self.assertRaises(SessionAuthError) as cm:
                await self.backend.login_with_retry(
                    "PB00000025", "wrong", build_session=self.build_session,
                    max_attempts=5)

        self.assertEqual(cm.exception.category, "invalid_credentials")
        self.assertEqual(login_pwd.call_count, 1)   # 只试一次
        self.build_session.assert_not_called()
        sleep.assert_not_called()

    async def test_antibot_retries_then_succeeds(self):
        """antiBot 临时拦截 → 重试后成功，并缓存票据。"""
        cas = _fake_cas()
        calls = 0

        async def _enter(self=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("Failed to get login parameters")
            return cas

        cb = AsyncMock()
        with patch(
            "src.credential_auth.CASClient.login_by_pwd",
            new_callable=MagicMock,
        ) as login_pwd, patch("asyncio.sleep") as sleep:
            login_pwd.return_value.__aenter__ = _enter
            r_cas, session = await self.backend.login_with_retry(
                "PB00000025", "secret", build_session=self.build_session,
                status_callback=cb, max_attempts=5, retry_delay=5)

        self.assertEqual(calls, 2)
        self.assertIs(r_cas, cas)
        cas.save_token.assert_called_once()          # 成功后缓存 TGC
        cb.assert_awaited_once()                     # 仅第一次失败时提示
        sleep.assert_awaited_once()
        await self.backend.close_cas(cas)

    async def test_retry_exhausted_raises(self):
        """重试耗尽 → SessionAuthError(antibot_params)。"""
        def _always_fail(*a, **k):
            raise RuntimeError("Failed to get login parameters")

        with patch(
            "src.credential_auth.CASClient.login_by_pwd",
            new_callable=MagicMock,
        ) as login_pwd, patch("asyncio.sleep"):
            login_pwd.return_value.__aenter__ = AsyncMock(side_effect=_always_fail)
            with self.assertRaises(SessionAuthError) as cm:
                await self.backend.login_with_retry(
                    "PB00000025", "secret", build_session=self.build_session,
                    max_attempts=3)

        self.assertEqual(cm.exception.category, "antibot_params")
        self.assertEqual(login_pwd.call_count, 3)

    async def test_eams_sso_retries_then_exhausts(self):
        """EAMS 换票/初始化失败属概率可恢复（eams_sso），重试到底后以 eams_sso 失败。"""
        cas = _fake_cas()
        failing_build = AsyncMock(side_effect=RuntimeError("Failed to get student id"))

        with patch(
            "src.credential_auth.CASClient.login_by_pwd",
            new_callable=MagicMock,
        ) as login_pwd, patch("asyncio.sleep"):
            login_pwd.return_value.__aenter__ = AsyncMock(return_value=cas)
            with self.assertRaises(SessionAuthError) as cm:
                await self.backend.login_with_retry(
                    "PB00000025", "secret", build_session=failing_build,
                    max_attempts=3)

        self.assertEqual(cm.exception.category, "eams_sso")
        self.assertEqual(login_pwd.call_count, 3)
        self.assertEqual(failing_build.await_count, 3)

    async def test_locks_are_per_username(self):
        lock_a = self.backend._lock_for("PB00000025")
        lock_a2 = self.backend._lock_for("PB00000025")
        lock_b = self.backend._lock_for("PB00000064")
        self.assertIs(lock_a, lock_a2)
        self.assertIsNot(lock_a, lock_b)

    async def test_expired_token_falls_back_and_removed(self):
        """票据复用失败（过期）→ 删除票据文件并回退账密。"""
        token_file = self.backend._token_path("PB00000025")
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text('{"domain": "id.ustc.edu.cn", "tgc": "TGC-expired"}')

        expired = _fake_cas()
        expired.__aenter__ = AsyncMock(side_effect=RuntimeError("Failed to login with the token"))
        fresh = _fake_cas()

        with patch(
            "src.credential_auth.CASClient.load_token", return_value=expired,
        ), patch(
            "src.credential_auth.CASClient.login_by_pwd",
            new_callable=MagicMock,
        ) as login_pwd:
            login_pwd.return_value.__aenter__ = AsyncMock(return_value=fresh)
            r_cas, _ = await self.backend.login_with_retry(
                "PB00000025", "secret", build_session=self.build_session,
                max_attempts=3)

        self.assertIs(r_cas, fresh)
        self.assertFalse(token_file.exists())        # 过期票据已删除
        await self.backend.close_cas(fresh)


if __name__ == "__main__":
    unittest.main()
