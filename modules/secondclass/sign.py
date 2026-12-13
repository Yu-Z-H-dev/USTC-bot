"""第二课堂科气值每日签到模块。

原理（逆向自 young.ustc.edu.cn 后端）：
  科气值(scientificqiValue)由二课后端在「当日第一个已认证会话」时自动写入
  一条「签到成功 +1」记录（同一天内重复登录/访问不重复加，后端去重）。
  因此签到只需两步：
    ① 用有效的二课 access_token 访问 /mobile/user/personalCenter（触发 +1）；
    ② 查 /sys/user/getScientificqiRecord 流水，确认本次运行确实产生了今天的签到记录。

命令：
  /sc_sign          — 手动签到并返回结果
  /sc_sign status   — 查询今日签到状态

每日自动签到：随 bot 启动（config secondclass.sign.on_start），按 sign_time 每天
执行一次，把结果推到飞书（config secondclass.sign.notify）。
token 失效时自动经统一守卫刷新后重试一次。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

from src.config.settings import get_settings
from src.router import CommandHandler
from src.utils.logger import get_logger

logger = get_logger("module.secondclass.sign")

_bot = None  # 由 secondclass.__init__ 的 set_bot 注入
_project_root: Path | None = None  # 由 set_ctx 注入


def set_bot(bot) -> None:
    global _bot
    _bot = bot


def set_ctx(ctx) -> None:
    global _project_root
    if ctx is not None and ctx.project_root is not None:
        _project_root = Path(ctx.project_root)


def _cfg_dir() -> Path:
    """config/secondclass 目录（token/状态文件所在地）。"""
    base = _project_root or Path(__file__).resolve().parents[2]
    return base / "config" / "secondclass"


# token 文件：由会话链路（账密/TGC）写入
def _token_file() -> Path:
    return _cfg_dir() / "young_token.json"


# 签到状态文件（记录上次签到日期,用于同日去重）
def _state_file() -> Path:
    return _cfg_dir() / "sign_state.json"


# ── 签到核心（基于 pyustc YouthService，复用其 AES 加密 requestParams） ──

# 触发科气值 +1 的接口：访问「个人中心」时后端自动写入「签到成功+1」记录
# （抓包确认：/mobile/user/personalCenter，Referer 为 my 页面）。
# 该接口需要 AES 加密的 requestParams，故经 pyustc YouthService 发起
# （其 _encrypt 用 token 后 32 字节做 AES-CBC key/iv，与前端同款）。

SIGN_URL = "/mobile/user/personalCenter"


async def _make_youth_service(token: str) -> YouthService:
    """用 token 构造已认证的 YouthService（async 上下文已在调用方管理）。"""
    from pyustc import YouthService
    ys = YouthService.login_by_token(token)
    await ys.__aenter__()
    return ys


async def _get_kexi_value(ys: YouthService) -> int | None:
    """只读查询当前科气值。接口异常返回 None（不抛出，交给调用方区分处理）。"""
    try:
        d = await ys.request("/sys/user/getScientificqiValue", "get")
        r = d.get("result") if isinstance(d, dict) else None
        return r.get("scientificqiValue") if isinstance(r, dict) else None
    except Exception:
        return None


async def _today_sign_dt(ys: YouthService) -> datetime | None:
    """返回今天「签到成功」记录的创建时间；今天尚无则 None。"""
    recs = (await ys.get_result(
        "/sys/user/getScientificqiRecord?pageNo=1&pageSize=50"
    ))["records"]
    today = datetime.now().strftime("%Y-%m-%d")
    for rec in recs:
        ct = rec.get("createTime") or ""
        if ct.startswith(today) and "签到成功" in (rec.get("content") or ""):
            return datetime.strptime(ct, "%Y-%m-%d %H:%M:%S")
    return None


async def _do_sign(token: str) -> tuple[int, str]:
    """执行一次签到。返回 (code, 描述)：
    2 = 本次运行使科气值 +1；0 = 今日已完成签到（当日去重，本次未增加）；-1 = 脚本问题（信号缺失）。
    判定以「签到前后科气值对比」为准（after > before 才是本次真正 +1 的硬证据，
    同时可输出数值）；流水记录用于区分「当日已签」与给出时间戳，并给足落库延迟。
    """
    ys = await _make_youth_service(token)
    try:
        # ① 签到前科气值（基线与主要判定依据）
        before = await _get_kexi_value(ys)

        # ② 访问个人中心（触发后端签到）
        await ys.request(SIGN_URL, "get", params={})

        # ③ 签到后科气值
        after = await _get_kexi_value(ys)

        # ④ 主判定：科气值增加 → 本次真正 +1（最可靠，抗流水落库延迟）
        if (
            after is not None
            and before is not None
            and after > before
        ):
            return 2, f"✅ 完成登录，科气值 {before} → {after}（+{after - before}）"

        # ⑤ 值没变：查今天流水是否有「+1」记录，区分「当日已签」与「脚本问题」
        #    后端落库有延迟，多次复查（最多 ~12s）后再定论。
        dt = await _today_sign_dt(ys)
        for _ in range(4):
            if dt is not None:
                break
            await asyncio.sleep(3)
            dt = await _today_sign_dt(ys)

        if dt is not None:
            # 值未增加但有今日记录 → 今天早已签到，本次被去重
            return 0, f"ℹ️ 今日已完成签到（科气值 {after}，本次未增加）"

        # 值未增加、今天也无记录 → 判定信号缺失，归为脚本问题
        return -1, "❌ 签到状态不明：科气值未增加且未见今日签到记录"
    finally:
        await ys.__aexit__(None, None, None)


async def _query_signed_dt() -> datetime | None:
    """只读查询今日签到时间；未签/异常返回 None。不触发签到。"""
    try:
        token_file = _token_file()
        token = json.loads(token_file.read_text(encoding="utf-8"))
        token = token["token"] if isinstance(token, dict) else token
        ys = await _make_youth_service(token)
        try:
            return await _today_sign_dt(ys)
        finally:
            await ys.__aexit__(None, None, None)
    except Exception:
        return None


async def _sign_once(allow_refresh: bool = True) -> str:
    """签到一次,返回给用户/飞书的描述。token 失效时尝试自动刷新。"""
    tok = _token_file()
    if not tok.exists():
        return f"❌ 缺少 token 文件 {tok.name} | 需先刷新会话（python -m src.session_refresher）"
    try:
        token = json.loads(tok.read_text(encoding="utf-8"))
        token = token["token"] if isinstance(token, dict) else token
        code, msg = await _do_sign(token)
        return msg
    except Exception as e:
        # token 可能失效。若允许刷新，经统一守卫（账密/TGC）。
        note = f"（{e}）"
        if not allow_refresh:
            return f"❌ 签到失败{note}"
        refreshed = await _refresh_all_sessions()
        if not refreshed:
            return f"❌ 签到失败{note}，且会话刷新失败 | 请稍后重试或检查网络与凭据"
        try:
            token = json.loads(tok.read_text(encoding="utf-8"))
            token = token["token"] if isinstance(token, dict) else token
            code, msg = await _do_sign(token)
            return f"{msg}（刷新会话后重签）"
        except Exception as e2:
            return f"❌ 刷新会话后仍签到失败（{e2}）"


async def _refresh_all_sessions() -> bool:
    """经统一守卫刷新全部会话（含 young_token），供签到失效时自愈。

    守卫自带：互斥锁+防抖、会话刷新（账密/TGC）、短退避重试。
    """
    from src.session_guard import refresh_sessions_guarded

    try:
        return await refresh_sessions_guarded(
            reason="二课签到 token 失效自愈"
        )
    except Exception as e:
        logger.error(f"会话刷新异常: {e}")
        return False


def _last_sign_date() -> str | None:
    try:
        return json.loads(_state_file().read_text(encoding="utf-8")).get("date")
    except Exception:
        return None


def _set_sign_date(date: str) -> None:
    try:
        _state_file().parent.mkdir(parents=True, exist_ok=True)
        _state_file().write_text(json.dumps({"date": date}), encoding="utf-8")
    except Exception as e:
        logger.debug(f"写签到状态失败: {e}")


# ── 手动命令 ─────────────────────────────────

class ScSignHandler(CommandHandler):
    """科气值签到命令。"""

    async def handle(self, args: list[str]) -> str:
        sub = args[0] if args else ""
        if sub in ("on", "start"):
            return start_daily_task()
        if sub in ("off", "stop"):
            return stop_daily_task()
        if sub == "status":
            dt = await _query_signed_dt()
            signed = f"✅ 今日已签到（{dt:%H:%M:%S}）" if dt is not None else "❌ 今日尚未签到"
            return f"{signed}\n{daily_task_status()}"
        if sub:
            return f"未知子命令: {sub}\n{self.get_usage()}"
        # 默认：立即签到（与旧行为一致：无参 = 手动签一次）
        if not _bot:
            # 无 bot 引用时仍可返回结果（由路由层文本回复）
            return await _sign_once()
        await _bot.send_text("⏳ 正在签到，请稍候...")
        return await _sign_once()

    def get_usage(self) -> str:
        return (
            "/sc_sign            - 手动签到并获得科气值\n"
            "/sc_sign on         - 启动每日自动签到（每天定时执行）\n"
            "/sc_sign off        - 停用每日自动签到\n"
            "/sc_sign status     - 查询今日签到状态与自动签到开关\n"
        )

    def get_usage_simple(self) -> str:
        return "/sc_sign — 每日科气值签到（支持 on/off/status）"


# ── 每日自动签到 ────────────────────────────

# 模块级单例：当前运行的每日自动签到任务（None = 未启用）
_daily_task: "asyncio.Task[None] | None" = None


def is_daily_task_running() -> bool:
    """每日自动签到任务是否在运行。"""
    return _daily_task is not None and not _daily_task.done()


def start_daily_task() -> str:
    """启用每日自动签到（幂等：已在运行则保持不动）。

    与配置 sign.on_start 无关的运行中开关：供 /sc_sign on|start 命令和
    模块自动启动逻辑共用。返回给用户的一行状态文案。
    """
    global _daily_task
    if is_daily_task_running():
        cfg = get_settings().secondclass
        return f"✅ 每日自动签到已在运行（每天 {cfg.sign_time} 执行）"
    task = asyncio.create_task(DailyTask().run_daily_loop())
    task.add_done_callback(_on_daily_task_done)
    _daily_task = task
    cfg = get_settings().secondclass
    return f"✅ 已启用每日自动签到（每天 {cfg.sign_time} 执行）"


def _on_daily_task_done(t: asyncio.Task) -> None:
    """任务结束（含被取消）时清空模块级引用，供下次 on 重新创建。"""
    global _daily_task
    if _daily_task is t:
        _daily_task = None


def stop_daily_task() -> str:
    """停用每日自动签到（幂等）。返回给用户的一行状态文案。"""
    global _daily_task
    t = _daily_task
    _daily_task = None  # 先清引用，保证停用后立即可重新启用
    if t is not None and not t.done():
        t.cancel()
    return "🛑 已停用每日自动签到（可随时用 /sc_sign on 重新启用，或 /sc_sign 手动签到一次）"


def daily_task_status() -> str:
    """每日自动签到运行状态段（供 /sc_sign status 拼接）。"""
    if is_daily_task_running():
        cfg = get_settings().secondclass
        return f"🔄 每日自动签到：运行中（每天 {cfg.sign_time}）"
    return "⏸️ 每日自动签到：已停用"


class DailyTask:
    """每日科气值自动签到任务。

    随 bot 启动（config secondclass.sign.on_start）或 /sc_sign on 创建，按配置时刻
    每天执行一次;当天已签则跳过,并把结果推到飞书。运行时可用 /sc_sign off 停用。
    """

    def __init__(self):
        self._task: asyncio.Task | None = None  # noqa: F821（此处仅记录，生命周期由模块级管理）

    async def run_daily_loop(self) -> None:
        cfg = get_settings().secondclass
        try:
            await asyncio.sleep(5)  # 等 bot 就绪
            while True:
                now = datetime.now()
                date_today = now.strftime("%Y-%m-%d")
                # 若今天已签过(状态文件记过),等到明天再执行
                if _last_sign_date() != date_today:
                    await self._check_and_sign(date_today)
                # 等到下一个配置时刻
                await self._sleep_until(cfg.sign_time)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"每日签到循环异常: {e}", exc_info=True)

    async def _sleep_until(self, hhmm: str) -> None:
        """睡到每日 hh:mm（若已过则睡到明天同一时刻）。"""
        now = datetime.now()
        try:
            hour, minute = (int(x) for x in hhmm.split(":"))
        except Exception:
            hour, minute = 9, 0
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)  # 已过今天就睡到明天同一时刻
        await asyncio.sleep((target - now).total_seconds())

    async def _check_and_sign(self, date_today: str) -> None:
        # 直接签到；_sign_once 内部会判定「今日已签」并返回对应文案，不重复执行
        msg = await _sign_once()
        # 成功（✅ 完成登录…）与「今日已完成签到」都视为本日已处理，写状态；
        # 脚本问题（❌ 前缀）不写，留待下次重试。
        if not msg.startswith("❌"):
            _set_sign_date(date_today)
        await self._notify(msg)

    async def _notify(self, msg: str) -> None:
        cfg = get_settings().secondclass
        if not _bot or not cfg.sign_notify:
            logger.info(f"科气签到: {msg}")
            return
        try:
            await _bot.send_text(f"🌱 第二课堂科气签到\n{msg}")
        except Exception as e:
            logger.debug(f"签到推送失败: {e}")
