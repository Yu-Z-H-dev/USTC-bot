"""第二课堂「活动态度」数据层 —— 三档标签的唯一真相来源。

设计（见 docs/secondclass_behavior_spec.md §1、§2）：

一个活动同时有三条**正交**的线：
  1. 态度（本模块）：`想去` / `再看看` / `别推了`
  2. 报名状态（平台事实）：已报名 / 未报名
  3. 补位状态（补位队列）：无 / 等待中 / 成功 / 已过期

态度本身分两列存：
  - `ai_verdict`   AI 首次判定（会随「改提示词/换模型/改画像」失效重判）
  - `user_verdict` 用户的手动覆盖（NULL = 未表态）

**有效值** = user_verdict 非空时取它，否则取 ai_verdict。
保留 AI 原始判定是为了让系统能学到「AI 判了什么、你改成了什么」。

与旧表的迁移关系（见规格 §2.3）：
  - `interested_activities` → user_verdict='want'
  - `ignored_activities`     → user_verdict='skip'
  - `ai_filter_result`       → 不迁移（二元语义已被三档取代，一次性作废重判）
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Iterable, Optional

from src.utils.logger import get_logger

logger = get_logger("module.secondclass.attitude")


# ── 三档取值 ──────────────────────────────────────────────────────────

WANT = "want"       # 想去
MAYBE = "maybe"     # 再看看
SKIP = "skip"       # 别推了

VERDICTS = (WANT, MAYBE, SKIP)

VERDICT_LABELS = {
    WANT: "想去",
    MAYBE: "再看看",
    SKIP: "别推了",
}


def normalize_verdict(value: Optional[str]) -> Optional[str]:
    """把外部输入收敛到三档之一；无法识别返回 None。"""
    if value is None:
        return None
    text = str(value).strip().lower()
    alias = {
        "want": WANT, "想去": WANT, "interested": WANT, "true": WANT,
        "maybe": MAYBE, "再看看": MAYBE, "不确定": MAYBE,
        "skip": SKIP, "别推了": SKIP, "不感兴趣": SKIP, "ignored": SKIP,
        "false": SKIP,
    }
    return alias.get(text)


@asynccontextmanager
async def _connect(db_path):
    import aiosqlite
    async with aiosqlite.connect(str(db_path)) as conn:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        yield conn


@dataclass
class ActivityAttitude:
    """一个活动的态度记录。"""

    activity_id: str
    ai_verdict: Optional[str] = None
    ai_reason: Optional[str] = None
    ai_hash: Optional[str] = None
    ai_at: Optional[int] = None
    user_verdict: Optional[str] = None
    updated_at: int = 0

    @property
    def effective(self) -> Optional[str]:
        """有效值：用户覆盖优先，否则 AI 判定。"""
        return self.user_verdict or self.ai_verdict

    @property
    def is_user_set(self) -> bool:
        return self.user_verdict is not None


class AttitudeStore:
    """态度表的读写。所有方法都容忍空输入。"""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._initialized = False

    # ── 建表与迁移 ────────────────────────────────────────────────────

    async def initialize(self) -> None:
        if self._initialized:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        async with _connect(self.db_path) as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS activity_attitude (
                    activity_id  TEXT PRIMARY KEY,
                    ai_verdict   TEXT,
                    ai_reason    TEXT,
                    ai_hash      TEXT,
                    ai_at        INTEGER,
                    user_verdict TEXT,
                    updated_at   INTEGER NOT NULL DEFAULT 0
                )
            """)
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_attitude_user ON activity_attitude(user_verdict)"
            )
            await db.execute("""
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            await db.commit()

            migrated = await self._meta_get(db, "attitude_migrated")
            if not migrated:
                await self._migrate_legacy(db)
                await self._meta_set(db, "attitude_migrated", "1")
                await db.commit()

        self._initialized = True

    @staticmethod
    async def _meta_get(db, key: str) -> Optional[str]:
        async with db.execute("SELECT value FROM schema_meta WHERE key=?", (key,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else None

    @staticmethod
    async def _meta_set(db, key: str, value: str) -> None:
        await db.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)", (key, value)
        )

    @staticmethod
    async def _migrate_legacy(db) -> None:
        """把旧的两张偏好表搬成三档。只跑一次（由 schema_meta 记账）。"""
        migrated = 0
        for table, verdict in (
            ("interested_activities", WANT),
            ("ignored_activities", SKIP),
        ):
            try:
                async with db.execute(f"SELECT activity_id, added_at FROM {table}") as cur:
                    rows = await cur.fetchall()
            except Exception:  # noqa: BLE001 — 旧表可能不存在
                continue
            for activity_id, added_at in rows:
                await db.execute(
                    "INSERT OR IGNORE INTO activity_attitude"
                    "(activity_id, user_verdict, updated_at) VALUES (?, ?, ?)",
                    (activity_id, verdict, int(added_at or 0)),
                )
                migrated += 1
        if migrated:
            logger.info(f"态度表迁移完成：从旧偏好表导入 {migrated} 条")

    # ── 读 ────────────────────────────────────────────────────────────

    async def get(self, activity_id: str) -> Optional[ActivityAttitude]:
        await self.initialize()
        async with _connect(self.db_path) as db:
            async with db.execute(
                "SELECT activity_id, ai_verdict, ai_reason, ai_hash, ai_at,"
                " user_verdict, updated_at FROM activity_attitude WHERE activity_id=?",
                (activity_id,),
            ) as cur:
                row = await cur.fetchone()
        return self._row_to_model(row) if row else None

    async def get_many(self, ids: Iterable[str]) -> dict[str, ActivityAttitude]:
        await self.initialize()
        ids = [i for i in ids if i]
        if not ids:
            return {}
        out: dict[str, ActivityAttitude] = {}
        # 分批避免 SQLite 变量上限
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            placeholders = ",".join("?" * len(chunk))
            async with _connect(self.db_path) as db:
                async with db.execute(
                    "SELECT activity_id, ai_verdict, ai_reason, ai_hash, ai_at,"
                    f" user_verdict, updated_at FROM activity_attitude"
                    f" WHERE activity_id IN ({placeholders})",
                    chunk,
                ) as cur:
                    for row in await cur.fetchall():
                        model = self._row_to_model(row)
                        out[model.activity_id] = model
        return out

    async def effective_map(self, ids: Iterable[str]) -> dict[str, str]:
        """{activity_id: 有效值}，只包含有态度的活动。"""
        records = await self.get_many(ids)
        return {
            aid: rec.effective
            for aid, rec in records.items()
            if rec.effective in VERDICTS
        }

    async def ids_with_effective(self, verdict: str) -> list[str]:
        """有效值等于某档的全部活动 id（含 AI 判的）。"""
        await self.initialize()
        async with _connect(self.db_path) as db:
            async with db.execute(
                "SELECT activity_id FROM activity_attitude"
                " WHERE COALESCE(user_verdict, ai_verdict) = ?",
                (verdict,),
            ) as cur:
                return [r[0] for r in await cur.fetchall()]

    async def user_set_ids(self, verdict: str) -> list[str]:
        """**用户亲手**设成某档的活动 id（AI 判的不算）。"""
        await self.initialize()
        async with _connect(self.db_path) as db:
            async with db.execute(
                "SELECT activity_id FROM activity_attitude WHERE user_verdict = ?",
                (verdict,),
            ) as cur:
                return [r[0] for r in await cur.fetchall()]

    async def stats(self) -> dict[str, int]:
        await self.initialize()
        out = {v: 0 for v in VERDICTS}
        async with _connect(self.db_path) as db:
            async with db.execute(
                "SELECT COALESCE(user_verdict, ai_verdict) AS v, COUNT(*)"
                " FROM activity_attitude GROUP BY 1"
            ) as cur:
                for verdict, count in await cur.fetchall():
                    if verdict in out:
                        out[verdict] = count
        return out

    # ── 写 ────────────────────────────────────────────────────────────

    async def set_ai(
        self,
        activity_id: str,
        verdict: str,
        reason: str = "",
        config_hash: Optional[str] = None,
        now: Optional[int] = None,
    ) -> bool:
        """写入 AI 判定。

        - `config_hash` 与已存值相同 → 视为缓存命中，不覆盖（返回 False）。
        - 哈希不同（改了提示词/模型/画像）→ 覆盖为新判定。
        - 用户覆盖列**不受影响**。
        """
        verdict = normalize_verdict(verdict)
        if verdict is None:
            raise ValueError(f"未知的态度取值: {verdict!r}")
        await self.initialize()
        ts = int(now if now is not None else time.time())

        async with _connect(self.db_path) as db:
            if config_hash is not None:
                async with db.execute(
                    "SELECT ai_hash FROM activity_attitude WHERE activity_id=?",
                    (activity_id,),
                ) as cur:
                    row = await cur.fetchone()
                if row and row[0] == config_hash:
                    return False
            await db.execute(
                "INSERT INTO activity_attitude"
                "(activity_id, ai_verdict, ai_reason, ai_hash, ai_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(activity_id) DO UPDATE SET"
                "   ai_verdict=excluded.ai_verdict,"
                "   ai_reason=excluded.ai_reason,"
                "   ai_hash=excluded.ai_hash,"
                "   ai_at=excluded.ai_at,"
                "   updated_at=excluded.updated_at",
                (activity_id, verdict, reason or "", config_hash, ts, ts),
            )
            await db.commit()
        return True

    async def set_user(
        self,
        activity_id: str,
        verdict: Optional[str],
        now: Optional[int] = None,
    ) -> None:
        """写入用户覆盖；传 None 表示撤销覆盖（回落到 AI 判定）。"""
        await self.initialize()
        verdict = normalize_verdict(verdict)
        ts = int(now if now is not None else time.time())

        async with _connect(self.db_path) as db:
            if verdict is None:
                await db.execute(
                    "UPDATE activity_attitude SET user_verdict=NULL, updated_at=?"
                    " WHERE activity_id=?",
                    (ts, activity_id),
                )
            else:
                await db.execute(
                    "INSERT INTO activity_attitude(activity_id, user_verdict, updated_at)"
                    " VALUES (?, ?, ?)"
                    " ON CONFLICT(activity_id) DO UPDATE SET"
                    "   user_verdict=excluded.user_verdict,"
                    "   updated_at=excluded.updated_at",
                    (activity_id, verdict, ts),
                )
            await db.commit()

    # ── 内部 ──────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_model(row) -> ActivityAttitude:
        return ActivityAttitude(
            activity_id=row[0],
            ai_verdict=row[1],
            ai_reason=row[2],
            ai_hash=row[3],
            ai_at=row[4],
            user_verdict=row[5],
            updated_at=row[6] or 0,
        )
