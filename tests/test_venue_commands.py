"""场馆新命令的离线测试：参数校验、渲染、写操作二次确认。

不连网：所有 client 调用都换成 AsyncMock；只验证命令层的行为契约。
"""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

import modules.venue_booking as venue
from modules.venue_booking import validation


class _FakeBot:
    def __init__(self) -> None:
        self.cards: list[dict] = []
        self.texts: list[str] = []

    async def send_card(self, card: dict) -> None:
        self.cards.append(card)

    async def send_text(self, text: str) -> None:
        self.texts.append(text)


class _FakeClient:
    def __init__(self, **results) -> None:
        self._results = results
        self.calls: list[tuple[str, tuple, dict]] = []

    def _record(self, name, args, kwargs):
        self.calls.append((name, args, kwargs))
        value = self._results.get(name, {"code": 0, "data": {}})
        if isinstance(value, Exception):
            raise value
        return value

    async def chart(self, **kwargs):
        return self._record("chart", (), kwargs)

    async def friend_list(self):
        return self._record("friend_list", (), {})

    async def my_orders(self, **kwargs):
        return self._record("my_orders", (), kwargs)

    async def my_partner_orders(self, **kwargs):
        return self._record("my_partner_orders", (), kwargs)

    async def friend_search(self, keyword):
        return self._record("friend_search", (keyword,), {})


class ValidationTest(unittest.TestCase):
    def test_update_fields_whitelist(self) -> None:
        value, err = validation.normalize_update("email", "a@b.com")
        self.assertIsNone(err)
        self.assertEqual(value, "a@b.com")

        value, err = validation.normalize_update("password", "x")
        self.assertIsNone(value)
        self.assertIn("不支持修改", err)

    def test_mobile_and_avatar(self) -> None:
        self.assertIsNone(validation.normalize_update("mobile", "13800000000")[1])
        self.assertIsNotNone(validation.normalize_update("mobile", "123")[1])
        self.assertIsNone(validation.normalize_update("avatar", "https://x/y.png")[1])
        self.assertIsNotNone(validation.normalize_update("avatar", "ftp://x")[1])

    def test_mask_value(self) -> None:
        self.assertEqual(validation.mask_value("mobile", "13800000000"), "138****0000")

    def test_parse_scene(self) -> None:
        self.assertEqual(validation.parse_scene("周"), ("week", None))
        self.assertEqual(validation.parse_scene(None), ("month", None))
        _, err = validation.parse_scene("decade")
        self.assertIn("不支持", err)

    def test_parse_order_no(self) -> None:
        self.assertEqual(validation.parse_order_no("bo00000000000032"),
                         ("BO00000000000032", None))
        self.assertIsNotNone(validation.parse_order_no("12345")[1])

    def test_parse_date_only_today_tomorrow(self) -> None:
        import datetime as dt

        today = dt.date(2026, 12, 7)
        self.assertEqual(validation.parse_date("今天", today=today)[0], "2026-12-07")
        self.assertEqual(validation.parse_date("明天", today=today)[0], "2026-12-08")
        _, err = validation.parse_date("2026-12-20", today=today)
        self.assertIn("只能查今天或明天", err)

    def test_pending_request(self) -> None:
        self.assertTrue(validation.is_pending_request({"flag_str": "待同意"}))
        self.assertTrue(validation.is_pending_request({"is_wait": True}))
        self.assertFalse(validation.is_pending_request({"flag_str": "已同意"}))

    def test_find_friend_matches_orders_exact_first(self) -> None:
        items = [
            {"friend": {"nickname": "张三丰", "salary_no": "PB2"}},
            {"friend": {"nickname": "张三", "salary_no": "PB1"}},
        ]
        matches = validation.find_friend_matches("张三", items)
        self.assertEqual(matches[0]["friend"]["salary_no"], "PB1")


