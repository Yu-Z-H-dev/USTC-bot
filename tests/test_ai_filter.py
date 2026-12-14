"""AI 分数制筛选测试：0-100 分、want 才推送、缓存指纹、失败兜底、取消语义。

对应行为：
  - AI 输出 score，代码按 want_threshold / maybe_threshold 映射三档；
  - 推送路径只保留 want，maybe/skip 只在 /sc_valid 查看；
  - AI 不可用时直接推送，理由标注「本次AI不可用」且不写缓存；
  - 判定落进态度表的 ai_verdict 列，按 config_hash 失效。
"""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

from modules.secondclass.ai_filter import AIFilter
from modules.secondclass.attitude import MAYBE, SKIP, WANT, ActivityAttitude


def _make_activity(aid: str, name: str, item_status: int = Status.APPLYING.code) -> SecondClass:
    data = {
        "itemName": name,
        "itemStatus": item_status,
        "itemCategory": "0",
        "module": "1",
        "moduleName": "创新创业",
        "businessDeptId": "1",
        "bussinessDeptName": "测试部门",
        "validHour": 2,
        "applyNum": 5,
        "peopleNum": 100,
        "conceive": "",
        "booleanRegistration": 0,
        "description": f"{name} 的简介",
    }
    return SecondClass(aid, data=data)


def _make_filter(
    api_key: str = "test-key",
    model: str = "gpt-4o-mini",
    max_concurrency: int = 5,
) -> AIFilter:
    return AIFilter(
        api_key=api_key,
        system_prompt="你是活动筛选助手。",
        user_prompt="用户偏好：{user_info}\n活动信息：{activity_info}\n请返回 JSON。",
        model=model,
        temperature=0.0,
        max_concurrency=max_concurrency,
    )


def _score_response(score: int, reason: str = "测试理由") -> AsyncMock:
    content = f'{{"score": {score}, "reason": "{reason}"}}'
    return AsyncMock(return_value=MagicMock(
        choices=[MagicMock(message=MagicMock(content=content))]
    ))


class FakeAttitudeStore:
    """内存版态度表，够 AIFilter 用。"""

    def __init__(self) -> None:
        self.records: dict[str, ActivityAttitude] = {}
        self.set_calls = 0

    def seed(self, activity_id: str, verdict: str, reason: str, config_hash: str) -> None:
        self.records[activity_id] = ActivityAttitude(
            activity_id=activity_id,
            ai_verdict=verdict,
            ai_reason=reason,
            ai_hash=config_hash,
        )

    async def get_many(self, ids):
        return {i: self.records[i] for i in ids if i in self.records}

    async def set_ai(self, activity_id, verdict, reason="", config_hash=None, now=None):
        self.set_calls += 1
        self.records[activity_id] = ActivityAttitude(
            activity_id=activity_id,
            ai_verdict=verdict,
            ai_reason=reason,
            ai_hash=config_hash,
        )
        return True


class FakePreferenceManager:
    def __init__(self) -> None:
        self.attitude_store = FakeAttitudeStore()

    async def get_preference_samples(self):
        return [], []

    def _format_samples(self, samples):
        return "（暂无）"

    async def get_ai_profile(self):
        return ""


