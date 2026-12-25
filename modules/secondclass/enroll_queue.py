"""满员活动的持久化跟踪名单：仅提醒或明确授权的自动候补。

规格见 docs/secondclass_behavior_spec.md §7。

要点：
  - **必须落库**：旧的空位监测把状态放在内存（`_last_apply`），进程一重启就忘干净，
    而用户要的是"跨天一直盯到报名截止"。
  - 旧记录没有明确授权，保留查看和删除，但不执行。
  - 终点是活动的 `apply_time.end`：过了就置为 expired，不再占用轮询。
  - 同一原因（同一个冲突对象 / 同一类失败）只提醒一次，避免 5 分钟刷一次屏。
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from src.utils.logger import get_logger

logger = get_logger("module.secondclass.enroll_queue")

# 队列状态
WAITING = "waiting"        # 等待空位
CONFIRMED = "confirmed"    # 已补位成功
EXPIRED = "expired"        # 报名已截止
DEAD = "dead"              # 其他原因终止（如活动被删除）

STATES = (WAITING, CONFIRMED, EXPIRED, DEAD)
AUTO = "auto"
REMIND = "remind"


@asynccontextmanager
async def _connect(db_path):
    import aiosqlite
    async with aiosqlite.connect(str(db_path)) as conn:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        yield conn


@dataclass
class QueueItem:
    activity_id: str
    state: str
    reason: Optional[str] = None          # full / full_conflict / ...
    conflict_id: Optional[str] = None     # 最近一次判定出的冲突对象
    added_at: int = 0
    last_try_at: Optional[int] = None
    tries: int = 0
    notified_at: Optional[int] = None
    notice_key: Optional[str] = None      # 去重键：同一原因只提醒一次
    mode: str = "legacy"
    owner: str = ""
    activity_name: str = ""


_ITEM_COLUMNS = ("activity_id, state, reason, conflict_id, added_at, last_try_at,"
                 " tries, notified_at, notice_key, mode, owner, activity_name")


class EnrollQueueStore:
    """补位队列的读写。"""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._initialized = False

    async def initialize(self) -> None:
        if self._initialized:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with _connect(self.db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("""
                CREATE TABLE IF NOT EXISTS enroll_queue (
                    activity_id TEXT PRIMARY KEY,
                    state       TEXT NOT NULL,
                    reason      TEXT,
                    conflict_id TEXT,
                    added_at    INTEGER NOT NULL,
                    last_try_at INTEGER,
                    tries       INTEGER NOT NULL DEFAULT 0,
                    notified_at INTEGER,
                    notice_key  TEXT,
                    mode        TEXT NOT NULL DEFAULT 'legacy',
                    owner       TEXT NOT NULL DEFAULT '',
                    activity_name TEXT NOT NULL DEFAULT ''
                )
            """)
            async with db.execute("PRAGMA table_info(enroll_queue)") as cursor:
                columns = {row[1] for row in await cursor.fetchall()}
            for name, default in (("mode", "legacy"), ("owner", ""), ("activity_name", "")):
                if name not in columns:
                    await db.execute(f"ALTER TABLE enroll_queue ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_queue_state ON enroll_queue(state)"
            )
            await db.commit()
        self._initialized = True

    # ── 写 ────────────────────────────────────────────────────────────

    async def add(
        self,
        activity_id: str,
        reason: str = "full",
        conflict_id: Optional[str] = None,
        now: Optional[int] = None,
        *,
        mode: str,
        owner: str = "",
        activity_name: str = "",
    ) -> None:
        """保存一次明确选择；状态或授权变化时重置旧轮询状态。"""
        if mode not in (AUTO, REMIND):
            raise ValueError("invalid tracking mode")
        await self.initialize()
        ts = int(now if now is not None else time.time())
        async with _connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO enroll_queue"
                "(activity_id, state, reason, conflict_id, added_at, mode, owner, activity_name)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(activity_id) DO UPDATE SET"
                "   state=excluded.state, reason=excluded.reason,"
                "   conflict_id=excluded.conflict_id, activity_name=excluded.activity_name,"
                "   added_at=CASE WHEN enroll_queue.mode=excluded.mode AND enroll_queue.owner=excluded.owner"
                "      AND enroll_queue.state=excluded.state THEN enroll_queue.added_at ELSE excluded.added_at END,"
                "   mode=excluded.mode, owner=excluded.owner,"
                "   notice_key=NULL, notified_at=NULL, tries=0, last_try_at=NULL",
                (activity_id, WAITING, reason, conflict_id, ts, mode, owner, activity_name),
            )
            await db.commit()

    async def update_state(
        self, activity_id: str, state: str, reason: Optional[str] = None
    ) -> None:
        await self.initialize()
        async with _connect(self.db_path) as db:
            if reason is None:
                await db.execute(
                    "UPDATE enroll_queue SET state=? WHERE activity_id=?",
                    (state, activity_id),
                )
            else:
                await db.execute(
                    "UPDATE enroll_queue SET state=?, reason=? WHERE activity_id=?",
                    (state, reason, activity_id),
                )
            await db.commit()

    async def record_try(self, activity_id: str, now: Optional[int] = None) -> None:
        await self.initialize()
        ts = int(now if now is not None else time.time())
        async with _connect(self.db_path) as db:
            await db.execute(
                "UPDATE enroll_queue SET tries=tries+1, last_try_at=? WHERE activity_id=?",
                (ts, activity_id),
            )
            await db.commit()

    async def mark_notified(
        self, activity_id: str, notice_key: str, now: Optional[int] = None
    ) -> bool:
        """按 notice_key 去重：同一原因只提醒一次。返回是否真的需要提醒。"""
        await self.initialize()
        async with _connect(self.db_path) as db:
            async with db.execute(
                "SELECT notice_key FROM enroll_queue WHERE activity_id=?",
                (activity_id,),
            ) as cur:
                row = await cur.fetchone()
            if row and row[0] == notice_key:
                return False
            ts = int(now if now is not None else time.time())
            await db.execute(
                "UPDATE enroll_queue SET notice_key=?, notified_at=? WHERE activity_id=?",
                (notice_key, ts, activity_id),
            )
            await db.commit()
        return True

    async def remove(self, activity_id: str) -> None:
        await self.initialize()
        async with _connect(self.db_path) as db:
            await db.execute("DELETE FROM enroll_queue WHERE activity_id=?", (activity_id,))
            await db.commit()

    # ── 读 ────────────────────────────────────────────────────────────

    async def get(self, activity_id: str) -> Optional[QueueItem]:
        await self.initialize()
        async with _connect(self.db_path) as db:
            async with db.execute(
                f"SELECT {_ITEM_COLUMNS}"
                " FROM enroll_queue WHERE activity_id=?",
                (activity_id,),
            ) as cur:
                row = await cur.fetchone()
        return self._row(row) if row else None

    async def list_waiting(self) -> list[QueueItem]:
        await self.initialize()
        async with _connect(self.db_path) as db:
            async with db.execute(
                f"SELECT {_ITEM_COLUMNS} FROM enroll_queue WHERE state=? ORDER BY added_at, activity_id",
                (WAITING,),
            ) as cur:
                return [self._row(r) for r in await cur.fetchall()]

    async def stats(self) -> dict[str, int]:
        await self.initialize()
        out = {s: 0 for s in STATES}
        async with _connect(self.db_path) as db:
            async with db.execute(
                "SELECT state, COUNT(*) FROM enroll_queue GROUP BY 1"
            ) as cur:
                for state, count in await cur.fetchall():
                    if state in out:
                        out[state] = count
        return out

    @staticmethod
    def _row(row) -> QueueItem:
        return QueueItem(
            activity_id=row[0],
            state=row[1],
            reason=row[2],
            conflict_id=row[3],
            added_at=row[4] or 0,
            last_try_at=row[5],
            tries=row[6] or 0,
            notified_at=row[7],
            notice_key=row[8],
            mode=row[9],
            owner=row[10],
            activity_name=row[11],
        )