class SportStatsHandlerTest(unittest.IsolatedAsyncioTestCase):
    async def test_stats_card_and_local_filter(self) -> None:
        bot = _FakeBot()
        client = _FakeClient(chart={"code": 0, "data": {
            "sport_pie": [
                {"kind": "羽毛球场", "count_day": 3, "count_order": 3, "sum_book_long": 5400},
                {"kind": "网球场", "count_day": 1, "count_order": 1, "sum_book_long": 1800},
            ],
        }})
        with patch.object(venue, "_bot", bot), \
             patch.object(venue, "_get_venue_client_for_handler",
                          AsyncMock(return_value=client)):
            out = await venue.SportStatsHandler().handle(["-t", "羽毛球"])

        self.assertEqual(out, "")
        self.assertEqual(len(bot.cards), 1)
        # 传空 tag 调接口，本地筛选
        self.assertEqual(client.calls[0][2]["tag"], "")


class SportWriteHandlersNeedConfirmTest(unittest.IsolatedAsyncioTestCase):
    async def test_update_only_sends_confirm_card(self) -> None:
        bot = _FakeBot()
        client = _FakeClient()
        with patch.object(venue, "_bot", bot), \
             patch.object(venue, "_get_venue_client_for_handler",
                          AsyncMock(return_value=client)):
            out = await venue.SportUpdateHandler().handle(
                ["email", "a@mail.ustc.edu.cn"]
            )
        self.assertEqual(out, "")
        self.assertEqual(len(bot.cards), 1)
        # 没有真正提交
        self.assertFalse(any(c[0] == "update_profile" for c in client.calls))

    async def test_update_rejects_bad_field(self) -> None:
        bot = _FakeBot()
        with patch.object(venue, "_bot", bot):
            out = await venue.SportUpdateHandler().handle(["password", "x"])
        self.assertIn("不支持修改", out)
        self.assertEqual(bot.cards, [])

    async def test_friend_del_ambiguous_keyword(self) -> None:
        bot = _FakeBot()
        client = _FakeClient(friend_list={"code": 0, "data": {"list": [
            {"friend": {"nickname": "张三", "salary_no": "PB1"}},
            {"friend": {"nickname": "张三", "salary_no": "PB2"}},
        ]}})
        with patch.object(venue, "_bot", bot), \
             patch.object(venue, "get_venue_client",
                          AsyncMock(return_value=client)), \
             patch.object(venue, "_get_venue_client_for_handler",
                          AsyncMock(return_value=client)):
            out = await venue.SportFriendDelHandler().handle(["张三"])
        self.assertIn("匹配到 2 位好友", out)
        self.assertEqual(bot.cards, [])

    async def test_invite_unknown_order(self) -> None:
        bot = _FakeBot()
        client = _FakeClient(
            my_orders={"code": 0, "data": {"list": []}},
            my_partner_orders={"code": 0, "data": {"list": []}},
        )
        with patch.object(venue, "_bot", bot), \
             patch.object(venue, "get_venue_client",
                          AsyncMock(return_value=client)), \
             patch.object(venue, "_get_venue_client_for_handler",
                          AsyncMock(return_value=client)):
            out = await venue.SportInviteHandler().handle(
                ["BO00000000000032", "张三"]
            )
        self.assertIn("没有", out)
        self.assertEqual(bot.cards, [])


