"""签退窗口守望 —— 60 秒级盯住临场项目。

为什么需要
----------
1. 全量扫描约 17 分钟一轮，已报名项目离开公开列表后，快照里的 hold_time
   会被永久冻结（第 0 层已在 `db.merge_enrolled` 修复）；
2. 但「签退窗口」不是 `hold_time.end`：组织方可以提前结束活动、随时关窗口；
3. 2026-11-29「树之"新叶"小剧场观演」计划 22:00 结束，21:12 组织方把 et 改成
   21:11 并关闭签退，bot 22:01 才发"已到预计结束时间"，用户 22:00 去签退已晚。

做法
----
只盯临场项目（st-60min ~ et+60min），每 60 秒对每个项目调：

    GET /item/scItem/queryById        -> st/et/status/updateTime
    GET /item/sign/basicInfo/{id}/1   -> flag（0 未确认 / 1 开放 / 2 窗口外）、签退名单

把「时间变更 / 窗口开启 / 即将关闭 / 窗口关闭未签退 / 已签退」即时推给用户，
并把新时间回写快照与参与缓存。活动结束后 60 分钟自动移出守望，平时零请求。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

from pyustc.young import SecondClass

from src.config.settings import get_settings
from src.utils.logger import get_logger

from .db import ActivityRepository, SecondClassDB
from .my_hours import patch_participation_times

logger = get_logger("module.secondclass.sign_watch")

TICK_SECONDS = 60
# 提醒节点：窗口关闭前 N 分钟（仅窗口开着且未签退时）。
# 不在结束前 3 分钟提醒：用户要求签退提示放在「结束后 3 分钟」，
# 由 reminder.py 统一发；这里保留 15/10 分钟两档窗口预警。
DEFAULT_LEADS = (15, 10)
# 状态条目保留天数
STATE_PRUNE_DAYS = 3
# 首次观测时，结束时间过去多久以内还值得补一条"已关闭"提醒
FIRST_CLOSE_GRACE_MINUTES = 30

_bot = None
# 最近一次实时时间 {item_id: (start, end)}，供 reminder 使用（60 秒内有效）
_FRESH: dict[str, tuple[datetime, datetime]] = {}
# 最近一次成功推送的时间，供 reminder 判断"守望者刚说过话"，避免重复提醒
_LAST_EVENT: dict[str, datetime] = {}


def set_bot(bot) -> None:
    global _bot
    _bot = bot


def fresh_hold_time(item_id: str) -> tuple[datetime, datetime] | None:
    """返回守望者刚拿到的时间；没有则 None。"""
    return _FRESH.get(item_id)


def last_event_at(item_id: str) -> datetime | None:
    """返回守望者最近一次成功推送的时间；没有则 None。"""
    return _LAST_EVENT.get(item_id)


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


def _fmt(dt: datetime) -> str:
    return dt.strftime("%m-%d %H:%M")


def _contains_student(names: Any, username: str) -> bool:
    if not names or not username:
        return False
    needle = f"({username})"
    return any(needle in str(name) for name in names)


def _sign_state(info: dict, username: str) -> bool | None:
    """True=已签退，False=明确未签退，None=名单里看不出来（可能被截断）。"""
    if _contains_student(info.get("signList"), username):
        return True
    if _contains_student(info.get("unSignList"), username):
        return False
    return None


class SignWatcher:
    """临场项目签退窗口守望。"""

    def __init__(
        self,
        auth,
        latest_db_fn: Callable[[], Path | None],
        *,
        preferences_db_fn: Callable[[], Path | None] | None = None,
        state_path: Path | None = None,
        bot=None,
        interval_seconds: int = TICK_SECONDS,
        pre_minutes: int = 60,
        post_minutes: int = 60,
        max_items: int = 5,
        notify: bool = True,
        username: str | None = None,
        leads: tuple[int, ...] = DEFAULT_LEADS,
        deadline_minutes: int = 15,
        now_fn: Callable[[], datetime] = datetime.now,
        service_factory: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self._auth = auth
        self._latest_db_fn = latest_db_fn
        self._preferences_db_fn = preferences_db_fn
        self._state_path = state_path
        self._bot = bot
        self._interval = max(20, int(interval_seconds))
        self._pre = max(0, int(pre_minutes))
        self._post = max(0, int(post_minutes))
        self._max_items = max(1, int(max_items))
        self._notify_enabled = bool(notify)
        self._username = username or get_settings().ustc.username
        self._leads = tuple(sorted({int(x) for x in leads}))
        self._deadline_minutes = max(0, int(deadline_minutes))
        self._now_fn = now_fn
        self._service_factory = service_factory
        self._task: asyncio.Task | None = None
        self._state: dict[str, Any] = self._load_state()

    # ── 生命周期 ──────────────────────────────────────

    def start(self) -> str:
        if self._task and not self._task.done():
            return "签退守望已在运行"
        self._task = asyncio.create_task(self.run_forever(), name="sc-sign-watch")
        return f"签退守望已启动（每 {self._interval} 秒检查临场项目）"

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def run_forever(self) -> None:
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — 单轮失败不能杀死守望
                logger.error(f"签退守望检查异常: {e}", exc_info=True)
            await asyncio.sleep(self._interval)

    # ── 单轮检查 ──────────────────────────────────────

    async def check_once(self) -> int:
        """检查一轮，返回本轮盯住的项目数。"""
        now = self._now_fn()
        db_path = self._latest_db_fn()
        if db_path is None or not Path(db_path).exists():
            return 0
        try:
            activities = await ActivityRepository().list_enrolled(db_path)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"签退守望读取已报名活动失败: {e}")
            return 0

        candidates: list[tuple[SecondClass, datetime, datetime]] = []
        for act in activities:
            try:
                if act.is_series:
                    continue  # 系列活动以子活动为准
                if str(act.data.get("form", "")) == "1":
                    continue  # 作品提交类没有现场签退
                hold = act.hold_time
            except (AttributeError, TypeError, ValueError, KeyError):
                continue
            if hold is None or hold.start is None or hold.end is None:
                continue
            if hold.start - timedelta(minutes=self._pre) <= now <= hold.end + timedelta(minutes=self._post):
                candidates.append((act, hold.start, hold.end))
        candidates.sort(key=lambda item: abs((item[1] - now).total_seconds()))
        candidates = candidates[: self._max_items]

        # 只为「本轮真的盯了」的项目保留实时时间，避免过期数据被 reminder 误用
        live_ids = {act.id for act, _s, _e in candidates}
        for item_id in list(_FRESH):
            if item_id not in live_ids:
                _FRESH.pop(item_id, None)
                _LAST_EVENT.pop(item_id, None)

        self._prune_state(now)
        if not candidates:
            self._save_state()
            return 0

        need_refresh = False
        service = None
        try:
            service = await self._open_service()
            for act, start, end in candidates:
                try:
                    await self._check_item(service, act, db_path, now, start, end)
                except asyncio.CancelledError:
                    raise
                except RuntimeError as e:
                    # pyustc 在 token 失效时抛 RuntimeError；换票后下一轮重试
                    need_refresh = True
                    logger.warning(f"签退守望接口失败（可能会话失效）: {e}")
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"签退守望检查「{act.name}」失败: {e}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"签退守望建立会话失败: {e}")
        finally:
            if service is not None:
                try:
                    await service.__aexit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass
            self._save_state()

        if need_refresh:
            await self._refresh_session()
        return len(candidates)

    async def _open_service(self):
        # create_youth_service 返回的实例已经 __aenter__ 过；再进一次会抛
        # "Cannot open a client instance more than once."（曾每分钟刷一条告警）。
        # 注入的工厂可能是未打开的实例，只有它需要进入。
        if self._service_factory is not None:
            service = await self._service_factory()
            if not getattr(service, "_is_open", False):
                await service.__aenter__()
            return service
        return await self._auth.create_youth_service()

    async def _refresh_session(self) -> None:
        try:
            from src.session_guard import refresh_sessions_guarded

            await refresh_sessions_guarded(reason="签退守望会话失效自愈")
        except Exception as e:  # noqa: BLE001
            logger.error(f"签退守望刷新会话失败: {e}")

    async def _check_item(
        self,
        service,
        act: SecondClass,
        db_path: Path,
        now: datetime,
        snapshot_start: datetime,
        snapshot_end: datetime,
    ) -> None:
        item_id = act.id
        # 本轮没成功拿到数据前，不保留上一轮的实时值，避免 reminder 用到过期时间
        _FRESH.pop(item_id, None)
        detail = await asyncio.wait_for(
            service.get_result("/item/scItem/queryById", params={"id": item_id}),
            timeout=15,
        )
        if not isinstance(detail, dict):
            return

        start = _parse_dt(detail.get("st")) or snapshot_start
        end = _parse_dt(detail.get("et")) or snapshot_end
        status = detail.get("itemStatus")
        try:
            status_code = int(status) if status is not None else None
        except (TypeError, ValueError):
            status_code = None

        _FRESH[item_id] = (start, end)
        try:
            old_status = int(act.data.get("itemStatus"))
        except (TypeError, ValueError):
            old_status = None
        if (
            start != snapshot_start
            or end != snapshot_end
            or (status_code is not None and status_code != old_status)
        ):
            await self._write_back(db_path, act, start, end, status_code)

        entry = self._state.setdefault("items", {}).setdefault(
            item_id, {"name": act.name, "notified": {}}
        )
        entry["name"] = act.name
        previous_et = _parse_dt(entry.get("et"))
        previous_flag = entry.get("flag")
        previous_signed = entry.get("signed")
        first_seen = previous_et is None

        # 签退窗口状态（拿不到就保持未知，不影响时间变更提醒）
        flag: str | None = None
        signed: bool | None = None
        try:
            info = await asyncio.wait_for(
                service.get_result(f"/item/sign/basicInfo/{item_id}/1"),
                timeout=15,
            )
            if isinstance(info, dict):
                # show=0/1 表示窗口内，show=2 表示窗口外。
                # 0 不可武断解释为关闭，保留原始三态避免漏报或错误转换。
                flag = str(info.get("flag")) if str(info.get("flag")) in ("0", "1", "2") else None
                signed = _sign_state(info, self._username)
        except Exception as e:  # noqa: BLE001 — 没签名接口/未开放时很常见
            logger.debug(f"签退窗口状态不可用「{act.name}」: {e}")

        # 签到状态：只在活动进行中查询，用于完成通知与截止提醒措辞
        signed_in: bool | None = None
        if start <= now <= end:
            try:
                info_in = await asyncio.wait_for(
                    service.get_result(f"/item/sign/basicInfo/{item_id}/0"),
                    timeout=15,
                )
                if isinstance(info_in, dict):
                    signed_in = _sign_state(info_in, self._username)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"签到状态不可用「{act.name}」: {e}")

        et_changed = (
            previous_et is not None
            and abs((end - previous_et).total_seconds()) >= 30
        )
        if et_changed:
            # 新窗口重新开始计数，旧的 open/close/临期提醒都作废
            for key in ("open", "closed", *[f"lead:{n}" for n in self._leads],
                        f"deadline:{self._deadline_minutes}"):
                entry.get("notified", {}).pop(key, None)

        closed_now = now > end
        unsigned = signed is False

        # ① 时间变更
        if et_changed:
            await self._notify_time_change(
                act, previous_et, end, detail.get("updateTime"), closed_now, signed
            )
            self._mark(entry, "time_change", now)
            if closed_now and unsigned:
                self._mark(entry, "closed", now)

        # ② 签退成功
        if signed is True and previous_signed is not True:
            await self._send(act, f"✅ 已检测到「{act.name}」签退成功。")
            self._mark(entry, "signed", now)

        # ②b 签到成功（只在活动进行中查询，避免无谓请求）
        if signed_in is True and entry.get("signed_in") is not True:
            await self._send(act, f"✅ 已检测到「{act.name}」签到成功。")
            self._mark(entry, "signed_in", now)

        # ③ 窗口开启
        window_opened = (
            flag == "1" and not closed_now and (previous_flag in ("0", "2") or first_seen)
        )
        if window_opened and signed is not True and not self._seen(entry, "open"):
            await self._notify_open(act, end)
            self._mark(entry, "open", now)

        # ④ 窗口关闭
        window_closed = flag == "2" and previous_flag == "1"
        if window_closed and signed is not True and not self._seen(entry, "closed"):
            await self._notify_closed(act, end, signed)
            self._mark(entry, "closed", now)

        # ⑤ 首次观测就发现已结束且未签退（bot 重启/刚加上守望）
        if first_seen and closed_now and unsigned and not self._seen(entry, "closed"):
            if now - end <= timedelta(minutes=FIRST_CLOSE_GRACE_MINUTES):
                await self._notify_closed(act, end, signed)
                self._mark(entry, "closed", now)

        # ⑥ 关闭前 N 分钟：只发最贴近的一档，避免 10 分钟和 3 分钟同时刷两条
        if flag == "1" and signed is not True:
            remaining = (end - now).total_seconds()
            for lead in self._leads:
                key = f"lead:{lead}"
                if not (0 < remaining <= lead * 60) or self._seen(entry, key):
                    continue
                await self._send(
                    act,
                    f"⏳「{act.name}」签退还剩 {lead} 分钟（截止 {_fmt(end)}），别忘了。",
                )
                # 比它更宽的档位一并标记，防止同一次窗口里重复提醒
                for other in self._leads:
                    if other >= lead:
                        self._mark(entry, f"lead:{other}", now)
                break

        # ⑦ 截止前 N 分钟：签到或签退任一未确认就再催一次（窗口开没开都算）
        if not closed_now and self._deadline_minutes > 0:
            remaining = (end - now).total_seconds()
            key = f"deadline:{self._deadline_minutes}"
            if 0 < remaining <= self._deadline_minutes * 60 and not self._seen(entry, key):
                missing = []
                # 活动没开始时不该催签到；已开始时签到未确认就列入
                if now >= start and signed_in is not True:
                    missing.append("签到")
                if signed is not True:
                    missing.append("签退")
                if missing:
                    await self._send(
                        act,
                        f"⏰「{act.name}」距截止还有 {self._deadline_minutes} 分钟"
                        f"（{_fmt(end)}），还没检测到{'、'.join(missing)}，别忘了。",
                    )
                    self._mark(entry, key, now)

        entry["st"] = start.strftime("%Y-%m-%d %H:%M:%S")
        entry["et"] = end.strftime("%Y-%m-%d %H:%M:%S")
        if flag is not None:
            entry["flag"] = flag
        if signed is not None:
            entry["signed"] = signed
        if signed_in is not None:
            entry["signed_in"] = signed_in
        entry["updated_at"] = now.isoformat(timespec="seconds")

    # ── 回写 ──────────────────────────────────────────

    async def _write_back(
        self,
        db_path: Path,
        act: SecondClass,
        start: datetime,
        end: datetime,
        status_code: int | None,
    ) -> None:
        try:
            act.data["st"] = start.strftime("%Y-%m-%d %H:%M:%S")
            act.data["et"] = end.strftime("%Y-%m-%d %H:%M:%S")
            if status_code is not None:
                act.data["itemStatus"] = status_code
        except Exception:  # noqa: BLE001
            pass
        try:
            await SecondClassDB(db_path).patch_activity_times(
                act.id, start=start, end=end, status=status_code
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"签退守望回写快照失败「{act.name}」: {e}")
        if self._preferences_db_fn is not None:
            try:
                prefs = self._preferences_db_fn()
                if prefs and Path(prefs).exists():
                    await patch_participation_times(
                        Path(prefs),
                        act.id,
                        start=start.strftime("%Y-%m-%d %H:%M:%S"),
                        end=end.strftime("%Y-%m-%d %H:%M:%S"),
                        status_code=status_code,
                    )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"签退守望回写参与缓存失败「{act.name}」: {e}")

    # ── 文案与推送 ────────────────────────────────────

    async def _notify_time_change(
        self,
        act: SecondClass,
        old_end: datetime,
        new_end: datetime,
        update_time: Any,
        closed_now: bool,
        signed: bool | None,
    ) -> None:
        stamps = f"（平台 {str(update_time)[:19]} 更新）" if update_time else ""
        if closed_now and signed is not True:
            tail = (
                "签退窗口已随之关闭，你尚未签退。\n请尽快联系组织方补签，"
                "否则本次学时可能受影响。"
                if signed is False
                else "签退窗口已随之关闭；若你尚未签退，请尽快联系组织方补签。"
            )
        elif closed_now:
            tail = "活动已结束。"
        else:
            tail = f"新的结束时间为 {_fmt(new_end)}，签退窗口可能同步调整，请留意。"
        await self._send(
            act,
            f"⚠️ 二课时间变更：「{act.name}」\n"
            f"结束：{_fmt(old_end)} → {_fmt(new_end)}{stamps}\n{tail}",
        )

    async def _notify_open(self, act: SecondClass, end: datetime) -> None:
        text = (
            f"🖊 签退窗口已开启：「{act.name}」\n"
            f"截止：{_fmt(end)}\n"
            "现在就可以签退，别等到最后。"
        )
        await self._send(act, text)

    async def _notify_closed(
        self, act: SecondClass, end: datetime, signed: bool | None
    ) -> None:
        if signed is False:
            tail = "你尚未签退。若刚离开现场，尽快联系组织方补签，否则本次学时可能受影响。"
        else:
            tail = "系统没能确认你的签退记录；若你尚未签退，请尽快联系组织方补签。"
        await self._send(
            act,
            f"❌ 签退窗口已关闭：「{act.name}」（截止 {_fmt(end)}）\n{tail}",
        )

    async def _send(
        self,
        act: SecondClass,
        text: str,
    ) -> None:
        if not self._notify_enabled:
            logger.info(f"[签退守望·影子] {text}")
            return
        bot = self._bot or _bot
        if bot is None:
            logger.warning(f"签退守望：bot 未就绪，跳过推送「{act.name}」")
            return
        try:
            await bot.send_text(text)
        except Exception as e:  # noqa: BLE001
            logger.error(f"签退守望推送失败「{act.name}」: {e}")
            return
        _LAST_EVENT[act.id] = self._now_fn()

    # ── 状态持久化 ────────────────────────────────────

    def _load_state(self) -> dict[str, Any]:
        if self._state_path is None or not self._state_path.exists():
            return {"items": {}}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), dict):
                return data
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(f"读取签退守望状态失败（按空状态处理）: {e}")
        return {"items": {}}

    def _save_state(self) -> None:
        if self._state_path is None:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            tmp.replace(self._state_path)
        except OSError as e:
            logger.warning(f"保存签退守望状态失败: {e}")

    def _prune_state(self, now: datetime) -> None:
        items = self._state.get("items", {})
        cutoff = now - timedelta(days=STATE_PRUNE_DAYS)
        for item_id in list(items):
            try:
                updated = datetime.fromisoformat(str(items[item_id].get("updated_at")))
            except (TypeError, ValueError):
                items.pop(item_id, None)
                continue
            if updated < cutoff:
                items.pop(item_id, None)

    @staticmethod
    def _seen(entry: dict, key: str) -> bool:
        return key in (entry.get("notified") or {})

    @staticmethod
    def _mark(entry: dict, key: str, now: datetime) -> None:
        entry.setdefault("notified", {})[key] = now.isoformat(timespec="seconds")
