"""OverlayFilter（与已报名活动时间重叠）单元测试。

重叠功能只**标记**不**丢弃**：重叠者保留在结果里，仅记入 overlap_reasons，
供卡片打【重】标签。

历史上曾有一个 drop_overlapping 开关（True = 重叠者被过滤掉），但没有任何
调用方设置它，导致 /sc_interested overlay 成为不可达死命令，已整体移除。
本测试锁定「只有标记、没有丢弃」这一语义，防止有人把丢弃逻辑加回来。
"""

import importlib
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

_PROJECT = Path(__file__).resolve().parents[1]
if str(_PROJECT) not in sys.path:
    sys.path.insert(0, str(_PROJECT))

filters_mod = importlib.import_module("modules.secondclass.filters")
OverlayFilter = filters_mod.OverlayFilter
EnrolledActivityTime = importlib.import_module("modules.secondclass.models").EnrolledActivityTime


def _act(aid, start, end, is_series=False, form="0"):
    """构造一个仅含 OverlayFilter 所需字段的活动替身。"""
    return SimpleNamespace(
        id=aid,
        name=f"活动{aid}",
        is_series=is_series,
        data={"form": form},
        hold_time=SimpleNamespace(start=start, end=end),
    )


class OverlayMarkTest(unittest.TestCase):
    def setUp(self):
        # 已报名：09-10 14:00~16:00
        self.enrolled = [
            EnrolledActivityTime(
                start=datetime(2026, 9, 10, 14, 0),
                end=datetime(2026, 9, 10, 16, 0),
                name="已报名活动",
            )
        ]

    def test_non_overlapping_not_marked(self):
        """不重叠 → 不标记。"""
        f = OverlayFilter(self.enrolled)
        acts = [_act("a", datetime(2026, 9, 10, 18, 0), datetime(2026, 9, 10, 20, 0))]
        reasons = f.mark(acts)
        self.assertEqual(reasons, {})

    def test_overlapping_is_marked(self):
        """重叠 → 标记，理由里含已报名活动名。"""
        f = OverlayFilter(self.enrolled)
        acts = [_act("a", datetime(2026, 9, 10, 15, 0), datetime(2026, 9, 10, 17, 0))]
        reasons = f.mark(acts)
        self.assertIn("a", reasons)
        self.assertIn("已报名活动", reasons["a"])

    def test_mark_does_not_mutate_input_list(self):
        """标记不得丢弃或改动传入列表——重叠者必须仍然可见。"""
        f = OverlayFilter(self.enrolled)
        acts = [
            _act("a", datetime(2026, 9, 10, 15, 0), datetime(2026, 9, 10, 17, 0)),  # 重叠
            _act("b", datetime(2026, 9, 10, 18, 0), datetime(2026, 9, 10, 20, 0)),  # 不重叠
        ]
        before = list(acts)
        f.mark(acts)
        self.assertEqual(acts, before)          # 列表本身不变，两个活动都还在
        self.assertEqual(len(acts), 2)

    def test_series_not_marked(self):
        """系列活动不参与重叠判定（由其叶子子活动各自判定）。"""
        f = OverlayFilter(self.enrolled)
        acts = [_act("s", datetime(2026, 9, 10, 15, 0), datetime(2026, 9, 10, 17, 0), is_series=True)]
        self.assertEqual(f.mark(acts), {})

    def test_submit_work_not_marked(self):
        """提交作品类（form=1）无固定现场时间 → 不参与重叠判定。"""
        f = OverlayFilter(self.enrolled)
        acts = [_act("w", datetime(2026, 9, 10, 15, 0), datetime(2026, 9, 10, 17, 0), form="1")]
        self.assertEqual(f.mark(acts), {})

    def test_no_enrolled_marks_nothing(self):
        """没有已报名活动 → 不做任何标记。"""
        f = OverlayFilter([])
        acts = [_act("a", datetime(2026, 9, 10, 15, 0), datetime(2026, 9, 10, 17, 0))]
        self.assertEqual(f.mark(acts), {})

    def test_multi_day_activity_skipped(self):
        """跨天活动不参与重叠判定（与 update_overlap_marks 规则一致）。"""
        f = OverlayFilter(self.enrolled)
        acts = [_act("a", datetime(2026, 9, 10, 23, 0), datetime(2026, 9, 11, 2, 0))]
        self.assertEqual(f.mark(acts), {})


if __name__ == "__main__":
    unittest.main()
