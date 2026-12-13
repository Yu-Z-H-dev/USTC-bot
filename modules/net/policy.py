"""网络通订阅策略：全部字段来自 config.yaml 的 net 段，不再单独持久化。"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

SCOPE_VALUES = {"domestic": "2", "international": "3"}
SCOPE_LABELS = {"domestic": "国内", "international": "国际"}
STATUS_LABELS = {"1": "用户中止", "2": "一直开通", "3": "预约中止"}


@dataclass
class NetPolicy:
    """一条订阅策略：每 cycle_days 天订阅一次，每次提交同样的三个参数。"""

    cycle_days: int = 2
    scope: str = "domestic"
    # 提交动作固定为「预约中止、截止当天」；页面是「一直开通」或「用户中止」时不自动改动。
    account_status: str = "3"
    check_time: str = "00:05"

    def __post_init__(self) -> None:
        self.cycle_days = max(1, int(self.cycle_days))
        self.scope = self.scope if self.scope in SCOPE_VALUES else "domestic"
        self.account_status = (self.account_status
                               if self.account_status in STATUS_LABELS else "3")

    @classmethod
    def from_config(cls, cfg) -> "NetPolicy":
        """从 settings 的 net 配置段构造；缺省值与旧版一致。"""
        return cls(
            cycle_days=getattr(cfg, "cycle_days", 2),
            scope=getattr(cfg, "scope", "domestic"),
            account_status=getattr(cfg, "account_status", "3"),
            check_time=getattr(cfg, "check_time", "00:05"),
        )

    # ── 周期 ──────────────────────────

    def is_due(self, day: dt.date, last_subscribed_on: dt.date | None) -> bool:
        """今天是否轮到订阅。从未订阅过则立即到期。"""
        if last_subscribed_on is None:
            return True
        return (day - last_subscribed_on).days >= self.cycle_days

    def next_due(self, day: dt.date, last_subscribed_on: dt.date | None) -> dt.date:
        """下次该订阅的日期；已过期（漏跑）时返回今天。"""
        if last_subscribed_on is None:
            return day
        due = last_subscribed_on + dt.timedelta(days=self.cycle_days)
        return max(due, day)

    @property
    def scope_value(self) -> str:
        """提交给页面的 scope 取值。"""
        return SCOPE_VALUES[self.scope]

    def describe(self) -> str:
        scope = SCOPE_LABELS.get(self.scope, self.scope)
        status = STATUS_LABELS.get(self.account_status, self.account_status)
        return (f"每 {self.cycle_days} 天订阅一次 · {scope} · {status} · 截止=当天"
                f" · 检查时刻 {self.check_time}")
