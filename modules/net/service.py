"""网络通订阅业务：按策略判断今天要不要订，写前读状态、写后回读确认。"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .client import CAMPUS_TZ, NetError, NetState, Session
from .policy import NetPolicy

DEFAULT_SCOPE = "2"   # 国内
DEFAULT_STATUS = "3"  # 预约中止


def today() -> dt.date:
    """校园时区的今天。"""
    return dt.datetime.now(CAMPUS_TZ).date()


def at_target(state: NetState, day: dt.date) -> bool:
    return (state.status == DEFAULT_STATUS and state.scope == DEFAULT_SCOPE
            and state.end_date == day)


class NetService:
    """一次查询或一次提交；不重试写请求。"""

    def __init__(self, auth, *, account_id: str = "", policy: NetPolicy | None = None,
                 state_file: Path | None = None, opener=None, clock=None) -> None:
        self._auth = auth
        self.account_id = (account_id or "").strip()
        self.policy = policy or NetPolicy()
        self.state_file = Path(state_file) if state_file else None
        self._opener = opener or Session.open
        self._clock = clock or today

    async def status(self) -> NetState:
        """只读查询当前状态。"""
        async with await self._opener(self._auth, self.account_id) as session:
            _, state = await session.read()
            return state

    async def run(self, *, force: bool) -> dict:
        """执行一次判断；force 表示无视策略，直接预约到今天。"""
        now = self._clock()
        due = force or self.policy.is_due(now)
        try:
            async with await self._opener(self._auth, self.account_id) as session:
                _, before = await session.read()
                if at_target(before, now):
                    if due:
                        self.policy.mark_subscribed(now)
                    return self._record("already", before,
                                        f"已经是国内、预约中止到 {now:%Y-%m-%d}，未提交")
                if not force:
                    if not before.is_scheduled_stop:
                        return self._record(
                            "skipped", before,
                            f"当前是「{before.status_label}」，不是预约中止，不自动改动")
                    if not due:
                        return self._record(
                            "skipped", before,
                            f"策略未到期，下次 {self.policy.next_due(now):%Y-%m-%d}")
                after = await session.apply(end_date=now)
        except NetError as exc:
            return self._record("failed", None, str(exc))
        self.policy.mark_subscribed(now)
        return self._record("subscribed", after,
                            f"已预约到 {now:%Y-%m-%d}（国内，预约中止）")

    # ── 状态文件 ──────────────────────

    def load_last(self) -> dict:
        if self.state_file is None or not self.state_file.exists():
            return {}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _record(self, action: str, state: NetState | None, message: str) -> dict:
        previous = self.load_last()
        failures = 0 if action != "failed" else int(previous.get("consecutive_failures", 0)) + 1
        record = {
            "last_run_time": dt.datetime.now(CAMPUS_TZ).isoformat(timespec="seconds"),
            "action": action,
            "success": action != "failed",
            "message": message,
            "account_id": state.account_id if state else self.account_id,
            "end_date": f"{state.end_date:%Y%m%d}" if state and state.end_date else "",
            "cycle_days": self.policy.cycle_days,
            "consecutive_failures": failures,
        }
        if self.state_file is not None:
            try:
                self.state_file.parent.mkdir(parents=True, exist_ok=True)
                self.state_file.write_text(json.dumps(record, ensure_ascii=False, indent=2),
                                           encoding="utf-8")
            except OSError:
                pass
        return record
