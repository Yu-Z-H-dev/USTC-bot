"""第二课堂数据层 — SQLite 快照读写 + 偏好存储 + 搜索索引。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Literal, Mapping

import aiosqlite
from pyustc.young import SecondClass
from pyustc.young.second_class import Status

from src.utils.logger import get_logger

from .mapper import secondclass_from_db_row, secondclass_to_db_row
from .models import EnrolledActivityTime

logger = get_logger("module.secondclass.db")


@asynccontextmanager
async def _connect(db_path):
    """统一的 SQLite 连接助手：自动开启 WAL 模式和 busy_timeout。"""
    async with aiosqlite.connect(str(db_path)) as conn:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        yield conn


# ── FTS 搜索索引 ─────────────────────────────

FTS_TABLE = "all_secondclass_fts"
FTS_COLUMNS = ["id", "name", "department", "labels", "conceive", "place_info"]
MIN_TRIGRAM_QUERY_LENGTH = 3


def keyword_can_use_trigram(keyword: str) -> bool:
    return len(keyword.strip()) >= MIN_TRIGRAM_QUERY_LENGTH


def quote_fts_query(keyword: str) -> str:
    """将关键词转为 FTS5 短语查询。"""
    return f'"{keyword}"'


def ensure_base_search_indexes(conn: sqlite3.Connection) -> None:
    """为 all_secondclass 创建基础索引。"""
    cursor = conn.cursor()
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_all_status ON all_secondclass(status)",
        "CREATE INDEX IF NOT EXISTS idx_all_name ON all_secondclass(name)",
        "CREATE INDEX IF NOT EXISTS idx_all_scan_time ON all_secondclass(scan_timestamp)",
        "CREATE INDEX IF NOT EXISTS idx_all_parent ON all_secondclass(parent_id)",
    ]
    for sql in indexes:
        try:
            cursor.execute(sql)
        except sqlite3.Error:
            pass


def supports_trigram_fts5(conn: sqlite3.Connection) -> bool:
    """检测当前 SQLite 是否支持 FTS5 trigram。"""
    try:
        cursor = conn.cursor()
        cursor.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS _fts_test USING fts5("
            "content=, tokenize='trigram'"
            ")"
        )
        cursor.execute("DROP TABLE IF EXISTS _fts_test")
        return True
    except sqlite3.OperationalError:
        return False


def has_full_text_search_index(conn: aiosqlite.Connection | sqlite3.Connection) -> bool:
    """检查 FTS 表是否存在且列兼容。"""
    try:
        cursor = (
            conn.execute(f"SELECT id FROM {FTS_TABLE} LIMIT 1")
            if isinstance(conn, aiosqlite.Connection)
            else conn.execute(f"SELECT id FROM {FTS_TABLE} LIMIT 1")
        )
        cursor.fetchone()
        return True
    except (sqlite3.OperationalError, Exception):
        return False


def rebuild_full_text_search_index(conn: sqlite3.Connection) -> bool:
    """重建 FTS 搜索索引。返回是否成功。"""
    try:
        if not supports_trigram_fts5(conn):
            logger.debug("当前 SQLite 不支持 FTS5 trigram")
            return False

        cursor = conn.cursor()
        cursor.execute(f"DROP TABLE IF EXISTS {FTS_TABLE}")
        cursor.execute(f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE}
            USING fts5(id UNINDEXED, name, department, labels, conceive, place_info, tokenize='trigram')
        """)
        cursor.execute(f"""
            INSERT INTO {FTS_TABLE}(id, name, department, labels, conceive, place_info)
            SELECT id, COALESCE(name,''), COALESCE(department,''),
                   COALESCE(labels,''), COALESCE(conceive,''), COALESCE(place_info,'')
            FROM all_secondclass
        """)
        return True
    except sqlite3.OperationalError as e:
        logger.debug(f"FTS5 trigram 不可用: {e}")
        return False


async def rebuild_full_text_search_index_async(conn: aiosqlite.Connection) -> bool:
    """异步重建 FTS 搜索索引。"""
    try:
        cursor = await conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS _fts_test_async USING fts5("
            "content=, tokenize='trigram')"
        )
        await conn.execute("DROP TABLE IF EXISTS _fts_test_async")
    except sqlite3.OperationalError:
        logger.debug("当前 SQLite 不支持 FTS5 trigram (async)")
        return False

    try:
        await conn.execute(f"DROP TABLE IF EXISTS {FTS_TABLE}")
        await conn.execute(f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE}
            USING fts5(id UNINDEXED, name, department, labels, conceive, place_info, tokenize='trigram')
        """)
        await conn.execute(f"""
            INSERT INTO {FTS_TABLE}(id, name, department, labels, conceive, place_info)
            SELECT id, COALESCE(name,''), COALESCE(department,''),
                   COALESCE(labels,''), COALESCE(conceive,''), COALESCE(place_info,'')
            FROM all_secondclass
        """)
        return True
    except sqlite3.OperationalError as e:
        logger.debug(f"FTS5 trigram 不可用 (async): {e}")
        return False


# ── 活动快照数据库 ──────────────────────────

ACTIVITY_TABLE_COLUMNS = """
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status INTEGER NOT NULL,
    create_time TEXT,
    apply_time TEXT,
    hold_time TEXT,
    tel TEXT NOT NULL,
    valid_hour REAL,
    apply_num INTEGER,
    apply_limit INTEGER,
    applied INTEGER,
    need_sign_info INTEGER NOT NULL,
    module TEXT,
    department TEXT,
    labels TEXT,
    conceive TEXT NOT NULL,
    is_series INTEGER NOT NULL,
    place_info TEXT,
    children_id TEXT,
    parent_id TEXT,
    scan_timestamp INTEGER NOT NULL,
    deep_scaned BOOLEAN NOT NULL,
    deep_scaned_time INTEGER,
    participation_form INTEGER,
    is_overlap INTEGER DEFAULT 0,
    overlap_reason TEXT
