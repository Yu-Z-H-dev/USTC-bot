"""第二课堂提醒与签到/签退窗口规则（唯一来源）。

提醒只发两次：
  1. 活动开始前 30 分钟：参加活动 + 签到提醒；
  2. 活动结束时刻：签退提醒。
不再做“第 45 分钟检测”或完成报告。

平台窗口（仅用于守望者判断异常关闭/时间变更，不再生成额外提醒）：
  签到窗口 = 活动开始前 45 分钟 ~ 活动开始后 15 分钟
  签退窗口 = 活动结束前 15 分钟 ~ 活动结束后 45 分钟

以 18:30–20:30 的活动为例：
  18:00 发送「活动即将开始，请参加并签到」
  20:30 发送「活动已结束，请及时签退」
"""
from __future__ import annotations

from datetime import datetime, timedelta

SIGNIN_OPEN_BEFORE = timedelta(minutes=45)
SIGNIN_CLOSE_AFTER = timedelta(minutes=15)
SIGNOUT_OPEN_BEFORE = timedelta(minutes=15)
SIGNOUT_CLOSE_AFTER = timedelta(minutes=45)
REMIND_BEFORE = timedelta(minutes=30)


def signin_open(start: datetime) -> datetime:
    return start - SIGNIN_OPEN_BEFORE


def signin_close(start: datetime) -> datetime:
    return start + SIGNIN_CLOSE_AFTER


def signin_remind(start: datetime) -> datetime:
    """参加/签到提醒：活动开始前 30 分钟。"""
    return start - REMIND_BEFORE


def signout_open(end: datetime) -> datetime:
    return end - SIGNOUT_OPEN_BEFORE


def signout_close(end: datetime) -> datetime:
    return end + SIGNOUT_CLOSE_AFTER


def signout_remind(end: datetime) -> datetime:
    """签退提醒：活动结束时刻。"""
    return end
