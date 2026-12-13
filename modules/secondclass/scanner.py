"""第二课堂扫描引擎 — Diff 对比 + 同步 + 扫描调度。"""

from __future__ import annotations

import asyncio
import json
import os
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from pyustc.young import SecondClass
from pyustc.young.second_class import Status

from src.health import health
from src.utils.logger import get_logger

from .db import ActivityRepository, SecondClassDB
from .models import ActivityChange, DiffResult, EnrolledActivityTime, FieldChange, FilteredActivity

if TYPE_CHECKING:
    from src.auth import AuthService

logger = get_logger("module.secondclass.scanner")

# ── Diff 比较引擎 ──────────────────────────

IGNORE_FIELDS = {"scan_timestamp", "deep_scaned", "deep_scaned_time"}

COMPARABLE_FIELDS = (
    "id", "name", "status", "create_time", "apply_time", "hold_time",
    "tel", "valid_hour", "apply_num", "apply_limit", "applied",
    "need_sign_info", "module", "department", "labels", "conceive",
    "is_series", "place_info", "children_id", "parent_id", "participation_form",
)

JSON_FIELDS = {"create_time", "apply_time", "hold_time", "module", "department", "labels", "children_id"}
BOOLEAN_FIELDS = {"applied", "need_sign_info", "is_series"}


class DiffEngine:
    """数据库差异对比引擎。"""

    def __init__(self, repository: ActivityRepository | None = None):
        self.repository = repository or ActivityRepository()

    async def diff(self, old_db: Path, new_db: Path) -> DiffResult:
        logger.info(f"开始对比: {old_db.name} → {new_db.name}")

        old_rows = await self.repository.list_all_rows(old_db)
        new_rows = await self.repository.list_all_rows(new_db)

        old_ids = set(old_rows.keys())
        new_ids = set(new_rows.keys())

        added = [
            ActivityChange(activity_id=aid, activity_name=self._name(new_rows[aid]), change_type="added")
            for aid in new_ids - old_ids
        ]
        removed = [
            ActivityChange(activity_id=aid, activity_name=self._name(old_rows[aid]), change_type="removed")
            for aid in old_ids - new_ids
        ]
        modified = []
        for aid in old_ids & new_ids:
            changes = self._compare_rows(old_rows[aid], new_rows[aid])
            if changes:
                modified.append(ActivityChange(
                    activity_id=aid, activity_name=self._name(new_rows[aid]),
                    change_type="modified", field_changes=changes,
                ))

        old_time = await self.repository.get_scan_time(old_db)
        new_time = await self.repository.get_scan_time(new_db)

        return DiffResult(
            added=added, removed=removed, modified=modified,
            old_scan_time=old_time, new_scan_time=new_time,
        )

    def _compare_rows(self, old: dict, new: dict) -> list[FieldChange]:
        changes = []
        for field in COMPARABLE_FIELDS:
            ov = self._normalize(field, old.get(field))
            nv = self._normalize(field, new.get(field))
            if ov != nv:
                changes.append(FieldChange(field_name=field, old_value=ov, new_value=nv))
        return changes

    def _normalize(self, field: str, value: Any) -> Any:
        if value is None:
            return None
        if field in JSON_FIELDS:
            if value == "null":
                return None
            try:
                return json.loads(value)
            except (json.JSONDecodeError, TypeError):
                return value
        if field in BOOLEAN_FIELDS:
            if isinstance(value, str):
                return value not in {"0", "false", "False", ""}
            return bool(value)
        if field == "participation_form":
            return str(value)
        return value

    @staticmethod
    def _name(row: dict) -> str:
        return str(row.get("name") or row.get("id") or "未知")


# ── 同步服务 ──────────────────────────

@dataclass
class SyncResult:
    target_db: Path
    activity_count: int = 0
    enrolled_count: int = 0
    enrolled_error: str | None = None