"""

INSERT_SQL = f"""
    INSERT OR REPLACE INTO {{table}} (
        id, name, status, create_time, apply_time, hold_time,
        tel, valid_hour, apply_num, apply_limit, applied,
        need_sign_info, module, department, labels, conceive,
        is_series, children_id, parent_id, scan_timestamp,
        deep_scaned, deep_scaned_time,
        place_info, participation_form,
        is_overlap, overlap_reason
    ) VALUES (
        :id, :name, :status, :create_time, :apply_time, :hold_time,
        :tel, :valid_hour, :apply_num, :apply_limit, :applied,
        :need_sign_info, :module, :department, :labels, :conceive,
        :is_series, :children_id, :parent_id, :scan_timestamp,
        :deep_scaned, :deep_scaned_time,
        :place_info, :participation_form,
        :is_overlap, :overlap_reason
    )
"""


class SecondClassDB:
    """活动快照数据库写入操作。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._ensure_tables()

    @contextmanager
    def _get_connection(self) -> Iterator[sqlite3.Connection]:
        """打开连接并在退出时显式关闭。

        注意：`sqlite3.Connection` 的 `with` 只管事务（成功提交/异常回滚），
        **不会关闭连接**。此前直接 `with self._get_connection() as conn:` 会把
        连接一直留到 GC 回收，导致同一快照文件被同时打开多个 fd（实测 5 个）。
        故这里自己保证 close()。所有调用点均已在块内显式 commit()。
        """
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _ensure_tables(self):
        with self._lock:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"CREATE TABLE IF NOT EXISTS all_secondclass ({ACTIVITY_TABLE_COLUMNS})"
                )
                cursor.execute("DROP TABLE IF EXISTS enrolled_secondclass")
                ensure_base_search_indexes(conn)
                conn.commit()

    async def update_all_secondclass(
        self,
        secondclasses: list[SecondClass],
        expand_series: bool = False,
    ):
        """全量替换 all_secondclass 表。

        注意：deep_update（深度更新活动详情）由 service 层调用方负责，
        数据层只负责写入快照。
        """
        scan_timestamp = int(time.time())
        rows_to_insert: list[dict[str, Any]] = []
        all_ids: set[str] = set()
        parent_children_map: dict[str, list[SecondClass]] = {}

        for sc in secondclasses:
            all_ids.add(sc.id)
            if sc.is_series and expand_series:
                try:
                    children = await sc.get_children()
                    parent_children_map[sc.id] = children
                    for child in children:
                        if child.id not in all_ids:
                            all_ids.add(child.id)
                except Exception:
                    parent_children_map[sc.id] = []

        for sc in secondclasses:
            children = parent_children_map.get(sc.id, [])
            children_ids = [c.id for c in children] if children else None
            row = secondclass_to_db_row(
                sc, children_ids=children_ids,
                scan_timestamp=scan_timestamp, deep_scaned=True,
                deep_scaned_time=scan_timestamp,
            )
            rows_to_insert.append(row)
            for child in children:
                row = secondclass_to_db_row(
                    child, parent_id=sc.id,
                    scan_timestamp=scan_timestamp, deep_scaned=True,
                    deep_scaned_time=scan_timestamp,
                )
                rows_to_insert.append(row)

        with self._lock:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                if all_ids:
                    placeholders = ",".join("?" * len(all_ids))
                    cursor.execute(
                        f"DELETE FROM all_secondclass WHERE id NOT IN ({placeholders})",
                        list(all_ids),
                    )
                else:
                    cursor.execute("DELETE FROM all_secondclass")
                cursor.executemany(INSERT_SQL.format(table="all_secondclass"), rows_to_insert)
                rebuild_full_text_search_index(conn)
                conn.commit()

    @staticmethod
    def _within_enrolled_retention(row: Mapping[str, Any], now: datetime) -> bool:
        """已结束项目保留 24 小时；结束时间缺失时保留等待详情补全。"""
        hold_time = row.get("hold_time")
        if not hold_time:
            return True
        try:
            end = json.loads(hold_time).get("end")
            if not end:
                return True
            return datetime.strptime(end, "%Y-%m-%d %H:%M:%S") >= now - timedelta(days=1)
        except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
            return True

    # 已报名项目离开公开列表后，只能从「我的参与」拿到新数据。
    # 这些字段以新数据为准：活动可能被组织方改时间、改状态。
    FRESH_ENROLLED_FIELDS = (
        "name",
        "status",
        "apply_time",
        "hold_time",
        "tel",
        "valid_hour",
        "need_sign_info",
        "is_series",
        "participation_form",
    )
    # 参与列表的 applyNum 恒为 0（实测 301/301），peopleNum 偶发缺失；
    # 只在新区 > 0 时覆盖，避免把快照里补全过的人数抹成 0。
    FRESH_ENROLLED_NUMERIC_FIELDS = ("apply_num", "apply_limit")

    @classmethod
    def _merge_enrolled_row(
        cls, previous: Mapping[str, Any], fresh: Mapping[str, Any]
    ) -> dict[str, Any]:
        """保留上一份快照的详情字段，用最新参与记录覆盖时间/状态等。

        原实现直接 `previous_rows.get(id, raw_row)` —— 整行沿用旧快照，
        把刚拉到的 `et` 丢掉。于是活动一离开公开列表，快照里的时间就永久
        冻结（2026-11-29「树之新叶」22:00 冻结、实际 21:11 结束，教训）。
        """
        row = dict(previous)
        for field in cls.FRESH_ENROLLED_FIELDS:
            value = fresh.get(field)
            if value is not None:
                row[field] = value
        for field in cls.FRESH_ENROLLED_NUMERIC_FIELDS:
            value = fresh.get(field)
            if value:
                row[field] = value
        # 本次合并确实看过这条记录，扫描时间跟着更新（diff 已忽略该字段）
        if fresh.get("scan_timestamp"):
            row["scan_timestamp"] = fresh["scan_timestamp"]
        return row

    async def merge_enrolled(
        self,
        activities: list[SecondClass],
        previous_db_path: Path | None = None,
        now: datetime | None = None,
    ) -> int:
        """把报名状态合入 all 表。

        详情字段（module/place/conceive…）继承上一快照，**时间与状态以最新
        参与记录为准**，否则已报名项目的时间会被永久冻结。
        """
        now = now or datetime.now()
        scan_ts = int(time.time())
        rows = [
            secondclass_to_db_row(sc, scan_timestamp=scan_ts, deep_scaned=False)
            for sc in activities
        ]
        previous_rows: dict[str, dict[str, Any]] = {}
        if previous_db_path and previous_db_path.exists():
            with sqlite3.connect(str(previous_db_path)) as previous:
                previous.row_factory = sqlite3.Row
                try:
                    previous_rows = {
                        str(row["id"]): dict(row)
                        for row in previous.execute(
                            "SELECT * FROM all_secondclass WHERE applied = 1"
                        )
                    }
                except sqlite3.OperationalError:
                    previous_rows = {}

        with self._lock:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("UPDATE all_secondclass SET applied = 0")
                merged = 0
                for raw_row in rows:
                    existing = cursor.execute(
                        "SELECT 1 FROM all_secondclass WHERE id = ?", (raw_row["id"],)
                    ).fetchone()
                    if existing:
                        cursor.execute(
                            "UPDATE all_secondclass SET applied = 1 WHERE id = ?",
                            (raw_row["id"],),
                        )
                        merged += 1
                        continue

                    previous = previous_rows.get(str(raw_row["id"]))
                    row = (
                        self._merge_enrolled_row(previous, raw_row)
                        if previous
                        else dict(raw_row)
                    )
                    if not self._within_enrolled_retention(row, now):
                        continue
                    row["applied"] = 1
                    row.setdefault("is_overlap", 0)
                    row.setdefault("overlap_reason", None)
                    cursor.execute(INSERT_SQL.format(table="all_secondclass"), row)
                    merged += 1
                rebuild_full_text_search_index(conn)
                conn.commit()
                return merged

    async def carry_enrolled_from(
        self, source_db_path: Path, now: datetime | None = None
    ) -> int:
        """已报名接口失败时，从上一快照补回 24 小时保留期内的项目。"""
        if not source_db_path.exists():
            return 0
        now = now or datetime.now()
        with sqlite3.connect(str(source_db_path)) as source:
            source.row_factory = sqlite3.Row
            try:
                rows = [
                    dict(row)
                    for row in source.execute(
                        "SELECT * FROM all_secondclass WHERE applied = 1"
                    )
                    if self._within_enrolled_retention(dict(row), now)
                ]
            except sqlite3.OperationalError:
                return 0

        with self._lock:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                for row in rows:
                    existing = cursor.execute(
                        "SELECT 1 FROM all_secondclass WHERE id = ?", (row["id"],)
                    ).fetchone()
                    if existing:
                        cursor.execute(
                            "UPDATE all_secondclass SET applied = 1 WHERE id = ?",
                            (row["id"],),
                        )
                    else:
                        row.setdefault("is_overlap", 0)
                        row.setdefault("overlap_reason", None)
                        cursor.execute(INSERT_SQL.format(table="all_secondclass"), row)
                rebuild_full_text_search_index(conn)
                conn.commit()
                return len(rows)

    async def prune_expired_enrolled(self, now: datetime | None = None) -> int:
        """删除举办时间已结束超过 24 小时的已报名活动，返回删除数量。"""
        now = now or datetime.now()
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    "SELECT id, hold_time FROM all_secondclass WHERE applied = 1"
                ).fetchall()
            except sqlite3.OperationalError:
                return 0
        expired = [
            str(row["id"])
            for row in rows
            if not self._within_enrolled_retention(dict(row), now)
        ]
        if not expired:
            return 0
        return await self.delete_all_activities(expired)

    async def patch_activity_times(
        self,
        activity_id: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        status: int | None = None,
    ) -> bool:
        """用实时数据回写单条活动的举办时间/状态（守望者专用）。

        快照是全量扫描的产物，临场项目每 60 秒就可能变一次；只改这一行，
        不重建整张表，也不受下一次快照轮换影响（下一轮扫描会用新数据覆盖）。
        """
        sets: list[str] = []
        params: list[Any] = []
        if start is not None and end is not None:
            sets.append("hold_time = ?")
            params.append(json.dumps({
                "start": start.strftime("%Y-%m-%d %H:%M:%S"),
                "end": end.strftime("%Y-%m-%d %H:%M:%S"),
            }))
        if status is not None:
            sets.append("status = ?")
            params.append(int(status))
        if not sets:
            return False
        params.append(activity_id)
        try:
            with self._lock:
                with self._get_connection() as conn:
                    cursor = conn.execute(
                        f"UPDATE all_secondclass SET {', '.join(sets)} WHERE id = ?",
                        params,
                    )
                    conn.commit()
                    return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.warning(f"回写活动时间失败 {activity_id}: {e}")
            return False

    async def set_applied(self, activity_id: str, applied: bool) -> int:
        """更新统一活动快照中的报名状态。"""
        with self._lock:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "UPDATE all_secondclass SET applied = ? WHERE id = ?",
                    (int(applied), activity_id),
                )
                conn.commit()
                return cursor.rowcount

    async def update_overlap_marks(self) -> int:
        """全量重算所有活动的重叠标记并写入 is_overlap / overlap_reason 列。

        优化规则（与用户约定）：
        - 只比较现场参与的活动（跳过系列活动 is_series=1 和提交作品类 participation_form=1）
        - 只比较同一天内的活动
        - 对每个活动，检查其 hold_time 是否和已报名活动的 hold_time 重叠

        实现说明：函数体全是同步 sqlite3（无 await），每次扫描都会调用。
        若直接在事件循环线程执行会冻结所有协程并延长扫描锁持有时间，
        故通过 asyncio.to_thread 放到线程池运行。

        :return: 标记为重叠的活动数量。
        """
        return await asyncio.to_thread(self._update_overlap_marks_sync)

    def _update_overlap_marks_sync(self) -> int:
        """update_overlap_marks 的同步实现（在线程池中执行）。"""
        now = datetime.now()
        with self._lock:
            with self._get_connection() as conn:
                cursor = conn.cursor()

                # 先重置所有标记
                cursor.execute("UPDATE all_secondclass SET is_overlap = 0, overlap_reason = NULL")

                # 读取已报名活动的时间段（排除系列和提交作品类）
                enrolled_rows = cursor.execute(
                    """SELECT id, name, hold_time FROM all_secondclass
                       WHERE applied = 1
                         AND is_series = 0
                         AND (participation_form IS NULL OR CAST(participation_form AS INTEGER) != 1)"""
                ).fetchall()

                enrolled_times: list[tuple[str, str, datetime, datetime, bool]] = []
                for row in enrolled_rows:
                    hold_json = row[2]
                    if not hold_json:
                        continue
                    try:
                        data = json.loads(hold_json)
                        # hold_time 可能是合法 JSON 但不是 dict（如 "null"/"[]"），
                        # 此时 data.get 抛 AttributeError 且不在下面的 except 元组里，
                        # 会中断整个标记计算 → 全部 is_overlap 静默保持 0。
                        # 与兄弟方法 list_enrolled_time_ranges 保持一致的防御。
                        if not isinstance(data, dict):
                            continue
                        start_str = data.get("start")
                        end_str = data.get("end")
                        if not start_str:
                            continue
                        start_dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S")
                        end_dt = datetime.strptime(end_str, "%Y-%m-%d %H:%M:%S") if end_str else None
                        effective_end = end_dt or (start_dt + timedelta(hours=2))
                        if effective_end < now - timedelta(days=1):
                            continue
                        enrolled_times.append(
                            (row[0], row[1] or "未知活动", start_dt, effective_end, end_dt is not None)
                        )
                    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
                        continue

                if not enrolled_times:
                    conn.commit()
                    return 0

                # 读取待检查的活动（排除已报名、系列、提交作品类）
                candidate_rows = cursor.execute(
                    """SELECT id, hold_time FROM all_secondclass
                       WHERE applied = 0
                         AND is_series = 0
                         AND (participation_form IS NULL OR CAST(participation_form AS INTEGER) != 1)"""
                ).fetchall()

                overlap_count = 0
                for row in candidate_rows:
                    act_id = row[0]
                    hold_json = row[1]
                    if not hold_json:
                        continue
                    try:
                        data = json.loads(hold_json)
                        # 同 enrolled 侧：非 dict 的合法 JSON 会让 data.get 抛
                        # AttributeError，必须显式挡掉，否则整轮标记计算中断。
                        if not isinstance(data, dict):
                            continue
                        start_str = data.get("start")
                        end_str = data.get("end")
                        if not start_str:
                            continue
                        act_start = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S")
                        act_end = datetime.strptime(end_str, "%Y-%m-%d %H:%M:%S") if end_str else None
                        effective_end = act_end or (act_start + timedelta(hours=2))
                        # 只比较同一天内的
                        if effective_end.date() != act_start.date():
                            continue

                        overlaps: list[str] = []
                        for eid, ename, estart, eend, has_real_end in enrolled_times:
                            if eend.date() != estart.date():
                                continue
                            if act_start < eend and effective_end > estart:
                                end_text = eend.strftime('%H:%M') if has_real_end else ''
                                overlaps.append(
                                    f"• {ename}（{estart.strftime('%m-%d %H:%M')}~{end_text}）"
                                )

                        if overlaps:
                            reason = "与已报名活动时间重叠：\n" + "\n".join(overlaps)
                            cursor.execute(
                                "UPDATE all_secondclass SET is_overlap = 1, overlap_reason = ? WHERE id = ?",
                                (reason, act_id),
                            )
                            overlap_count += 1
                    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
                        continue

                conn.commit()
                return overlap_count

    async def delete_all_activities(self, activity_ids) -> int:
        """删除 all_secondclass 表中指定活动（用于清理过期活动）。"""
        ids = list(activity_ids)
        if not ids:
            return 0
        with self._lock:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                placeholders = ",".join("?" * len(ids))
                cursor.execute(
                    f"DELETE FROM all_secondclass WHERE id IN ({placeholders})",
                    ids,
                )
                deleted = cursor.rowcount
                rebuild_full_text_search_index(conn)
                conn.commit()
                return deleted

    async def upsert_all_batch(self, activities: list[SecondClass]) -> int:
        """批量更新 all_secondclass 表中的指定活动（不删除其他记录）。

        用于扫描后补全缺失的详情字段，只更新传入的活动。
        """
        if not activities:
            return 0
        scan_ts = int(time.time())
        rows = [
            secondclass_to_db_row(sc, scan_timestamp=scan_ts, deep_scaned=True,
                                   deep_scaned_time=scan_ts)
            for sc in activities
        ]
        with self._lock:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                for row in rows:
                    existing = cursor.execute(
                        "SELECT applied FROM all_secondclass WHERE id = ?", (row["id"],)
                    ).fetchone()
                    if existing and existing[0]:
                        row["applied"] = 1
                    cursor.execute(INSERT_SQL.format(table="all_secondclass"), row)
                rebuild_full_text_search_index(conn)
                conn.commit()
        return len(rows)

