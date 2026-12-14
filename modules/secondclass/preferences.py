"""第二课堂用户偏好管理 — 感兴趣/不感兴趣 + AI 缓存 + 时间筛选配置。"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from pyustc.young import SecondClass

from src.utils.logger import get_logger

from .db import ActivityRepository, PreferenceKind, PreferenceRepository
from .attitude import AttitudeStore

if TYPE_CHECKING:
    from .ai_filter import AIFilter
    from .filters import FilterContext

logger = get_logger("module.secondclass.preferences")


@asynccontextmanager
async def _connect(db_path):
    """统一的 SQLite 连接助手：自动开启 WAL 模式和 busy_timeout。"""
    import aiosqlite
    async with aiosqlite.connect(str(db_path)) as conn:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        yield conn


class UserPreferenceManager:
    """用户偏好管理器（感兴趣/不感兴趣/AI 筛选缓存）。"""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.preference_repo = PreferenceRepository(db_path)
        self.activity_repo = ActivityRepository()
        # 三档态度（想去/再看看/别推了）的唯一真相来源，见 attitude.py
        self.attitude_store = AttitudeStore(db_path)
        self._ai_instance: "AIFilter | None" = None
        self._ai_user_info: str = ""
        self._preference_sample_limit: int = 30
        self._initialized = False

    def configure_ai(
        self,
        ai_filter: "AIFilter | None",
        user_info: str = "",
        preference_sample_limit: int = 30,
    ) -> None:
        """注入 AI 筛选器实例与用户偏好描述（由模块初始化时调用）。"""
        self._ai_instance = ai_filter
        self._ai_user_info = user_info or ""
        self._preference_sample_limit = preference_sample_limit

    async def ai_filter(
        self,
        activities: list[SecondClass],
        context: "FilterContext",
        progress_cb=None,
    ) -> tuple[list[SecondClass], list[FilteredActivity], dict[str, str]]:
        """AI 智能筛选入口（管线第 7 步调用）。

        返回 (保留的活动, 被过滤的活动, {id: 保留理由})。
        未配置 AI 时不筛选，全部保留。
        """
        if not self._ai_instance:
            logger.debug("AI 筛选未配置，跳过")
            keep_reasons = {a.id: "未启用AI筛选，默认保留" for a in activities}
            return activities, [], keep_reasons

        prefer_cached = context.use_ai_cache and not context.force_ai_review
        kept, filtered, keep_reasons = await self._ai_instance.filter_activities(
            activities,
            user_info=self._ai_user_info,
            prefer_cached=prefer_cached,
            preference_manager=self,
            progress_cb=progress_cb,
            push_only=context.ai_push_only,
        )
        return kept, filtered, keep_reasons

    async def get_preference_samples(self) -> tuple[list[dict], list[dict]]:
        """取最近 N 条感兴趣/不感兴趣样本（含冻结元数据），供 AI prompt 注入。

        断链记录（元数据字段全为 NULL）跳过，不注入 prompt。
        """
        await self.initialize()
        limit = self._preference_sample_limit
        interested = await self.preference_repo.get_recent_with_meta(
            PreferenceKind.INTERESTED, limit
        )
        ignored = await self.preference_repo.get_recent_with_meta(
            PreferenceKind.IGNORED, limit
        )
        # 过滤掉元数据全空的断链记录
        def _has_meta(sample: dict) -> bool:
            return any(sample.get(c) for c in ("name", "module", "department", "labels", "conceive"))
        interested = [s for s in interested if _has_meta(s)]
        ignored = [s for s in ignored if _has_meta(s)]
        return interested, ignored

    async def get_ai_profile(self) -> str:
        """读取 AI 沉淀的偏好描述。"""
        await self.initialize()
        return await self.preference_repo.get_ai_profile()

    async def _maybe_consolidate(self, kind: str) -> None:
        """写入后检查：若该偏好表超过 sample_limit 条，触发沉淀。

        溢出的最旧记录经 AI 归纳后更新 ai_user_profile，然后删除溢出记录。
        """
        if not self._ai_instance or not self._ai_instance.client:
            return  # AI 未配置，无法沉淀
        count = await self.preference_repo.count(kind)
        if count <= self._preference_sample_limit:
            return
        overflow_n = count - self._preference_sample_limit
        old_samples = await self.preference_repo.get_oldest_with_meta(kind, overflow_n)
        if not old_samples:
            return
        logger.info(f"偏好沉淀: {kind} 表 {count} 条超限，沉淀 {overflow_n} 条旧记录")
        try:
            new_profile = await self._consolidate(kind, old_samples)
            if new_profile:
                await self.preference_repo.save_ai_profile(new_profile)
                ids = [s["activity_id"] for s in old_samples]
                await self.preference_repo.remove_many(kind, ids)
                logger.info(f"偏好沉淀完成: ai_user_profile 已更新，删除 {len(ids)} 条旧记录")
        except Exception as e:
            logger.warning(f"偏好沉淀失败: {e}", exc_info=True)

    async def _consolidate(self, kind: str, old_samples: list[dict]) -> str:
        """调用 AI 把溢出的旧偏好样本归纳进 ai_user_profile。"""
        kind_label = "感兴趣" if kind == PreferenceKind.INTERESTED else "不感兴趣"
        other_kind = PreferenceKind.IGNORED if kind == PreferenceKind.INTERESTED else PreferenceKind.INTERESTED
        other_label = "不感兴趣" if other_kind == PreferenceKind.IGNORED else "感兴趣"
        # get_preference_samples() 返回 (感兴趣样本, 不感兴趣样本)；
        # 此前固定取第一个元素，导致归纳「感兴趣」溢出时把感兴趣样本当作
        # 「不感兴趣」样本喂给 AI，污染偏好画像。
        _interested_samples, _ignored_samples = await self.get_preference_samples()
        other_samples = (
            _ignored_samples if kind == PreferenceKind.INTERESTED else _interested_samples
        )
        current_profile = await self.preference_repo.get_ai_profile()

        from .ai_filter import _load_prompt
        from pathlib import Path
        project_root = Path(__file__).resolve().parent.parent.parent
        consolidate_prompt_path = project_root / "config" / "prompts" / "consolidate_prompt.md"
        try:
            consolidate_template = _load_prompt(consolidate_prompt_path)
        except OSError:
            logger.warning("沉淀 prompt 文件不存在，跳过沉淀")
            return ""

        prompt = consolidate_template.format(
            user_info=self._ai_user_info or "（用户未提供手写描述）",
            current_profile=current_profile or "（暂无，这是首次沉淀）",
            kind_label=kind_label,
            old_samples=self._format_samples(old_samples),
            other_kind=other_label,
            other_samples=self._format_samples(other_samples),
        )
        return await self._ai_instance.consolidate(prompt)

    @staticmethod
    def _format_samples(samples: list[dict]) -> str:
        """把偏好样本格式化为 prompt 文本（每条一行）。"""
        if not samples:
            return "（暂无）"
        lines = []
        for i, s in enumerate(samples, 1):
            module = s.get("module") or "?"
            name = s.get("name") or "未知活动"
            dept = s.get("department") or ""
            conceive = (s.get("conceive") or "")[:60]
            parts = [f"{i}. [{module}] {name}"]
            if dept:
                parts.append(f" — {dept}")
            if conceive:
                parts.append(f" — {conceive}")
            lines.append("".join(parts))
        return "\n".join(lines)

    async def initialize(self) -> None:
        if self._initialized:
            return

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        await self.preference_repo.initialize()
        # 态度表（含从旧偏好表的一次性迁移）
        await self.attitude_store.initialize()

        # AI 筛选结果表
        async with _connect(self.db_path) as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS ai_filter_result (
                    activity_id TEXT PRIMARY KEY,
                    reviewed_at INTEGER NOT NULL,
                    is_interested BOOLEAN NOT NULL,
                    reason TEXT NOT NULL,
                    config_hash TEXT
                )
            """)
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_ai_reviewed ON ai_filter_result(reviewed_at)"
            )
            # 兼容旧库：早期表结构没有 config_hash 列。该列是筛选配置（用户画像 +
            # 两段提示词 + 模型）的指纹，配置一变旧判定就自动作废。补列后旧行一律
            # 为 NULL，读缓存时视为未命中，会在下一次扫描时重判。
            async with db.execute("PRAGMA table_info(ai_filter_result)") as cursor:
                columns = {row[1] for row in await cursor.fetchall()}
            if "config_hash" not in columns:
                await db.execute(
                    "ALTER TABLE ai_filter_result ADD COLUMN config_hash TEXT"
                )
                logger.info(
                    "ai_filter_result 已补列 config_hash：历史判定视为过期，下次扫描重判"
                )
            # AI 待审队列：筛选失败/超时时不推送的新活动，等下一轮补判成功后推送
            await db.execute("""
                CREATE TABLE IF NOT EXISTS pending_ai_review (
                    activity_id TEXT PRIMARY KEY,
                    parent_id TEXT,
                    added_at INTEGER NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_attempt_at INTEGER
                )
            """)
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_pending_ai_added ON pending_ai_review(added_at)"
            )
            await db.commit()

        self._initialized = True
        logger.info(f"偏好数据库已初始化: {self.db_path}")

    # ── 不感兴趣 ──

    async def add_ignored(
        self, activity_id: str, metadata: dict[str, str] | None = None
    ) -> bool:
        await self.initialize()
        try:
            _, failed = await self.preference_repo.add_many(
                PreferenceKind.IGNORED, [activity_id],
                metadata={activity_id: metadata} if metadata else None,
            )
            if failed == 0:
                await self._maybe_consolidate(PreferenceKind.IGNORED)
            return failed == 0
        except Exception as e:
            logger.error(f"添加不感兴趣失败: {e}")
            return False

    async def add_ignored_batch(
        self, ids: list[str], metadata: dict[str, dict[str, str]] | None = None
    ) -> tuple[int, int]:
        await self.initialize()
        ok, failed = await self.preference_repo.add_many(PreferenceKind.IGNORED, ids, metadata)
        if ok > 0:
            await self._maybe_consolidate(PreferenceKind.IGNORED)
        return ok, failed

    async def is_ignored(self, activity_id: str) -> bool:
        await self.initialize()
        return await self.preference_repo.exists(PreferenceKind.IGNORED, activity_id)

    async def get_all_ignored_ids(self) -> set[str]:
        await self.initialize()
        return await self.preference_repo.get_ids(PreferenceKind.IGNORED)

    async def remove_ignored(self, activity_id: str) -> bool:
        await self.initialize()
        await self.preference_repo.remove_many(PreferenceKind.IGNORED, [activity_id])
        return True

    async def get_ignored_count(self) -> int:
        await self.initialize()
        return await self.preference_repo.count(PreferenceKind.IGNORED)

    # ── 感兴趣 ──

    async def add_interested(
        self, activity_id: str, metadata: dict[str, str] | None = None
    ) -> bool:
        await self.initialize()
        try:
            _, failed = await self.preference_repo.add_many(
                PreferenceKind.INTERESTED, [activity_id],
                metadata={activity_id: metadata} if metadata else None,
            )
            if failed == 0:
                await self._maybe_consolidate(PreferenceKind.INTERESTED)
            return failed == 0
        except Exception as e:
            logger.error(f"添加感兴趣失败: {e}")
            return False

    async def add_interested_batch(
        self, ids: list[str], metadata: dict[str, dict[str, str]] | None = None
    ) -> tuple[int, int]:
        await self.initialize()
        ok, failed = await self.preference_repo.add_many(PreferenceKind.INTERESTED, ids, metadata)
        if ok > 0:
            await self._maybe_consolidate(PreferenceKind.INTERESTED)
        return ok, failed

    async def is_interested(self, activity_id: str) -> bool:
        await self.initialize()
        return await self.preference_repo.exists(PreferenceKind.INTERESTED, activity_id)

    async def get_all_interested_ids(self) -> set[str]:
        await self.initialize()
        return await self.preference_repo.get_ids(PreferenceKind.INTERESTED)

    async def remove_interested(self, activity_id: str) -> bool:
        await self.initialize()
        await self.preference_repo.remove_many(PreferenceKind.INTERESTED, [activity_id])
        return True

    async def get_interested_count(self) -> int:
        await self.initialize()
        return await self.preference_repo.count(PreferenceKind.INTERESTED)

    async def get_preferences_in_db(self, kind: str, latest_db: Path) -> list[SecondClass]:
        """获取偏好列表与活动数据库的交集。"""
        await self.initialize()
        ids = await (self.get_all_interested_ids() if kind == "interested" else self.get_all_ignored_ids())
        if not ids:
            return []
        return await self.activity_repo.get_by_ids(latest_db, list(ids))

    async def toggle_ignored(
        self, activity_id: str, metadata: dict[str, str] | None = None
    ) -> tuple[bool, bool]:
        """切换不感兴趣状态，返回 (success, is_now_ignored)。"""
        current = await self.is_ignored(activity_id)
        if current:
            ok = await self.remove_ignored(activity_id)
            return ok, False
        else:
            ok = await self.add_ignored(activity_id, metadata)
            return ok, True

    async def toggle_interested(
        self, activity_id: str, metadata: dict[str, str] | None = None
    ) -> tuple[bool, bool]:
        """切换感兴趣状态，返回 (success, is_now_interested)。"""
        current = await self.is_interested(activity_id)
        if current:
            ok = await self.remove_interested(activity_id)
            return ok, False
        else:
            ok = await self.add_interested(activity_id, metadata)
            return ok, True

    # ── 感兴趣白名单恢复 ──

    async def restore_interested(self, activities: list[SecondClass]) -> tuple[list[SecondClass], list[SecondClass]]:
        """将感兴趣白名单中的活动从待筛选列表移出。"""
        if not activities:
            return [], []

        interested = await self.get_all_interested_ids()
        if not interested:
            return activities, []

        to_filter, restored = [], []
        for a in activities:
            if a.id in interested:
                restored.append(a)
            else:
                to_filter.append(a)

        if restored:
            logger.info(f"从感兴趣白名单恢复了 {len(restored)} 个活动")
        return to_filter, restored

    # ── AI 筛选缓存 ──

    # ── AI 待审队列（方案 A：AI 失败时不推送，下轮补判） ──

    async def add_pending_ai_review(self, rows: list[tuple[str, Optional[str]]]) -> int:
        """把暂未判定成功的新活动加入待审队列（幂等，已存在则忽略）。"""
        if not rows:
            return 0
        now = int(time.time())
        added = 0
        async with _connect(self.db_path) as db:
            for aid, parent_id in rows:
                try:
                    cur = await db.execute(
                        "INSERT OR IGNORE INTO pending_ai_review "
                        "(activity_id, parent_id, added_at, attempts, last_attempt_at) "
                        "VALUES (?, ?, ?, 0, NULL)",
                        (aid, parent_id, now),
                    )
                    added += cur.rowcount or 0
                except Exception as e:
                    logger.warning(f"加入待审队列失败 {aid}: {e}")
            await db.commit()
        return added

    async def get_pending_ai_review(self) -> list[dict]:
        """返回待审队列（按加入时间升序）。"""
        async with _connect(self.db_path) as db:
            async with db.execute(
                "SELECT activity_id, parent_id, attempts, last_attempt_at "
                "FROM pending_ai_review ORDER BY added_at ASC"
            ) as cursor:
                rows = await cursor.fetchall()
                return [
                    {
                        "activity_id": r[0],
                        "parent_id": r[1],
                        "attempts": r[2] or 0,
                        "last_attempt_at": r[3],
                    }
                    for r in rows
                ]

    async def bump_pending_ai_review(self, activity_ids: list[str]) -> None:
        """把一批待审条目的尝试次数 +1 并记录最近尝试时间。"""
        if not activity_ids:
            return
        now = int(time.time())
        async with _connect(self.db_path) as db:
            for aid in activity_ids:
                await db.execute(
                    "UPDATE pending_ai_review SET attempts = attempts + 1, last_attempt_at = ? "
                    "WHERE activity_id = ?",
                    (now, aid),
                )
            await db.commit()

    async def remove_pending_ai_review(self, activity_ids: list[str]) -> None:
        """从待审队列移除一批 activity_id。"""
        if not activity_ids:
            return
        placeholders = ",".join("?" * len(activity_ids))
        async with _connect(self.db_path) as db:
            await db.execute(
                f"DELETE FROM pending_ai_review WHERE activity_id IN ({placeholders})",
                activity_ids,
            )
            await db.commit()


