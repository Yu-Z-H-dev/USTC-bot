"""偏好增强单元测试 — 元数据冻结 + AI 沉淀触发 + 样本查询。

测试覆盖：
  - add_ignored/add_interested 带 metadata 冻结到偏好表
  - get_preference_samples 返回最近 N 条带元数据的样本
  - _maybe_consolidate 超限时触发 AI 沉淀
  - get_ai_profile / save_ai_profile 读写
  - _format_samples 格式化输出

不连接真实 AI API，全部 mock。
"""

import asyncio
import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from modules.secondclass.db import PreferenceKind, PreferenceRepository
from modules.secondclass.preferences import UserPreferenceManager

prefs_mod = importlib.import_module("modules.secondclass.preferences")


class _FakeAIFilter:
    """模拟 AIFilter，记录 consolidate 调用。"""
    def __init__(self):
        self.client = MagicMock()  # 非None → AI 已配置
        self.consolidate_calls = []

    async def consolidate(self, prompt):
        self.consolidate_calls.append(prompt)
        return "归纳后的偏好描述"


class PreferenceMetadataTest(unittest.IsolatedAsyncioTestCase):
    """元数据冻结测试。"""

    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "preferences.db"
        self.pm = UserPreferenceManager(self.db_path)
        await self.pm.initialize()

    async def asyncTearDown(self):
        self._tmpdir.cleanup()

    async def test_add_ignored_with_metadata(self):
        meta = {"name": "测试活动", "module": "学术", "department": "物理学院",
                "labels": "讲座", "conceive": "物理讲座"}
        ok = await self.pm.add_ignored("act-1", metadata=meta)
        self.assertTrue(ok)

        repo = self.pm.preference_repo
        samples = await repo.get_recent_with_meta(PreferenceKind.IGNORED, 10)
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]["name"], "测试活动")
        self.assertEqual(samples[0]["module"], "学术")

    async def test_add_interested_with_metadata(self):
        meta = {"name": "体育活动", "module": "体育", "department": "体育部",
                "labels": "", "conceive": ""}
        ok = await self.pm.add_interested("act-2", metadata=meta)
        self.assertTrue(ok)

        repo = self.pm.preference_repo
        samples = await repo.get_recent_with_meta(PreferenceKind.INTERESTED, 10)
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]["name"], "体育活动")

    async def test_add_without_metadata_stores_nulls(self):
        ok = await self.pm.add_ignored("act-3")
        self.assertTrue(ok)

        repo = self.pm.preference_repo
        samples = await repo.get_recent_with_meta(PreferenceKind.IGNORED, 10)
        self.assertEqual(len(samples), 1)
        self.assertIsNone(samples[0]["name"])

    async def test_toggle_ignored_passes_metadata(self):
        meta = {"name": "切换测试", "module": "测试", "department": "",
                "labels": "", "conceive": ""}
        success, now_ignored = await self.pm.toggle_ignored("act-4", metadata=meta)
        self.assertTrue(success)
        self.assertTrue(now_ignored)

        repo = self.pm.preference_repo
        samples = await repo.get_recent_with_meta(PreferenceKind.IGNORED, 10)
        self.assertEqual(samples[0]["name"], "切换测试")


class PreferenceSamplesTest(unittest.IsolatedAsyncioTestCase):
    """get_preference_samples 测试。"""

    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "preferences.db"
        self.pm = UserPreferenceManager(self.db_path)
        await self.pm.initialize()

    async def asyncTearDown(self):
        self._tmpdir.cleanup()

    async def test_samples_filter_out_unlinked(self):
        """元数据全空的断链记录被过滤掉。"""
        # 有元数据的
        await self.pm.add_interested("act-1", metadata={"name": "有元数据", "module": "学术"})
        # 无元数据的（断链）
        await self.pm.add_interested("act-2")

        interested, ignored = await self.pm.get_preference_samples()
        self.assertEqual(len(interested), 1)
        self.assertEqual(interested[0]["name"], "有元数据")

    async def test_sample_limit_respected(self):
        """返回条数不超过 preference_sample_limit。"""
        self.pm._preference_sample_limit = 2
        for i in range(5):
            await self.pm.add_interested(f"act-{i}", metadata={"name": f"活动{i}", "module": "测试"})

        interested, _ = await self.pm.get_preference_samples()
        self.assertEqual(len(interested), 2)


