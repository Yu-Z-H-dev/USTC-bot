"""冲突计算 —— 谁占用了你的时间。

规格见 docs/secondclass_behavior_spec.md §6。

**占位集合**（谁在占用时间）：

    已报名（applied=1，未结束）

“想去”只是兴趣态度，不再等同于真实报名，也不参与占位/冲突判定。
2026-12-14 解耦：想去不再自动报名，也不再阻止其他活动报名。

不参与判定的（沿用既有口径）：
  - 系列活动容器（is_series=1）
  - 提交作品类（participation_form=1）
  - 起止跨天的活动（现有实现只比较同一天内的）
  - 结束超过 1 天的已报名活动（避免历史活动一直挡路）
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional

from pyustc.young import SecondClass

from src.utils.logger import get_logger

from .enroll_service import Conflict

logger = get_logger("module.secondclass.conflict")

# 已报名活动结束超过这个时长就不再占位
ENDED_GRACE = timedelta(days=1)


@dataclass
class Occupied:
    """一段被占用的时间。"""

    activity_id: str
    name: str
    start: datetime
    end: datetime
    source: str = "enrolled"   # 仅真实已报名


def parse_hold(raw: str | None) -> Optional[tuple[datetime, datetime]]:
    """解析 hold_time 的 JSON。返回 (start, end)，无法解析返回 None。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    start_str = data.get("start")
    if not start_str:
        return None
    try:
        start = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    end_str = data.get("end")
    end = None
    if end_str:
        try:
            end = datetime.strptime(end_str, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            end = None
    return start, (end or start)


def is_same_day(start: datetime, end: datetime) -> bool:
    return start.date() == end.date()


def occupancy_from_enrollment(activity: SecondClass, now: datetime) -> Occupied | None:
    """Build an occupancy for a confirmed write using the same scope as the snapshot."""
    if str(activity.data.get("itemCategory")) == "1" or str(activity.data.get("form")) == "1":
        return None
    try:
        hold = activity.hold_time
    except (KeyError, TypeError, ValueError):
        return None
    if hold is None or hold.start is None:
        return None
    start, end = hold.start, hold.end or hold.start
    if not is_same_day(start, end) or end < now - ENDED_GRACE:
        return None
    return Occupied(activity.id, activity.name or activity.id, start, end)


def load_occupancy(
    db_path: Path,
    want_ids: Iterable[str] = (),
    now: Optional[datetime] = None,
) -> list[Occupied]:
    """从快照库读出占位时间段（同步实现，调用方负责丢线程池）。"""
    now = now or datetime.now()
    # want_ids 保留参数兼容；解耦后不再把“想去”当作已占用。
    _ = want_ids
    result: list[Occupied] = []
    if not Path(db_path).exists():
        return result

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as e:
        logger.warning(f"打开快照库失败: {e}")
        return result

    try:
        rows = conn.execute(
            "SELECT id, name, hold_time, is_series, participation_form, applied"
            " FROM all_secondclass"
        ).fetchall()
    except sqlite3.Error as e:
        logger.warning(f"读取活动时间失败: {e}")
        conn.close()
        return result
    conn.close()

    for activity_id, name, hold_raw, is_series, form, applied in rows:
        if is_series:
            continue
        if str(form or "0") == "1":
            continue
        if not applied:
            continue

        parsed = parse_hold(hold_raw)
        if parsed is None:
            continue
        start, end = parsed
        if not is_same_day(start, end):
            continue
        if end < now - ENDED_GRACE:
            continue

        result.append(Occupied(
            activity_id=activity_id,
            name=name or "未知活动",
            start=start,
            end=end,
            source="enrolled",
        ))
    return result


async def load_occupancy_async(
    db_path: Path,
    want_ids: Iterable[str] = (),
    now: Optional[datetime] = None,
) -> list[Occupied]:
    """在线程池里跑同步实现，避免阻塞事件循环。"""
    return await asyncio.to_thread(load_occupancy, db_path, list(want_ids), now)


def find_conflict(
    activity: SecondClass,
    occupied: list[Occupied],
    *,
    skip_ids: Iterable[str] = (),
) -> Optional[Conflict]:
    """判断某个活动是否与占位集合重叠。"""
    raw = None
    try:
        hold = activity.hold_time
    except (KeyError, TypeError):
        hold = None
    if hold is None or not hold.start:
        return None
    start = hold.start
    end = hold.end or start
    if not is_same_day(start, end):
        return None

    skip = set(skip_ids) | {activity.id}
    for item in occupied:
        if item.activity_id in skip:
            continue
        if not is_same_day(item.start, item.end):
            continue
        if start < item.end and end > item.start:
            return Conflict(
                activity_id=item.activity_id,
                activity_name=item.name,
                window=f"{start:%m-%d %H:%M}~{end:%H:%M}",
            )
    return None
