"""我的参与记录 + 学时公示结论的本地缓存。

为什么需要缓存
--------------
`/sc_info` 之前每次都要实时请求，实测耗时：

    拉「我的参与」列表  27.8s   ← 3 页 × 8.5s，pageSize 不影响单次耗时
    查学时公示（14 个） 2.2s

也就是说真正的瓶颈是**每次请求的固定开销约 8.5 秒**（服务端那张表有
150 万行，按 token 过滤后仍有开销），跟返回条数几乎无关：

    pageSize=100 → 8.49s
    pageSize=50  → 8.61s
    pageSize=20  → 7.95s

于是做了两件事：

1. **一次拿全**：pageSize 提到 300，288 条一页返回，10s 而不是 25s。
2. **落库**：列表和学时结论写进 `preferences.db`，`/sc_info` 只读库（毫秒级），
   刷新交给扫描后的后台任务。

为什么放 preferences.db 而不是快照库
------------------------------------
快照每 15 分钟换新文件、只保留 10 份，而且 `prune_expired_enrolled` 会删掉
「举办结束超 24 小时」的已报名项目 —— 学时公示中的那批正好被删掉，恰恰是
最需要看的一批。参与记录和学时结论属于「我的」数据，跟快照轮换无关。

缓存时效
--------
- 参与列表：跟随扫描刷新（15 分钟），超过 30 分钟视为过期
- 学时结论：
  - 查询失败       → 5 分钟后重试
  - 公示窗口仍开   → 10 分钟刷新（组织方可能修正名单）
  - 公示窗口已结束 → 永久缓存（结论不会再变）
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

from src.utils.logger import get_logger

from .db import _connect
from .item_hours import (
    HOUR_FLOW_STATUSES,
    ItemHours,
    describe,
    fetch_one,
    needs_query,
)

logger = get_logger("module.secondclass.my_hours")

# 参与列表超过这个秒数视为过期（扫描 15 分钟一轮，留一倍余量）
PARTICIPATION_TTL = 1800

# 学时结论的 TTL
HOURS_TTL_ERROR = 300      # 查询失败：5 分钟后重试
HOURS_TTL_ACTIVE = 600     # 公示窗口仍开：10 分钟

# 报名中项目的人数刷新间隔。太短会让每次 /sc_info 都付一次 queryById，
# 太长又看不到实时变化；5 分钟覆盖扫描间隔的三分之一。
APPLY_STATS_TTL = 300

# 一次请求拉全的页大小。实测 288 条记录 10s 返回，比 3 页快 2.5 倍。
_FETCH_PAGE_SIZE = 300
_FETCH_MAX_PAGES = 10


# ── 表结构 ────────────────────────────────────────────

async def initialize(db_path: Path) -> None:
    """建表（幂等）。"""
    async with _connect(db_path) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS my_participation (
                item_id     TEXT PRIMARY KEY,
                payload     TEXT NOT NULL,
                status_code INTEGER,
                status_name TEXT,
                valid_hour  REAL,
                fetched_at  INTEGER NOT NULL
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_my_part_status"
            " ON my_participation(status_code)"
        )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS item_hours (
                item_id      TEXT PRIMARY KEY,
                in_publicity INTEGER,
                active       INTEGER NOT NULL DEFAULT 0,
                publicity_st TEXT,
                publicity_et TEXT,
                fetched_at   INTEGER NOT NULL,
                error        TEXT
            )
        """)
        # 报名人数补全时间：参与记录的 applyNum 恒为 0（实测 288/288），
        # 真实人数只在 /item/scItem/queryById 里，需单独补一次并记下时间。
        async with db.execute("PRAGMA table_info(my_participation)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if "apply_synced_at" not in columns:
            await db.execute(
                "ALTER TABLE my_participation ADD COLUMN apply_synced_at INTEGER"
            )
        await db.commit()


# ── 参与记录 ──────────────────────────────────────────

async def replace_participations(db_path: Path, activities: list[SecondClass]) -> int:
    """整体替换参与记录（平台的列表是权威全集）。"""
    now = int(time.time())
    rows = [
        (
            a.id,
            json.dumps(a.data, ensure_ascii=False),
            a.status.code if a.status is not None else None,
            a.status.name if a.status is not None else None,
            _valid_hour(a),
            now,
        )
        for a in activities
    ]
    async with _connect(db_path) as db:
        await db.execute("DELETE FROM my_participation")
        await db.executemany(
            "INSERT OR REPLACE INTO my_participation"
            " (item_id, payload, status_code, status_name, valid_hour, fetched_at)"
            " VALUES (?,?,?,?,?,?)",
            rows,
        )
        await db.commit()
    return len(rows)


async def patch_participation_times(
    db_path: Path,
    item_id: str,
    *,
    start: str | None = None,
    end: str | None = None,
    status_code: int | None = None,
) -> bool:
    """用守望者拿到的实时时间回写参与缓存。

    `/sc_info` 直接读这张表；不回写的话，组织方 21:12 改了结束时间，
    用户要等到下一轮扫描（~17 分钟）后才能看到。
    """
    async with _connect(db_path) as db:
        async with db.execute(
            "SELECT payload FROM my_participation WHERE item_id = ?", (item_id,)
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return False
        try:
            payload = json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            return False

        changed = False
        if start and payload.get("st") != start:
            payload["st"] = start
            changed = True
        if end and payload.get("et") != end:
            payload["et"] = end
            changed = True
        if status_code is not None and payload.get("itemStatus") != status_code:
            payload["itemStatus"] = status_code
            changed = True
        if not changed:
            return False

        payload_json = json.dumps(payload, ensure_ascii=False)
        if status_code is not None:
            try:
                status_name = Status.from_code(status_code).name
            except ValueError:
                status_name = None
            await db.execute(
                "UPDATE my_participation SET payload = ?, status_code = ?, status_name = ?"
                " WHERE item_id = ?",
                (payload_json, status_code, status_name, item_id),
            )
        else:
            # 没给状态就只改时间，不能把原 status_code 抹成 NULL
            await db.execute(
                "UPDATE my_participation SET payload = ? WHERE item_id = ?",
                (payload_json, item_id),
            )
        await db.commit()
        return True


def _valid_hour(activity: SecondClass) -> Optional[float]:
    try:
        value = activity.valid_hour
        return float(value) if value is not None else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


# ── 报名人数补全 ──────────────────────────────────────

# 从活动详情里取的人数相关字段
APPLY_STAT_FIELDS = ("applyNum", "peopleNum", "partakeNum", "peopleNumBetterFlag")

# 报名计数仍在变化的状态，每轮都要重新取
_LIVE_APPLY_STATUSES = frozenset({Status.APPLYING, Status.PUBLISHED})


def _needs_apply_stats(activity: SecondClass, synced_at: Optional[int], now: int) -> bool:
    """这个项目要不要重新取报名人数。

    参与记录里的 applyNum **恒为 0**（实测 288/288）—— 它给的是「我的参与」
    视角，不是活动聚合。真实人数只在 /item/scItem/queryById 里。

    - 报名中：人数一直在变，按 TTL 刷新（默认 5 分钟，覆盖扫描间隔的 1/3）
    - 其余：报名已截止，人数冻结，取到一次就不用再取
    """
    try:
        apply_num = activity.apply_num
    except (KeyError, TypeError):
        apply_num = None

    if activity.status in _LIVE_APPLY_STATUSES:
        # 已知人数且刚取过 → 本轮跳过。/sc_info 就不会为此付 0.8s。
        if apply_num not in (None, 0) and synced_at is not None:
            return (now - synced_at) >= APPLY_STATS_TTL
        return True
    if apply_num in (None, 0):
        return True
    return synced_at is None


async def enrich_apply_stats(
    db_path: Path,
    auth,
    *,
    max_concurrent: int = 5,
    skip_status_codes: frozenset = frozenset(),
) -> int:
    """给缓存里的参与记录补上真实的报名人数。

    单次 queryById 约 0.3s，并发 5 个。全量 288 条要 ~29s（一次性），
    所以默认跳过 `skip_status_codes`（/sc_info 本来就不显示的状态），
    实际只补二十几个，3s 内完成。
    """
    if auth is None:
        return 0

    # 调用方可能传 Status 枚举，也可能传 code；库里存的是 code，统一成 code
    skip_codes = {
        s.code if hasattr(s, "code") else int(s) for s in skip_status_codes
    }

    now = int(time.time())
    async with _connect(db_path) as db:
        async with db.execute(
            "SELECT item_id, payload, status_code, apply_synced_at"
            " FROM my_participation"
        ) as cursor:
            rows = await cursor.fetchall()

    targets: list[str] = []
    for item_id, payload, status_code, synced_at in rows:
        if status_code in skip_codes:
            continue
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            continue
        probe = SecondClass(item_id, dict(data))
        probe.data.clear()
        probe.data.update(data)
        if _needs_apply_stats(probe, synced_at, now):
            targets.append(item_id)

    if not targets:
        return 0

    try:
        ys = await auth.create_youth_service()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"创建会话以补全报名人数失败: {e}")
        return 0

    semaphore = asyncio.Semaphore(max_concurrent)
    updates: dict[str, dict] = {}

    async def _one(item_id: str) -> None:
        async with semaphore:
            try:
                res = await ys.request(
                    "/item/scItem/queryById", "get", params={"id": item_id}
                )
                result = (res or {}).get("result") or {}
                if isinstance(result, dict) and result:
                    updates[item_id] = {
                        k: result[k] for k in APPLY_STAT_FIELDS if k in result
                    }
            except Exception as e:  # noqa: BLE001 — 单个失败不影响其余
                logger.debug(f"补全报名人数失败 {item_id}: {e}")

    try:
        await asyncio.gather(*(_one(i) for i in targets))
    finally:
        try:
            await ys.__aexit__(None, None, None)
        except Exception:
            pass

    if not updates:
        return 0

    stamp = int(time.time())
    async with _connect(db_path) as db:
        for item_id, stats in updates.items():
            async with db.execute(
                "SELECT payload FROM my_participation WHERE item_id=?", (item_id,)
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                continue
            try:
                data = json.loads(row[0])
            except (TypeError, ValueError):
                continue
            data.update(stats)
            await db.execute(
                "UPDATE my_participation SET payload=?, apply_synced_at=?"
                " WHERE item_id=?",
                (json.dumps(data, ensure_ascii=False), stamp, item_id),
            )
        await db.commit()

    logger.info(f"报名人数已补全：{len(updates)} 个（共 {len(targets)} 个需补）")
    return len(updates)


async def load_participations(
    db_path: Path, *, hide_statuses: frozenset = frozenset()
) -> tuple[list[SecondClass], Optional[int]]:
    """从库里读参与记录，返回 (活动列表, 最旧抓取时间)。

    最旧抓取时间为 None 表示库里没有数据（首次运行），调用方应实时拉一次。
    """
    if not db_path.exists():
        return [], None
    async with _connect(db_path) as db:
        try:
            async with db.execute(
                "SELECT item_id, payload, status_code, valid_hour, fetched_at"
                " FROM my_participation"
            ) as cursor:
                rows = await cursor.fetchall()
        except Exception as e:  # noqa: BLE001 — 表不存在等情况退化为空
            logger.debug(f"读取参与缓存失败: {e}")
            return [], None

    if not rows:
        return [], None

    activities: list[SecondClass] = []
    oldest = int(time.time())
    for item_id, payload, status_code, _valid_hour_db, fetched_at in rows:
        oldest = min(oldest, fetched_at or 0)
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        # 平台返回的 booleanRegistration 恒为 0，需自己标——卡片靠它显示【已报名】
        data["booleanRegistration"] = 1
        activity = SecondClass(item_id, data)
        activity.data.clear()
        activity.data.update(data)
        if hide_statuses and activity.status in hide_statuses:
            continue
        activities.append(activity)
    return activities, oldest


# ── 学时结论 ──────────────────────────────────────────

async def save_hours(db_path: Path, item_id: str, hours: ItemHours) -> None:
    async with _connect(db_path) as db:
        await db.execute(
            "INSERT OR REPLACE INTO item_hours"
            " (item_id, in_publicity, active, publicity_st, publicity_et,"
            "  fetched_at, error) VALUES (?,?,?,?,?,?,?)",
            (
                item_id,
                hours.in_publicity,
                1 if hours.active else 0,
                hours.start,
                hours.end,
                int(time.time()),
                hours.error or None,
            ),
        )
        await db.commit()


async def save_hours_bulk(db_path: Path, results: dict[str, ItemHours]) -> None:
    if not results:
        return
    now = int(time.time())
    rows = [
        (
            item_id,
            h.in_publicity,
            1 if h.active else 0,
            h.start,
            h.end,
            now,
            h.error or None,
        )
        for item_id, h in results.items()
    ]
    async with _connect(db_path) as db:
        await db.executemany(
            "INSERT OR REPLACE INTO item_hours"
            " (item_id, in_publicity, active, publicity_st, publicity_et,"
            "  fetched_at, error) VALUES (?,?,?,?,?,?,?)",
            rows,
        )
        await db.commit()


@dataclass
class HoursRecord:
    hours: ItemHours
    fetched_at: int

    def stale(self, now: int) -> bool:
        age = now - self.fetched_at
        if self.hours.error:
            return age >= HOURS_TTL_ERROR
        if self.hours.active:
            return age >= HOURS_TTL_ACTIVE
        # 窗口已关，结论不会再变 → 永久有效
        return False


async def load_hours(db_path: Path, item_ids: list[str]) -> dict[str, HoursRecord]:
    if not item_ids or not db_path.exists():
        return {}
    placeholders = ",".join("?" * len(item_ids))
    async with _connect(db_path) as db:
        try:
            async with db.execute(
                "SELECT item_id, in_publicity, active, publicity_st, publicity_et,"
                f" fetched_at, error FROM item_hours WHERE item_id IN ({placeholders})",
                list(item_ids),
            ) as cursor:
                rows = await cursor.fetchall()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"读取学时缓存失败: {e}")
            return {}
    out: dict[str, HoursRecord] = {}
    for item_id, in_pub, active, st, et, fetched_at, error in rows:
        out[item_id] = HoursRecord(
            hours=ItemHours(
                item_id=item_id,
                in_publicity=in_pub,
                active=bool(active),
                start=st,
                end=et,
                error=error or "",
            ),
            fetched_at=fetched_at or 0,
        )
    return out


# ── 刷新编排 ──────────────────────────────────────────

async def refresh_participations(db_path: Path, auth) -> int:
    """实时拉全量参与列表并落库。返回条数；失败返回 0。"""
    if auth is None:
        return 0
    activities = await _fetch_all_participations(auth)
    if not activities:
        return 0
    n = await replace_participations(db_path, activities)
    logger.info(f"参与列表已刷新：{n} 条")
    return n


async def _fetch_all_participations(auth) -> list[SecondClass]:
    try:
        ys = await auth.create_youth_service()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"创建会话以拉取参与列表失败: {e}")
        return []

    out: list[SecondClass] = []
    seen: set[str] = set()
    try:
        for page in range(1, _FETCH_MAX_PAGES + 1):
            res = await ys.get_result(
                "/item/scParticipateItem/list",
                params={"pageNo": page, "pageSize": _FETCH_PAGE_SIZE},
            )
            records = (res or {}).get("records") or []
            if not records:
                break
            for record in records:
                activity_id = record.get("id")
                if not activity_id or activity_id in seen:
                    continue
                seen.add(activity_id)
                record = dict(record)
                record["booleanRegistration"] = 1
                activity = SecondClass(activity_id, record)
                activity.data.clear()
                activity.data.update(record)
                out.append(activity)
            if len(out) >= ((res or {}).get("total") or 0):
                break
    except Exception as e:  # noqa: BLE001
        logger.warning(f"拉取我的参与列表失败: {e}")
        if not out:
            return []
    finally:
        try:
            await ys.__aexit__(None, None, None)
        except Exception:
            pass
    return out