class ScanSyncService:
    """从 SecondClass 拉取活动并写入快照数据库。

    内化了 young token 失效自动刷新：sync() 里若首次同步因 token 失效报错，
    会自动经全量换票（统一守卫）后用新 token 重试一次，
    使常驻扫描在 token 过期时自愈，无需手动刷新或定时任务。
    """

    def __init__(self, auth: AuthService, expand_series: bool = False):
        self._auth = auth
        self._expand_series = expand_series

    async def _fetch_enrolled_list(self, ys) -> list[SecondClass]:
        """分页获取已报名项目，用于合并报名状态和历史项目。"""
        activities: list[SecondClass] = []
        page, size = 1, 50
        while True:
            result = await ys.get_result(
                "/item/scParticipateItem/list",
                params={"pageNo": page, "pageSize": size},
            )
            records = result.get("records") or []
            for record in records:
                activity_id = record.get("id")
                if not activity_id:
                    continue
                record["booleanRegistration"] = 1
                activity = SecondClass(activity_id, record)
                activity.data.clear()
                activity.data.update(record)
                activities.append(activity)
            total = result.get("total") or 0
            if not records or page * size >= total:
                return activities
            page += 1

    def _previous_snapshot(self, target_db: Path) -> Path | None:
        candidates = sorted(target_db.parent.glob("secondclass_*.db"), reverse=True)
        return next((path for path in candidates if path.resolve() != target_db.resolve()), None)

    async def _sync_body(self, ys, target_db: Path) -> tuple[int, int, str | None]:
        """拉取活动并写入唯一快照表。"""
        db = SecondClassDB(target_db)
        await db.update_all_secondclass(
            [sc async for sc in SecondClass.find(apply_ended=False)],
            expand_series=self._expand_series,
        )

        enrolled_error = None
        previous = self._previous_snapshot(target_db)
        try:
            await db.merge_enrolled(
                await self._fetch_enrolled_list(ys),
                previous_db_path=previous,
            )
        except Exception as e:
            enrolled_error = str(e)
            logger.warning(f"获取已报名活动失败: {e}")
            if previous:
                carried = await db.carry_enrolled_from(previous)
                logger.warning(f"已从 {previous.name} 继承 {carried} 条报名状态")

        # 清理服务端仍标记为"报名中"、但报名与举办时间均已过去的历史活动。
        # 二课 enrolmentList 有时会返回 itemStatus=APPLYING 的过期数据，
        # 仅靠状态过滤无法剔除；此处以时间双重判定兜底删除。
        await self._prune_ended_activities(db)

        # 已报名但已结束超过 24 小时的活动：信息保留期已过，从统一快照移除。
        expired_enrolled = await db.prune_expired_enrolled()
        if expired_enrolled:
            logger.info(f"已清理 {expired_enrolled} 个结束超 24 小时的已报名活动")

        repo = ActivityRepository()
        return (
            await repo.count_all(target_db),
            await repo.count_enrolled(target_db),
            enrolled_error,
        )

    async def _prune_ended_activities(self, db: SecondClassDB) -> int:
        """删除报名与举办时间均已过去的历史活动，返回删除数量。

        判定标准：apply_time.end 与 hold_time.end 都早于当前时间。
        仅报名结束但仍在举办期、或时间为空的活动均不会误删。
        """
        repo = ActivityRepository()
        try:
            row_map = await repo.list_all_rows(db.db_path)
        except Exception as e:
            logger.warning(f"读取到期活动候选失败: {e}")
            return 0
        if not row_map:
            return 0

        try:
            activities = await repo.get_by_ids(db.db_path, list(row_map.keys()))
        except Exception as e:
            logger.warning(f"获取到期活动详情失败: {e}")
            return 0

        now = datetime.now()
        expired = []
        for sc in activities:
            try:
                if sc.applied:
                    continue
                if sc.hold_time is None or sc.hold_time.end is None:
                    continue
                if sc.apply_time is None or sc.apply_time.end is None:
                    continue
                if sc.hold_time.end < now and sc.apply_time.end < now:
                    expired.append(sc.id)
            except (KeyError, TypeError, ValueError):
                continue

        if not expired:
            return 0
        try:
            n = await db.delete_all_activities(expired)
        except Exception as e:
            logger.warning(f"删除过期活动失败: {e}")
            return 0
        logger.info(f"已清理 {n} 个过期活动")
        return n

    @staticmethod
    async def _refresh_young() -> bool:
        """经统一守卫全量换票（含 young_token）。返回是否成功。

        守卫自带：互斥锁+防抖、会话刷新（账密/TGC）、短退避重试。
        """
        from src.session_guard import refresh_sessions_guarded

        try:
            return await refresh_sessions_guarded(
                reason="二课扫描 token 失效自愈",
            )
        except Exception as e:
            logger.error(f"二课 token 自动刷新失败: {e}")
            return False

    async def sync(self, target_db: Path) -> SyncResult:
        """执行一次同步：拉取 + 写入快照。token 失效时自动换票重试一次。"""

        async def _run(service) -> SyncResult:
            total, enrolled, enrolled_error = await self._sync_body(service, target_db)
            return SyncResult(
                target_db=target_db,
                activity_count=total,
                enrolled_count=enrolled,
                enrolled_error=enrolled_error,
            )

        ys = await self._auth.create_youth_service()
        try:
            try:
                return await _run(ys)
            except Exception as e:
                # 首次失败：尝试全量换票后用新 token 重试一次（自愈，不中断扫描）
                logger.warning(f"二课同步失败（{e}），尝试自动刷新 token 后重试一次...")
                if not await self._refresh_young():
                    raise
                await ys.__aexit__(None, None, None)
                ys = await self._auth.create_youth_service()  # 用新 token 重建
                return await _run(ys)
        finally:
            await ys.__aexit__(None, None, None)


