"""sport token 自动重获链路测试。

验证 modules/venue_booking/token_refresher.py 的对外行为契约：
  - refresh_sport_token(username, save) → {token, open_id, saved_at}，成功时落盘
  - refresh_sport_token_by_password(username, password) → {token, open_id}
  - 失败路径 → 抛 RuntimeError 并带可识别信息

测试边界切在外部依赖：账密→ticket（src.sessions 门面，此处替换
refresher._exchange_sport_ticket）、项目内置 sport_api 的 USTCSportClient（换 token）、
以及文件系统（临时目录真实读写）。被测模块自己的内部辅助
（_new_sport_client / _token_cache_path 等）真实运行。
"""

import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

refresher = importlib.import_module("modules.venue_booking.token_refresher")

class _FakeSportClient:
    """真实外部依赖 USTCSportClient 的替身。"""

    def __init__(self, login_cas_payload=None, login_join_payload=None, login_cas_exc=None):
        self.open_id = ""
        self._login_cas_payload = login_cas_payload or {}
        self._login_join_payload = login_join_payload or {}
        self._login_cas_exc = login_cas_exc
        self.login_cas_calls = 0
        self.login_join_calls = 0

    def login_cas(self, ticket, wl="", scene=""):
        self.login_cas_calls += 1
        if self._login_cas_exc:
            raise self._login_cas_exc
        return self._login_cas_payload

    def login_join(self, cas_info, basic_info, cas_player, bind_token=""):
        self.login_join_calls += 1
        self.last_bind_token = bind_token
        return self._login_join_payload


def _success_login_cas_payload() -> dict:
    return {"code": 0, "data": {
        "token": "tok-123",
        "cas_player": {"open_id": "oid-abc", "avatar": "x"},
        "cas_info": {"email": "a@b.com"},
    }}


def _needs_join_payload() -> dict:
    return {"code": 0, "data": {
        "token": "",
        "cas_player": {"open_id": "oid-abc", "avatar": "x", "mobile": "138"},
        "cas_info": {"email": "a@b.com", "bind_token": "bind-xyz",
                     "gid": "G1", "salary_no": "S1"},
    }}


class _FakeClientFactory:
    def __init__(self, instance: _FakeSportClient):
        self._instance = instance

    def __call__(self, *args, **kwargs):
        return self._instance


def _patch_external_dependencies(client: _FakeSportClient):
    """mock 外部依赖：账密→ticket 换票（门面） + sport client。"""
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        from modules.venue_booking.sport_api.core import client as sport_client
        from modules.venue_booking.sport_api.core import auth as sport_auth  # noqa: F401

        with (
            patch.object(
                refresher, "_exchange_sport_ticket",
                AsyncMock(return_value="ST-TICKET"),
            ),
            patch.object(
                refresher, "_load_default_password",
                return_value="pwd-123",
            ),
            patch.object(sport_client, "USTCSportClient", _FakeClientFactory(client)),
        ):
            yield

    return _ctx()


class RefreshSportTokenSuccessTest(unittest.IsolatedAsyncioTestCase):
    async def test_exchanges_token_without_join(self):
        """login_cas 直接返回 token → 不调用 login_join，结果含 token/open_id 并落盘。"""
        client = _FakeSportClient(login_cas_payload=_success_login_cas_payload())
        with tempfile.TemporaryDirectory() as td:
            with _patch_external_dependencies(client):
                result = await refresher.refresh_sport_token(
                    username="PB00000064", save=True)

        self.assertEqual(result["token"], "tok-123")
        self.assertEqual(result["open_id"], "oid-abc")
        self.assertIn("saved_at", result)
        self.assertEqual(client.login_join_calls, 0)
        written_path = Path(refresher.CONFIG_DIR) / "venue" / "venue_token_PB00000064.json"
        self.assertTrue(written_path.exists())
        self.assertEqual(json.loads(written_path.read_text())["token"], "tok-123")
        written_path.unlink()  # 清理：测试产生的真实文件

    async def test_save_false_skips_writing_file(self):
        client = _FakeSportClient(login_cas_payload=_success_login_cas_payload())
        with _patch_external_dependencies(client):
            result = await refresher.refresh_sport_token(
                username="PBnoexist", save=False)

        self.assertEqual(result["token"], "tok-123")
        self.assertFalse((Path(refresher.CONFIG_DIR) / "venue" / "venue_token_PBnoexist.json").exists())


