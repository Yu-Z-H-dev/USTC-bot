"""科气值签到单元测试。

只测纯逻辑，不连网：
  * 签到状态文件读写（_set_sign_date / _last_sign_date）
  * _do_sign 的返回契约（以「签到前后科气值对比」为主判定）：
      - 2 = 签到后科气值增加（本次运行真正 +1）
      - 0 = 值未增加但今日有「签到成功」流水（当日已签，被去重；含落库延迟后的复查命中）
      - -1 = 值未增加且无流水（判定信号缺失，脚本问题）
  * 后端异步写延迟的复查路径

通过 monkeypatch _make_youth_service，用一个假 YouthService（FakeYS）隔离网络：
  - FakeYS.request() 按 URL 分发：科气值接口返回可配置序列，其余（含触发签到的
    personalCenter）返回 {"success": True}，与 sign/Mobile 真实行为一致；
  - FakeYS.get_result() 返回脚本化的「今日签到记录」序列。
"""

import importlib.util
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

# 直接按文件加载 sign.py，避免触发 secondclass 包初始化（依赖 openai 等运行时包）
_spec = importlib.util.spec_from_file_location(
    "module.secondclass.sign",
    Path(__file__).resolve().parents[1] / "modules" / "secondclass" / "sign.py",
)
sign = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sign)


class _FakeState:
    """将 sign._state_file 指向临时目录，避免污染真实 config。"""

    def __init__(self, tmp: Path):
        tmp = Path(tmp)
        self.file = tmp / "sign_state.json"
        self._orig = sign._state_file

    def __enter__(self):
        sign._state_file = lambda: self.file
        return self

    def __exit__(self, *a):
        sign._state_file = self._orig


class FakeYS:
    """Fake YouthService：科气值 + 流水都由脚本控制。"""

    def __init__(self, kexi_seq, record_sequence):
        # kexi_seq: _get_kexi_value 每次查询应返回的科气值（None=接口无数据）
        # record_sequence: 每次 get_result 查询应返回的今日签到时间（None=无记录）
        self._kexi = list(kexi_seq)
        self._seq = list(record_sequence)
        self._n = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def request(self, url, method="get", **kw):
        if url == "/sys/user/getScientificqiValue":
            val = self._kexi.pop(0) if self._kexi else None
            if val is None:
                return {}
            return {"result": {"scientificqiValue": val}}
        # 其余（personalCenter 触发签到等）只关心调用成功
        return {"success": True}

    async def get_result(self, path, **kw):
        dt = self._seq[self._n] if self._n < len(self._seq) else self._seq[-1]
        self._n += 1
        records = []
        if dt is not None:
            records.append({
                "createTime": dt.strftime("%Y-%m-%d %H:%M:%S"),
                "content": "签到成功",
            })
        return {"records": records}


class SignStateTest(unittest.TestCase):
    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp, _FakeState(tmp):
            self.assertIsNone(sign._last_sign_date())
            sign._set_sign_date("2026-08-15")
            self.assertEqual(sign._last_sign_date(), "2026-08-15")

    def test_state_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp, _FakeState(tmp):
            self.assertIsNone(sign._last_sign_date())


class SignContractTest(unittest.IsolatedAsyncioTestCase):
    def _patch_ys(self, fake):
        sign._make_youth_service = lambda token: fake.__aenter__()
        return self

    async def _run(self, kexi_seq, record_seq):
        """kexi_seq: getScientificqiValue 返回值序列（如 [100, 101]）。
        record_seq: 流水查询返回的今日签到时间列表（None=无）。"""
        self._patch_ys(FakeYS(kexi_seq, record_seq))
        # 复查循环 sleep 最长 3×4=12s，测试里替换为 no-op 以加速
        with patch.object(sign.asyncio, "sleep", new=AsyncMock()):
            return await sign._do_sign("fake-token")

    async def test_already_signed_today_returns_0(self):
        # 值未增加，但今日流水记录在本次开始前（今晨已签）→ 去重 → return 0
        early = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        code, msg = await self._run([100, 100], [early])
        self.assertEqual(code, 0)
        self.assertIn("已完成", msg)

    async def test_this_run_plus1_returns_2(self):
        # 签到后科气值 +1（主判定）→ return 2
        code, msg = await self._run([100, 101], [None])
        self.assertEqual(code, 2)
        self.assertIn("科气值", msg)

    async def test_async_delay_retry_then_signed_returns_0(self):
        # 值未增加（异步延迟未体现），流水首次查不到，复查命中 → 视为今日已签 → return 0
        late = datetime.now() + timedelta(seconds=5)
        code, msg = await self._run([100, 100], [None, late])
        self.assertEqual(code, 0)
        self.assertIn("已完成", msg)

    async def test_never_signed_returns_minus1(self):
        # 值未增加、始终无今日流水 → 信号缺失 → 脚本问题 return -1
        code, msg = await self._run([100, 100], [None, None])
        self.assertEqual(code, -1)
        self.assertIn("签到状态不明", msg)

    async def test_value_unchanged_has_record_returns_0(self):
        # 值未增加（100→100，主判定不触发），但有今日流水 → return 0
        now = datetime.now()
        code, msg = await self._run([100, 100], [now])
        self.assertEqual(code, 0)


class DailyTaskControlTest(unittest.IsolatedAsyncioTestCase):
    """/sc_sign on|off 每日自动签到开关的生命周期测试。

    只验证模块级任务启停与幂等（不实际执行签到网络调用）。
    """

    def _fake_settings(self, sign_time="09:00"):
        import types
        cfg = types.SimpleNamespace(
            secondclass=types.SimpleNamespace(sign_time=sign_time),
            sign_notify=True,
        )
        return cfg

    def setUp(self):
        sign.get_settings = lambda: self._fake_settings()
        # 确保每个用例从干净状态开始
        t = sign._daily_task
        if t is not None and not t.done():
            t.cancel()
        sign._daily_task = None

    async def test_start_then_running(self):
        msg = sign.start_daily_task()
        self.assertIn("已启用", msg)
        self.assertTrue(sign.is_daily_task_running())

    async def test_start_idempotent(self):
        sign.start_daily_task()
        msg2 = sign.start_daily_task()
        self.assertIn("已在运行", msg2)
        self.assertTrue(sign.is_daily_task_running())

    async def test_stop_daily_task(self):
        sign.start_daily_task()
        msg = sign.stop_daily_task()
        self.assertIn("已停用", msg)
        await asyncio_zzz(sign.asyncio)
        self.assertFalse(sign.is_daily_task_running())

    async def test_status_reflects_switch(self):
        sign.start_daily_task()
        status = sign.daily_task_status()
        self.assertIn("运行中", status)
        sign.stop_daily_task()
        await asyncio_zzz(sign.asyncio)
        status2 = sign.daily_task_status()
        self.assertIn("停用", status2)

    async def test_off_then_on_restarts(self):
        sign.start_daily_task()
        sign.stop_daily_task()
        msg = sign.start_daily_task()
        self.assertIn("已启用", msg)


async def asyncio_zzz(asyncio_mod):
    """等任务取消回调落地（事件循环多空转一拍）。"""
    await asyncio_mod.sleep(0)
    await asyncio_mod.sleep(0)


if __name__ == "__main__":
    unittest.main()
