"""基础命令：/help、/health 不再注册中文/问号别名。"""

from __future__ import annotations

import unittest

import modules.base as base
from src.router import RouteRegistry


class BaseCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = RouteRegistry()
        self.registry.register(
            "help", base.HelpHandler(self.registry), module_name="base",
        )
        self.registry.register("ping", base.PingHandler(), module_name="base")

    def test_help_is_registered(self) -> None:
        self.assertIsNotNone(self.registry.get_handler("help"))

    def test_base_aliases_are_removed(self) -> None:
        for name in ("帮助", "?", "？", "健康"):
            self.assertIsNone(self.registry.get_handler(name), name)

    def test_help_panel_title_is_help(self) -> None:
        card = base._build_help_card(self.registry, simple=False)
        titles = [
            el["header"]["title"]["content"]
            for el in card["elements"]
            if el.get("tag") == "collapsible_panel"
        ]
        self.assertEqual(len(titles), 1)
        self.assertTrue(titles[0].startswith("/help"), titles)


if __name__ == "__main__":
    unittest.main()
