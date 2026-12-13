"""已报名活动变化通知筛选回归测试。

覆盖 2026-10-14 的「归属校验」修复（该修复最初只改在 VM 上，后回合并进主仓）。

`DiffResult.get_enrolled_changes(enrolled_ids)` 的契约：

  1. 时间/地点（`hold_time` / `place_info`）变化 —— 只有「当前已报名」
     (activity_id ∈ enrolled_ids) 的活动才保留；未报名活动改时间与用户无关。
  2. `applied` 报名状态翻转 —— **无条件放行**，不受归属校验约束。
     因为 0→1 时活动才刚进 enrolled_ids、1→0 时已经不在 enrolled_ids，
     只靠归属校验会把翻转过滤掉，日历同步（建/删日程）随即失效。
  3. `apply_num` 等频繁变动的元数据字段 —— 即便已报名也不推送。

修复前漏了第 1 条，导致任意活动改 hold_time/place_info 都被当成
「已报名活动变化」推送（0 报名也会刷提醒）。
"""

from __future__ import annotations

import unittest
from typing import Any

from modules.secondclass.models import ActivityChange, DiffResult, FieldChange


class EnrolledChangeFilterTest(unittest.TestCase):
    """get_enrolled_changes 的归属校验与 applied 例外。"""

    @staticmethod
    def _f(name: str, old: Any = "old", new: Any = "new") -> FieldChange:
        return FieldChange(name, old, new)

    @staticmethod
    def _change(activity_id: str, *field_changes: FieldChange) -> ActivityChange:
        return ActivityChange(
            activity_id=activity_id,
            activity_name=f"活动{activity_id}",
            change_type="modified",
            field_changes=list(field_changes),
        )

    # ────────────────────────────────────────────────────────────────
    # 1) 归属校验：未报名活动的时间/地点变化必须丢弃
    # ────────────────────────────────────────────────────────────────

    def test_unenrolled_time_and_place_changes_are_dropped(self) -> None:
        """核心回归：0 报名时，任何活动改时间/地点都不得进入推送。"""
        diff = DiffResult(modified=[
            self._change("a1", self._f("hold_time")),
            self._change("a2", self._f("place_info")),
        ])

        self.assertEqual(diff.get_enrolled_changes(set()), [])

    def test_enrolled_time_change_is_kept(self) -> None:
        """已报名活动改时间必须仍然推送。"""
        diff = DiffResult(modified=[
            self._change("a1", self._f("hold_time")),
        ])

        changes = diff.get_enrolled_changes({"a1"})

        self.assertEqual([c.activity_id for c in changes], ["a1"])

    def test_enrolled_place_change_is_kept(self) -> None:
        diff = DiffResult(modified=[
            self._change("a1", self._f("place_info")),
        ])

        self.assertEqual(len(diff.get_enrolled_changes({"a1"})), 1)

    def test_only_enrolled_activity_kept_when_mixed(self) -> None:
        """同一批差异里只有已报名的那个活动保留。"""
        diff = DiffResult(modified=[
            self._change("a1", self._f("hold_time")),
            self._change("a2", self._f("place_info")),
        ])

        changes = diff.get_enrolled_changes({"a2"})

        self.assertEqual([c.activity_id for c in changes], ["a2"])

    # ────────────────────────────────────────────────────────────────
    # 2) applied 翻转例外：日历同步依赖，不受归属校验约束
    # ────────────────────────────────────────────────────────────────

    def test_new_enrollment_applied_flip_allowed(self) -> None:
        """0→1 新报名：需建日程；即使 enrolled_ids 尚无该 id 也必须放行。"""
        diff = DiffResult(modified=[
            self._change("a1", self._f("applied", False, True)),
        ])

        # enrolled_ids 取新快照时通常已含该 id，但两种取值都不得漏
        self.assertEqual(len(diff.get_enrolled_changes({"a1"})), 1)
        self.assertEqual(len(diff.get_enrolled_changes(set())), 1)

    def test_cancel_applied_flip_allowed(self) -> None:
        """1→0 取消报名：enrolled_ids 已不含该 id，仍需放行以删日程。"""
        diff = DiffResult(modified=[
            self._change("a1", self._f("applied", True, False)),
        ])

        changes = diff.get_enrolled_changes(set())

        self.assertEqual([c.activity_id for c in changes], ["a1"])

    def test_applied_flip_keeps_whole_change_with_time_field(self) -> None:
        """applied 与 hold_time 同时变化时，整条因 applied 例外而保留。"""
        diff = DiffResult(modified=[
            self._change("a1", self._f("applied", False, True), self._f("hold_time")),
        ])

        self.assertEqual(len(diff.get_enrolled_changes(set())), 1)

    # ────────────────────────────────────────────────────────────────
    # 3) 元数据字段：即便已报名也不推送
    # ────────────────────────────────────────────────────────────────

    def test_metadata_only_changes_dropped_even_when_enrolled(self) -> None:
        diff = DiffResult(modified=[
            self._change("a1", self._f("apply_num")),
            self._change("a1", self._f("apply_limit")),
            self._change("a1", self._f("module")),
            self._change("a1", self._f("department")),
            self._change("a1", self._f("status")),
        ])

        self.assertEqual(diff.get_enrolled_changes({"a1"}), [])

    def test_unenrolled_metadata_and_time_mix_dropped(self) -> None:
        """apply_num + hold_time 混合但未报名 → 整条丢弃。"""
        diff = DiffResult(modified=[
            self._change("a1", self._f("apply_num"), self._f("hold_time")),
        ])

        self.assertEqual(diff.get_enrolled_changes(set()), [])

    def test_enrolled_metadata_and_time_mix_kept(self) -> None:
        """已报名 + 混合字段 → 整条保留（由展示层再挑出时间/地点）。"""
        diff = DiffResult(modified=[
            self._change("a1", self._f("apply_num"), self._f("hold_time"),
                         self._f("place_info")),
        ])

        self.assertEqual(len(diff.get_enrolled_changes({"a1"})), 1)

    # ────────────────────────────────────────────────────────────────
    # 4) 作用域：只看 modified
    # ────────────────────────────────────────────────────────────────

    def test_added_and_removed_out_of_scope(self) -> None:
        diff = DiffResult(
            added=[self._change("a1", self._f("hold_time"))],
            removed=[self._change("a2", self._f("place_info"))],
        )

        self.assertEqual(diff.get_enrolled_changes({"a1", "a2"}), [])

    def test_empty_modified_returns_empty(self) -> None:
        self.assertEqual(DiffResult().get_enrolled_changes({"a1"}), [])


if __name__ == "__main__":
    unittest.main()
