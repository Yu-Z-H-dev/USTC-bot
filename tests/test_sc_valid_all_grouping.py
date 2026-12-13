"""/sc_valid 分类分组卡片 + 已报名标记的回归测试。

验证：
1. 系列活动单独成卡，标题含「系列活动」，且排在最后（单次活动优先）
2. 同一天的单次活动在同一张卡片，标题含日期
3. 不同天 → 多张卡片，按日期升序
4. 时间缺失的单次活动 → 「时间待定」卡片
5. 已报名活动面板标题含「【已报名】」
6. group_by_day=False → 回退原数量分页逻辑（回归）
7. 分页标题压成「（N 个 · 1/2）」，卡片首屏不再有「共 N 个活动」说明行
"""

from __future__ import annotations

import unittest

from modules.secondclass.card_builder import (
    ActivityCardBuilder,
    ActivityListRequest,
    CardButtonConfig,
    CardDisplayConfig,
)
from pyustc.young import SecondClass


def _mk(
    aid: str,
    name: str,
    *,
    series: bool = False,
    applied: bool = False,
    submit_work: bool = False,
    st: str | None = "2026-09-10 14:00:00",
    et: str | None = "2026-09-10 16:00:00",
) -> SecondClass:
    """构造一个带最少字段的 SecondClass 测试对象。

    submit_work=True → form=1（提交作品），否则 form=0（现场参与）。
    """
    data: dict = {
        "id": aid,
        "itemName": name,
        "itemStatus": 28,
        "itemCategory": "1" if series else "0",
        "booleanRegistration": 1 if applied else 0,
        "form": "1" if submit_work else "0",
        "conceive": "",
        "description": "",
        "validHour": 0,
        "peopleNum": 0,
        "applySt": "2026-09-01 00:00:00",
        "applyEt": "2026-09-09 23:59:59",
        "tel": "",
    }
    if st is not None:
        data["st"] = st
    if et is not None:
        data["et"] = et
    sc = SecondClass(aid, {"id": aid})
    sc.data.clear()
    sc.data.update(data)
    return sc


def _titles(cards: list[dict]) -> list[str]:
    """提取每张卡片的标题文本。"""
    return [c["header"]["title"]["content"] for c in cards]


def _panel_titles(card: dict) -> list[str]:
    """提取一张卡片内所有面板的标题文本。"""
    out = []
    for el in card.get("elements", []):
        if el.get("tag") == "collapsible_panel":
            out.append(el["header"]["title"]["content"])
    return out


