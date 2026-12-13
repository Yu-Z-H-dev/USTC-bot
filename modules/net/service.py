"""网络通订阅业务：按策略判断今天要不要订，写前读状态、写后回读确认。"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from .client import CAMPUS_TZ, NetError, NetState, Session
from .policy import SCOPE_LABELS, STATUS_LABELS, NetPolicy


def today() -> dt.date:
    """校园时区的今天。"""
    return dt.datetime.now(CAMPUS_TZ).date()


def at_target(state: NetState, day: dt.date, policy: NetPolicy) -> bool:
    """页面是否已经是策略要求的状态（范围、开通状态、截止当天）。"""
    return (state.status == policy.account_status and state.scope == policy.scope_value
            and state.end_date == day)


def _write_private(path: Path, text: str) -> None:
    """状态文件只含账户 ID 与结果，不含凭据；按仅本人可读写落盘。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass  # 目录不属于当前用户时收紧失败，不影响记录本身
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class NetService:
    """一次巡检：读状态 → 按策略判断 → 到期才提交一次 → 回读确认。不重试写请求。"""

    def __init__(self, auth, *, account_id: str = "", policy: NetPolicy | None = None,
                 state_file: Path | None = None, opener=None, clock=None) -> None:
        self._auth = auth
        self.account_id = (account_id or "").strip()
        self.policy = policy or NetPolicy()
        self.state_file = Path(state_file) if state_file else None
        self._opener = opener or Session.open
        self._clock = clock or today

    async def run(self) -> dict:
        """按策略执行一次判断；到期才提交，提交后回读确认。"""
        now = self._clock()
        last = self.last_subscribed_on()
        due = self.policy.is_due(now, last)
        try:
            async with await self._opener(self._auth, self.account_id) as session:
                _, before = await session.read()
                if at_target(before, now, self.policy):
                    if due:
                        self.mark_subscribed(now)
                    return self._record(
                        "already", "covered", before,
                        f"已经是{self._target_text()}到 {now:%Y-%m-%d}，未提交")
                if not before.is_scheduled_stop:
                    return self._record(
                        "skipped", "other_status", before,
                        f"当前是「{before.status_label}」，不是预约中止，不自动改动")
                if not due:
                    return self._record(
                        "skipped", "off_day", before,
                        f"策略未到期，下次 {self.policy.next_due(now, last):%Y-%m-%d}")
                after = await session.apply(end_date=now, scope=self.policy.scope_value,
                                            status=self.policy.account_status)
        except NetError as exc:
            return self._record("failed", "error", None, str(exc))
        self.mark_subscribed(now)
        return self._record("subscribed", "renewed", after,
                            f"已预约到 {now:%Y-%m-%d}（{self._target_text()}）")

    def _target_text(self) -> str:
        return (f"{SCOPE_LABELS[self.policy.scope]}、"
                f"{STATUS_LABELS[self.policy.account_status]}")

    # ── 状态文件（运行时记录，不是配置） ──────────────────────

    def load_last(self) -> dict:
        if self.state_file is None or not self.state_file.exists():
            return {}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def last_subscribed_on(self) -> dt.date | None:
        raw = self.load_last().get("last_subscribed_on")
        if not raw:
            return None
        try:
            return dt.date.fromisoformat(str(raw))
        except ValueError:
            return None

    def mark_subscribed(self, day: dt.date) -> None:
        record = self.load_last()
        record["last_subscribed_on"] = day.isoformat()
        self._write(record)

    def _record(self, action: str, reason: str, state: NetState | None, message: str) -> dict:
        previous = self.load_last()
        failures = 0 if action != "failed" else int(previous.get("consecutive_failures", 0)) + 1
        record = {
            "last_run_time": dt.datetime.now(CAMPUS_TZ).isoformat(timespec="seconds"),
            "action": action,
            "reason": reason,
            "success": action != "failed",
            "message": message,
            "account_id": state.account_id if state else self.account_id,
            "end_date": f"{state.end_date:%Y%m%d}" if state and state.end_date else "",
            "cycle_days": self.policy.cycle_days,
            "consecutive_failures": failures,
            "last_subscribed_on": previous.get("last_subscribed_on"),
        }
        self._write(record)
        return record

    def _write(self, record: dict) -> None:
        if self.state_file is None:
            return
        try:
            _write_private(self.state_file, json.dumps(record, ensure_ascii=False, indent=2))
        except OSError:
            pass
