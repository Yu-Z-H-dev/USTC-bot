"""周期性会话保鲜巡检 — 到期前主动续命，替代手动刷新命令（Phase C）。

设计目标：不让用户等查询时撞上"会话已失效"（那是被动的自愈，用户可能
已经看到一次失败）。巡检按固定周期主动探活：
  - EAMS：复用 auth._is_eams_dead 的真实探针（校验 eams cookies）；
  - young：按 token 文件新鲜度（mtime 超阈值）触发全量刷新（兜底）。
失效即经 src.session_guard 刷新，带锁/防抖/进度上报，
与查询期自愈完全同构。

由 main.py 在 bot 就绪后 start()；bot 退出时 stop()。
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional

from src.health import health
from src.utils.logger import get_logger

logger = get_logger("session_keepalive")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
YOUNG_TOKEN_FILE = PROJECT_ROOT / "config" / "secondclass" / "young_token.json"
# young token 文件超过该时长（小时）视为可能过期，巡检时触发全量刷新。
YOUNG_MAX_AGE_HOURS = 20


class SessionKeepalive:
    """周期性会话保鲜巡检任务。

    :param auth: AuthService（提供 EAMS 探活与守卫刷新依赖）。
    :param interval_minutes: 巡检间隔（分钟）；0 或 None = 关闭自动巡检。
    :param auto_refresh: 会话失效自动刷新总开关（false 时只探活不刷新）。
    """

    def __init__(
        self,
        auth,
        *,
        interval_minutes: int = 30,
        auto_refresh: bool = True,
    ):
        self._auth = auth
        self._interval_seconds = (max(int(interval_minutes or 0), 0) * 60)
        self._auto_refresh = auto_refresh
        self._task: Optional[asyncio.Task] = None
        self._progress: Optional[Callable[[str], Awaitable[None]]] = None
        # 本轮巡检刷新过程的输出（开始/结果/收尾），巡检结束只挑最后一条推飞书
        self._refresh_log: list[str] = []
        self._last_patrol: Optional[datetime] = None
        self._last_summary: str = ""

    # ── 生命周期 ──────────────────────────────────

    def start(self, progress: Optional[Callable[[str], Awaitable[None]]] = None) -> None:
        """启动巡检后台任务（幂等）。"""
        if self._interval_seconds <= 0:
            logger.info("会话保鲜巡检已关闭（interval=0）")
            return
        if self._task is not None and not self._task.done():
            return
        self._progress = progress
        self._task = health.spawn("会话保鲜巡检", self._loop())
        logger.info(f"会话保鲜巡检已启动（每 {self._interval_seconds // 60} 分钟一次）")

    async def stop(self) -> None:
        """停止巡检任务（幂等）。"""
        t = self._task
        self._task = None
        if t is not None and not t.done():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass

    def status(self) -> str:
        if self._interval_seconds <= 0:
            return "⏸️ 会话保鲜巡检：已关闭（session.keepalive_interval_minutes=0）"
        running = self._task is not None and not self._task.done()
        state = "运行中" if running else "未启动"
        last = self._last_patrol.strftime("%m-%d %H:%M") if self._last_patrol else "—"
        return (
            f"🔄 会话保鲜巡检：{state}（每 {self._interval_seconds // 60} 分钟）\n"
            f"最近巡检：{last} | 上次结论：{self._last_summary or '—'}"
        )

    # ── 巡检主体 ──────────────────────────────────

    async def patrol_once(self) -> str:
        """执行一次巡检（可独立测试）。返回简短结论文案。

        只做探活与"必要时刷新"；任何单项异常单独捕获，不影响其他项。
        """
        if not self._auto_refresh:
            self._last_summary = "自动刷新已关闭（仅探活）"
            return self._last_summary

        events: list[str] = []
        self._refresh_log.clear()

        # ① EAMS 真实探活
        try:
            if self._auth is not None and await self._auth._is_eams_dead():
                ok = await self._refresh(only_eams=True, reason="会话保鲜巡检 EAMS")
                events.append(f"EAMS:{'已续命' if ok else '刷新失败'}")
            else:
                events.append("EAMS:健康")
        except Exception as e:  # noqa: BLE001 - 巡检容错
            logger.error(f"会话保鲜巡检 EAMS 探活异常: {e}")
            events.append(f"EAMS:异常({e})")

        # ② young token 新鲜度（mtime 兜底）
        try:
            if await self._young_stale():
                ok = await self._refresh(only_eams=False, reason="会话保鲜巡检 young")
                events.append(f"young:{'已刷新' if ok else '刷新失败'}")
            else:
                events.append("young:新鲜")
        except Exception as e:  # noqa: BLE001
            logger.error(f"会话保鲜巡检 young 检查异常: {e}")
            events.append(f"young:异常({e})")

        self._last_patrol = datetime.now()
        self._last_summary = "；".join(events)
        logger.info(f"会话保鲜巡检完成 — {self._last_summary}")
        # 整轮巡检只推一条飞书（原来会刷出 开始/完成/已更新 三条）
        await self._notify_result()
        return self._last_summary

    async def _refresh(self, *, only_eams: bool, reason: str) -> bool:
        """经统一守卫执行刷新。

        巡检期间不逐条推飞书——原来一条巡检会刷出「开始 / 完成 / 已更新」
        三条消息。这里只把刷新器的输出收进 _refresh_log，巡检结束统一推
        最后一条结果，一条巡检只发一条。
        """
        from src.session_guard import refresh_sessions_guarded

        return await refresh_sessions_guarded(
            only_eams=only_eams,
            reason=reason,
            progress=self._collect_progress,
        )

    async def _collect_progress(self, msg: str) -> None:
        """收集刷新进度（只记录，不推送）。"""
        self._refresh_log.append(msg)
        logger.debug(msg)

    def _last_result_line(self) -> str:
        """取本轮刷新输出里最后一条「结果」行。

        丢弃「🔄 …」开始播报与「✅ …完成」收尾播报；没有实际刷新则返回空。
        失败行（❌/✗）保留，便于第一时间看到。
        """
        for line in reversed(self._refresh_log):
            if line.startswith("🔄") or line.endswith("完成"):
                continue
            return line
        return ""

    async def _notify_result(self) -> None:
        """整轮巡检只推一条飞书：刷新器最后一条结果（如「✅ EAMS 会话已更新」）。

        会话都新鲜、本轮没刷新时什么都不推——不产生无意义的消息。
        """
        if self._progress is None or not self._refresh_log:
            return
        msg = self._last_result_line()
        if not msg:
            return
        try:
            await self._progress(msg)
        except Exception as e:  # noqa: BLE001 - 推送失败不能影响巡检
            logger.debug(f"巡检结果推送失败: {e}")

    async def _young_stale(self) -> bool:
        """young_token.json 缺失或 mtime 超阈值 → 需要刷新。"""
        try:
            if not YOUNG_TOKEN_FILE.exists():
                return True
            age = time.time() - YOUNG_TOKEN_FILE.stat().st_mtime
            return age > YOUNG_MAX_AGE_HOURS * 3600
        except Exception:
            return True

    async def _loop(self) -> None:
        try:
            # 等 bot 就绪后再开始周期
            await asyncio.sleep(5)
            while True:
                try:
                    await self.patrol_once()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    logger.error(f"会话保鲜巡检循环异常: {e}", exc_info=True)
                await asyncio.sleep(self._interval_seconds)
        except asyncio.CancelledError:
            logger.info("会话保鲜巡检已停止")
        except Exception as e:  # noqa: BLE001
            logger.error(f"会话保鲜巡检循环终止: {e}", exc_info=True)
