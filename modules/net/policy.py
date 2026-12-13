"""网络通订阅策略：按天为最小单位的循环，持久化到 config/net/policy.json。"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from pathlib import Path

SCOPE_LABELS = {"domestic": "国内", "international": "国际"}
STATUS_LABELS = {"3": "预约中止", "2": "一直开通", "1": "用户中止"}


def _as_date(value) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        return None


@dataclass
class NetPolicy:
    """一条订阅策略：每 cycle_days 天订阅一次，每次提交同样的三个参数。"""

    cycle_days: int = 2
    scope: str = "domestic"
    account_status: str = "3"
    end_date_rule: str = "today"
    check_time: str = "00:05"
    enabled: bool = False
    last_subscribed_on: dt.date | None = None
    path: Path | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.cycle_days = max(1, int(self.cycle_days))
        self.scope = self.scope if self.scope in SCOPE_LABELS else "domestic"
        self.account_status = (self.account_status
                               if self.account_status in STATUS_LABELS else "3")

    # ── 周期 ──────────────────────────

    def is_due(self, day: dt.date) -> bool:
        """今天是否轮到订阅。从未订阅过则立即到期。"""
        if self.last_subscribed_on is None:
            return True
        return (day - self.last_subscribed_on).days >= self.cycle_days

    def next_due(self, day: dt.date) -> dt.date:
        """下次该订阅的日期；已过期（漏跑）时返回今天。"""
        if self.last_subscribed_on is None:
            return day
        due = self.last_subscribed_on + dt.timedelta(days=self.cycle_days)
        return max(due, day)

    def mark_subscribed(self, day: dt.date) -> None:
        self.last_subscribed_on = day
        self.save()

    def describe(self) -> str:
        scope = SCOPE_LABELS.get(self.scope, self.scope)
        status = STATUS_LABELS.get(self.account_status, self.account_status)
        return (f"每 {self.cycle_days} 天订阅一次 · {scope} · {status} · 截止=当天"
                f" · 检查时刻 {self.check_time}")

    # ── 持久化 ────────────────────────

    def to_dict(self) -> dict:
        return {
            "cycle_days": self.cycle_days,
            "scope": self.scope,
            "account_status": self.account_status,
            "end_date_rule": self.end_date_rule,
            "check_time": self.check_time,
            "enabled": self.enabled,
            "last_subscribed_on": (self.last_subscribed_on.isoformat()
                                   if self.last_subscribed_on else None),
        }

    def save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    @classmethod
    def load(cls, path: Path, *, cycle_days: int = 2, scope: str = "domestic",
             account_status: str = "3", check_time: str = "00:05") -> "NetPolicy":
        """读策略；文件缺失或损坏时用传入的默认值建一条新策略。"""
        path = Path(path)
        data: dict = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                data = {}
        policy = cls(
            cycle_days=int(data.get("cycle_days", cycle_days) or cycle_days),
            scope=str(data.get("scope", scope) or scope),
            account_status=str(data.get("account_status", account_status) or account_status),
            end_date_rule=str(data.get("end_date_rule", "today") or "today"),
            check_time=str(data.get("check_time", check_time) or check_time),
            enabled=bool(data.get("enabled", False)),
            last_subscribed_on=_as_date(data.get("last_subscribed_on")),
            path=path,
        )
        return policy