# ── 扫描协调器 ──────────────────────────

# 注：曾有一个 ScanOptions 数据类（deep_update / notify_diff / notify_enrolled_change /
# notify_new_activities / no_filter / wait_for_notifications）。其中 5 个字段 scan()
# 从未读取，只有 notify_enrolled_change 真正生效，属"看着像开关其实没用"的接口。
# 已整体删除，只保留唯一有效的 notify_enrolled_change 作为关键字参数。


@dataclass
class ScanResult:
    success: bool = False
    new_db_path: Path | None = None
    old_db_path: Path | None = None
    activity_count: int = 0
    enrolled_count: int = 0
    diff: DiffResult | None = None
    enrolled_changes: list[ActivityChange] = field(default_factory=list)
    error: str | None = None
    notification_errors: list[str] = field(default_factory=list)


class ScanCoordinator:
    """编排一次扫描的全流程：同步 → 补旧 → diff → 事件发布。"""

    def __init__(
        self,
        *,
        auth: AuthService,
        db_dir: Path,
        keep_old_activity: bool = True,
        max_history: int = 10,
    ):
        self._auth = auth
        self._db_dir = db_dir
        self._keep_old_activity = keep_old_activity
        self._max_history = max_history
        self._sync_service = ScanSyncService(auth, expand_series=True)
        self._diff_engine = DiffEngine()
        self._repository = ActivityRepository()
        self._db_dir.mkdir(parents=True, exist_ok=True)
        self._scan_lock = asyncio.Lock()

    def _list_db_files(self) -> list[Path]:
        pattern = "secondclass_*.db"
        dbs = sorted(self._db_dir.glob(pattern), reverse=True)
        return dbs

    def _get_new_db_path(self) -> Path:
        """生成新快照路径。

        旧实现只精确到秒（%Y%m%d_%H%M%S）。多进程同时扫描时两个进程会算出
        同一文件名，此时 old_db == new_db：sync 的 DELETE+INSERT 会覆盖上一份
        有效快照，失败清理还会把它 unlink 掉。这里加到微秒并显式避让已存在文件。
        """
        for _ in range(50):
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            path = self._db_dir / f"secondclass_{ts}.db"
            if not path.exists():
                return path
        # 理论上到不了这里；兜底用进程号再错开一次
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        return self._db_dir / f"secondclass_{ts}_{os.getpid()}.db"

    def _get_latest_db(self) -> Path | None:
        # 跳过 0 字节文件：孤儿 WAL 曾把已删除的快照"复活"成无表的空壳，
        # 若它被当作最新快照，/sc valid、/sc info、空位监测会同时查不到活动。
        for path in self._list_db_files():
            try:
                if path.stat().st_size > 0:
                    return path
            except OSError:
                continue
        return None

    def _cleanup(self):
        dbs = self._list_db_files()
        removed = 0
        for old in dbs[self._max_history:]:
            try:
                old.unlink()
                # WAL 模式下每个快照还带 -wal / -shm 附属文件，必须一并删除。
                # 只删 .db 会留下孤儿 WAL，此后任何用同名路径重新打开的连接
                # 都会依据孤儿 WAL 把主文件"复活"成一个无表的 0 字节空壳
                # （实测已出现该类文件，并持续占用磁盘）。
                for suffix in ("-wal", "-shm"):
                    try:
                        Path(str(old) + suffix).unlink(missing_ok=True)
                    except OSError as e:
                        logger.warning(f"清理附属文件失败 {old.name}{suffix}: {e}")
                removed += 1
                logger.info(f"已清理旧数据库: {old.name}")
            except OSError as e:
                logger.error(f"清理失败 {old.name}: {e}")
        remaining = len(self._list_db_files())
        logger.info(f"快照档案统计: 现有 {remaining} 个数据库文件（上限 {self._max_history}，本次删除 {removed}）")

    def _cleanup_orphan_sidecars(self) -> int:
        """删除主文件已不存在的 -wal / -shm 孤儿附属文件。

        孤儿 WAL 不会出现在 secondclass_*.db 的 glob 结果里（文件名以 -wal/-shm
        结尾），因此 _cleanup() 永远清不到它们：既持续占用磁盘，又会在同名路径
        被重新打开时把已删除的快照"复活"成无表的空壳。
        只在主文件缺失时删除，绝不会碰到正在使用的快照。
        """
        removed = 0
        for suffix in ("-wal", "-shm"):
            for sidecar in self._db_dir.glob(f"secondclass_*{suffix}"):
                base = Path(str(sidecar)[: -len(suffix)])
                if base.exists():
                    continue  # 主文件还在（可能在用），跳过
                try:
                    sidecar.unlink()
                    removed += 1
                except OSError as e:
                    logger.warning(f"清理孤儿附属文件失败 {sidecar.name}: {e}")
        if removed:
            logger.info(f"已清理 {removed} 个孤儿 WAL/SHM 附属文件")
        return removed

    async def scan(self, *, notify_enrolled_change: bool = False) -> ScanResult:
        async with self._scan_lock:
            logger.info("=" * 50)
            logger.info("开始扫描第二课堂...")

            old_db = self._get_latest_db()
            new_db = self._get_new_db_path()
            result = ScanResult(new_db_path=new_db, old_db_path=old_db)

            try:
                sync_result = await self._sync_service.sync(new_db)
                result.activity_count = sync_result.activity_count
                result.enrolled_count = sync_result.enrolled_count
                logger.info(f"扫描到 {result.activity_count} 个活动，已报名 {result.enrolled_count}")

                if self._keep_old_activity and old_db and old_db != new_db:
                    kept = await self._keep_old_unended(old_db, new_db)
                    if kept:
                        result.activity_count = await self._repository.count_all(new_db)
                        logger.info(f"补入 {kept} 个未结束活动，总数 {result.activity_count}")

                # 补全列表中缺失的详情字段（模块、组织单位、地点、活动构想等）
                await self._enrich_missing_details(new_db)

                if old_db and old_db != new_db:
                    await self._do_diff(old_db, new_db, notify_enrolled_change, result)

                # 重算重叠标记（新快照会把 is_overlap 重置为 0，必须每次重算）
                try:
                    await SecondClassDB(new_db).update_overlap_marks()
                except Exception as e:
                    # 失败不阻断扫描，但要明确后果：本快照的 is_overlap 会全部停留在 0，
                    # 即 /sc valid all 上的【重】标签会全部消失，直到下次成功重算。
                    logger.error(
                        f"更新重叠标记失败，本快照的重叠标记将全部为空（【重】标签缺失）: {e}",
                        exc_info=True,
                    )

                # 先宣告成功再清理：_cleanup 只是清理旧文件的家务活，
                # 若它抛异常会被下面的 except 捕获并 unlink(new_db)，
                # 把刚写好的有效快照删掉。故这里必须容错且置于 success 之后。
                result.success = True
                try:
                    self._cleanup()
                    self._cleanup_orphan_sidecars()
                except Exception as e:
                    logger.warning(f"清理旧快照失败（不影响本次扫描）: {e}")
                logger.info(f"扫描完成: {new_db.name}")
                return result

            except Exception as e:
                logger.error(f"扫描失败: {e}", exc_info=True)
                result.error = str(e)
                if new_db.exists():
                    try:
                        new_db.unlink()
                    except OSError:
                        pass
                raise
            except BaseException as e:
                # CancelledError 等 BaseException 也会跳过 except Exception，需要清理半成品 DB
                if not isinstance(e, asyncio.CancelledError) or not result.success:
                    if new_db.exists():
                        try:
                            new_db.unlink()
                        except OSError:
                            pass
                raise

    async def _do_diff(
        self, old_db: Path, new_db: Path, notify_enrolled_change: bool, result: ScanResult
    ):
        diff = await self._diff_engine.diff(old_db, new_db)
        result.diff = diff
        logger.info(f"差异: {diff.get_summary()}")

        if notify_enrolled_change:
            enrolled_ids = await self._repository.list_enrolled_ids(new_db)
            result.enrolled_changes = diff.get_enrolled_changes(enrolled_ids)

    async def _keep_old_unended(self, old_db: Path, new_db: Path) -> int:
        old_rows = await self._repository.list_all_rows(old_db)
        new_rows = await self._repository.list_all_rows(new_db)
        missing_ids = [aid for aid in old_rows if aid not in new_rows]

        if not missing_ids:
            return 0

        logger.info(f"发现 {len(missing_ids)} 个旧活动未出现在新快照，深度更新检查...")
        missing = await self._repository.get_by_ids(old_db, list(missing_ids))

        # 深度更新（使用 CAS 刷新）
        from .service import update_activities_batch
        updated = await update_activities_batch(self._auth, missing)

        now = datetime.now()
        to_keep = [a for a in updated if a.hold_time and a.hold_time.end and a.hold_time.end > now]

        if not to_keep:
            return 0

        db = SecondClassDB(new_db)
        await db.upsert_all_batch(to_keep)
        return len(to_keep)

    async def _enrich_missing_details(self, db_path: Path) -> int:
        """补全快照中缺失的详情字段。

        列表 API（enrolmentList）不返回 moduleName、bussinessDeptName、
        placeInfo（地点）、conceive（活动构想）等字段，
        只有详情 API（queryById）才有。此方法对缺失这些字段的活动
        批量调用深度更新来补全。
        """
        if not self._auth:
            return 0

        row_map = await self._repository.list_all_rows(db_path)
        if not row_map:
            return 0

        all_activities = await self._repository.get_by_ids(db_path, list(row_map.keys()))

        missing = []
        for sc in all_activities:
            need_update = False
            if not sc.data.get("moduleName") or not sc.data.get("bussinessDeptName"):
                need_update = True
            elif sc.status == Status.APPLYING and not sc.data.get("placeInfo"):
                need_update = True
            if need_update:
                missing.append(sc)

        if not missing:
            logger.debug("所有活动详情已完整，无需补全")
            return 0

        logger.info(f"发现 {len(missing)} 个活动缺少详情，正在深度更新...")
        from .service import update_activities_batch
        updated = await update_activities_batch(self._auth, missing)

        if not updated:
            return 0

        db = SecondClassDB(db_path)
        await db.upsert_all_batch(updated)
        logger.info(f"已补全 {len(updated)} 个活动的详情")
        return len(updated)


