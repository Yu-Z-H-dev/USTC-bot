"""第二类输出整改的回归测试。

覆盖四件事：
1. 富文本清洗（`to_plain_text` / `truncate_text`）——后端的 `conceive`
   字段携带大量 `<br />`、`&nbsp;`、`&ldquo;`，直接进飞书会变乱码；
2. 卡片首屏不再有「共 N 个活动」说明行；
3. 分页标题压成「（N 个 · 1/2）」，不再出现双层括号；
4. `/sc_info` 按状态分段，且隐藏「已结项 / 学时已通过」。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

import modules.secondclass as sc
from modules.secondclass.card_builder import (
    ActivityCardBuilder,
    ActivityListRequest,
    CardButtonConfig,
    CardDisplayConfig,
)
from modules.secondclass.view import to_plain_text, truncate_text


# ── 富文本清洗 ──────────────────────────────

class PlainTextTest(unittest.TestCase):
    def test_br_becomes_newline(self) -> None:
        self.assertEqual(to_plain_text("第一段<br />第二段"), "第一段\n第二段")
        self.assertEqual(to_plain_text("第一段<br>第二段"), "第一段\n第二段")
        self.assertEqual(to_plain_text("第一段<BR/>第二段"), "第一段\n第二段")

    def test_entities_unescaped(self) -> None:
        self.assertEqual(to_plain_text("2026年&ldquo;蜗壳&rdquo;"), "2026年“蜗壳”")
        self.assertEqual(to_plain_text("a&nbsp;b"), "a b")
        self.assertEqual(to_plain_text("A&amp;B"), "A&B")
        self.assertEqual(to_plain_text("1&mdash;2"), "1—2")

    def test_other_tags_stripped(self) -> None:
        self.assertEqual(to_plain_text("<p>正文</p>"), "正文")
        self.assertEqual(to_plain_text("正常<span style='x'>文字</span>"), "正常文字")

    def test_escaped_tag_stays_literal(self) -> None:
        """`&lt;b&gt;` 是用户想显示的字面量，不能被当成标签删掉。"""
        self.assertEqual(to_plain_text("&lt;b&gt;不是标签&lt;/b&gt;"), "<b>不是标签</b>")

    def test_blank_lines_collapsed(self) -> None:
        self.assertEqual(to_plain_text("a<br /><br /><br />b"), "a\nb")

    def test_line_leading_space_trimmed(self) -> None:
        """`&nbsp;一、&nbsp;活动概况` → 行首不留空格。"""
        self.assertEqual(to_plain_text("&nbsp;一、&nbsp;活动概况"), "一、 活动概况")

    def test_empty_inputs(self) -> None:
        self.assertEqual(to_plain_text(None), "")
        self.assertEqual(to_plain_text(""), "")

    def test_no_entity_left_after_clean(self) -> None:
        raw = "&nbsp;&nbsp;一、 &nbsp;活动概况<br /><br />地点：中区<br />&ldquo;引用&rdquo;"
        out = to_plain_text(raw)
        self.assertNotIn("<br", out)
        self.assertNotIn("&nbsp;", out)
        self.assertNotIn("&ldquo;", out)


class TruncateTest(unittest.TestCase):
    def test_short_text_untouched(self) -> None:
        self.assertEqual(truncate_text("短文本"), "短文本")

    def test_default_limit_covers_real_data(self) -> None:
        """实测最长构想 507 字；默认上限必须能装下。"""
        from modules.secondclass.view import DETAIL_TEXT_LIMIT

        self.assertGreater(DETAIL_TEXT_LIMIT, 507)
        self.assertEqual(truncate_text("字" * 507), "字" * 507)

    def test_long_text_gets_ellipsis_and_total(self) -> None:
        """截断时标出原文总字数，让用户知道后面还有多少。"""
        out = truncate_text("字" * 300, 200)
        self.assertTrue(out.startswith("字" * 200))
        self.assertTrue(out.endswith("…（全文 300 字）"))

    def test_truncation_marker_not_counted_as_content(self) -> None:
        """正文部分严格是 limit 个字，标记不掺进正文。"""
        out = truncate_text("字" * 300, 200)
        body = out.split("…")[0]
        self.assertEqual(len(body), 200)

    def test_never_cuts_entity(self) -> None:
        """先清洗再截断——截断点上不能出现残缺的 `&ldquo;`。"""
        raw = "字" * 190 + "&ldquo;" + "字" * 100
        out = truncate_text(to_plain_text(raw), 200)
        self.assertNotIn("&", out)
        self.assertNotIn(";", out)

    def test_limit_zero_means_no_truncation(self) -> None:
        self.assertEqual(truncate_text("字" * 5000, 0), "字" * 5000)


# ── 卡片首屏与分页标题 ───────────────────────

def _act(aid: str, name: str, *, status: Status = Status.APPLYING) -> SecondClass:
    data = {
        "id": aid,
        "itemName": name,
        "itemStatus": status.code,
        "itemCategory": "0",
        "form": "0",
        "conceive": "",
        "validHour": 1,
        "peopleNum": 0,
        "applyNum": 0,
        "booleanRegistration": 0,
        "st": "2026-11-05 19:00:00",
        "et": "2026-11-05 21:00:00",
    }
    obj = SecondClass(aid, {"id": aid})
    obj.data.clear()
    obj.data.update(data)
    return obj


class CardLayoutTest(unittest.TestCase):
    def setUp(self) -> None:
        self.builder = ActivityCardBuilder()
        self.config = CardDisplayConfig(max_activities_per_card=2)
        self.btn = CardButtonConfig(show_attitude=False)

    def test_no_count_row_on_card(self) -> None:
        """首屏直接是活动面板，不再有「共 N 个活动」。"""
        acts = [_act("a1", "活动一"), _act("a2", "活动二")]
        cards = self.builder.build_cards(
            ActivityListRequest(activities=acts, title="可报名活动（2 个）", button_config=self.btn),
            self.config,
        )
        self.assertEqual(len(cards), 1)
        elements = cards[0]["elements"]
        self.assertEqual(elements[0]["tag"], "collapsible_panel")
        joined = str(elements)
        self.assertNotIn("个活动", joined)
        self.assertNotIn('"hr"', joined)

    def test_page_title_single_bracket(self) -> None:
        acts = [_act(f"a{i}", f"活动{i}") for i in range(5)]
        cards = self.builder.build_cards(
            ActivityListRequest(activities=acts, title="可报名活动（5 个）", button_config=self.btn),
            self.config,
        )
        titles = [c["header"]["title"]["content"] for c in cards]
        self.assertEqual(len(cards), 3)
        self.assertEqual(titles[0], "可报名活动（5 个 · 1/3）")
        self.assertEqual(titles[2], "可报名活动（5 个 · 3/3）")
        for title in titles:
            self.assertNotIn("）（", title)

    def test_no_page_number_for_single_card(self) -> None:
        acts = [_act("a1", "活动一")]
        cards = self.builder.build_cards(
            ActivityListRequest(activities=acts, title="可报名活动（1 个）", button_config=self.btn),
            self.config,
        )
        self.assertEqual(cards[0]["header"]["title"]["content"], "可报名活动（1 个）")


# ── /sc_info 状态分段 ────────────────────────

class InfoSegmentTest(unittest.TestCase):
    def test_hidden_completed_statuses(self) -> None:
        self.assertIn(Status.FINISHED, sc._INFO_HIDDEN_STATUSES)
        self.assertIn(Status.HOUR_APPROVED, sc._INFO_HIDDEN_STATUSES)
        # 「学时驳回」需要跟进，不能被藏
        self.assertNotIn(Status.HOUR_REJECTED, sc._INFO_HIDDEN_STATUSES)

    def test_segment_names_cover_every_status(self) -> None:
        for status in Status:
            if status in sc._INFO_HIDDEN_STATUSES:
                continue
            name = sc._info_segment_name(status)
            self.assertIn(name, {n for n, _ in sc._INFO_SEGMENTS},
                          f"{status.name} 没有归属分段")

    def test_grouping_order_and_empty_segments(self) -> None:
        acts = [
            _act("h1", "公示中活动", status=Status.HOUR_PUBLIC),
            _act("a1", "报名中活动", status=Status.APPLYING),
            _act("e1", "报名结束活动", status=Status.APPLY_ENDED),
        ]
        segments = sc._group_enrolled_by_status(acts)
        self.assertEqual([name for name, _ in segments],
                         ["正在报名", "报名结束（待参加）", "学时公示"])
        self.assertEqual([a.id for a in segments[0][1]], ["a1"])

    def test_finished_excluded_from_display(self) -> None:
        """调用方负责先过滤；这里锁定「过滤后已结项确实不在分段里」。"""
        acts = [
            _act("a1", "报名中", status=Status.APPLYING),
            _act("f1", "已结项", status=Status.FINISHED),
        ]
        kept = [a for a in acts if a.status not in sc._INFO_HIDDEN_STATUSES]
        segments = sc._group_enrolled_by_status(kept)
        ids = [a.id for _, items in segments for a in items]
        self.assertEqual(ids, ["a1"])

    def test_unknown_status_falls_back_to_other(self) -> None:
        self.assertEqual(sc._info_segment_name(None), "其他")
        self.assertEqual(sc._info_segment_name(Status.ABNORMAL), "其他")


class InfoHandlerTest(unittest.IsolatedAsyncioTestCase):
    """`/sc_info` 全量输出：分段发卡、隐藏已完成、不再单独发提交作品文字块。"""

    async def asyncSetUp(self) -> None:
        self.sent_texts: list[str] = []
        self.built: list[ActivityListRequest] = []

        class _FakeBot:
            async def send_text(self, text):
                self_outer.sent_texts.append(text)

            async def send_card(self, card):
                return None

        self_outer = self
        bot = _FakeBot()

        class _FakeStore:
            async def effective_map(self, ids):
                return {}

        class _FakePM:
            attitude_store = _FakeStore()
            db_path = Path("/tmp/prefs.db")

            async def initialize(self):
                return None

            async def get_all_ignored_ids(self):
                return set()

        class _FakeBuilder:
            def build_cards(self, request, config):
                self_outer.built.append(request)
                return []

        self.activities = [
            _act("a1", "报名中", status=Status.APPLYING),
            _act("a2", "报名结束", status=Status.APPLY_ENDED),
            _act("f1", "已结项", status=Status.FINISHED),
            _act("h1", "学时已通过", status=Status.HOUR_APPROVED),
            _act("r1", "学时驳回", status=Status.HOUR_REJECTED),
        ]

        async def _list_enrolled(_self, _db):
            return self_outer.activities

        async def _build_info_view(_db_path, _auth, *, hide_statuses):
            kept = [a for a in self_outer.activities if a.status not in hide_statuses]
            return kept, {}, "缓存", True

        self._patches = [
            patch.object(sc, "_bot", bot),
            patch.object(sc, "_get_latest_db", return_value=Path("/tmp/snap.db")),
            patch.object(sc, "_ensure_preferences", return_value=_FakePM()),
            patch.object(sc, "_save_displayed", AsyncMock()),
            patch.object(sc, "_card_builder", _FakeBuilder()),
            patch.object(sc.sc_my_hours, "initialize", AsyncMock()),
            patch.object(sc.sc_my_hours, "build_info_view", _build_info_view),
            patch("modules.secondclass.db.ActivityRepository.list_enrolled", _list_enrolled),
        ]
        for item in self._patches:
            item.start()

    async def asyncTearDown(self) -> None:
        for item in self._patches:
            item.stop()

    async def test_segments_sent_in_order(self) -> None:
        await sc.ScInfoHandler().handle([])
        titles = [req.title for req in self.built]
        self.assertEqual(titles, [
            "正在报名（1 个）",
            "报名结束（待参加）（1 个）",
            "学时驳回（1 个）",
        ])

    async def test_completed_statuses_hidden(self) -> None:
        await sc.ScInfoHandler().handle([])
        names = [a.name for req in self.built for a in req.activities]
        self.assertNotIn("已结项", names)
        self.assertNotIn("学时已通过", names)

    async def test_no_separate_submit_block(self) -> None:
        """只发一条汇总 + 各段卡片，不再有提交作品文字块。"""
        await sc.ScInfoHandler().handle([])
        self.assertEqual(len(self.sent_texts), 1)
        self.assertIn("已报名活动", self.sent_texts[0])
        self.assertNotIn("提交作品", self.sent_texts[0])

    async def test_arguments_ignored(self) -> None:
        """子命令已删除：带任何参数都走同一套全量输出。"""
        await sc.ScInfoHandler().handle(["结项"])
        self.assertEqual(len(self.built), 3)

    async def test_empty_after_filter(self) -> None:
        self.activities = [_act("f1", "已结项", status=Status.FINISHED)]
        text = await sc.ScInfoHandler().handle([])
        self.assertIn("暂无已报名活动", text)
        self.assertEqual(self.built, [])


class ButtonStatusGateTest(unittest.TestCase):
    """按钮按活动状态收敛：报名截止后取消报名无效。"""

    def setUp(self) -> None:
        self.cfg = CardButtonConfig(
            show_attitude=False, show_join=False, show_cancel=True,
        )

    def _actions(self, status: Status) -> set[str]:
        activity = _act("a1", "活动", status=status)
        activity.data["booleanRegistration"] = 1
        return {b["value"]["action"] for b in self.cfg.buttons(activity)}


    def test_applying_allows_cancel(self) -> None:
        self.assertIn("sc_cancel", self._actions(Status.APPLYING))

    def test_apply_ended_blocks_cancel(self) -> None:
        self.assertNotIn("sc_cancel", self._actions(Status.APPLY_ENDED))

    def test_hour_public_blocks_cancel(self) -> None:
        self.assertNotIn("sc_cancel", self._actions(Status.HOUR_PUBLIC))

    def test_later_stages_block_cancel(self) -> None:
        for status in (Status.HOUR_APPEND_PUBLIC, Status.PUBLIC_ENDED,
                       Status.HOUR_APPLYING, Status.HOUR_APPROVED, Status.FINISHED):
            self.assertNotIn("sc_cancel", self._actions(status), f"{status.name} 不该有取消报名")

    def test_unknown_status_keeps_old_behaviour(self) -> None:
        """状态读不出来时保守保留按钮，别把功能悄悄删掉。"""
        activity = _act("a1", "活动")
        activity.data.pop("itemStatus", None)
        actions = {b["value"]["action"] for b in self.cfg.buttons(activity)}
        self.assertIn("sc_cancel", actions)


class SearchHandlerTest(unittest.IsolatedAsyncioTestCase):
    """`/sc_search` 必须把当前态度传进卡片，否则三个按钮永远显示未选中。"""

    async def asyncSetUp(self) -> None:
        self.built: list[ActivityListRequest] = []

        class _FakeBot:
            async def send_text(self, text):
                return None

            async def send_card(self, card):
                return None

        class _FakeStore:
            async def effective_map(self, ids):
                return {"a1": "skip"}

        class _FakePM:
            attitude_store = _FakeStore()

            async def initialize(self):
                return None

            async def get_all_ignored_ids(self):
                return set()

        class _FakeBuilder:
            def build_cards(self, request, config):
                self_outer.built.append(request)
                return []

        self_outer = self
        self.activities = [_act("a1", "搜索结果")]

        async def _search(_self, _db, _keyword):
            return self_outer.activities

        async def _update(_auth, acts):
            return acts

        self._patches = [
            patch.object(sc, "_bot", _FakeBot()),
            patch.object(sc, "_auth", object()),
            patch.object(sc, "_get_latest_db", return_value=Path("/tmp/snap.db")),
            patch.object(sc, "_ensure_preferences", return_value=_FakePM()),
            patch.object(sc, "_save_displayed", AsyncMock()),
            patch.object(sc, "_card_builder", _FakeBuilder()),
            patch.object(sc, "_filter_hidden_by_attitude",
                         AsyncMock(side_effect=lambda acts, **_kw: acts)),
            patch("modules.secondclass.db.ActivityRepository.search", _search),
            patch("modules.secondclass.service.update_activities_batch", _update),
        ]
        for item in self._patches:
            item.start()

    async def asyncTearDown(self) -> None:
        for item in self._patches:
            item.stop()

    async def test_attitudes_passed_to_card(self) -> None:
        await sc.ScSearchHandler().handle(["关键词"])
        self.assertEqual(len(self.built), 1)
        self.assertEqual(self.built[0].attitudes, {"a1": "skip"})


if __name__ == "__main__":
    unittest.main()