def load_time_filter_config(tf: dict | None) -> dict | None:
    """从 `time_filter:` 配置段生成 TimeFilter 可用的 busy_schedule dict。

    传入 config 中 `secondclass.time_filter` 段（dict），例如:
        time_filter:
          enabled: true
          weekly_preferences:
            monday:
              - start: "14:00"
                end: "16:00"
            ...

    判定语义只有一种：活动与某天的没空时段**有重叠即排除**，无重叠则不处理。
    （曾文档化过 overlap_mode: partial/full/threshold 与 overlap_threshold，
    但代码从未实现后两者、也没有读取过这两个键，属死配置，已从配置与本函数
    文档中删除。）

    返回: {0: [("14:00", "16:00"), ...], 1: [...], ...}
          weekday 从 0（周一）到 6（周日）
          None 表示未启用或配置不存在
    """
    if not tf or not isinstance(tf, dict):
        return None
    if not tf.get("enabled", False):
        return None

    weekly = tf.get("weekly_preferences", {})
    day_keys = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    busy_schedule: dict[int, list[tuple[str, str]]] = {}

    for weekday, key in enumerate(day_keys):
        ranges = weekly.get(key, [])
        if not ranges:
            continue
        pairs = []
        for r in ranges:
            if isinstance(r, dict) and r.get("start") and r.get("end"):
                pairs.append((r["start"], r["end"]))
        if pairs:
            busy_schedule[weekday] = pairs

    if not busy_schedule:
        logger.info("时间筛选已启用但未配置任何时间段")
        return None

    logger.info(f"时间筛选配置已加载: {len(busy_schedule)} 天有时间段")
    return busy_schedule