# ── 活动快照只读查询 ──────────────────────────

SearchMode = Literal["name_like", "full_text"]


class ActivityRepository:
    """活动快照数据库只读查询。"""

    def __init__(self, search_mode: SearchMode = "name_like"):
        self.search_mode = search_mode

    async def count_all(self, db_path: Path) -> int:
        return await self._count(db_path, "all_secondclass")

    async def count_enrolled(self, db_path: Path) -> int:
        return await self._count_where(db_path, "applied = 1")

    async def list_valid(self, db_path: Path) -> list[SecondClass]:
        valid_codes = [Status.APPLYING.code, Status.PUBLISHED.code]
        placeholders = ",".join("?" * len(valid_codes))
        # 排序：系列项目在前（组内顺序无所谓）；单次项目按举办时间升序，
        # 时间缺失（待定）的单次项目排在该组末尾。hold_time 为 ISO 时间 JSON 文本，
        # 字典序即时间序，SQL 直接排、零额外开销。
        # parent_id IS NULL：排除系列子活动，子活动只通过父活动的"查看子活动"按钮访问。
        return await self._query(
            db_path,
            f"SELECT * FROM all_secondclass WHERE status IN ({placeholders}) "
              f"AND parent_id IS NULL "
              f"ORDER BY is_series DESC, "
              f"CASE WHEN hold_time IS NULL THEN 1 ELSE 0 END, "
              f"hold_time ASC",
            valid_codes,
        )

    async def search(self, db_path: Path, keyword: str, mode: SearchMode | None = None) -> list[SecondClass]:
        kw = keyword.strip()
        if not kw:
            return []

        search_mode = mode or self.search_mode
        if search_mode == "full_text":
            result = await self._search_fts(db_path, kw)
            if result is not None:
                return result
        return await self._search_like(db_path, kw)

    async def search_by_name(self, db_path: Path, keyword: str) -> list[SecondClass]:
        return await self._search_like(db_path, keyword)

    async def _search_like(self, db_path: Path, keyword: str) -> list[SecondClass]:
        kw = keyword.strip().lower()
        if not kw:
            return []
        return await self._query(
            db_path,
            "SELECT * FROM all_secondclass WHERE LOWER(name) LIKE ? ORDER BY name",
            [f"%{kw}%"],
        )

    async def _search_fts(self, db_path: Path, keyword: str) -> list[SecondClass] | None:
        if not keyword_can_use_trigram(keyword):
            return None
        if not db_path.exists():
            return []

        try:
            async with _connect(db_path) as conn:
                conn.row_factory = aiosqlite.Row
                if not await self._has_fts_async(conn):
                    if not await rebuild_full_text_search_index_async(conn):
                        return None
                    await conn.commit()
                query = f"""
                    SELECT a.* FROM {FTS_TABLE} f
                    JOIN all_secondclass a ON a.id = f.id
                    WHERE {FTS_TABLE} MATCH ?
                    ORDER BY bm25({FTS_TABLE}), a.name
                """
                activities = []
                async with conn.execute(query, [quote_fts_query(keyword)]) as cursor:
                    async for row in cursor:
                        activities.append(secondclass_from_db_row(dict(row)))
                return activities
        except sqlite3.Error as e:
            logger.warning(f"FTS 搜索失败，回退到 LIKE: {e}")
            return None

    async def _has_fts_async(self, conn: aiosqlite.Connection) -> bool:
        try:
            await conn.execute(f"SELECT id FROM {FTS_TABLE} LIMIT 1")
            return True
        except sqlite3.OperationalError:
            return False

    async def get_by_ids(self, db_path: Path, activity_ids: list[str]) -> list[SecondClass]:
        if not activity_ids:
            return []
        unique = list(dict.fromkeys(activity_ids))
        placeholders = ",".join("?" * len(unique))
        activities = await self._query(
            db_path,
            f"SELECT * FROM all_secondclass WHERE id IN ({placeholders})",
            unique,
        )
        mapping = {a.id: a for a in activities}
        return [mapping[a] for a in activity_ids if a in mapping]

    async def list_enrolled(self, db_path: Path) -> list[SecondClass]:
        return await self._query(
            db_path,
            "SELECT * FROM all_secondclass WHERE applied = 1 "
            "ORDER BY is_series DESC, "
            "CASE WHEN hold_time IS NULL THEN 1 ELSE 0 END, hold_time ASC",
            [],
        )

    async def list_enrolled_ids(self, db_path: Path) -> set[str]:
        rows = await self._query_raw(
            db_path, "SELECT id FROM all_secondclass WHERE applied = 1", []
        )
        return {str(row["id"]) for row in rows}

    async def get_overlap_reasons(self, db_path: Path) -> dict[str, str]:
        """读取数据库中预计算的重叠标记，返回 {activity_id: overlap_reason}。"""
        if not db_path or not db_path.exists():
            return {}
        rows = await self._query_raw(
            db_path,
            "SELECT id, overlap_reason FROM all_secondclass WHERE is_overlap = 1 AND overlap_reason IS NOT NULL",
            [],
        )
        return {str(row["id"]): str(row["overlap_reason"]) for row in rows}

    async def has_children(self, db_path: Path) -> bool:
        """快照是否包含系列子活动（parent_id IS NOT NULL）。

        用于判断是否为首次启用 expand_series 的基线扫描。
        """
        if not db_path or not db_path.exists():
            return False
        rows = await self._query_raw(
            db_path, "SELECT 1 FROM all_secondclass WHERE parent_id IS NOT NULL LIMIT 1", []
        )
        return len(rows) > 0

    async def list_enrolled_time_ranges(self, db_path: Path) -> list[EnrolledActivityTime]:
        if not db_path.exists():
            return []
        result: list[EnrolledActivityTime] = []
        now = datetime.now()
        try:
            async with _connect(db_path) as db:
                async with db.execute(
                    """SELECT hold_time, name, participation_form
                       FROM all_secondclass
                       WHERE applied = 1
                         AND (participation_form IS NULL
                              OR CAST(participation_form AS INTEGER) != 1)"""
                ) as cursor:
                    async for row in cursor:
                        hold_time_json = row[0]
                        name = row[1] or "未知活动"
                        if not hold_time_json:
                            continue
                        try:
                            data = json.loads(hold_time_json)
                            if not isinstance(data, dict):
                                continue
                            start_str = data.get("start")
                            end_str = data.get("end")
                            start_dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S") if start_str else None
                            end_dt = datetime.strptime(end_str, "%Y-%m-%d %H:%M:%S") if end_str else None
                            if not start_dt:
                                continue
                            effective_end = end_dt or (start_dt + timedelta(hours=2))
                            if effective_end < now - timedelta(days=1):
                                continue
                            result.append(EnrolledActivityTime(start=start_dt, end=end_dt, name=name))
                        except (json.JSONDecodeError, ValueError, TypeError):
                            continue
        except Exception as e:
            logger.error(f"获取已报名时间列表失败: {e}")
        return result

    async def list_all_rows(self, db_path: Path) -> dict[str, dict]:
        """返回 all_secondclass 的原始行（供 diff 使用）。"""
        rows = await self._query_raw(db_path, "SELECT * FROM all_secondclass", [])
        return {str(row["id"]): row for row in rows}

    async def get_scan_time(self, db_path: Path) -> datetime | None:
        if not db_path.exists():
            return None
        try:
            async with _connect(db_path) as db:
                async with db.execute("SELECT MIN(scan_timestamp) FROM all_secondclass") as cursor:
                    row = await cursor.fetchone()
                    if row and row[0]:
                        return datetime.fromtimestamp(row[0])
        except Exception as e:
            logger.warning(f"获取扫描时间失败: {e}")
        return None

    async def _count(self, db_path: Path, table: str) -> int:
        if not db_path.exists():
            return 0
        async with _connect(db_path) as db:
            async with db.execute(f"SELECT COUNT(*) FROM {table}") as cursor:
                row = await cursor.fetchone()
                return row[0] if row else 0

    async def _count_where(self, db_path: Path, where: str) -> int:
        if not db_path.exists():
            return 0
        async with _connect(db_path) as db:
            async with db.execute(
                f"SELECT COUNT(*) FROM all_secondclass WHERE {where}"
            ) as cursor:
                row = await cursor.fetchone()
                return row[0] if row else 0

    async def _query(self, db_path: Path, sql: str, params: list) -> list[SecondClass]:
        if not db_path.exists():
            return []
        activities: list[SecondClass] = []
        async with _connect(db_path) as conn:
            conn.row_factory = aiosqlite.Row
            async with conn.execute(sql, params) as cursor:
                async for row in cursor:
                    activities.append(secondclass_from_db_row(dict(row)))
        return activities

    async def _query_raw(self, db_path: Path, sql: str, params: list) -> list[dict]:
        if not db_path.exists():
            return []
        rows: list[dict] = []
        async with _connect(db_path) as conn:
            conn.row_factory = aiosqlite.Row
            async with conn.execute(sql, params) as cursor:
                async for row in cursor:
                    rows.append(dict(row))
        return rows


