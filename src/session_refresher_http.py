"""会话刷新器。本模块是会话自愈/巡检/手动刷新的唯一会话重建入口。

本模块是会话自愈/巡检/手动刷新的唯一会话重建入口：
  1. CAS：先尝试 config/cas_tokens/master.json 的 SOURCEID_TGC 票据缓存，
     失效则账密登录（3 次 × 退避），成功后写回票据；
  2. EAMS：EAMSClient.create(cas) 原生 ISG 内联换票，导出 eams_session.json；
  3. 二课：YouthService.login(cas)（pyustc_compat 修复版）换 access_token，
     写回 young_token.json。

调用方：src/session_guard（统一守卫）、python -m src.session_refresher（手动刷新）。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from src.pyustc_compat import apply_pyustc_compat

apply_pyustc_compat()  # 幂等

from pyustc import CASClient, EAMSClient, YouthService  # noqa: E402

from src.utils.logger import get_logger  # noqa: E402

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
EAMS_COOKIE_DOMAIN = "jw.ustc.edu.cn"
_TGC_FILE = CONFIG_DIR / "cas_tokens" / "master.json"


def _tgc_owner_path() -> Path:
    return _TGC_FILE.with_suffix(".owner")

logger = get_logger("session_refresher_http")


@dataclass
class HTTPRefreshResult:
    """刷新的结果。"""

    ok: bool = False
    eams: bool = False            # EAMS 会话是否已更新
    young: bool = False           # young token 是否已更新
    cas_alive: bool = True        # 保持字段兼容（本实现总能重建 CAS）
    error: Optional[str] = None
    details: list[str] = field(default_factory=list)


def _tgc_owned_by(username: str) -> bool:
    """旧版本没有 owner 文件时，按当前默认账号处理。"""
    owner_file = _tgc_owner_path()
    if not owner_file.exists():
        return True
    try:
        owner = owner_file.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return not owner or owner == username


async def _open_cas_by_tgc() -> CASClient:
    """用 TGC 票据缓存恢复 CAS 会话（失败抛异常）。"""
    cas = CASClient.load_token(str(_TGC_FILE), fallback_to_pwd=False)
    await cas.__aenter__()
    return cas


async def _login_cas_by_pwd(credentials: tuple[str, str]) -> CASClient:
    """账密登录 CAS，3 次退避重试，成功后写回 TGC 票据。"""
    username, password = credentials
    last_err: Optional[BaseException] = None
    for attempt in range(1, 4):
        try:
            cas = await CASClient.login_by_pwd(username, password).__aenter__()
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < 3:
                await asyncio.sleep(2.0 * attempt)
            continue
        try:
            _TGC_FILE.parent.mkdir(parents=True, exist_ok=True)
            cas.save_token(str(_TGC_FILE))
            _tgc_owner_path().write_text(username, encoding="utf-8")
        except Exception:
            _TGC_FILE.unlink(missing_ok=True)
            _tgc_owner_path().unlink(missing_ok=True)
        return cas
    assert last_err is not None
    raise RuntimeError("CAS 账密登录失败（重试 3 次）") from last_err


async def _build_cas(credentials: tuple[str, str]) -> CASClient:
    """TGC 恢复优先，账密兜底。"""
    if _TGC_FILE.exists() and not _tgc_owned_by(credentials[0]):
        logger.warning("TGC 缓存与当前账号不匹配，改为账密登录")
    elif _TGC_FILE.exists():
        try:
            return await _open_cas_by_tgc()
        except Exception as e:
            logger.info("TGC 票据恢复失败（%s），账密重新登录", type(e).__name__)
    return await _login_cas_by_pwd(credentials)


def _read_credentials() -> tuple[str, str]:
    """从配置读取主账号（供刷新器独立使用）。"""
    import yaml

    cfg_path = CONFIG_DIR / "config.yaml"
    if not cfg_path.exists():
        raise RuntimeError(f"配置文件不存在: {cfg_path}")
    with open(cfg_path) as f:
        data = yaml.safe_load(f) or {}

    from src.config.settings import USTCConfig

    cfg = USTCConfig(data.get("ustc") or {})
    if not cfg.username or not cfg.password:
        raise RuntimeError("config.yaml 缺少 ustc 账号或密码")
    return cfg.username, cfg.password


def _export_eams_cookies(eams) -> list[dict]:
    """从 EAMSClient 客户端 cookie jar 导出为标准 session 文件格式，供历史工具读取。"""
    jars = [c.cookies.jar for c in getattr(eams, "_clients", [eams])]
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for jar in jars:
        for c in jar:
            if not str(c.domain).endswith(EAMS_COOKIE_DOMAIN):
                continue
            key = (c.name, c.value)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain,
                    "path": c.path,
                    "secure": c.secure,
                }
            )
    return out


async def _refresh_eams_http(cas: CASClient, log: Callable[[str], None]) -> bool:
    """CAS → EAMS 会话（ISG 内联换票）并导出 eams_session.json。"""
    eams = None
    try:
        eams = await EAMSClient.create(cas, client_count=1)
        await eams.__aenter__()
        cookies = _export_eams_cookies(eams)
        if not cookies:
            return False
        out = CONFIG_DIR / "session" / "eams_session.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(cookies, indent=1, ensure_ascii=False), encoding="utf-8")
        return True
    finally:
        if eams is not None:
            try:
                await eams.__aexit__(None, None, None)
            except Exception:
                pass


async def _refresh_young_http(
    cas: CASClient, log: Callable[[str], None], username: str
) -> bool:
    """CAS → young access_token 并导出 young_token.json（记录所属学号）。"""
    ys = YouthService()
    try:
        await ys.__aenter__()
        await ys.login(cas)  # 垫片修复版：await 正确 + 3 次内联重试
        token = getattr(ys, "_access_token", "")
        if not token:
            return False
        out = CONFIG_DIR / "secondclass" / "young_token.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps({"token": token, "username": username}, ensure_ascii=False),
            encoding="utf-8",
        )
        return True
    finally:
        try:
            await ys.__aexit__(None, None, None)
        except Exception:
            pass


async def refresh_sessions_http(
    *,
    refresh_eams: bool = True,
    refresh_young: bool = True,
    log: Optional[Callable[[str], None]] = None,
    credentials: Optional[tuple[str, str]] = None,
) -> HTTPRefreshResult:
    """刷新 EAMS / young 会话产物。

    :param refresh_eams: 是否刷新 EAMS 会话。
    :param refresh_young: 是否刷新 young token。
    :param log: 同步进度回调（默认打日志）。
    :param credentials: (username, password)；默认从 config.yaml 读取。
    :return: HTTPRefreshResult。
    """
    log = log or (lambda m: logger.info(m))

    try:
        creds = credentials or _read_credentials()
    except Exception as e:
        return HTTPRefreshResult(ok=False, error=f"credentials: {e}")

    try:
        cas = await _build_cas(creds)
    except Exception as e:
        log(f"✗ CAS 登录失败（{e}）")
        return HTTPRefreshResult(ok=False, error=f"cas login: {e}")

    res = HTTPRefreshResult(cas_alive=True)
    try:
        if refresh_eams:
            try:
                res.eams = await _refresh_eams_http(cas, log)
                res.details.append("EAMS" if res.eams else "EAMS-失败")
                log("✅ EAMS 会话已更新" if res.eams else "✗ EAMS 换票失败")
            except Exception as e:  # noqa: BLE001
                res.details.append(f"EAMS-异常:{e}")
                log(f"✗ EAMS 换票异常（{e}）")

        if refresh_young:
            try:
                res.young = await _refresh_young_http(cas, log, creds[0])
                res.details.append("young" if res.young else "young-失败")
                log("✅ young token 已更新" if res.young else "✗ young 换票失败")
            except Exception as e:  # noqa: BLE001
                res.details.append(f"young-异常:{e}")
                log(f"✗ young 换票异常（{e}）")

        res.ok = (not refresh_eams or res.eams) and (not refresh_young or res.young)
        return res
    finally:
        try:
            await cas.__aexit__(None, None, None)
        except Exception:
            pass
