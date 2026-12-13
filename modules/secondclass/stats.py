"""第二课堂学习统计模块 — 学时 / 科气值 / 参与项目数。

数据来源：young 平台（只读接口，无副作用，不触发签到）。
- 学时：paramdesign/scMyInfo/info → periodTotal（总学时）+ 德智体美劳细项
- 科气值：/sys/user/getScientificqiValue → scientificqiValue
- 参与项目数：/item/scParticipateItem/list → total（接口按当前 token 用户过滤）

用法：
  /sc_stats             — 立即输出一张「我的第二课堂统计」卡片
  /sc_stats 学号 密码   — 用指定账号登录并输出该账号的统计卡片
  /sc_stats on|start    — 开启每日定时推送（按配置时间，默认 22:30）
  /sc_stats off|stop    — 关闭每日定时推送
  /sc_stats status      — 查看今日数据 + 定时推送开关状态

每日定时：随 bot 启动（config secondclass.stats.on_start）或 /sc_stats on 启用，
按 secondclass.stats.time（HH:MM，缺省 22:30）每天推一次，结果发飞书卡片。
token 失效时自动经统一守卫刷新后重试一次。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from src.config.settings import get_settings
from src.router import CommandHandler
from src.sessions import FeatureNotAvailable, SessionAuthError
from src.utils.logger import get_logger

logger = get_logger("module.secondclass.stats")

_bot = None  # 由 secondclass.__init__ 的 set_bot 注入
_project_root: Path | None = None  # 由 set_ctx 注入

# 默认定时汇报时刻（未配置时）
DEFAULT_REPORT_TIME = "22:30"


def set_bot(bot) -> None:
    global _bot
    _bot = bot


def set_ctx(ctx) -> None:
    global _project_root
    if ctx is not None and ctx.project_root is not None:
        _project_root = Path(ctx.project_root)


def _cfg_dir() -> Path:
    """config/secondclass 目录（token 文件所在地）。"""
    base = _project_root or Path(__file__).resolve().parents[2]
    return base / "config" / "secondclass"


def _token_file() -> Path:
    return _cfg_dir() / "young_token.json"


def _read_token() -> str:
    """读取 young_token.json 中的 token。"""
    tok = _token_file()
    if not tok.exists():
        raise FileNotFoundError(f"缺少 token 文件 {tok.name} | 需先刷新会话（python -m src.session_refresher）")
    d = json.loads(tok.read_text(encoding="utf-8"))
    return d["token"] if isinstance(d, dict) else d


# ── 数据采集（全部只读） ─────────────────────────

async def _collect_stats(ys) -> dict:
    """从已建立的 YouthService 会话采集统计字段（全部只读）。"""
    ys._client.timeout = httpx.Timeout(30.0)

    # ① 我的信息（学时等）
    info = await ys.request("paramdesign/scMyInfo/info", "get")
    r = info.get("result") or {}

    # ② 科气值
    kv = await ys.request("/sys/user/getScientificqiValue", "get")
    kr = kv.get("result") or {}
    scientific_value = kr.get("scientificqiValue")

    # ③ 参与项目数量（按 token 用户过滤）
    part = await ys.get_result(
        "/item/scParticipateItem/list", params={"pageNo": 1, "pageSize": 1}
    )
    participated = part.get("total")

    return {
        "username": r.get("username"),
        "realname": r.get("realname"),
        "grade": r.get("grade"),
        "record_total": r.get("recordTotal"),
        "period_total": r.get("periodTotal"),
        "period_breakdown": {
            "德": r.get("periodVirtue"),
            "智": r.get("periodWisdom"),
            "体": r.get("periodBody"),
            "美": r.get("periodPretty"),
            "劳": r.get("periodWork"),
        },
        "scientific_value": scientific_value,
        "participated_total": participated,
    }


async def fetch_stats(token: str | None = None) -> dict:
    """拉取学时/科气值/参与项目数。返回 dict；接口异常向上抛。"""
    if token is None:
        token = _read_token()
    from pyustc.young.service import YouthService

    ys = await YouthService.login_by_token(token).__aenter__()
    try:
        return await _collect_stats(ys)
    finally:
        await ys.__aexit__(None, None, None)


async def _fetch_with_refresh() -> dict:
    """先拉取；token 失效异常时经全量刷新后再试一次。"""
    try:
        return await fetch_stats()
    except Exception as e:
        logger.warning(f"统计拉取失败（{e}），尝试刷新会话后重试")
        refreshed = await _refresh_all_sessions()
        if not refreshed:
            raise
        return await fetch_stats()


async def _fetch_stats_with_credentials(
    username: str,
    password: str,
) -> dict:
    """带账密登录查询指定账号的第二课堂统计。

    - 走 credential_auth：TGC 缓存命中免重登，账密登录自带分类重试；
    - YouthService 的构建与查询在同一 async 上下文（满足 ContextVar）。
    发布版未打包 credential_auth 时抛 FeatureNotAvailable。
    """
    try:
        from src.credential_auth import CredentialAuthBackend
    except ImportError as e:
        raise FeatureNotAvailable(
            "本版本不支持账号密码登录，请使用默认账号"
        ) from e

    from pyustc.young.service import YouthService

    async def _young_from_cas(cas):
        ys = YouthService()
        await ys.__aenter__()
        try:
            await ys.login(cas)  # 兼容垫片补齐的登录实现
            return ys
        except Exception:
            await ys.__aexit__(None, None, None)
            raise

    backend = CredentialAuthBackend()
    cas, ys = await backend.login_with_retry(
        username,
        password,
        build_session=_young_from_cas,
        max_attempts=3,
        retry_delay=2.0,
    )
    try:
        return await _collect_stats(ys)
    finally:
        try:
            await ys.__aexit__(None, None, None)
        finally:
            await backend.close_cas(cas)


async def _refresh_all_sessions() -> bool:
    """经统一守卫刷新全部会话（含 young_token），供统计失效时自愈。

    守卫自带：互斥锁+防抖、会话刷新（账密/TGC）、短退避重试。
    """
    from src.session_guard import refresh_sessions_guarded

    try:
        return await refresh_sessions_guarded(
            reason="二课统计 token 失效自愈",
        )
    except Exception as e:
        logger.error(f"会话刷新异常: {e}")
        return False


# ── 卡片构建（lark_md 渲染） ─────────────────────

def build_stats_card(data: dict) -> dict:
    """构建「我的第二课堂统计」interactive 卡片（lark_md 渲染 Markdown）。"""
    period_total = data.get("period_total")
    bd = data.get("period_breakdown") or {}
    name = data.get("realname") or "我"
    username = data.get("username") or ""

    score_parts = []
    score_parts.append(
        f"📚 总学时　{period_total} 学时"
        if period_total is not None else "📚 总学时　N/A"
    )
    score_parts.append(
        f"🎯 科气值　{data.get('scientific_value')}"
        if data.get("scientific_value") is not None else "🎯 科气值　N/A"
    )
    score_parts.append(
        f"📋 参与项目　{data.get('participated_total')} 个"
        if data.get("participated_total") is not None else "📋 参与项目　N/A"
    )

    elements = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(score_parts)}},
        {"tag": "hr"},
    ]

    if bd:
        fmt = [f"{k}：{v if v is not None else '—'}" for k, v in bd.items()]
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "**学习成长构成（德智体美劳）**\n" + "　".join(fmt),
                },
            }
        )
        elements.append({"tag": "hr"})

    elements.append(
        {
            "tag": "note",
            "elements": [
                {"tag": "plain_text", "content": f"{name}（{username}） · 数据来自 young 平台"}
            ],
        }
    )

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": "✨ 我的第二课堂统计"},
            "template": "blue",
        },
        "elements": elements,
    }


def build_stats_markdown(data: dict) -> str:
    """纯文本 markdown 摘要（无飞书卡片环境时兜底）。"""
    bd = data.get("period_breakdown") or {}
    lines = [
        f"✨ 我的第二课堂统计（{data.get('realname') or '我'} {data.get('username') or ''}）",
        "",
        f"- **总学时**：`{data.get('period_total')}` 学时",
        f"- **科气值**：`{data.get('scientific_value')}`",
        f"- **参与项目**：`{data.get('participated_total')}` 个",
    ]
    if bd:
        lines.append("")
        lines.append("学习成长构成（德智体美劳）：")
        lines.append("　".join(f"{k}：{v if v is not None else '—'}" for k, v in bd.items()))
    return "\n".join(lines)


# ── 每日定时推送 ────────────────────────────

# 模块级单例：当前定时任务（None = 未启用）
_daily_task: "asyncio.Task[None] | None" = None


def _report_time() -> str:
    """从配置读定时时刻；缺省 DEFAULT_REPORT_TIME。"""
    try:
        t = get_settings().secondclass.stats_time
        return t or DEFAULT_REPORT_TIME
    except Exception:
        return DEFAULT_REPORT_TIME


def is_daily_task_running() -> bool:
    return _daily_task is not None and not _daily_task.done()


def start_daily_task() -> str:
    """启用每日统计推送（幂等）。返回一行状态文案。"""
    global _daily_task
    if is_daily_task_running():
        return f"✅ 每日统计推送已在运行（每天 {_report_time()}）"
    task = asyncio.create_task(DailyStatsTask().run_daily_loop())
    task.add_done_callback(_on_daily_task_done)
    _daily_task = task
    return f"✅ 已启用每日统计推送（每天 {_report_time()} 自动汇报）"


def _on_daily_task_done(t: asyncio.Task) -> None:
    global _daily_task
    if _daily_task is t:
        _daily_task = None


def stop_daily_task() -> str:
    """停用每日统计推送（幂等）。返回一行状态文案。"""
    global _daily_task
    t = _daily_task
    _daily_task = None
    if t is not None and not t.done():
        t.cancel()
    return "🛑 已停用每日统计推送（可用 /sc_stats on 重新开启）"


def daily_task_status() -> str:
    if is_daily_task_running():
        return f"🔄 每日统计推送：运行中（每天 {_report_time()}）"
    return "⏸️ 每日统计推送：已停用"


class DailyStatsTask:
    """每日第二课堂统计推送任务。"""

    async def run_daily_loop(self) -> None:
        try:
            await asyncio.sleep(5)  # 等 bot 就绪
            while True:
                await self._sleep_until(_report_time())
                try:
                    await self._report_once()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"每日统计推送异常: {e}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"每日统计循环异常: {e}", exc_info=True)

    async def _sleep_until(self, hhmm: str) -> None:
        """睡到每日 hh:mm（若已过则睡到明天同一时刻）。"""
        now = datetime.now()
        try:
            hour, minute = (int(x) for x in hhmm.split(":"))
        except Exception:
            hour, minute = 22, 30
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())

    async def _report_once(self) -> None:
        data = await _fetch_with_refresh()
        msg = build_stats_markdown(data)
        logger.info(f"每日统计: {data.get('username')} 学时={data.get('period_total')} "
                    f"科气值={data.get('scientific_value')} 参与={data.get('participated_total')}")
        if not _bot:
            logger.info(f"科气统计: {msg}")
            return
        try:
            await _bot.send_card(build_stats_card(data))
        except Exception as e:
            logger.debug(f"统计卡片推送失败: {e}")


# ── 手动命令 ────────────────────────────────

class ScStatsHandler(CommandHandler):
    """第二课堂学习统计命令。"""

    async def handle(self, args: list[str]) -> str:
        # /sc_stats [学号]：指定账号时密码从 config.yaml 读取
        from src.accounts import split_account_arg

        account, rest, err = split_account_arg(args)
        if err:
            return err
        if account is not None:
            if rest and rest[0] != "status":
                return f"未知参数: {' '.join(rest)}\n{self.get_usage()}"
            try:
                data = await _fetch_stats_with_credentials(
                    account.username, account.password
                )
            except FeatureNotAvailable as e:
                return f"❌ {e}"
            except SessionAuthError as e:
                return f"❌ 指定账号登录失败：{e}"
            except Exception as e:
                return f"❌ 指定账号统计拉取失败：{e}"
            if not _bot:
                return build_stats_markdown(data)
            await _bot.send_card(build_stats_card(data))
            return ""   # 卡片已发出，无需额外文本回复

        args = rest
        sub = args[0] if args else ""
        if sub in ("on", "start"):
            return start_daily_task()
        if sub in ("off", "stop"):
            return stop_daily_task()
        if sub == "status":
            try:
                data = await _fetch_with_refresh()
            except Exception as e:
                return f"❌ 统计拉取失败：{e}"
            return f"{build_stats_markdown(data)}\n{daily_task_status()}"

        if sub:
            return f"未知子命令: {sub}\n{self.get_usage()}"
        # 默认：立即输出卡片
        try:
            data = await _fetch_with_refresh()
        except Exception as e:
            return f"❌ 统计拉取失败：{e}"
        if not _bot:
            return build_stats_markdown(data)
        await _bot.send_card(build_stats_card(data))
        return ""   # 卡片已发出，无需额外文本回复

    def get_usage(self) -> str:
        return (
            "/sc_stats [学号]  - 学习统计卡片（带学号查指定账号，密码从配置读取；不带则用默认账号）\n"
            "/sc_stats on        - 开启每日定时统计推送（时间见配置，缺省 22:30）\n"
            "/sc_stats off       - 关闭每日定时统计推送\n"
            "/sc_stats status    - 查看统计 + 定时推送开关状态\n"
        )

    def get_usage_simple(self) -> str:
        return "/sc_stats [学号] — 学习统计（学时/科气值/参与项目，带学号查指定账号）"