class VenueCardTest(unittest.TestCase):
    def test_friends_card_has_accept_reject_buttons(self) -> None:
        from modules.venue_booking.card_builder import build_friends_card

        card = build_friends_card([], [{
            "id": 7,
            "request_user": {"nickname": "申请人", "salary_no": "PB1"},
            "flag_str": "待同意",
        }], session_id="sess-1")
        text = repr(card)
        self.assertIn("venue_friend_accept", text)
        self.assertIn("venue_friend_reject", text)
        self.assertIn("sess-1", text)

    def test_stats_card_uses_pie_totals(self) -> None:
        from modules.venue_booking.card_builder import build_stats_card

        card = build_stats_card({
            "total_minutes_now": 0,
            "sport_pie": [
                {"kind": "羽毛球场", "count_day": 3, "count_order": 4, "sum_book_long": 5400},
            ],
        }, scene_label="本月")
        text = repr(card)
        self.assertIn("分项目合计", text)
        self.assertIn("1 小时 30 分钟", text)

    def test_confirmation_cards_have_actions(self) -> None:
        from modules.venue_booking.card_builder import (
            build_invite_confirm_card,
            build_update_confirm_card,
        )

        invite = build_invite_confirm_card(
            {"order_no": "BO00000000000032", "kind_name": "羽毛球场"},
            {"id": 1, "nickname": "张三"},
        )
        self.assertIn("venue_invite_partner", repr(invite))

        update = build_update_confirm_card("email", "邮箱", "a***@b.com",
                                           submit_value="a@b.com")
        self.assertIn("venue_my_update", repr(update))


