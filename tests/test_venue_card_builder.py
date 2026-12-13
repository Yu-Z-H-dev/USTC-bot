"""场馆卡片构建器测试。

只通过**公开入口函数**（build_orders_card / build_*_card）验证「输入 dict → 输出卡片 dict」
的对外行为契约，不直接调用 _build_order_element / _build_order_actions 等内部辅助——
这样内部实现重构（改名/合并/内联）时测试无需改动，只要对外卡片结构不变。

不连网、不启动 bot。重点覆盖订单卡片三态判定与按钮权限组合（交接文档标记的高回归风险点）。
"""

import importlib
import unittest

card_builder = importlib.import_module("modules.venue_booking.card_builder")


def _order(**overrides) -> dict:
    """构造一条标准订单 dict，用 overrides 覆盖关键字段。"""
    base = {
        "order_no": "O123",
        "kind_name": "羽毛球",
        "book_date_short": "08-13",
        "book_time_short": "14:00-16:00",
        "space_name": "东区羽毛球馆",
        "order_flag_str": "预约成功",
        "is_invite": False,
        "partner_list": [],
    }
    base.update(overrides)
    return base


def _text(el: dict) -> str:
    """从 lark_md div 元素里取出 content 文本。"""
    return el.get("text", {}).get("content", "")


def _order_card_body(orders: list, **kw) -> str:
    """取 build_orders_card 第一条订单的展示文本（首个 div 元素）。"""
    card = card_builder.build_orders_card(orders, **kw)
    divs = [e for e in card["elements"]
            if e.get("tag") == "div" and e.get("text", {}).get("tag") == "lark_md"]
    return _text(divs[0]) if divs else ""


def _order_card_actions(orders: list, **kw) -> list[dict]:
    """取 build_orders_card 所有按钮的 value 列表。"""
    card = card_builder.build_orders_card(orders, **kw)
    vals = []
    for e in card["elements"]:
        if e.get("tag") == "action":
            vals.extend(btn["value"] for btn in e["actions"])
    return vals


class BuildOrdersCardTest(unittest.TestCase):
    """build_orders_card 整体结构。"""

    def test_empty_orders_shows_placeholder(self):
        card = card_builder.build_orders_card([])
        self.assertEqual(card["header"]["title"]["content"], "📋 我的订单")
        self.assertIn("暂无订单记录", _text(card["elements"][0]))

    def test_truncates_to_ten_orders(self):
        orders = [_order(order_no=f"O{i}") for i in range(15)]
        card = card_builder.build_orders_card(orders)
        divs = [e for e in card["elements"]
                if e.get("tag") == "div" and e.get("text", {}).get("tag") == "lark_md"]
        self.assertLessEqual(len(divs), 10)

    def test_custom_title_propagated(self):
        card = card_builder.build_orders_card([_order()], title="📋 TA 的订单")
        self.assertEqual(card["header"]["title"]["content"], "📋 TA 的订单")