class TestAIFilter(unittest.TestCase):
    USER_INFO = "什么都感兴趣"

    def setUp(self) -> None:
        self.acts = [
            _make_activity("a1", "编程工作坊"),
            _make_activity("a2", "街舞培训班"),
        ]

    # ── 未配置 key ──

    def test_no_api_key_keeps_all(self) -> None:
        f = _make_filter(api_key="")
        kept, filtered, reasons = self._run(f, self.acts)
        self.assertEqual(len(kept), 2)
        self.assertEqual(filtered, [])
        self.assertIn("未启用AI筛选", reasons["a1"])

    # ── 三档 ──

    def test_want_kept(self) -> None:
        f = _make_filter()
        with patch.object(f.client.chat.completions, "create", _score_response(90)):
            kept, filtered, reasons = self._run(f, self.acts, prefer_cached=False)
        self.assertEqual([a.id for a in kept], ["a1", "a2"])
        self.assertEqual(filtered, [])
        self.assertIn("测试理由", reasons["a1"])

    def test_maybe_not_pushed_by_default(self) -> None:
        f = _make_filter()
        with patch.object(f.client.chat.completions, "create",
                          _score_response(55, "没命中任何项")):
            kept, filtered, _ = self._run(f, self.acts, prefer_cached=False)
        self.assertEqual(kept, [], "maybe 只在 /sc_valid 查看，不推送")
        self.assertEqual(len(filtered), 2)
        self.assertIn("55分", filtered[0].reason)

    def test_manual_view_keeps_all_verdicts(self) -> None:
        f = _make_filter()
        with patch.object(f.client.chat.completions, "create",
                          _score_response(55, "没命中任何项")):
            kept, filtered, reasons = self._run(
                f, self.acts, prefer_cached=False, push_only=False
            )
        self.assertEqual(len(kept), 2, "/sc_valid 主动查看应保留 maybe")
        self.assertEqual(filtered, [])
        self.assertIn("55分", reasons["a1"])

    def test_skip_filtered(self) -> None:
        f = _make_filter()
        create = AsyncMock(side_effect=[
            MagicMock(choices=[MagicMock(message=MagicMock(
                content='{"score": 90, "reason": "ok"}'))]),
            MagicMock(choices=[MagicMock(message=MagicMock(
                content='{"score": 20, "reason": "命中舞蹈"}'))]),
        ])
        with patch.object(f.client.chat.completions, "create", create):
            kept, filtered, _ = self._run(f, self.acts, prefer_cached=False)
        self.assertEqual([a.id for a in kept], ["a1"])
        self.assertEqual([x.activity_id for x in filtered], ["a2"])
        self.assertIn("命中舞蹈", filtered[0].reason)
        self.assertEqual(filtered[0].filter_type, "ai")

    def test_closed_activity_skipped_without_api(self) -> None:
        """已不可报名的活动不调 AI，原样保留，也不落库。"""
        f = _make_filter()
        pm = FakePreferenceManager()
        closed = _make_activity("c1", "已截止活动", item_status=Status.APPLY_ENDED.code)

        with patch.object(f.client.chat.completions, "create",
                          side_effect=AssertionError("不应为已截止活动调用 API")):
            kept, filtered, reasons = self._run_async(f.filter_activities(
                [closed], user_info=self.USER_INFO,
                prefer_cached=False, preference_manager=pm,
            ))

        self.assertEqual([a.id for a in kept], ["c1"])
        self.assertEqual(filtered, [])
        self.assertIn("跳过判定", reasons["c1"])
        self.assertEqual(len(pm.attitude_store.records), 0, "跳过的活动不应落库")

    # ── 缓存 ──

    def test_cache_hit_skips_api(self) -> None:
        f = _make_filter()
        pm = FakePreferenceManager()
        h = f._config_hash(self.USER_INFO)
        pm.attitude_store.seed("a1", WANT, "缓存通过", h)
        pm.attitude_store.seed("a2", SKIP, "缓存拒绝", h)

        with patch.object(f.client.chat.completions, "create",
                          side_effect=AssertionError("不应调用API")):
            kept, filtered, _ = self._run(f, self.acts, prefer_cached=True, pm=pm)

        self.assertEqual([a.id for a in kept], ["a1"])
        self.assertEqual([x.activity_id for x in filtered], ["a2"])

    def test_cache_hash_mismatch_rejudges(self) -> None:
        f = _make_filter()
        pm = FakePreferenceManager()
        pm.attitude_store.seed("a1", SKIP, "旧判定", "旧指纹")
        pm.attitude_store.seed("a2", SKIP, "旧判定", "旧指纹")

        with patch.object(f.client.chat.completions, "create",
                          _score_response(90, "重判")) as create:
            kept, filtered, _ = self._run(f, self.acts, prefer_cached=True, pm=pm)

        self.assertEqual(create.call_count, 2, "指纹不符应当重判")
        self.assertEqual(len(kept), 2)
        self.assertEqual(filtered, [])

    def test_partial_cache(self) -> None:
        f = _make_filter()
        pm = FakePreferenceManager()
        pm.attitude_store.seed("a1", WANT, "缓存通过", f._config_hash(self.USER_INFO))

        with patch.object(f.client.chat.completions, "create",
                          _score_response(20, "API拒绝")):
            kept, filtered, _ = self._run(f, self.acts, prefer_cached=True, pm=pm)

        self.assertEqual([a.id for a in kept], ["a1"])
        self.assertEqual([x.activity_id for x in filtered], ["a2"])

    # ── 落库 ──

    def test_persists_verdict_with_hash(self) -> None:
        f = _make_filter()
        pm = FakePreferenceManager()
        with patch.object(f.client.chat.completions, "create", _score_response(90)):
            self._run(f, self.acts, prefer_cached=False, pm=pm)

        expected = f._config_hash(self.USER_INFO)
        self.assertEqual(len(pm.attitude_store.records), 2)
        for aid in ("a1", "a2"):
            record = pm.attitude_store.records[aid]
            self.assertEqual(record.ai_verdict, WANT)
            self.assertEqual(record.ai_hash, expected)

    def test_incremental_save_per_activity(self) -> None:
        """逐条落盘：取消时才不会整批作废。"""
        f = _make_filter()
        pm = FakePreferenceManager()
        with patch.object(f.client.chat.completions, "create", _score_response(90)):
            self._run(f, self.acts, prefer_cached=False, pm=pm)
        self.assertEqual(pm.attitude_store.set_calls, len(self.acts))

    # ── 失败兜底 ──

    def test_failure_pushes_and_not_cached(self) -> None:
        f = _make_filter()
        pm = FakePreferenceManager()
        with patch.object(f.client.chat.completions, "create",
                          AsyncMock(side_effect=RuntimeError("API down"))):
            kept, _filtered, reasons = self._run(f, self.acts, prefer_cached=False, pm=pm)

        self.assertEqual(len(kept), 2, "AI 不可用时必须直接推送")
        self.assertTrue(all("本次AI不可用" in r for r in reasons.values()))
        self.assertEqual(len(pm.attitude_store.records), 0, "失败结果不应污染缓存")

    def test_parse_failure_pushes(self) -> None:
        f = _make_filter()
        with patch.object(f.client.chat.completions, "create", AsyncMock(return_value=MagicMock(
                choices=[MagicMock(message=MagicMock(content="不是JSON"))]))):
            kept, _filtered, reasons = self._run(f, self.acts, prefer_cached=False)
        self.assertEqual(len(kept), 2)
        self.assertTrue(all("本次AI不可用" in r for r in reasons.values()))

    def test_legacy_interested_format_accepted(self) -> None:
        """旧二元格式仍能解析：true→want，false→skip。"""
        f = _make_filter()
        create = AsyncMock(side_effect=[
            MagicMock(choices=[MagicMock(message=MagicMock(
                content='{"interested": true, "reason": "旧格式通过"}'))]),
            MagicMock(choices=[MagicMock(message=MagicMock(
                content='{"interested": false, "reason": "旧格式拒绝"}'))]),
        ])
        with patch.object(f.client.chat.completions, "create", create):
            kept, filtered, _ = self._run(f, self.acts, prefer_cached=False)
        self.assertEqual([a.id for a in kept], ["a1"])
        self.assertEqual([x.activity_id for x in filtered], ["a2"])

    # ── 取消语义 ──

    def test_cancel_mid_batch_keeps_finished_judgments(self) -> None:
        f = _make_filter(max_concurrency=1)
        pm = FakePreferenceManager()
        second_started = asyncio.Event()
        calls = {"n": 0}

        async def create(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return MagicMock(choices=[MagicMock(message=MagicMock(
                    content='{"verdict": "want", "reason": "第一条"}'))])
            second_started.set()
            await asyncio.Event().wait()
            raise AssertionError("不可达")

        async def scenario():
            task = asyncio.create_task(f.filter_activities(
                self.acts, user_info=self.USER_INFO,
                prefer_cached=False, preference_manager=pm,
            ))
            await asyncio.wait_for(second_started.wait(), timeout=5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        with self.assertLogs("module.secondclass.ai_filter", level="INFO") as captured, \
                patch.object(f.client.chat.completions, "create", create):
            self._run_async(scenario())

        messages = [r.getMessage() for r in captured.records]
        self.assertTrue(any("AI 筛选被取消" in m for m in messages), f"取消未按取消处理: {messages}")
        self.assertFalse(any(r.levelname == "ERROR" for r in captured.records))
        self.assertIn("a1", pm.attitude_store.records, "已完成的判定应当已落盘")
        self.assertNotIn("a2", pm.attitude_store.records)

    # ── 分数映射与状态 ──

    def test_score_thresholds(self) -> None:
        f = _make_filter()
        cases = [(85, WANT), (70, WANT), (69, MAYBE), (40, MAYBE), (39, SKIP), (0, SKIP)]
        for score, expected in cases:
            _s, verdict, _r = f._validate_result(
                {"score": score, "reason": "x"}, "raw"
            )
            self.assertEqual(verdict, expected, f"score={score}")

    def test_status_text_contains_concurrency_and_thresholds(self) -> None:
        f = _make_filter(max_concurrency=5)
        text = f.status_text()
        self.assertIn("并发 5", text)
        self.assertIn("want≥70", text)

    # ── 连接测试 ──

    def test_connection_success(self) -> None:
        f = _make_filter()
        with patch.object(f.client.models, "list", new=AsyncMock(return_value=MagicMock(
            data=[MagicMock(id="gpt-4o-mini")]
        ))), patch.object(f.client.chat.completions, "create", _score_response(90, "ok")):
            ok, msg = self._run_async(f.test_connection())
        self.assertTrue(ok, msg)

    def test_connection_fail_wrong_model(self) -> None:
        f = _make_filter()
        with patch.object(f.client.models, "list", new=AsyncMock(return_value=MagicMock(
            data=[MagicMock(id="other-model")]
        ))):
            ok, msg = self._run_async(f.test_connection())
        self.assertFalse(ok)
        self.assertIn("不在可用列表", msg)

    def test_connection_no_key(self) -> None:
        f = _make_filter(api_key="")
        ok, _ = self._run_async(f.test_connection())
        self.assertFalse(ok)

    # ── 辅助 ──

    def _run(self, f, acts, prefer_cached=True, pm=None, push_only=True):
        return self._run_async(f.filter_activities(
            acts, user_info=self.USER_INFO,
            prefer_cached=prefer_cached, preference_manager=pm,
            push_only=push_only,
        ))

    @staticmethod
    def _run_async(coro):
        return asyncio.run(coro)


if __name__ == "__main__":
    unittest.main()
