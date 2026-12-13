"""第二课堂签到/签退窗口规则（唯一来源）。

平台规则（60 分钟窗口）：
  签到窗口 = 活动开始前 45 分钟 ~ 活动开始后 15 分钟
  签退窗口 = 活动结束前 15 分钟 ~ 活动结束后 45 分钟

每个窗口只发两次：
  1. 窗口开始后第 15 分钟：发送卡片提醒（第一次提醒）；
  2. 窗口开始后第 45 分钟：检测签到/签退；
     未完成 → 提醒；已完成 → 输出「签到完成 / 签退完成」。

因此：
  签到：第一次 = 开始前 30 分钟，检测 = 活动开始时刻，窗口关闭 = 开始后 15 分钟；
  签退：第一次 = 活动结束时刻，检测 = 结束后 30 分钟，窗口关闭 = 结束后 45 分钟。
"""
from __future__ import annotations

from datetime import datetime, timedelta

SIGNIN_OPEN_BEFORE = timedelta(minutes=45)
SIGNIN_CLOSE_AFTER = timedelta(minutes=15)
SIGNOUT_OPEN_BEFORE = timedelta(minutes=15)
SIGNOUT_CLOSE_AFTER = timedelta(minutes=45)
FIRST_REMIND_AFTER_OPEN = timedelta(minutes=15)
CHECKPOINT_AFTER_OPEN = timedelta(minutes=45)


def signin_open(start: datetime) -> datetime:
    return start - SIGNIN_OPEN_BEFORE


def signin_close(start: datetime) -> datetime:
    return start + SIGNIN_CLOSE_AFTER


def signin_first_remind(start: datetime) -> datetime:
    return signin_open(start) + FIRST_REMIND_AFTER_OPEN


def signin_check(start: datetime) -> datetime:
    return signin_open(start) + CHECKPOINT_AFTER_OPEN


def signout_open(end: datetime) -> datetime:
    return end - SIGNOUT_OPEN_BEFORE


def signout_close(end: datetime) -> datetime:
    return end + SIGNOUT_CLOSE_AFTER


def signout_first_remind(end: datetime) -> datetime:
    return signout_open(end) + FIRST_REMIND_AFTER_OPEN


def signout_check(end: datetime) -> datetime:
    return signout_open(end) + CHECKPOINT_AFTER_OPEN
