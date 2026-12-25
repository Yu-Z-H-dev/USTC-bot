"""第二类输出的态度层测试：三档按钮与列表过滤（规格 §3.2、§9）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

import modules.secondclass as sc
from modules.secondclass.attitude import MAYBE, SKIP, WANT, AttitudeStore
from modules.secondclass.card_builder import ActivityCardBuilder, CardButtonConfig


def _act(aid: str, name: str = "活动", parent: str | None = None) -> SecondClass:
    data = {
        "itemName": name,
        "itemStatus": Status.APPLYING.code,
        "itemCategory": "0",
        "module": "1",
        "moduleName": "创新创业",
        "businessDeptId": "1",
        "bussinessDeptName": "测试部门",
        "validHour": 2,
        "applyNum": 5,
        "peopleNum": 100,
        "booleanRegistration": 0,
        "needSignInfo": "0",
        "conceive": "",
        "description": "",
        "st": "2026-11-05 19:00:00",
        "et": "2026-11-05 21:00:00",
    }
    if parent:
        data["parentId"] = parent
    obj = SecondClass(aid, data=data)
    obj.data = data
    return obj


class ButtonTest(unittest.TestCase):
    def test_three_attitude_buttons(self) -> None:
        activity = _act("a1")
        btns = CardButtonConfig().buttons(activity)
        labels = [b["text"]["content"] for b in btns]

        self.assertEqual(labels[:3], ["想去", "再看看", "别推了"])
        self.assertEqual([b["value"]["action"] for b in btns[:3]],
                         ["sc_want", "sc_maybe", "sc_skip"])
        # 没表态时三个都是普通样式
        self.assertTrue(all(b["type"] == "default" for b in btns[:3]))

    def test_current_verdict_highlighted(self) -> None:
        activity = _act("a1")
        btns = CardButtonConfig(attitude=WANT).buttons(activity)
        self.assertEqual(btns[0]["text"]["content"], "✓ 想去")
        self.assertEqual(btns[0]["type"], "primary")
        self.assertEqual(btns[1]["type"], "default")

    def test_ignored_flag_highlights_skip(self) -> None:
        """旧调用方传 is_ignored=True 时，等价于当前态度是「别推了」。"""
        btns = CardButtonConfig(is_ignored=True).buttons(_act("a1"))
        self.assertEqual(btns[2]["text"]["content"], "✓ 别推了")

    def test_join_button_present_by_default(self) -> None:
        """报名与「想去」是两件事：卡片上必须另有直接的「去报名」。"""
        btns = CardButtonConfig().buttons(_act("a1"))
        by_action = {b["value"]["action"]: b for b in btns}
        self.assertIn("sc_join", by_action)
        self.assertEqual(by_action["sc_join"]["text"]["content"], "去报名")
        # 三档按钮仍然都在
        for action in ("sc_want", "sc_maybe", "sc_skip"):
            self.assertIn(action, by_action)

    def test_join_button_hidden_when_not_joinable(self) -> None:
        """系列项目 / 已报名 / 状态不可报名的，不给「去报名」。"""
        series = _act("s1")
        series.data["itemCategory"] = "1"

        applied = _act("a2")
        applied.data["booleanRegistration"] = 1

        ended = _act("a3")
        ended.data["itemStatus"] = Status.APPLY_ENDED.code

        for activity in (series, applied, ended):
            actions = [b["value"]["action"]
                       for b in CardButtonConfig().buttons(activity)]
            self.assertNotIn("sc_join", actions, f"{activity.id} 不该有去报名")

    def test_join_button_can_be_disabled(self) -> None:
        """/sc_info 等已报名视图显式关掉。"""
        btns = CardButtonConfig(show_join=False).buttons(_act("a1"))
        self.assertNotIn("sc_join", [b["value"]["action"] for b in btns])

    def test_attitude_buttons_can_be_hidden(self) -> None:
        btns = CardButtonConfig(show_attitude=False, show_cancel=True).buttons(_act("a1"))
        actions = [b["value"]["action"] for b in btns]
        self.assertNotIn("sc_want", actions)
        self.assertIn("sc_cancel", actions)

    def test_activities_request_passes_attitude(self) -> None:
        from modules.secondclass.card_builder import ActivityListRequest, CardDisplayConfig

        req = ActivityListRequest(
            activities=[_act("a1")],
            attitudes={"a1": MAYBE},
        )
        card = ActivityCardBuilder().build_cards(req, CardDisplayConfig())[0]
        text = str(card)
        self.assertIn("✓ 再看看", text)


class AttitudeFilterTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AttitudeStore(Path(self._tmp.name) / "prefs.db")
        await self.store.initialize()

        class _FakePM:
            attitude_store = self.store

        self._pm = _FakePM()
        self._patch = patch.object(sc, "_ensure_preferences", return_value=self._pm)
        self._patch.start()

    async def asyncTearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    async def test_skip_hidden(self) -> None:
        await self.store.set_user("a1", SKIP)
        await self.store.set_user("a2", WANT)
        result = await sc._filter_hidden_by_attitude([_act("a1"), _act("a2")])
        self.assertEqual([a.id for a in result], ["a2"])

    async def test_unstated_shown(self) -> None:
        result = await sc._filter_hidden_by_attitude([_act("a1")])
        self.assertEqual([a.id for a in result], ["a1"])

    async def test_series_skip_hides_children(self) -> None:
        await self.store.set_user("s1", SKIP)
        children = [_act("c1", parent="s1"), _act("c2", parent="s1")]
        result = await sc._filter_hidden_by_attitude(children)
        self.assertEqual(result, [], "系列被标别推了，其子活动默认隐藏")

    async def test_child_explicit_verdict_overrides_series(self) -> None:
        """子活动自己表过态 → 更具体的优先，不被系列压制。"""
        await self.store.set_user("s1", SKIP)
        await self.store.set_user("c1", WANT)
        children = [_act("c1", parent="s1"), _act("c2", parent="s1")]
        result = await sc._filter_hidden_by_attitude(children)
        self.assertEqual([a.id for a in result], ["c1"])


class CardAttitudeActionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AttitudeStore(Path(self._tmp.name) / "prefs.db")
        await self.store.initialize()

        class _FakePM:
            attitude_store = self.store

            async def initialize(self):
                return None

            async def get_all_ignored_ids(self):
                return set()

        self._pm = _FakePM()
        self._patch = patch.object(sc, "_ensure_preferences", return_value=self._pm)
        self._patch.start()

    async def asyncTearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    async def test_maybe_only_writes_attitude(self) -> None:
        with patch.object(sc, "_fetch_activity", AsyncMock()) as fetch:
            result = await sc._card_set_attitude("a1", "活动", MAYBE)
        fetch.assert_not_called()
        self.assertEqual((await self.store.get("a1")).user_verdict, MAYBE)
        self.assertIn("再看看", result["toast"]["content"])

    async def test_skip_writes_attitude(self) -> None:
        await sc._card_set_attitude("a1", "活动", SKIP)
        self.assertEqual((await self.store.get("a1")).user_verdict, SKIP)

    async def test_want_only_records_attitude(self) -> None:
        bot = MagicMock(send_card=AsyncMock())
        with patch.object(sc, "_fetch_activity", AsyncMock()) as fetch, \
                patch.object(sc, "_attempt_enroll", AsyncMock()) as attempt, \
                patch.object(sc, "_bot", bot):
            result = await sc._card_set_attitude("a1", "活动", WANT)
        fetch.assert_not_awaited()
        attempt.assert_not_awaited()
        bot.send_card.assert_not_awaited()
        self.assertEqual((await self.store.get("a1")).user_verdict, WANT)
        self.assertIn("去报名", result["toast"]["content"])

    async def test_full_join_only_offers_choice_then_explicitly_enables_auto(self) -> None:
        activity = _act("a1")
        activity.data["applyNum"] = 100
        bot = MagicMock(send_card=AsyncMock(return_value=True), send_text=AsyncMock())
        queue = MagicMock(add=AsyncMock(), remove=AsyncMock())
        with patch.object(sc, "_auth", object()), patch.object(sc, "_bot", bot), \
                patch.object(sc, "_fetch_activity", AsyncMock(return_value=activity)), \
                patch.object(sc, "_find_conflict_for", AsyncMock(return_value=None)), \
                patch.object(sc, "_ensure_enroll_queue", return_value=queue):
            result = await sc._card_join("a1", "活动", "owner")
            queue.add.assert_not_awaited()
            self.assertIsNone(await self.store.get("a1"))
            card = bot.send_card.await_args.args[0]
            actions = [b["value"] for el in card["elements"] for b in el.get("actions", [])]
            self.assertEqual([a["action"] for a in actions], ["sc_want_remind", "sc_want_queue", "sc_want_decline"])
            for payload, operator in ((actions[1], "intruder"), ({**actions[1], "activity_id": "other"}, "owner"),
                                      ({**actions[1], "ticket": ""}, "owner")):
                denied = await sc._on_sc_card_action(payload, "card", operator)
                self.assertEqual(denied["toast"]["type"], "error")
            queue.add.assert_not_awaited()
            accepted = await sc._on_sc_card_action(actions[1], "card", "owner")
            again = await sc._on_sc_card_action(actions[1], "card", "owner")
            queue.add.assert_awaited_once_with("a1", mode="auto", owner="", activity_name="活动")
        self.assertIn("满", result["toast"]["content"])
        self.assertIn("已授权", accepted["toast"]["content"])
        self.assertEqual(again["toast"]["type"], "error")


    async def test_join_does_not_write_attitude(self) -> None:
        """「去报名」只报名，不该顺手打上「想去」。"""
        from modules.secondclass.enroll_service import EnrollOutcome, EnrollStatus

        outcome = EnrollOutcome(EnrollStatus.OK, "活动", "✅ 已报名")
        with patch.object(sc, "_auth", object()), \
                patch.object(sc, "_bot", object()), \
                patch.object(sc, "_fetch_activity", AsyncMock(return_value=_act("a1"))), \
                patch.object(sc, "_attempt_enroll", AsyncMock(return_value=outcome)), \
                patch.object(sc, "_after_enroll_success", AsyncMock()) as after:
            result = await sc._card_join("a1", "活动")

        self.assertIn("报名成功", result["toast"]["content"])
        record = await self.store.get("a1")
        self.assertIsNone(record, "去报名不该在态度表里留下任何记录")
        after.assert_awaited_once()


    async def test_schedule_conflict_sends_only_card(self) -> None:
        """课表冲突只发确认卡片——文字和卡片说的是同一件事，不该两条都发。"""
        from modules.secondclass.enroll_service import EnrollOutcome, EnrollStatus

        outcome = EnrollOutcome(
            EnrollStatus.SCHEDULE_CONFLICT, "活动",
            "⚠️《活动》与你的上课时段重叠（与周二的配置时间冲突 (7:00-18:30)），确认仍要报名？",
            detail="与周二的配置时间冲突 (7:00-18:30)",
        )
        sent: list[str] = []

        class _Bot:
            async def send_text(self, text):
                sent.append(text)

        with patch.object(sc, "_auth", object()), \
                patch.object(sc, "_bot", _Bot()), \
                patch.object(sc, "_fetch_activity", AsyncMock(return_value=_act("a1"))), \
                patch.object(sc, "_attempt_enroll", AsyncMock(return_value=outcome)), \
                patch.object(sc, "_send_schedule_confirm_card", AsyncMock(return_value=True)) as card:
            result = await sc._card_join("a1", "活动")

        card.assert_awaited_once()
        self.assertEqual(sent, [], "课表冲突不该再补一条同样的文字")
        self.assertIn("冲突", result["toast"]["content"])


class ScheduleConfirmTest(unittest.IsolatedAsyncioTestCase):
    async def test_confirm_passes_flag_to_service(self) -> None:
        from modules.secondclass.enroll_service import EnrollOutcome, EnrollStatus

        seen = {}

        class _Service:
            async def attempt(self, activity, *, confirm_schedule=False):
                seen["confirm"] = confirm_schedule
                return EnrollOutcome(EnrollStatus.OK, "活动", "✅ 已报名")

        act = _act("a1")
        with patch.object(sc, "_auth", object()), patch.object(sc, "_bot", object()), \
                patch.object(sc, "_fetch_activity", AsyncMock(return_value=act)), \
                patch.object(sc, "_after_enroll_success", AsyncMock()), \
                patch.object(sc, "_build_enroll_service", return_value=_Service()):
            token = sc._issue_confirmation("schedule", act, "owner")
            result = await sc._on_sc_card_action(
                {"action": "sc_confirm_schedule", "activity_id": "a1", "ticket": token}, "card", "owner",
            )

        self.assertTrue(seen["confirm"], "确认卡片必须带 confirm_schedule=True")
        self.assertIn("报名成功", result["toast"]["content"])


class TextConfirmationTest(unittest.IsolatedAsyncioTestCase):
    async def test_join_does_not_follow_replaced_displayed_list(self) -> None:
        with patch.object(sc, "_auth", object()), patch.object(sc, "_bot", object()), \
                patch.object(sc, "_displayed_activities", [_act("a1", "第一项")]), \
                patch.object(sc, "_card_join", AsyncMock(return_value={"toast": {"content": "ok"}})) as join:
            preview = await sc.ScJoinHandler().handle(["1"])
            self.assertIn("第一项", preview)
            token = preview.split("/sc_confirm_join ", 1)[1].split("（", 1)[0]
            sc._displayed_activities = [_act("a2", "另一项")]
            self.assertIn("失效", await sc.ScConfirmJoinHandler().handle(["1"]))
            self.assertIn("失效", await sc.ScCancelHandler().handle(["confirm", token]))
            self.assertEqual(await sc.ScConfirmJoinHandler().handle([token]), "ok")
            self.assertIn("失效", await sc.ScConfirmJoinHandler().handle([token]))
            join.assert_awaited_once_with("a1", "第一项")

    async def test_expiration_and_account_change_stop_confirmation(self) -> None:
        activity = _act("a1")
        with patch.object(sc, "_auth", object()), patch.object(sc, "_bot", object()), \
                patch.object(sc, "_account_owner", return_value="account-one") as owner, \
                patch.object(sc.time, "monotonic", return_value=100) as clock, \
                patch.object(sc, "_card_join", AsyncMock()) as join:
            token = sc._issue_confirmation("join", activity)
            owner.return_value = "account-two"
            self.assertIn("失效", await sc.ScConfirmJoinHandler().handle([token]))
            owner.return_value = "account-one"
            clock.return_value = 400
            self.assertIn("失效", await sc.ScConfirmJoinHandler().handle([token]))
            join.assert_not_awaited()

    def test_confirmation_is_not_logged(self) -> None:
        from src.bot.client import _mask_message_text

        for form in ("/sc_confirm_join secret", "/sc confirm_join secret", "/sc_cancel confirm secret"):
            self.assertNotIn("secret", _mask_message_text(form))

    async def test_queue_remove_clears_pending_tracking_confirmation(self) -> None:
        from modules.secondclass.enroll_queue import AUTO, EnrollQueueStore

        with tempfile.TemporaryDirectory() as tmp:
            queue = EnrollQueueStore(Path(tmp) / "queue.db")
            await queue.add("a1", mode=AUTO, activity_name="活动")
            with patch.object(sc, "_ensure_enroll_queue", return_value=queue):
                token = sc._issue_confirmation("vacancy", _act("a1"), "owner")
                handler = sc.ScQueueHandler()
                self.assertIn("自动候补", await handler.handle([]))
                self.assertIn("已停止", await handler.handle(["remove", "a1"]))
                result = await sc._on_sc_card_action(
                    {"action": "sc_want_queue", "activity_id": "a1", "ticket": token}, "card", "owner",
                )
                self.assertEqual(result["toast"]["type"], "error")
                self.assertIsNone(await queue.get("a1"))


class PreferenceHandlerTest(unittest.IsolatedAsyncioTestCase):
    """旧 /sc_preference 读旧表且拒绝中文参数；现在必须按三档工作。"""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AttitudeStore(Path(self._tmp.name) / "prefs.db")
        await self.store.initialize()

        class _FakePM:
            attitude_store = self.store

            async def initialize(self):
                return None

            async def get_all_ignored_ids(self):
                return set()

        self.activities = [_act("a1"), _act("a2"), _act("a3")]

        async def _get_by_ids(_self, _db, ids):
            return [a for a in self.activities if a.id in set(ids)]

        self._patches = [
            patch.object(sc, "_ensure_preferences", return_value=_FakePM()),
            patch.object(sc, "_get_latest_db", return_value=Path(self._tmp.name) / "snap.db"),
            patch("modules.secondclass.db.ActivityRepository.get_by_ids", _get_by_ids),
            patch.object(sc, "_save_displayed", AsyncMock()),
            patch.object(sc, "_card_builder"),
        ]
        started = [item.start() for item in self._patches]
        builder = started[-1]
        builder.build_cards.return_value = []
        self.builder = builder

    async def asyncTearDown(self) -> None:
        for item in self._patches:
            item.stop()
        self._tmp.cleanup()

    async def test_chinese_argument_is_accepted(self) -> None:
        await self.store.set_user("a1", WANT)
        handler = sc.ScPreferenceHandler()
        result = await handler.handle(["想去"])
        self.assertEqual(result, "", "命中文档时应发卡片而不是报错")
        self.builder.build_cards.assert_called_once()
        title = self.builder.build_cards.call_args[0][0].title
        self.assertIn("想去", title)
        self.assertIn("你设 1", title)

    async def test_summary_counts_user_vs_ai(self) -> None:
        await self.store.set_user("a1", WANT)
        await self.store.set_ai("a2", WANT)
        await self.store.set_ai("a3", SKIP)
        handler = sc.ScPreferenceHandler()

        text = await handler.handle([])
        self.assertIn("想去 2（你设 1 / AI 1）", text)
        self.assertIn("别推了 1（你设 0 / AI 1）", text)

    async def test_unknown_argument_reports_usage(self) -> None:
        handler = sc.ScPreferenceHandler()
        text = await handler.handle(["乱写"])
        self.assertIn("用法", text)


if __name__ == "__main__":
    unittest.main()


class LegacyIgnoreSyncTest(unittest.IsolatedAsyncioTestCase):
    """三档态度与旧的 interested/ignored 两套存储的双向同步。

    态度改造后卡片走 `activity_attitude`，但旧的两张表**仍然参与筛选**
    （filters.py 第 4 步 IgnoreFilter / restore_interested）。于是出现
    两种"看着成功其实没生效"：

      - 卡片点「再去看看」→ 态度改了，id 还在 ignored_activities
      - `/sc_interested` 恢复 → 只写 interested_activities，态度仍是 skip
    """

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "prefs.db"
        self.store = AttitudeStore(self.db)
        await self.store.initialize()

        from modules.secondclass import UserPreferenceManager
        self.pm = UserPreferenceManager(self.db)
        await self.pm.initialize()

        outer = self

        class _FakePM:
            attitude_store = self.store

            async def initialize(self):
                return None

            async def get_all_ignored_ids(self):
                return await outer.pm.get_all_ignored_ids()

            async def remove_ignored(self, aid):
                return await outer.pm.remove_ignored(aid)

        self._patch = patch.object(sc, "_ensure_preferences", return_value=_FakePM())
        self._patch.start()

    async def asyncTearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    async def test_non_skip_verdict_clears_legacy_ignore(self) -> None:
        """卡片点「再去看看」要把 id 从旧忽略表摘掉，否则列表里仍然被滤。"""
        await self.pm.add_ignored("a1")
        self.assertIn("a1", await self.pm.get_all_ignored_ids())

        with patch.object(sc, "_fetch_activity", AsyncMock()):
            await sc._card_set_attitude("a1", "活动", MAYBE)

        self.assertNotIn("a1", await self.pm.get_all_ignored_ids())
        self.assertEqual((await self.store.get("a1")).user_verdict, MAYBE)

    async def test_skip_verdict_keeps_legacy_ignore(self) -> None:
        """点「别推了」不需要动旧表（它本来就该在这个表里语义上等价）。"""
        with patch.object(sc, "_fetch_activity", AsyncMock()):
            await sc._card_set_attitude("a1", "活动", SKIP)
        self.assertEqual((await self.store.get("a1")).user_verdict, SKIP)

    async def test_revive_turns_skip_into_maybe(self) -> None:
        """`/sc_interested` 恢复时，skip 的活动要变成「再看看」才真的可见。"""
        await self.store.set_user("a1", SKIP)
        await self.store.set_user("a2", MAYBE)
        await self.store.set_user("a3", WANT)

        changed = await sc._revive_attitudes(
            MagicMock(attitude_store=self.store), ["a1", "a2", "a3"]
        )

        self.assertEqual(changed, 1, "只改 skip 的那一个")
        self.assertEqual((await self.store.get("a1")).user_verdict, MAYBE)
        self.assertEqual((await self.store.get("a2")).user_verdict, MAYBE,
                         "已是的不能动，也不该算进 changed")
        self.assertEqual((await self.store.get("a3")).user_verdict, WANT)

    async def test_revive_skips_ai_only_skip_when_user_wants(self) -> None:
        """用户亲手标了想去、AI 判 skip → 有效值是想去，不该被降级。"""
        await self.store.set_ai("a1", SKIP, "不感兴趣")
        await self.store.set_user("a1", WANT)

        changed = await sc._revive_attitudes(
            MagicMock(attitude_store=self.store), ["a1"]
        )

        self.assertEqual(changed, 0)
        self.assertEqual((await self.store.get("a1")).user_verdict, WANT)

    async def test_revive_handles_missing_record(self) -> None:
        """没有态度记录的活动不该报错。"""
        changed = await sc._revive_attitudes(
            MagicMock(attitude_store=self.store), ["nonexistent"]
        )
        self.assertEqual(changed, 0)