class OrderCardTriStateTest(unittest.TestCase):
    """订单卡片三态判定（交接踩坑点）——全部经 build_orders_card 公开入口验证。

    三态：
      1. 被邀请（is_invite=True）        → "邀请你参加"
      2. 自己发起 + 同伴未确认（待同伴确认） → "等待同伴确认中..."
      3. 自己发起 + 同伴已确认（预约成功）   → "同伴已确认"
    """

    def test_invited_order_shows_inviter(self):
        body = _order_card_body([_order(is_invite=True, player_nickname="张三")])
        self.assertIn("张三 邀请你参加", body)

    def test_my_order_waiting_partner(self):
        body = _order_card_body([_order(
            is_invite=False, order_flag_str="待同伴确认",
            partner_list=[{"partner_nickname": "李四"}])])
        self.assertIn("等待同伴确认中...", body)

    def test_my_order_partner_confirmed(self):
        body = _order_card_body([_order(
            is_invite=False, order_flag_str="预约成功",
            partner_list=[{"partner_nickname": "李四"}])])
        self.assertIn("同伴已确认", body)

    def test_invited_takes_priority_over_flag(self):
        """被邀请优先于 flag 判定：即使 flag=待同伴确认 也走邀请分支。"""
        body = _order_card_body([_order(
            is_invite=True, order_flag_str="待同伴确认", player_nickname="王五")])
        self.assertIn("王五 邀请你参加", body)
        self.assertNotIn("等待同伴确认", body)

    def test_solo_order_no_state_line(self):
        """自己发起 + 无同伴 → 不显示三态文案。"""
        body = _order_card_body([_order(is_invite=False, order_flag_str="预约成功", partner_list=[])])
        self.assertNotIn("邀请你参加", body)
        self.assertNotIn("等待同伴确认", body)
        self.assertNotIn("同伴已确认", body)

    def test_partner_names_extracted(self):
        body = _order_card_body([_order(
            partner_list=[{"partner_nickname": "李四"}, {"nickname": "王五"}])])
        self.assertIn("李四", body)
        self.assertIn("王五", body)

    def test_status_icon_mapping(self):
        for flag, icon in [("预约成功", "✅"), ("已取消", "❌"), ("待同伴确认", "⏳")]:
            body = _order_card_body([_order(order_flag_str=flag)])
            self.assertTrue(body.startswith(icon), f"flag={flag} 应以 {icon} 开头: {body[:5]}")

    def test_unknown_flag_uses_default_icon(self):
        self.assertTrue(_order_card_body([_order(order_flag_str="未知状态")]).startswith("📄"))

    def test_venue_detail_from_block_data(self):
        """场地具体号从 book_block_data 提取并拼接到展示文本。"""
        body = _order_card_body([_order(
            space_name="东区羽毛球馆", book_block_data=[{"name": "5号"}])])
        self.assertIn("东区羽毛球馆 · 5号", body)

    def test_venue_detail_fallback_to_space_name(self):
        body = _order_card_body([_order(space_name="中区体育馆")])
        self.assertIn("中区体育馆", body)


class OrderCardActionsTest(unittest.TestCase):
    """订单按钮权限组合与优先级——经 build_orders_card 公开入口验证。"""

    def test_invited_and_can_agree_shows_agree_reject(self):
        vals = _order_card_actions([_order(is_invite=True, can_agree=True)])
        self.assertEqual({v["action"] for v in vals}, {"venue_reply_invite"})
        self.assertEqual({v["agree"] for v in vals}, {"true", "false"})

    def test_can_cancel_shows_cancel(self):
        vals = _order_card_actions([_order(can_cancel=True)])
        self.assertEqual([v["action"] for v in vals], ["venue_cancel_order"])

    def test_can_quit_shows_quit(self):
        vals = _order_card_actions([_order(can_quit=True)])
        self.assertEqual(vals[0]["action"], "venue_quit_order")

    def test_can_delete_shows_delete(self):
        vals = _order_card_actions([_order(can_delete=True)])
        self.assertEqual(vals[0]["action"], "venue_delete_order")

    def test_no_permissions_no_buttons(self):
        self.assertEqual(_order_card_actions([_order()]), [])

    def test_invite_agree_priority_over_cancel(self):
        """被邀请可同意 优先于 可取消。"""
        vals = _order_card_actions([_order(is_invite=True, can_agree=True, can_cancel=True)])
        self.assertEqual({v["action"] for v in vals}, {"venue_reply_invite"})

    def test_order_actions_can_coexist(self):
        vals = _order_card_actions([_order(can_cancel=True, can_quit=True, can_delete=True)])
        actions = {v["action"] for v in vals}
        self.assertIn("venue_cancel_order", actions)
        self.assertIn("venue_quit_order", actions)
        self.assertIn("venue_delete_order", actions)

    def test_invite_button_coexists_with_delete(self):
        vals = _order_card_actions([_order(can_invite=True, can_delete=True)])
        actions = {v["action"] for v in vals}
        self.assertIn("venue_pick_friends", actions)
        self.assertIn("venue_delete_order", actions)

    def test_session_id_injected_into_all_buttons(self):
        vals = _order_card_actions([_order(is_invite=True, can_agree=True)], session_id="s1")
        for v in vals:
            self.assertEqual(v.get("session_id"), "s1")


