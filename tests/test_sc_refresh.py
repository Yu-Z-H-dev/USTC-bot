"""`/sc_refresh` 与扫描后参与缓存刷新的测试。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import modules.secondclass as sc


class _FakeBot:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def send_text(self, text: str) -> None:
        self.texts.append(text)


class ScRefreshTest(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_participation_only(self) -> None:
        bot = _FakeBot()
        refresh = AsyncMock(return_value=3)
        with patch.object(sc, "_bot", bot), \
             patch.object(sc, "_auth", object()), \
             patch.object(sc, "_refresh_my_hours_cache", new=refresh):
            out = await sc.ScRefreshHandler().handle([])

        refresh.assert_awaited_once()
        self.assertIn("参与活动 3 个", out)
        self.assertIn("/sc_info", out)
        self.assertTrue(any("正在刷新" in t for t in bot.texts))

    async def test_refresh_reports_failure(self) -> None:
        bot = _FakeBot()
        with patch.object(sc, "_bot", bot), \
             patch.object(sc, "_auth", object()), \
             patch.object(sc, "_refresh_my_hours_cache", new=AsyncMock(return_value=0)):
            out = await sc.ScRefreshHandler().handle([])

        self.assertIn("没有刷新到参与记录", out)

    async def test_scan_callback_refreshes_even_without_diff(self) -> None:
        """活动目录无差异时也必须刷新参与缓存（本次 bug 的回归测试）。"""
        refresh = AsyncMock(return_value=2)
        with patch.object(sc, "_bot", _FakeBot()), \
             patch.object(sc, "_refresh_my_hours_cache", new=refresh):
            await sc._on_scan_complete(SimpleNamespace(success=True, diff=None))

        refresh.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
