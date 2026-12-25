import importlib
import unittest
from unittest.mock import patch

venue_client = importlib.import_module("modules.venue_booking.client_wrapper")


def _reset_shared_state():
    """重置跨实例共享的刷新合并状态（每个用例跑前复位）。"""
    venue_client._LAST_SUCCESS_MONOTONIC = float("-inf")
    venue_client._REFRESH_INFLIGHT = None


def _make_wrapper():
    """构造不带 __init__ 的 wrapper 并补齐 __init__ 才会设置的属性。"""
    w = venue_client.VenueClientWrapper.__new__(venue_client.VenueClientWrapper)
    w._username = "PB00000064"
    w._use_cache = True
    w._direct_token = None
    w._direct_open_id = None
    w._client = None
    return w


class VenueTokenOnlyAuthTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_shared_state()

    async def test_login_uses_cached_token(self):
        wrapper = _make_wrapper()
        client = object()

        with (
            patch.object(
                venue_client,
                "_load_token_cache",
                return_value={"token": "token", "open_id": "open-id"},
            ),
            patch.object(venue_client, "USTCSportClient", return_value=client) as create_client,
        ):
            result = await wrapper._login()

        self.assertIs(result, client)
        create_client.assert_called_once_with("token", "open-id")

    async def test_login_no_cache_auto_refreshes(self):
        """无缓存时自动通过刷新器重获 token。"""
        from unittest.mock import AsyncMock

        wrapper = _make_wrapper()
        client = object()

        with (
            patch.object(venue_client, "_load_token_cache", return_value={}),
            patch.object(
                venue_client, "USTCSportClient", return_value=client
            ) as create_client,
            patch(
                "modules.venue_booking.token_refresher.refresh_sport_token",
                new=AsyncMock(return_value={"token": "new-token", "open_id": "new-open"}),
            ) as refresh,
        ):
            result = await wrapper._login()

        self.assertIs(result, client)
        create_client.assert_called_once_with("new-token", "new-open")
        refresh.assert_called_once()

    async def test_login_no_cache_refresh_fails(self):
        """无缓存且自动重获失败时抛错。"""
        from unittest.mock import AsyncMock

        wrapper = _make_wrapper()

        with (
            patch.object(venue_client, "_load_token_cache", return_value={}),
            patch(
                "modules.venue_booking.token_refresher.refresh_sport_token",
                new=AsyncMock(side_effect=RuntimeError("CAS 失效")),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "自动重获失败"):
                await wrapper._login()


class VenueAutoRefreshTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_shared_state()

    async def test_run_sync_auto_refreshes_on_json_auth_error(self):
        """JSON 返回认证错误时自动重获并重试一次，返回重试结果。"""
        from unittest.mock import AsyncMock

        wrapper = _make_wrapper()
        old_client = object()
        new_client = object()
        wrapper._client = old_client

        # 第一次调用(旧 client)返回认证错误，重试(新 client)返回成功
        def fake_func(client, *args):
            if client is old_client:
                return {"code": 401, "message": "请登录"}
            if client is new_client:
                return {"code": 0, "data": "ok"}

        with (
            patch.object(venue_client, "_load_token_cache", return_value={}),
            patch.object(venue_client, "_clear_token_cache") as clear_cache,
            patch.object(venue_client, "USTCSportClient", return_value=new_client) as create_client,
            patch(
                "modules.venue_booking.token_refresher.refresh_sport_token",
                new=AsyncMock(return_value={"token": "t2", "open_id": "o2"}),
            ),
        ):
            result = await wrapper._run_sync(fake_func, "x")

        self.assertEqual(result, {"code": 0, "data": "ok"})
        create_client.assert_called_once_with("t2", "o2")
        self.assertIs(wrapper._client, new_client)

    async def test_run_sync_auto_refreshes_on_exception(self):
        """同步调用抛认证异常时自动重获并重试。"""
        from unittest.mock import AsyncMock

        wrapper = _make_wrapper()
        old_client = object()
        new_client = object()
        wrapper._client = old_client

        def fake_func(client, *args):
            if client is old_client:
                raise RuntimeError("401 Unauthorized")
            return {"code": 0}

        with (
            patch.object(venue_client, "_load_token_cache", return_value={}),
            patch.object(venue_client, "USTCSportClient", return_value=new_client),
            patch(
                "modules.venue_booking.token_refresher.refresh_sport_token",
                new=AsyncMock(return_value={"token": "t2", "open_id": "o2"}),
            ),
        ):
            result = await wrapper._run_sync(fake_func, "x")

        self.assertEqual(result, {"code": 0})

    async def test_run_sync_retry_still_fails(self):
        """重获后重试仍认证失败时抛错。"""
        from unittest.mock import AsyncMock

        wrapper = _make_wrapper()
        old_client = object()
        new_client = object()
        wrapper._client = old_client

        def fake_func(client, *args):
            # 旧 client 触发重获；新 client 重试仍返回认证错误
            return {"code": 401, "message": "请登录"}

        with (
            patch.object(venue_client, "_load_token_cache", return_value={}),
            patch.object(venue_client, "USTCSportClient", return_value=new_client),
            patch(
                "modules.venue_booking.token_refresher.refresh_sport_token",
                new=AsyncMock(return_value={"token": "t2", "open_id": "o2"}),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "仍失败"):
                await wrapper._run_sync(fake_func, "x")

    async def test_non_auth_error_not_refreshed(self):
        """非认证异常不触发自动重获，原样抛出。"""
        wrapper = _make_wrapper()
        wrapper._client = object()

        def fake_func(client, *args):
            raise ValueError("数据格式错误")

        with (
            patch("modules.venue_booking.token_refresher.refresh_sport_token") as refresh,
        ):
            with self.assertRaises(ValueError):
                await wrapper._run_sync(fake_func, "x")
            refresh.assert_not_called()


class VenueAutoRefreshDebounceTest(unittest.IsolatedAsyncioTestCase):
    """防抖窗口内的并发刷新：复用刚刷新的缓存，而不是报错。"""

    def setUp(self):
        _reset_shared_state()

    def _make_in_debounce(self):
        import time as _time
        wrapper = _make_wrapper()
        venue_client._LAST_SUCCESS_MONOTONIC = _time.monotonic()  # 刚刷新过
        return wrapper

    async def test_debounce_window_reuses_fresh_cache(self):
        """防抖窗口内 + 缓存已有 token → 直接复用，不报错、不再刷新。"""
        from unittest.mock import AsyncMock

        wrapper = self._make_in_debounce()
        client = object()

        with (
            patch.object(
                venue_client,
                "_load_token_cache",
                return_value={"token": "fresh-t", "open_id": "fresh-o"},
            ),
            patch.object(venue_client, "USTCSportClient", return_value=client) as create,
            patch(
                "modules.venue_booking.token_refresher.refresh_sport_token",
                new=AsyncMock(side_effect=AssertionError("不应再刷新")),
            ) as refresh,
        ):
            result = await wrapper._auto_refresh()

        self.assertIs(result, client)
        create.assert_called_once_with("fresh-t", "fresh-o")
        refresh.assert_not_called()

    async def test_debounce_window_empty_cache_still_raises(self):
        """防抖窗口内但缓存为空 → 保持原防御语义，抛"过于频繁"。"""
        wrapper = self._make_in_debounce()

        with (
            patch.object(venue_client, "_load_token_cache", return_value={}),
            patch("modules.venue_booking.token_refresher.refresh_sport_token") as refresh,
        ):
            with self.assertRaisesRegex(RuntimeError, "刷新过频"):
                await wrapper._auto_refresh()
            refresh.assert_not_called()

    async def test_outside_debounce_refreshes_normally(self):
        """非防抖窗口 → 走正常刷新路径（行为不变）。"""
        from unittest.mock import AsyncMock

        wrapper = _make_wrapper()
        venue_client._LAST_SUCCESS_MONOTONIC = float("-inf")
        client = object()

        with (
            patch(
                "modules.venue_booking.token_refresher.refresh_sport_token",
                new=AsyncMock(return_value={"token": "t", "open_id": "o"}),
            ) as refresh,
            patch.object(venue_client, "USTCSportClient", return_value=client) as create,
        ):
            result = await wrapper._auto_refresh()

        self.assertIs(result, client)
        refresh.assert_awaited_once()
        create.assert_called_once_with("t", "o")


if __name__ == "__main__":
    unittest.main()
