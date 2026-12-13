"""sport（场馆运动）token 刷新器
===============================

sport API 认证需要 `token + open_id + 签名`，token 约 24h 过期。

本模块通过**CAS 账密登录**（优先复用 SOURCEID_TGC 缓存）换取 sport 的
一次性 ST ticket，再经 `POST /api/login/cas` 换得 token + open_id，必要时补全
`/api/login/join`，最终写入
`config/venue/venue_token_<学号>.json`（与 client_wrapper 读取格式一致）。

设计目标：
  - 可被 `client_wrapper.py` 在 token 失效时自动调用（自动重获），
  - 也可被 `src/session_refresher.py` 在启动/手动刷新时调用。
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx

logger = logging.getLogger("venue.sport_token")

# 项目 config 目录（本文件在 modules/venue_booking/ 下，config 在三级上级）
CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config"

# sport 的 CAS service URL（get_ticket 的 service 参数）
SPORT_SERVICE = "https://sport.ustc.edu.cn/mp/cas"


def _token_cache_path(username: str) -> Path:
    return CONFIG_DIR / "venue" / f"venue_token_{username}.json"


def _load_temp_file(path: Path) -> dict:
    """读取当前已缓存的 token（判断是否仍有效）。"""
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


async def refresh_sport_token(
    cas_session_path: Path | None = None,
    username: str | None = None,
    *,
    save: bool = True,
    request_timeout: float = 20.0,
) -> dict:
    """换取 sport token（账密 → ST ticket → token）。

    :param cas_session_path: 兼容保留参数，本版不再使用；
        认证固定走账密换票（TGC 票据缓存加速）。
    :param username: 学号；默认取 config.yaml 的 ustc.username（仅用于写文件名）
    :param save: 成功时写入 config/venue_token_<username>.json
    :param request_timeout: 请求超时（秒）
    :return: {"token", "open_id", "saved_at", ...}；失败抛 RuntimeError
    """
    if username is None:
        username = _load_default_username()
    password = _load_default_password(username)

    result = await _exchange_sport_token(username, password)
    result["saved_at"] = datetime.now(timezone.utc).isoformat()
    if save:
        path = _token_cache_path(username)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("sport token 已写入 %s", path.name)
    return result


def _parse_cas_response(payload: dict) -> tuple[dict, dict, dict, str, str]:
    """解析 /login/cas：返回 (data, cas_info, cas_player, open_id, token)。"""
    if payload.get("code") not in (0, "0"):
        raise RuntimeError(
            f"sport /login/cas 失败: code={payload.get('code')} "
            f"msg={payload.get('message', '')}"
        )
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    ci = data.get("cas_info") or {}
    cp = data.get("cas_player") or {}
    open_id = cp.get("open_id") or data.get("open_id") or ""
    token = payload.get("token") or data.get("token") or ""
    return data, ci, cp, open_id, token


def _identity(ci: dict) -> tuple[str, str]:
    return str(ci.get("gid") or ""), str(ci.get("salary_no") or "")


async def _exchange_sport_token(username: str, password: str) -> dict:
    """用当前站点协议换取 sport token。

    2026-12 改版后 /login/cas 只返回 cas_info.bind_token 与
    cas_player.open_id，不再直接发 token。流程：
      1. ticket1 → /login/cas → open_id + bind_token + 身份；
      2. 在 open_id 上下文下再换 ticket2 → /login/cas；
      3. /login/join 带上 bind_token → data.token。
    """
    client = _new_sport_client()

    ticket1 = await _exchange_sport_ticket(username, password)
    logger.info("sport ticket1 换取成功: %s...", str(ticket1)[:16])
    try:
        payload1 = await asyncio.to_thread(client.login_cas, ticket1, wl="", scene="")
    except Exception as e:
        raise RuntimeError(f"sport /login/cas 请求失败: {e}") from e
    _, ci1, cp1, open_id, token = _parse_cas_response(payload1)
    if token:
        return {"token": token, "open_id": open_id}
    if not open_id:
        raise RuntimeError("sport /login/cas 没有返回 open_id")

    client.open_id = open_id
    ticket2 = await _exchange_sport_ticket(username, password)
    logger.info("sport ticket2 换取成功: %s...", str(ticket2)[:16])
    try:
        payload2 = await asyncio.to_thread(client.login_cas, ticket2, wl="", scene="")
    except Exception as e:
        raise RuntimeError(f"sport /login/cas 请求失败: {e}") from e
    _, ci2, cp2, open_id2, token = _parse_cas_response(payload2)
    if token:
        return {"token": token, "open_id": open_id2 or open_id}

    if _identity(ci1) != ("", "") and _identity(ci2) != ("", "") and _identity(ci1) != _identity(ci2):
        raise RuntimeError("sport CAS 身份校验失败：两次登录不是同一账号")

    bind_token = ci2.get("bind_token") or ci1.get("bind_token") or ""
    profile = {
        "avatar": cp2.get("avatar", ""),
        "mobile": cp2.get("mobile", ""),
        "email": ci2.get("email", cp2.get("email", "")),
    }
    try:
        joined = await asyncio.to_thread(
            client.login_join, ci2, profile, cp2, bind_token
        )
    except Exception as e:
        raise RuntimeError(f"sport /login/join 请求失败: {e}") from e
    if joined.get("code") not in (0, "0"):
        raise RuntimeError(
            f"sport /login/join 失败: code={joined.get('code')} "
            f"msg={joined.get('message', '')}"
        )
    jd = joined.get("data") if isinstance(joined.get("data"), dict) else joined
    token = jd.get("token") or ""
    if not token:
        raise RuntimeError("sport /login/join 没有返回 token")
    return {"token": token, "open_id": jd.get("open_id") or open_id2 or open_id}


async def _exchange_sport_ticket(username: str, password: str) -> str:
    """账密 → sport 的 CAS ST ticket（经 src.sessions 门面：TGC 缓存 + 重试）。"""
    from src.sessions import get_facade

    return await get_facade().get_ticket_by_credentials(
        username, password, SPORT_SERVICE,
    )


def _new_sport_client():
    """构造项目内置的同步 sport API 客户端。"""
    from .sport_api.core import auth as _sport_auth  # noqa: F401
    from .sport_api.core.client import USTCSportClient

    return USTCSportClient()


def _load_ustc_config():
    """直接读取 config.yaml 的 ustc 段（不依赖全局 settings 是否已 init）。"""
    import yaml

    from src.config.settings import USTCConfig

    cfg_path = CONFIG_DIR / "config.yaml"
    try:
        with open(cfg_path) as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        raise RuntimeError(f"读取配置失败: {e}") from e
    return USTCConfig(data.get("ustc") or {})


def _load_default_username() -> str:
    try:
        return _load_ustc_config().username
    except Exception:
        return ""


def _load_default_password(username: str | None = None) -> str:
    """读取 config.yaml 中指定账号（缺省为默认账号）的密码。

    :raises RuntimeError: 配置缺失或不匹配时。
    """
    cfg = _load_ustc_config()
    account = None
    if username:
        account = next((a for a in cfg.accounts if a.username == username), None)
    else:
        account = cfg.default_account
    if account is None:
        raise RuntimeError(
            "config.yaml 未配置该账号密码，无法自动重获场馆 token"
        )
    if not account.password:
        raise RuntimeError(
            "config.yaml 缺少该账号的 password，无法自动重获场馆 token"
        )
    return account.password


async def refresh_sport_token_by_password(username: str, password: str) -> dict:
    """用 CAS 账密登录并换取 sport token + open_id。

    与 refresh_sport_token 不同：
    - refresh_sport_token: 默认配置账号的账密/TGC → ticket → token
    - 本函数: 调用方指定账密 → get_ticket → token（供 bot 命令中指定账号使用）

    登录经 src.sessions 会话门面分派到账密后端（含分类重试）；
    发布版未打包账密后端时透传 FeatureNotAvailable。

    :return: {"token": ..., "open_id": ...}
    :raises FeatureNotAvailable: 账密登录能力不可用（发布版）
    :raises RuntimeError: 账密登录失败、换票失败或获取 token 失败
    """
    from src.sessions import FeatureNotAvailable

    try:
        return await _exchange_sport_token(username, password)
    except FeatureNotAvailable:
        raise
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"CAS 账密登录或换票失败: {e}") from e


async def ensure_valid_sport_token(username: str | None = None) -> None:
    """确保存在有效的 sport token；无效则重新换取并保存。

    供 client_wrapper 在 token 失效时自动调用。
    """
    uname = username or _load_default_username()
    await refresh_sport_token(username=uname)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(refresh_sport_token())
