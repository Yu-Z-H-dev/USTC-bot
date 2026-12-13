"""sport 客户端代理配置测试（不连网）。"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from modules.venue_booking.sport_api.core.client import USTCSportClient


class VenueProxyTest(unittest.TestCase):
    def test_proxy_env_sets_session_proxies(self) -> None:
        with patch.dict(os.environ, {"SPORT_PROXY_URL": "http://127.0.0.1:3128"}):
            client = USTCSportClient()
        self.assertEqual(client._session.proxies["http"], "http://127.0.0.1:3128")
        self.assertEqual(client._session.proxies["https"], "http://127.0.0.1:3128")

    def test_no_proxy_env_keeps_direct(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SPORT_PROXY_URL", None)
            client = USTCSportClient()
        self.assertFalse(bool(client._session.proxies))


if __name__ == "__main__":
    unittest.main()