class FriendSearchCardTest(unittest.TestCase):
    def test_no_results(self):
        card = card_builder.build_friend_search_card("张", [])
        self.assertIn("未找到", _text(card["elements"][0]))

    def test_results_with_add_buttons(self):
        results = [{"friend": {"id": 1, "nickname": "张三", "salary_no": "PB01"}},
                   {"friend": {"id": 2, "nickname": "张四", "salary_no": "PB02"}}]
        card = card_builder.build_friend_search_card("张", results)
        actions = [e for e in card["elements"] if e.get("tag") == "action"]
        self.assertEqual(len(actions), 2)
        self.assertEqual(actions[0]["actions"][0]["value"]["friend_id"], "1")

    def test_flat_user_object_format(self):
        results = [{"id": 9, "nickname": "李四", "salary_no": ""}]
        card = card_builder.build_friend_search_card("李", results)
        actions = [e for e in card["elements"] if e.get("tag") == "action"]
        self.assertEqual(actions[0]["actions"][0]["value"]["friend_id"], "9")


class InviteNotificationCardTest(unittest.TestCase):
    def test_card_structure_and_actions(self):
        order = {"order_no": "O9", "kind_name": "网球", "space_name": "网球场",
                 "book_date_short": "08-14", "book_time_short": "10:00",
                 "player_nickname": "赵六"}
        card = card_builder.build_invite_notification_card(order)
        body = _text(card["elements"][0])
        self.assertIn("赵六", body)
        self.assertIn("网球", body)
        actions = [e for e in card["elements"] if e.get("tag") == "action"]
        self.assertEqual({b["value"]["agree"] for b in actions[0]["actions"]}, {"true", "false"})


class UpcomingReminderCardTest(unittest.TestCase):
    def test_reminder_content(self):
        card = card_builder.build_upcoming_reminder_card(
            {"order_no": "O1", "kind_name": "游泳", "space_name": "",
             "book_date_short": "08-15", "book_time_short": "08:00"})
        self.assertIn("即将开始", _text(card["elements"][0]))
        self.assertIn("游泳", _text(card["elements"][0]))


class PenaltyCardsTest(unittest.TestCase):
    def test_change_card_shows_new_items(self):
        card = card_builder.build_penalty_change_card(
            [{"date": "08-01", "kind_name": "羽毛球", "reason": "爽约"}], old_count=2)
        body = _text(card["elements"][0])
        self.assertIn("**3** 条", body)  # 2 + 1，数字被粗体包裹
        self.assertIn("羽毛球", body)

    def test_status_card_empty(self):
        self.assertIn("无惩罚", _text(card_builder.build_penalty_status_card([])["elements"][0]))

    def test_status_card_with_items(self):
        card = card_builder.build_penalty_status_card(
            [{"date": "08-01", "kind_name": "羽毛球", "reason": "爽约"}])
        self.assertIn("**1** 条", _text(card["elements"][0]))


class ProfileCardTest(unittest.TestCase):
    def test_profile_rendering(self):
        card = card_builder.build_profile_card({
            "player": {"nickname": "小明", "salary_no": "PB01", "email": "", "mobile": ""},
            "statistics": {"overflow_count_month": 1, "overflow_count": 5},
        })
        body = _text(card["elements"][0])
        self.assertIn("小明", body)
        self.assertIn("未设置", body)
        self.assertIn("累计违约", body)


class FriendsCardTest(unittest.TestCase):
    def test_friends_list_table(self):
        friends = [{"friend": {"nickname": "张三", "salary_no": "PB01"},
                    "recent": "已成为好友313天"}]
        card = card_builder.build_friends_card(friends)
        column_sets = [e for e in card["elements"] if e.get("tag") == "column_set"]
        self.assertEqual(len(column_sets), 2)  # 表头 + 数据行
        # "已成为好友313天" → "313天"
        data_cols = column_sets[1]["columns"]
        self.assertTrue(any("313天" in c["elements"][0]["text"]["content"] for c in data_cols))


if __name__ == "__main__":
    unittest.main()
