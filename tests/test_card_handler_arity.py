"""卡片回调 arity 回归测试。

背景：src/main.py 的分发器固定以 3 个位置参数
(action_value, open_message_id, operator_open_id) 调用各模块卡片处理器；
历史上 grade/course_assist/venue_booking 三个处理器只声明 2 个形参，
导致点卡片报 '_on_xxx_card_action() takes 2 positional arguments but 3 were given'。
此测试保证所有已注册处理器都能接受 3 参数调用。
"""

from __future__ import annotations

import importlib
import unittest


class CardHandlerArityTest(unittest.IsolatedAsyncioTestCase):
    async def test_all_card_handlers_accept_three_args(self):
        mods = ["modules.grade", "modules.course_assist",
                "modules.venue_booking", "modules.secondclass"]
        for m in mods:
            with self.subTest(module=m):
                mod = importlib.import_module(m)
                handler = mod.get_card_action_handler()
                # 空 action 对各模块都是「未知操作」快路径，不应抛 TypeError
                resp = await handler({}, "open_message_id", "operator_open_id")
                self.assertIsInstance(resp, dict)


if __name__ == "__main__":
    unittest.main()
