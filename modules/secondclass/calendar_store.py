"""第二课堂 — 活动 ↔ 飞书日历事件映射表。

记录「二课活动 id → 飞书日历 event_id」的对应关系，用于：
- 取消报名 / 扫描漂移时，精确删除对应日历日程；
- 避免扫描对账与卡片报名并发时重复创建日程。

持久化为 JSON 文件（原子写），路径：data/secondclass/calendar_map.json。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Optional

from src.utils.logger import get_logger

logger = get_logger("module.secondclass.calendar_store")


class CalendarStore:
    """活动 ↔ 日历事件映射表（内存 + 磁盘原子持久化）。"""

    def __init__(self, db_dir: Path):
        self._path = Path(db_dir) / "calendar_map.json"
        self._lock = threading.RLock()
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    # ── 磁盘读写 ──────────────────────────────────

    def _load(self) -> None:
        if not self._path.exists():
            self._data = {}
            return
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                self._data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"日历映射表读取失败，按空处理: {e}")
            self._data = {}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
            tmp.replace(self._path)
        except OSError as e:
            logger.error(f"日历映射表写入失败: {e}")

    # ── 查询 ──────────────────────────────────────

    def get(self, activity_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            return self._data.get(activity_id)

    def all(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return dict(self._data)

    def exists(self, activity_id: str) -> bool:
        with self._lock:
            return activity_id in self._data

    def has_event(self, activity_id: str) -> bool:
        """该活动是否已有真实 event_id（而非 pending 占位）。"""
        rec = self.get(activity_id)
        return bool(rec and rec.get("event_id"))

    def is_fresh_pending(self, activity_id: str, ttl_seconds: int) -> bool:
        """是否存在「仍在处理中」的 pending 占位（写入时间未超 TTL）。

        mark_pending 在调用飞书 API 前落占位以防并发重复创建，正常路径由
        ensure_calendar_event 的 finally 清除。但进程被强杀（SIGKILL / 断电 /
        OOM）时 finally 不会执行，占位会永久残留；若守卫只看「记录是否存在」，
        该活动将再也建不出日历日程。

        因此这里以 created_at 判定新鲜度：只有 TTL 内的占位才算「处理中」。
        created_at 缺失（旧格式记录）时按陈旧处理，优先保证可恢复。
        """
        rec = self.get(activity_id)
        if not rec or rec.get("event_id"):
            return False
        created = rec.get("created_at")
        if not isinstance(created, (int, float)):
            return False
        return (time.time() - created) < ttl_seconds

    # ── 写入 ──────────────────────────────────────

    def mark_pending(self, activity_id: str, activity_name: str, attendee: str | None) -> None:
        """调飞书 API 之前先落一条 pending 记录，防并发重复创建。"""
        with self._lock:
            self._data[activity_id] = {
                "event_id": None,
                "activity_name": activity_name,
                "attendee_open_id": attendee,
                "state": "pending",
                "created_at": int(time.time()),
            }
            self._save()

    def set_event(self, activity_id: str, event_id: str) -> None:
        """pending 记录回填真实 event_id。"""
        with self._lock:
            rec = self._data.get(activity_id)
            if rec is None:
                self._data[activity_id] = {}
                rec = self._data[activity_id]
            rec["event_id"] = event_id
            rec["state"] = "synced"
            rec["synced_at"] = int(time.time())
            self._save()

    def remove(self, activity_id: str) -> None:
        with self._lock:
            if activity_id in self._data:
                del self._data[activity_id]
                self._save()

    def remove_by_name(self, activity_name: str) -> None:
        """删除所有名称匹配的记录（无 event_id 时的兜底）。"""
        with self._lock:
            removed = [aid for aid, rec in self._data.items()
                       if rec.get("activity_name") == activity_name]
            for aid in removed:
                del self._data[aid]
            if removed:
                self._save()