class AIProfileTest(unittest.IsolatedAsyncioTestCase):
    """ai_user_profile 读写测试。"""

    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "preferences.db"
        self.pm = UserPreferenceManager(self.db_path)
        await self.pm.initialize()

    async def asyncTearDown(self):
        self._tmpdir.cleanup()

    async def test_get_empty_profile(self):
        profile = await self.pm.get_ai_profile()
        self.assertEqual(profile, "")

    async def test_save_and_get_profile(self):
        repo = self.pm.preference_repo
        await repo.save_ai_profile("用户喜欢体育类活动")
        profile = await self.pm.get_ai_profile()
        self.assertEqual(profile, "用户喜欢体育类活动")


class ConsolidationTest(unittest.IsolatedAsyncioTestCase):
    """_maybe_consolidate 沉淀触发测试。"""

    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "preferences.db"
        self.pm = UserPreferenceManager(self.db_path)
        await self.pm.initialize()
        self.fake_ai = _FakeAIFilter()
        self.pm.configure_ai(self.fake_ai, user_info="测试用户", preference_sample_limit=3)

    async def asyncTearDown(self):
        self._tmpdir.cleanup()

    async def test_no_consolidation_under_limit(self):
        """未超限时不触发沉淀。"""
        for i in range(3):
            await self.pm.add_ignored(f"act-{i}", metadata={"name": f"活动{i}", "module": "测试"})
        self.assertEqual(len(self.fake_ai.consolidate_calls), 0)

    @patch("modules.secondclass.ai_filter._load_prompt")
    async def test_consolidation_triggers_on_overflow(self, mock_load_prompt):
        """超限时触发沉淀并删除旧记录。"""
        # mock _load_prompt 返回简单模板（避免文件系统依赖）
        mock_load_prompt.return_value = "{user_info} {current_profile} {kind_label} {old_samples} {other_kind} {other_samples}"

        for i in range(5):
            await self.pm.add_ignored(f"act-{i}", metadata={"name": f"活动{i}", "module": "测试"})

        # 应触发了至少一次沉淀
        self.assertGreater(len(self.fake_ai.consolidate_calls), 0)

        # ai_user_profile 已更新
        profile = await self.pm.get_ai_profile()
        self.assertEqual(profile, "归纳后的偏好描述")

        # 记录数应被删减到 limit 以内
        count = await self.pm.preference_repo.count(PreferenceKind.IGNORED)
        self.assertLessEqual(count, 3)

    async def test_no_consolidation_without_ai(self):
        """AI 未配置时不触发沉淀。"""
        self.pm.configure_ai(None, user_info="", preference_sample_limit=2)
        for i in range(5):
            await self.pm.add_ignored(f"act-{i}", metadata={"name": f"活动{i}", "module": "测试"})
        # 不崩溃，记录都在
        count = await self.pm.preference_repo.count(PreferenceKind.IGNORED)
        self.assertEqual(count, 5)


class FormatSamplesTest(unittest.TestCase):
    """_format_samples 静态方法测试。"""

    def test_empty_samples(self):
        result = UserPreferenceManager._format_samples([])
        self.assertEqual(result, "（暂无）")

    def test_format_with_all_fields(self):
        samples = [
            {"module": "学术", "name": "物理讲座", "department": "物理学院", "conceive": "量子力学"},
        ]
        result = UserPreferenceManager._format_samples(samples)
        self.assertIn("[学术]", result)
        self.assertIn("物理讲座", result)
        self.assertIn("物理学院", result)
        self.assertIn("量子力学", result)

    def test_format_with_missing_fields(self):
        samples = [{"module": "", "name": "", "department": "", "conceive": ""}]
        result = UserPreferenceManager._format_samples(samples)
        self.assertIn("[?]", result)
        self.assertIn("未知活动", result)


if __name__ == "__main__":
    unittest.main()