# ── 用户偏好存储 ──────────────────────────

class PreferenceKind(str):
    IGNORED = "ignored"
    INTERESTED = "interested"


# 偏好表冻结的活动元数据列（标记时从快照复制，活动结束后快照清了偏好表里还有）
_PREFERENCE_META_COLUMNS = ("name", "module", "department", "labels", "conceive")


class PreferenceRepository:
    """用户偏好（感兴趣/不感兴趣）数据库 CRUD。"""

    _TABLES = {
        PreferenceKind.IGNORED: "ignored_activities",
        PreferenceKind.INTERESTED: "interested_activities",
    }
    _OPPOSITE = {
        PreferenceKind.IGNORED: PreferenceKind.INTERESTED,
        PreferenceKind.INTERESTED: PreferenceKind.IGNORED,
    }

    def __init__(self, db_path: Path):
        self.db_path = db_path

    async def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with _connect(self.db_path) as db:
            for kind, table in self._TABLES.items():
                # 新安装：直接创建带元数据列的表
                meta_cols = ", ".join(f"{c} TEXT" for c in _PREFERENCE_META_COLUMNS)
                await db.execute(f"""
                    CREATE TABLE IF NOT EXISTS {table} (
                        activity_id TEXT PRIMARY KEY,
                        added_at INTEGER NOT NULL,
                        {meta_cols}
                    )
                """)
                await db.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_added ON {table}(added_at)")
                # 已有表迁移：逐列 ALTER TABLE ADD COLUMN（重复列名会被 catch 跳过）
                for col in _PREFERENCE_META_COLUMNS:
                    try:
                        await db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
                    except Exception:
                        pass  # 列已存在
            # AI 用户偏好描述沉淀表（单行表，id=1 固定）
            await db.execute("""
                CREATE TABLE IF NOT EXISTS ai_user_profile (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    profile TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL
                )
            """)
            await db.commit()

    async def get_ids(self, kind: str) -> set[str]:
        table = self._table(kind)
        async with _connect(self.db_path) as db:
            async with db.execute(f"SELECT activity_id FROM {table}") as cursor:
                rows = await cursor.fetchall()
                return {row[0] for row in rows}

    async def exists(self, kind: str, activity_id: str) -> bool:
        table = self._table(kind)
        async with _connect(self.db_path) as db:
            async with db.execute(
                f"SELECT 1 FROM {table} WHERE activity_id = ?", (activity_id,)
            ) as cursor:
                return await cursor.fetchone() is not None

    async def add_many(
        self,
        kind: str,
        activity_ids: list[str],
        metadata: dict[str, dict[str, str]] | None = None,
    ) -> tuple[int, int]:
        """批量写入偏好。metadata 可选映射 activity_id → {name, module, ...}。

        写入时从 metadata 冻结活动元数据，活动结束后快照表清了偏好表里仍有，
        供 AI 样本注入使用。
        """
        if not activity_ids:
            return 0, 0
        table = self._table(kind)
        opposite = self._table(self._OPPOSITE[kind])
        unique = list(dict.fromkeys(activity_ids))
        placeholders = ",".join("?" * len(unique))
        now = int(time.time())
        meta = metadata or {}
        cols = ", ".join(["activity_id", "added_at"] + list(_PREFERENCE_META_COLUMNS))
        placeholders_v = ", ".join(["?"] * (2 + len(_PREFERENCE_META_COLUMNS)))
        rows = []
        for aid in unique:
            m = meta.get(aid, {})
            row = [aid, now] + [m.get(c, None) for c in _PREFERENCE_META_COLUMNS]
            rows.append(row)
        try:
            async with _connect(self.db_path) as db:
                await db.execute("BEGIN")
                await db.execute(
                    f"DELETE FROM {opposite} WHERE activity_id IN ({placeholders})", unique
                )
                await db.executemany(
                    f"INSERT OR REPLACE INTO {table} ({cols}) VALUES ({placeholders_v})", rows
                )
                await db.commit()
            return len(activity_ids), 0
        except Exception as e:
            logger.error(f"批量写入偏好失败 kind={kind}: {e}")
            return 0, len(activity_ids)

    async def remove_many(self, kind: str, activity_ids: list[str]) -> int:
        if not activity_ids:
            return 0
        table = self._table(kind)
        unique = list(dict.fromkeys(activity_ids))
        placeholders = ",".join("?" * len(unique))
        async with _connect(self.db_path) as db:
            cursor = await db.execute(
                f"DELETE FROM {table} WHERE activity_id IN ({placeholders})", unique
            )
            await db.commit()
            return cursor.rowcount or 0

    async def count(self, kind: str) -> int:
        table = self._table(kind)
        async with _connect(self.db_path) as db:
            async with db.execute(f"SELECT COUNT(*) FROM {table}") as cursor:
                row = await cursor.fetchone()
                return row[0] if row else 0

    def _table(self, kind: str) -> str:
        if kind not in self._TABLES:
            raise ValueError(f"未知偏好类型: {kind}")
        return self._TABLES[kind]

    async def get_recent_with_meta(
        self, kind: str, limit: int = 30
    ) -> list[dict[str, Any]]:
        """取最近 N 条偏好记录（含冻结的元数据）。"""
        table = self._table(kind)
        cols = ", ".join(["activity_id", "added_at"] + list(_PREFERENCE_META_COLUMNS))
        async with _connect(self.db_path) as db:
            async with db.execute(
                f"SELECT {cols} FROM {table} ORDER BY added_at DESC LIMIT ?", (limit,)
            ) as cursor:
                rows = await cursor.fetchall()
                col_names = ["activity_id", "added_at"] + list(_PREFERENCE_META_COLUMNS)
                return [dict(zip(col_names, row)) for row in rows]

    async def get_oldest_with_meta(
        self, kind: str, limit: int
    ) -> list[dict[str, Any]]:
        """取最旧 N 条偏好记录（含冻结的元数据）。用于沉淀后清理。"""
        table = self._table(kind)
        cols = ", ".join(["activity_id", "added_at"] + list(_PREFERENCE_META_COLUMNS))
        async with _connect(self.db_path) as db:
            async with db.execute(
                f"SELECT {cols} FROM {table} ORDER BY added_at ASC LIMIT ?", (limit,)
            ) as cursor:
                rows = await cursor.fetchall()
                col_names = ["activity_id", "added_at"] + list(_PREFERENCE_META_COLUMNS)
                return [dict(zip(col_names, row)) for row in rows]

    async def get_ai_profile(self) -> str:
        """读取 AI 沉淀的偏好描述。"""
        async with _connect(self.db_path) as db:
            async with db.execute(
                "SELECT profile FROM ai_user_profile WHERE id = 1"
            ) as cursor:
                row = await cursor.fetchone()
                return row[0] if row else ""

    async def save_ai_profile(self, profile: str) -> None:
        """保存 AI 沉淀的偏好描述（upsert 单行）。"""
        now = int(time.time())
        async with _connect(self.db_path) as db:
            await db.execute(
                "INSERT OR REPLACE INTO ai_user_profile (id, profile, updated_at) VALUES (1, ?, ?)",
                (profile, now),
            )
            await db.commit()
