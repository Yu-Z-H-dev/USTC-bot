"""session_refresher_http 测试 — 会话刷新器。

覆盖：credential 缺失 / CAS 登录失败 / 全量 happy path / 单项编排异常。全称 mock：绝不连真实网络。
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import src.session_refresher_http as http_mod


class RefreshSessionsHttpTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self._patchers = [patch.object(http_mod, "CONFIG_DIR", self.tmp_path)]
        for p in self._patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patchers])

    async def test_missing_credentials_fails(self):
        with patch.object(http_mod, "_read_credentials",
                          side_effect=RuntimeError("config.yaml 缺少 ustc.username")):
            res = await http_mod.refresh_sessions_http()
        self.assertFalse(res.ok)
        self.assertIn("credentials", res.error or "")

    async def test_cas_login_failure_fails(self):
        with (
            patch.object(http_mod, "_read_credentials", return_value=("U", "P")),
            patch.object(http_mod, "_build_cas",
                        AsyncMock(side_effect=RuntimeError("CAS 账密登录失败（重试 3 次）"))),
        ):
            res = await http_mod.refresh_sessions_http()
        self.assertFalse(res.ok)
        self.assertIn("cas login", res.error or "")

    async def test_happy_path_both_exported(self):
        fake_cas = AsyncMock(name="cas_ctx")
        fake_cas.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(http_mod, "_read_credentials", return_value=("U", "P")),
            patch.object(http_mod, "_build_cas", AsyncMock(return_value=fake_cas)),
            patch.object(http_mod, "_refresh_eams_http", AsyncMock(return_value=True)),
            patch.object(http_mod, "_refresh_young_http", AsyncMock(return_value=True)),
        ):
            res = await http_mod.refresh_sessions_http()
        self.assertTrue(res.ok)
        self.assertTrue(res.eams)
        self.assertTrue(res.young)

    async def test_only_eams_skips_young(self):
        fake_cas = AsyncMock(name="cas_ctx_2")
        fake_cas.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(http_mod, "_read_credentials", return_value=("U", "P")),
            patch.object(http_mod, "_build_cas", AsyncMock(return_value=fake_cas)),
            patch.object(http_mod, "_refresh_eams_http", AsyncMock(return_value=True)),
            patch.object(http_mod, "_refresh_young_http",
                         AsyncMock(return_value=True)) as young_mock,
        ):
            res = await http_mod.refresh_sessions_http(refresh_young=False)
        self.assertTrue(res.ok)
        self.assertFalse(res.young)
        young_mock.assert_not_awaited()

    async def test_exception_in_eams_marks_failure_but_young_still_attempted(self):
        fake_cas = AsyncMock(name="cas_ctx_3")
        fake_cas.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(http_mod, "_read_credentials", return_value=("U", "P")),
            patch.object(http_mod, "_build_cas", AsyncMock(return_value=fake_cas)),
            patch.object(http_mod, "_refresh_eams_http",
                         AsyncMock(side_effect=RuntimeError("boom"))),
            patch.object(http_mod, "_refresh_young_http", AsyncMock(return_value=True)),
        ):
            res = await http_mod.refresh_sessions_http()
        self.assertFalse(res.ok)
        self.assertTrue(res.young)
        self.assertIn("EAMS-异常", ";".join(res.details))