# ── 自管理扫描调度器 ──────────────────────────


class SecondClassScanner:
    """第二课堂自管理扫描调度器。

    参考 GradeMonitorScheduler 模式，纯 asyncio 实现，不依赖 APScheduler。
    默认不自动启动，用户发 /sc_check start 后开始，或配置 scan_on_start=true。
    """

    def __init__(self, coordinator: ScanCoordinator):
        self._coordinator = coordinator
        self._task: asyncio.Task | None = None
        self._interval_minutes: int = 15
        self._run_count: int = 0
        self._last_run_time: datetime | None = None
        self._last_result: str = ""
        self._on_scan_complete: Optional[callable] = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def run_count(self) -> int:
        return self._run_count

    @property
    def interval_minutes(self) -> int:
        return self._interval_minutes

    @property
    def last_run_time(self) -> datetime | None:
        return self._last_run_time

    @property
    def last_result(self) -> str:
        return self._last_result

    def set_on_scan_complete(self, callback: callable):
        """设置扫描完成回调（用于发飞书通知）。"""
        self._on_scan_complete = callback

    def start(self, interval_minutes: int = 15) -> str:
        if self.is_running:
            self._task.cancel()
            self._task = None

        self._interval_minutes = max(5, interval_minutes)
        self._run_count = 0
        self._task = health.spawn("第二课堂扫描", self._run_loop())
        logger.info(f"第二课堂扫描已启动: 间隔 {self._interval_minutes} 分钟")
        return (
            f"📡 第二课堂扫描已启动\n"
            f"间隔: 每 {self._interval_minutes} 分钟扫描一次\n"
            f"立即执行首次扫描..."
        )

    def stop(self) -> str:
        if not self.is_running:
            return "📡 第二课堂扫描未在运行"

        self._task.cancel()
        self._task = None
        return (
            f"📡 第二课堂扫描已停止\n"
            f"共扫描: {self._run_count} 次"
        )

    def get_status(self) -> str:
        if not self.is_running:
            return "📡 第二课堂扫描: 未启动"

        lines = ["📡 第二课堂扫描: 运行中"]
        lines.append(f"  扫描间隔: 每 {self._interval_minutes} 分钟")
        lines.append(f"  已扫描: {self._run_count} 次")
        if self._last_run_time:
            lines.append(f"  上次扫描: {self._last_run_time:%m-%d %H:%M}")
        if self._last_result:
            lines.append(f"  上次结果: {self._last_result}")
        return "\n".join(lines)

    async def scan_once(self, *, notify_enrolled_change: bool = False) -> ScanResult:
        """执行一次手动扫描。

        scan() 失败时会抛异常而不是返回 success=False，这里必须接住并转成
        失败结果：否则调用方（/sc_check once、/sc valid rescan）那句
        "❌ 扫描失败: {result.error}" 永远走不到，用户只会看到一个通用框架错误；
        而且 _last_result/_run_count 也不会更新，状态栏会一直显示上次的"✅ 成功"。
        """
        try:
            result = await self._coordinator.scan(
                notify_enrolled_change=notify_enrolled_change
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._last_run_time = datetime.now()
            self._run_count += 1
            self._last_result = f"❌ 失败: {e}"
            return ScanResult(success=False, error=str(e))
        self._last_run_time = datetime.now()
        self._run_count += 1
        if result.success:
            self._last_result = f"✅ 成功 ({result.activity_count} 活动)"
        else:
            self._last_result = f"❌ 失败: {result.error}"
        return result

    async def _run_single_scan(self, *, notify_enrolled_change: bool = False) -> ScanResult:
        """执行单次扫描并更新状态、触发回调。"""
        result = await self._coordinator.scan(
            notify_enrolled_change=notify_enrolled_change
        )
        self._last_run_time = datetime.now()
        self._run_count += 1
        if result.success:
            self._last_result = f"✅ 成功 ({result.activity_count} 活动)"
        else:
            self._last_result = f"❌ 失败: {result.error}"

        if self._on_scan_complete and result.success:
            try:
                await self._on_scan_complete(result)
            except Exception as e:
                logger.error(f"扫描完成回调失败: {e}")
        return result

    async def _run_loop(self):
        """调度主循环：立即执行第一次，之后按间隔执行。

        首次扫描不检测已报名变化（做基线），基线成功之后每次扫描都检测。
        基线失败时必须继续用 notify=False，否则下一次扫描会拿过期的
        old_db 做对比，把历史变化当成新变化刷屏。
        """
        notify = False
        while True:
            baseline_ok = False
            try:
                result = await self._run_single_scan(notify_enrolled_change=notify)
                baseline_ok = bool(result and result.success)
            except asyncio.CancelledError:
                logger.info("扫描循环已取消")
                raise
            except Exception as e:
                logger.error(f"扫描循环单次执行异常: {e}", exc_info=True)
            if baseline_ok:
                notify = True
            await asyncio.sleep(self._interval_minutes * 60)