async def refresh_hours(
    db_path: Path, auth, activities: list[SecondClass], *, force: bool = False
) -> int:
    """按 TTL 刷新学时公示结论。返回本次实际查询的条数。"""
    if auth is None or not activities:
        return 0
    targets = [a for a in activities if needs_query(a.status)]
    if not targets:
        return 0

    cached = await load_hours(db_path, [a.id for a in targets])
    now = int(time.time())
    todo = [
        a for a in targets
        if force or a.id not in cached or cached[a.id].stale(now)
    ]
    if not todo:
        return 0

    try:
        ys = await auth.create_youth_service()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"创建会话以刷新学时公示失败: {e}")
        return 0

    results: dict[str, ItemHours] = {}
    try:
        for activity in todo:
            results[activity.id] = await fetch_one(ys, activity.id)
    finally:
        try:
            await ys.__aexit__(None, None, None)
        except Exception:
            pass

    await save_hours_bulk(db_path, results)
    logger.info(f"学时公示已刷新：{len(results)} 个（共 {len(targets)} 个需查）")
    return len(results)


async def build_info_view(
    db_path: Path, auth, *, hide_statuses: frozenset
) -> tuple[list[SecondClass], dict[str, str], str, bool]:
    """给 /sc_info 组装视图，返回 (活动, 学时结论, 数据源说明, 是否用了缓存)。

    库里有数据就直接用（毫秒级）；没有或过期才实时拉。
    """
    activities, oldest = await load_participations(db_path, hide_statuses=hide_statuses)
    now = int(time.time())
    used_cache = bool(activities)
    source = "缓存"

    stale = oldest is None or (now - oldest) > PARTICIPATION_TTL
    if stale:
        # 过期或首次：实时拉一次并落库
        refreshed = await refresh_participations(db_path, auth)
        if refreshed:
            activities, oldest = await load_participations(
                db_path, hide_statuses=hide_statuses
            )
            used_cache = False
            source = "实时"
        elif activities:
            source = "缓存（刷新失败）"
        else:
            source = "无数据"

    if not activities:
        return [], {}, source, used_cache

    # 报名人数：缓存里 applyNum 恒为 0 的（从没补过），这里补一次。
    # 正常情况下扫描后的后台任务已经补好了，这里命中 0 个、不发请求。
    try:
        if await enrich_apply_stats(db_path, auth, skip_status_codes=hide_statuses):
            activities, oldest = await load_participations(
                db_path, hide_statuses=hide_statuses
            )
    except Exception as e:  # noqa: BLE001 — 补不上就保持原样，不影响列表
        logger.warning(f"补全报名人数失败: {e}")

    # 学时结论：先读缓存，再按 TTL 补查
    await refresh_hours(db_path, auth, activities)
    records = await load_hours(db_path, [a.id for a in activities])

    notes: dict[str, str] = {}
    for activity in activities:
        rec = records.get(activity.id)
        if rec is None:
            continue
        note = describe(activity.status, rec.hours, activity.valid_hour)
        if note:
            notes[activity.id] = note
    return activities, notes, source, used_cache