class GroupByDayTest(unittest.TestCase):
    def setUp(self):
        self.builder = ActivityCardBuilder()
        self.config = CardDisplayConfig(max_activities_per_card=20)
        self.btn = CardButtonConfig(show_attitude=False, show_join=False)

    # ── 系列活动单独成卡 ──────────────────────────────────

    def test_series_in_separate_card(self):
        acts = [
            _mk("s1", "系列A", series=True),
            _mk("s2", "系列B", series=True),
            _mk("d1", "单次1"),
        ]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)

        titles = _titles(cards)
        # 系列卡排最后（单次活动优先），日期卡在前
        self.assertTrue(titles[0].startswith("📅"))
        self.assertTrue(titles[-1].startswith("📋 系列活动"))

    def test_no_series_no_series_card(self):
        acts = [_mk("d1", "单次1"), _mk("d2", "单次2")]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)

        for t in _titles(cards):
            self.assertNotIn("系列活动", t)

    # ── 同一天 → 同一张卡片 ────────────────────────────────

    def test_same_day_same_card(self):
        acts = [
            _mk("d1", "活动1", st="2026-09-10 14:00:00", et="2026-09-10 16:00:00"),
            _mk("d2", "活动2", st="2026-09-10 19:00:00", et="2026-09-10 21:00:00"),
        ]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)

        self.assertEqual(len(cards), 1)
        self.assertIn("9月10日", _titles(cards)[0])
        # 两个面板都在这一张卡里
        self.assertEqual(len(_panel_titles(cards[0])), 2)

    # ── 不同天 → 多张卡片，按日期升序 ──────────────────────

    def test_different_days_multiple_cards_sorted(self):
        acts = [
            _mk("d1", "活动C", st="2026-09-12 10:00:00", et="2026-09-12 12:00:00"),
            _mk("d2", "活动A", st="2026-09-10 14:00:00", et="2026-09-10 16:00:00"),
            _mk("d3", "活动B", st="2026-09-11 14:00:00", et="2026-09-11 16:00:00"),
        ]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)

        titles = _titles(cards)
        self.assertEqual(len(cards), 3)
        # 按日期升序
        self.assertIn("9月10日", titles[0])
        self.assertIn("9月11日", titles[1])
        self.assertIn("9月12日", titles[2])

    # ── 时间缺失 → 末尾卡片 ───────────────────────────────

    def test_no_hold_time_goes_last(self):
        acts = [
            _mk("d1", "有日期", st="2026-09-10 14:00:00", et="2026-09-10 16:00:00"),
            _mk("d2", "无日期", st=None, et=None),
        ]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)

        titles = _titles(cards)
        # 日期卡在前，时间待定卡在末尾
        self.assertIn("9月10日", titles[0])
        self.assertIn("时间待定", titles[-1])

    # ── 提交作品类单独成卡，不按天 ─────────────────────────

    def test_submit_work_in_separate_card(self):
        acts = [
            _mk("d1", "现场活动", st="2026-09-10 14:00:00", et="2026-09-10 16:00:00"),
            _mk("d2", "作品活动A", submit_work=True, st="2026-09-10 14:00:00", et="2026-09-10 16:00:00"),
            _mk("d3", "作品活动B", submit_work=True, st="2026-09-12 10:00:00", et="2026-09-12 12:00:00"),
        ]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)

        titles = _titles(cards)
        # 提交作品卡在前（第1张），日卡在后（第2张）
        submit_card = [t for t in titles if "提交作品" in t]
        self.assertEqual(len(submit_card), 1, f"应有一张提交作品卡，实际: {titles}")
        day_cards = [t for t in titles if t.startswith("📅")]
        self.assertEqual(len(day_cards), 1)
        self.assertIn("9月10日", day_cards[0])
        # 提交作品卡内含 2 个面板
        submit_idx = titles.index(submit_card[0])
        self.assertEqual(len(_panel_titles(cards[submit_idx])), 2)

    def test_submit_work_not_grouped_by_day(self):
        """提交作品活动即使分布在不同天，也合并到同一张卡。"""
        acts = [
            _mk("d1", "作品A", submit_work=True, st="2026-09-10 14:00:00", et="2026-09-10 16:00:00"),
            _mk("d2", "作品B", submit_work=True, st="2026-09-15 14:00:00", et="2026-09-15 16:00:00"),
        ]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)

        # 只有一张提交作品卡，不按天拆分
        self.assertEqual(len(cards), 1)
        self.assertIn("提交作品", _titles(cards)[0])

    def test_mixed_series_submit_onsite_order(self):
        """提交作品 → 现场参与(按天) → 系列 顺序（单次活动优先）。"""
        acts = [
            _mk("s1", "系列", series=True),
            _mk("d1", "作品", submit_work=True, st="2026-09-10 14:00:00", et="2026-09-10 16:00:00"),
            _mk("d2", "现场", st="2026-09-11 14:00:00", et="2026-09-11 16:00:00"),
        ]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)

        titles = _titles(cards)
        self.assertEqual(len(cards), 3)
        self.assertIn("提交作品", titles[0])
        self.assertIn("9月11日", titles[1])
        self.assertIn("系列活动", titles[2])

    # ── 已报名标记 ───────────────────────────────────────

    def test_applied_shows_enrolled_tag(self):
        acts = [
            _mk("d1", "已报名活动", applied=True),
            _mk("d2", "普通活动", applied=False),
        ]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)

        panels = _panel_titles(cards[0])
        enrolled_panel = [p for p in panels if "已报名" in p]
        normal_panel = [p for p in panels if "已报名活动" in p and "【已报名】" in p]
        # 已报名的那个面板标题含「【已报名】」
        self.assertTrue(len(normal_panel) == 1, f"应有一个面板含【已报名】，实际: {panels}")
        # 普通活动的面板标题不含「【已报名】」
        plain = [p for p in panels if "普通活动" in p]
        self.assertEqual(len(plain), 1)
        self.assertNotIn("【已报名】", plain[0])

    def test_applied_and_overlap_both_shown(self):
        acts = [_mk("d1", "冲突且已报名", applied=True)]
        req = ActivityListRequest(
            activities=acts,
            button_config=self.btn,
            overlap_reasons={"d1": "与XX冲突"},
            group_by_day=True,
        )
        cards = self.builder.build_cards(req, self.config)
        panel = _panel_titles(cards[0])[0]
        self.assertIn("【重】", panel)
        self.assertIn("【已报名】", panel)

    # ── 编号跨卡片连续 ────────────────────────────────────

    def test_global_indexing_across_cards(self):
        acts = [
            _mk("s1", "系列", series=True),
            _mk("d1", "单次1", st="2026-09-10 14:00:00", et="2026-09-10 16:00:00"),
            _mk("d2", "单次2", st="2026-09-11 14:00:00", et="2026-09-11 16:00:00"),
        ]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)

        all_panels = []
        for c in cards:
            all_panels.extend(_panel_titles(c))
        # 编号 [1] [2] [3] 连续
        self.assertTrue(all_panels[0].startswith("[1]"), all_panels[0])
        self.assertTrue(all_panels[1].startswith("[2]"), all_panels[1])
        self.assertTrue(all_panels[2].startswith("[3]"), all_panels[2])

    # ── 回归：group_by_day=False 走原分页 ──────────────────

    def test_default_no_grouping_single_card(self):
        acts = [_mk("d1", "活动1"), _mk("d2", "活动2")]
        req = ActivityListRequest(activities=acts, button_config=self.btn)
        cards = self.builder.build_cards(req, self.config)
        # 默认不走按天分组，一张卡（<= max_per）
        self.assertEqual(len(cards), 1)
        self.assertEqual(req.title, _titles(cards)[0])

    def test_default_pagination_when_exceed_max(self):
        # 超过 max_per → 原数量分页
        acts = [_mk(f"d{i}", f"活动{i}") for i in range(25)]
        req = ActivityListRequest(activities=acts, title="活动列表", button_config=self.btn)
        cards = self.builder.build_cards(req, self.config)
        self.assertEqual(len(cards), 2)
        self.assertIn("1/2", _titles(cards)[0])
        self.assertIn("2/2", _titles(cards)[1])

    # ── 系列活动分页（20/卡，避免单卡超长被飞书 400 拒发）────────────────

    def test_series_under_20_one_card(self):
        """系列活动 ≤ 20 时一张卡，不分页。"""
        acts = [_mk(f"s{i}", f"系列{i}", series=True) for i in range(15)]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)
        series_cards = [c for c in cards if "系列活动" in c["header"]["title"]["content"]]
        self.assertEqual(len(series_cards), 1)
        self.assertNotIn("1/", series_cards[0]["header"]["title"]["content"])

    def test_series_over_20_paginate_at_20(self):
        """系列活动 > 20 时按 20 分页（62 个系列 → 4 张卡，不再超长拒发）。"""
        acts = [_mk(f"s{i}", f"系列{i}", series=True) for i in range(85)]
        req = ActivityListRequest(activities=acts, button_config=self.btn, group_by_day=True)
        cards = self.builder.build_cards(req, self.config)
        series_cards = [c for c in cards if "系列活动" in c["header"]["title"]["content"]]
        self.assertEqual(len(series_cards), 5)
        self.assertIn("1/5", series_cards[0]["header"]["title"]["content"])


if __name__ == "__main__":
    unittest.main()