class VenueRegistrationTest(unittest.TestCase):
    def test_all_selected_commands_are_registered(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        from src.context import AppContext
        from src.router import RouteRegistry

        registry = RouteRegistry()
        ctx = AppContext(registry=registry)
        fake_settings = SimpleNamespace(
            venue_booking=SimpleNamespace(enabled=False)
        )
        with patch("src.config.settings.get_settings", return_value=fake_settings):
            venue.register(ctx)

        for command in (
            "sport_me", "sport_orders", "sport_addfriend", "sport_friends",
            "sport_punish", "sport_stats", "sport_invite",
            "sport_friend_del", "sport_update",
        ):
            self.assertIsNotNone(registry.get_handler(command), command)

        for action in (
            "venue_friend_accept", "venue_friend_reject", "venue_friend_delete",
            "venue_invite_partner", "venue_pick_friends", "venue_invite_friend",
            "venue_my_update", "venue_cancel",
        ):
            self.assertIn(action, ctx.card_action_handlers)


class SportFriendsWiringTest(unittest.IsolatedAsyncioTestCase):
    async def test_pending_requests_render_accept_buttons(self) -> None:
        bot = _FakeBot()
        client = _FakeClient(friend_list={"code": 0, "data": {
            "list": [],
            "request": [{
                "id": 9,
                "request_user": {"nickname": "申请人", "salary_no": "PB1"},
                "flag_str": "待同意",
            }],
        }})
        with patch.object(venue, "_bot", bot), \
             patch.object(venue, "get_venue_client",
                          AsyncMock(return_value=client)):
            out = await venue.SportFriendsHandler().handle([])
        self.assertEqual(out, "")
        self.assertEqual(len(bot.cards), 1)
        text = repr(bot.cards[0])
        self.assertIn("venue_friend_accept", text)
        self.assertIn("venue_friend_reject", text)


class OrderInviteCardTest(unittest.TestCase):
    def test_order_number_and_invite_button(self) -> None:
        from modules.venue_booking.card_builder import build_orders_card

        card = build_orders_card([{
            "order_no": "BO00000000000089",
            "kind_name": "羽毛球场",
            "book_date_short": "12月07日",
            "book_time_short": "20:00-21:00",
            "order_flag_str": "预约成功",
            "can_invite": True,
            "can_delete": True,
        }])
        text = repr(card)
        self.assertIn("BO00000000000089", text)
        self.assertIn("venue_pick_friends", text)
        self.assertIn("venue_delete_order", text)  # 与删除记录并列，而不是二选一

    def test_invite_friends_card_is_reusable(self) -> None:
        from modules.venue_booking.card_builder import build_invite_friends_card

        card = build_invite_friends_card(
            {"order_no": "BO00000000000089", "kind_name": "羽毛球场"},
            [
                {"friend": {"id": 1, "nickname": "甲", "salary_no": "PB1"}},
                {"friend": {"id": 2, "nickname": "乙", "salary_no": "PB2"}},
            ],
            session_id="sess-1",
        )
        text = repr(card)
        self.assertEqual(text.count("venue_invite_friend"), 2)
        self.assertIn("sess-1", text)
        self.assertIn("不会关闭", text)


class OrderInviteActionTest(unittest.IsolatedAsyncioTestCase):
    async def test_pick_friends_sends_all_friends_card(self) -> None:
        bot = _FakeBot()
        client = _FakeClient(friend_list={"code": 0, "data": {"list": [
            {"friend": {"id": 1, "nickname": "甲"}},
            {"friend": {"id": 2, "nickname": "乙"}},
        ]}})
        with patch.object(venue, "_bot", bot), \
             patch.object(venue, "get_venue_client",
                          AsyncMock(return_value=client)):
            out = await venue._handle_pick_friends_card({
                "order_no": "BO00000000000089",
                "kind_name": "羽毛球场",
            })
        self.assertIn("toast", out)
        self.assertEqual(len(bot.cards), 1)
        self.assertEqual(repr(bot.cards[0]).count("venue_invite_friend"), 2)

    async def test_invite_friend_sends_once_and_keeps_card(self) -> None:
        client = _FakeClient()
        client.invite_partner = AsyncMock(return_value={"code": 0, "message": "ok"})
        with patch.object(venue, "get_venue_client",
                          AsyncMock(return_value=client)):
            out = await venue._handle_invite_friend_card({
                "order_no": "BO00000000000089",
                "player_id": "1",
                "player_nickname": "甲",
                "player_salary_no": "PB1",
            })
        self.assertIn("success", out["toast"]["type"])
        client.invite_partner.assert_awaited_once()
        args = client.invite_partner.await_args.args
        self.assertEqual(args[0], "BO00000000000089")
        self.assertEqual(args[1]["id"], 1)


class InviteEligibilityTest(unittest.TestCase):
    def test_api_flag_false_but_upcoming_order_is_invitable(self) -> None:
        from modules.venue_booking.card_builder import _order_is_invitable

        now = 1_800_000_000
        order = {
            "can_invite": False,
            "is_invite": False,
            "order_flag_str": "预约成功",
            "start_at": now + 3600,
            "partner_list": [{"partner_uid": 1}, {"partner_uid": 2}],
        }
        self.assertTrue(_order_is_invitable(order, now=now))

    def test_past_cancelled_or_invited_order_not_invitable(self) -> None:
        from modules.venue_booking.card_builder import _order_is_invitable

        now = 1_800_000_000
        base = {
            "can_invite": False,
            "is_invite": False,
            "order_flag_str": "预约成功",
            "start_at": now + 3600,
            "partner_list": [],
        }
        self.assertFalse(_order_is_invitable({**base, "start_at": now - 1}, now=now))
        self.assertFalse(_order_is_invitable({**base, "order_flag_str": "已取消"}, now=now))
        self.assertFalse(_order_is_invitable({**base, "is_invite": True}, now=now))

    def test_full_order_not_invitable(self) -> None:
        from modules.venue_booking.card_builder import _order_is_invitable

        now = 1_800_000_000
        order = {
            "can_invite": False,
            "is_invite": False,
            "order_flag_str": "预约成功",
            "start_at": now + 3600,
            "partner_list": [
                {"partner_uid": 1}, {"partner_uid": 2}, {"partner_uid": 3},
            ],
        }
        self.assertFalse(_order_is_invitable(order, now=now))

    def test_order_card_shows_invite_even_when_api_flag_false(self) -> None:
        import time
        from modules.venue_booking.card_builder import build_orders_card

        card = build_orders_card([{
            "order_no": "BO00000000000089",
            "kind_name": "羽毛球场",
            "book_date_short": "12月07日",
            "book_time_short": "22:00-22:30",
            "order_flag_str": "预约成功",
            "can_invite": False,
            "can_cancel": True,
            "is_invite": False,
            "start_at": int(time.time()) + 3600,
            "partner_list": [{"partner_uid": 1}],
        }])
        self.assertIn("venue_pick_friends", repr(card))