class RefreshSportTokenJoinBranchTest(unittest.IsolatedAsyncioTestCase):
    async def test_needs_login_join_to_complete(self):
        client = _FakeSportClient(
            login_cas_payload=_needs_join_payload(),
            login_join_payload={"code": 0, "data": {"token": "tok-from-join"}},
        )
        with _patch_external_dependencies(client):
            result = await refresher.refresh_sport_token(username="PBjoin", save=False)

        self.assertEqual(client.login_cas_calls, 2)
        self.assertEqual(client.login_join_calls, 1)
        self.assertEqual(client.last_bind_token, "bind-xyz")
        self.assertEqual(client.open_id, "oid-abc")
        self.assertEqual(result["token"], "tok-from-join")


class RefreshSportTokenFailureTest(unittest.IsolatedAsyncioTestCase):
    async def test_missing_password_raises(self):
        with patch.object(refresher, "_load_default_password",
                          side_effect=RuntimeError("config.yaml 缺少 ustc.password")):
            with self.assertRaisesRegex(RuntimeError, "ustc.password"):
                await refresher.refresh_sport_token(username="PBx")

    async def test_no_token_no_openid_raises(self):
        client = _FakeSportClient(login_cas_payload={"code": 1, "message": "fail", "data": {}})
        with _patch_external_dependencies(client):
            with self.assertRaisesRegex(RuntimeError, "login/cas 失败"):
                await refresher.refresh_sport_token(username="PBx", save=False)

    async def test_login_cas_exception_wrapped(self):
        client = _FakeSportClient(login_cas_exc=ValueError("network down"))
        with _patch_external_dependencies(client):
            with self.assertRaisesRegex(RuntimeError, "login/cas 请求失败"):
                await refresher.refresh_sport_token(username="PBx", save=False)

    async def test_join_exception_wrapped(self):
        client = _FakeSportClient(
            login_cas_payload=_needs_join_payload(),
            login_join_payload=None,
        )
        client.login_join = lambda *a: (_ for _ in ()).throw(RuntimeError("join boom"))
        with _patch_external_dependencies(client):
            with self.assertRaisesRegex(RuntimeError, "login/join 请求失败"):
                await refresher.refresh_sport_token(username="PBx", save=False)


class RefreshSportTokenByPasswordTest(unittest.IsolatedAsyncioTestCase):
    """账密路径：CAS 账密登录 → ticket → login_cas → token。"""

    async def test_password_path_exchanges_token(self):
        client = _FakeSportClient(login_cas_payload=_success_login_cas_payload())

        facade = AsyncMock()
        facade.get_ticket_by_credentials = AsyncMock(return_value="ST-PWD")

        from modules.venue_booking.sport_api.core import client as sport_client
        from modules.venue_booking.sport_api.core import auth as sport_auth  # noqa: F401

        with (
            patch("src.sessions.get_facade", return_value=facade),
            patch.object(sport_client, "USTCSportClient", _FakeClientFactory(client)),
        ):
            result = await refresher.refresh_sport_token_by_password("PB01", "pwd")

        self.assertEqual(result["token"], "tok-123")
        self.assertEqual(result["open_id"], "oid-abc")
        self.assertEqual(client.login_cas_calls, 1)

    async def test_password_login_failure_wrapped(self):
        facade = AsyncMock()
        facade.get_ticket_by_credentials = AsyncMock(
            side_effect=RuntimeError("CAS 账密登录或换票失败"))
        with patch("src.sessions.get_facade", return_value=facade):
            with self.assertRaisesRegex(RuntimeError, "CAS 账密登录或换票失败"):
                await refresher.refresh_sport_token_by_password("PB01", "wrong")


class LoadTempFileTest(unittest.TestCase):
    """_load_temp_file 是纯文件操作（真实读写临时文件，不 mock）。"""

    def test_missing_file_returns_empty(self):
        self.assertEqual(refresher._load_temp_file(Path("/nonexistent/xyz.json")), {})

    def test_invalid_json_returns_empty(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write("not json{{{")
            path = Path(f.name)
        try:
            self.assertEqual(refresher._load_temp_file(path), {})
        finally:
            path.unlink()

    def test_valid_json_loaded(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"token": "t"}, f)
            path = Path(f.name)
        try:
            self.assertEqual(refresher._load_temp_file(path), {"token": "t"})
        finally:
            path.unlink()


if __name__ == "__main__":
    unittest.main()
