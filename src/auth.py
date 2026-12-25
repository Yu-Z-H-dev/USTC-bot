"""统一认证服务。

全部认证均通过官方 pyustc 完成：
  - CAS：账密登录 login_by_pwd + SOURCEID_TGC 票据缓存（约 1 天有效，命中跳过
    登录页；仅在 TGC 失效时才重新账密登录，登录成功写回新票据）；
  - EAMS：CAS 会话 → EAMSClient.create 内联换票（5 分钟 TTL 缓存复用）；
  - 二课：young access_token 文件缓存复用，过期后重换写回；
  - 场馆 sport：cas.get_ticket 现取现用。


用法：
    auth = AuthService(username, password)
    async with await auth.create_eams() as eams: ...
    ys = await auth.create_youth_service()
    ticket = await auth.get_cas_ticket("https://sport.ustc.edu.cn/mp/cas")
"""

from __future__ import annotations

import asyncio
import json

import httpx
import time
from pathlib import Path
from typing import Optional

from src.pyustc_compat import apply_pyustc_compat

apply_pyustc_compat()  # 幂等：保证 pyustc 适配垫片已生效

from pyustc import CASClient, EAMSClient, YouthService  # noqa: E402

from src.utils.logger import get_logger  # noqa: E402

logger = get_logger("auth")

# EAMS 会话缓存 TTL（秒）：高频调用（空位监控 1s）复用同一连接
EAMS_CACHE_TTL = 300  # 5 分钟
# 官方 EAMSClient 会为每条连接各取一次性 CAS ticket。默认单连接更稳，
# 避免校园网/网关超时和并发消费 ticket；业务复用同一缓存，不影响正常查询。
EAMS_CLIENT_COUNT = 1

# CAS 会话内存缓存 TTL（秒）：CAS 会话约 8 小时过期，提前重建
CAS_CACHE_TTL = 7 * 3600  # 7 小时

# SOURCEID_TGC 票据缓存（主账号）：命中可跳过登录页，约 1 天存活
_TGC_DIR = Path(__file__).resolve().parent.parent / "config" / "cas_tokens"
_TGC_FILE = _TGC_DIR / "master.json"


def _tgc_owner_path() -> Path:
    """TGC 归属文件：记录当前 master.json 属于哪个学号。

    默认账号变更后，不能把旧账号的 TGC 当成新账号的。
    用 _TGC_FILE 派生而不是写死 master.owner，测试替换 _TGC_FILE 时也能跟着走。
    """
    return _TGC_FILE.with_suffix(".owner")

YOUNG_TOKEN_FILE = (
    Path(__file__).resolve().parent.parent
    / "config" / "secondclass" / "young_token.json"
)
# young token 文件超过该时长（小时）视为可能过期，使用时重换
YOUNG_MAX_AGE_HOURS = 20


def _cas_rejected(exc: BaseException) -> bool:
    """CAS 侧拒绝了当前会话 —— 说明缓存的 TGC 已失效，必须丢票重登。

    和"网络抖了"要分开：网络错误重试一次就好，票还可能是好的；
    而这几条是 CAS 明确不给票据，只有换掉 TGC 才有救。
    """
    msg = str(exc)
    return (
        "Failed to get ticket" in msg
        or "Failed to login with the token" in msg
        or "Failed to get login parameters" in msg
    )


def _eams_dead_signature(exc: BaseException) -> bool:
    """EAMS 建连/会话失效特征；瞬态 HTTP 故障也允许重建 CAS 后重试一次。

    2026-11-08 补入 "Failed to get ticket"：CAS 的 TGC 过期后，
    `cas_client.get_ticket()` 只拿到 200 登录页而非 302+ticket，抛
    RuntimeError("Failed to get ticket")。这条以前不在名单里，导致
    `_build_eams` 不重建 CAS 直接上抛（表现为 /get_grade 报"教务系统
    暂时不可用"），`_is_eams_dead` 也误判为健康（日志照样打
    "EAMS:健康"），问题完全不可见。
    """
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    msg = str(exc)
    return (
        "Failed to get course table" in msg
        or "Failed to get student id" in msg
        or _cas_rejected(exc)
    )


class _CachedEAMSClient:
    """EAMSClient 包装器，阻止 __aexit__ 关闭连接（由缓存管理生命周期）。"""

    def __init__(self, eams: EAMSClient):
        self._eams = eams

    async def __aenter__(self):
        return self._eams

    async def __aexit__(self, *args):
        pass  # 不关闭——由缓存管理生命周期
class AuthService:
    """统一认证服务。"""

    def __init__(self, username: str, password: str):
        # CASClient 会把空值回退到环境变量，容易把配置错误伪装成认证失败；
        # 在入口处拒绝空凭据，让启动和命令日志可直接定位配置问题。
        if not username or not password:
            raise ValueError("认证缺少 ustc.username 或 ustc.password")
        self._username = username
        self._password = password
        self._cas_client: Optional[CASClient] = None
        self._cas_built_at: float = 0.0
        self._cas_lock = asyncio.Lock()
        self._cached_eams: Optional[EAMSClient] = None
        self._cached_eams_expires: float = 0.0
        self._eams_build_lock = asyncio.Lock()
        self._progress_sender = None

    def set_progress_sender(self, sender) -> None:
        """注入进度推送回调（bot 在线时推飞书）。"""
        self._progress_sender = sender

    async def _notify_progress(self, msg: str) -> None:
        if self._progress_sender is not None:
            try:
                await self._progress_sender(msg)
            except Exception as e:
                logger.debug(f"进度推送失败: {e}")

    @property
    def username(self) -> str:
        return self._username

    @property
    def password(self) -> str:
        return self._password

    # ── CAS 登录（TGC 缓存 + 内存缓存） ────────────────

    async def _close_cas_async(self) -> None:
        if self._cas_client is not None:
            try:
                await self._cas_client.__aexit__(None, None, None)
            except Exception:
                pass
            self._cas_client = None

    def _tgc_is_owned_by_current_user(self) -> bool:
        """TGC 缓存是否属于当前账号；旧版本没有 owner 文件时按当前账号处理。"""
        owner_file = _tgc_owner_path()
        try:
            if owner_file.exists():
                owner = owner_file.read_text(encoding="utf-8").strip()
                return not owner or owner == self._username
        except OSError:
            return False
        return True

    def _write_tgc_owner(self) -> None:
        try:
            owner_file = _tgc_owner_path()
            owner_file.parent.mkdir(parents=True, exist_ok=True)
            owner_file.write_text(self._username, encoding="utf-8")
        except OSError as e:
            logger.debug("写入 TGC owner 失败: %s", e)

    async def _login_cas_by_tgc(self) -> bool:
        """尝试用缓存的 TGC 票据恢复 CAS 会话。返回是否成功。"""
        if not _TGC_FILE.exists():
            return False
        if not self._tgc_is_owned_by_current_user():
            logger.warning("CAS TGC 缓存与当前账号不匹配，跳过并改走账密登录")
            return False
        try:
            cas = CASClient.load_token(str(_TGC_FILE), fallback_to_pwd=False)
            await cas.__aenter__()
        except Exception as e:
            logger.debug("TGC 票据恢复失败，回退账密登录: %s", type(e).__name__)
            return False
        self._cas_client = cas
        self._cas_built_at = time.monotonic()
        # 旧版本缓存的 TGC 没有 owner 文件：这次成功恢复后补写，之后换默认账号就会校验。
        if not _tgc_owner_path().exists():
            self._write_tgc_owner()
        logger.info("CAS 会话已恢复（TGC 票据缓存）")
        return True

    async def _login_cas_by_pwd(self) -> CASClient:
        last_err: Optional[BaseException] = None
        for attempt in range(1, 4):
            try:
                cas = await CASClient.login_by_pwd(
                    self._username, self._password
                ).__aenter__()
            except Exception as e:  # noqa: BLE001
                last_err = e
                detail = str(e)
                if "Failed to get login parameters" in detail:
                    reason = "CAS 登录页参数不可用或被风控拦截"
                elif any(marker in detail.lower() for marker in ("login failed", "密码", "用户名")):
                    reason = "CAS 拒绝凭据"
                elif isinstance(e, (TimeoutError, OSError)) or "timeout" in detail.lower():
                    reason = "CAS 网络连接失败"
                else:
                    reason = f"{type(e).__name__}: {detail[:160]}"
                logger.warning(
                    "CAS 账密登录失败（第 %s/3 次）：%s",
                    attempt, reason,
                )
                if attempt < 3:
                    await asyncio.sleep(2.0 * attempt)
                continue
            try:
                _TGC_DIR.mkdir(parents=True, exist_ok=True)
                cas.save_token(str(_TGC_FILE))
                self._write_tgc_owner()
                logger.info("CAS TGC 票据已缓存")
            except Exception:
                _TGC_FILE.unlink(missing_ok=True)
                _tgc_owner_path().unlink(missing_ok=True)
            return cas
        assert last_err is not None
        raise RuntimeError(
            "CAS 账密登录失败（3 次重试均未成功）；"
            "请检查网络、账号密码，或稍后重试以避开 CAS 风控"
        ) from last_err

    async def _build_cas(self) -> CASClient:
        """构建 CAS 会话：TGC 票据优先，失效则账密登录并缓存新票据。"""
        if await self._login_cas_by_tgc():
            return self._cas_client
        cas = await self._login_cas_by_pwd()
        self._cas_client = cas
        self._cas_built_at = time.monotonic()
        logger.info("CAS 账密登录成功")
        return cas

    async def _ensure_cas(self, force: bool = False) -> CASClient:
        """获取 CAS 会话（内存缓存，TTL 内复用；force 强制重建）。"""
        async with self._cas_lock:
            if self._cas_client is not None and not force:
                if time.monotonic() - self._cas_built_at < CAS_CACHE_TTL:
                    return self._cas_client
            await self._close_cas_async()
            return await self._build_cas()


    # ── EAMS（教务系统 - 选课/成绩） ────────────────

    async def create_eams(self):
        """创建 EAMSClient 的 async 上下文管理器（5 分钟 TTL 缓存）。

        用法:
            async with await auth.create_eams() as eams:
                ...
        """
        async with self._eams_build_lock:
            if (
                self._cached_eams is not None
                and time.monotonic() < self._cached_eams_expires
            ):
                return _CachedEAMSClient(self._cached_eams)
            await self._build_eams()
            return _CachedEAMSClient(self._cached_eams)

    async def _make_eams(self, *, force_cas: bool) -> EAMSClient:
        cas = await self._ensure_cas(force=force_cas)
        eams = await EAMSClient.create(cas, client_count=EAMS_CLIENT_COUNT)
        await eams.__aenter__()
        return eams

    async def _build_eams(self) -> None:
        """关闭旧缓存并新建 EAMS 会话。

        构建失败（会话失效）→ 重建 CAS 后重试一次。
        注意：调用方应已持有 self._eams_build_lock。
        """
        await self._invalidate_cached_eams()
        try:
            eams = await self._make_eams(force_cas=False)
        except Exception as e:  # noqa: BLE001 - 只对明确的瞬态/会话错误重试
            if _eams_dead_signature(e):
                await self._notify_progress("🔄 EAMS 会话或网络链路异常，正在重建 CAS...")
                logger.warning("EAMS 会话创建失败（%s），重建 CAS 后重试...", e)
                # 关键：CAS 明确拒绝时，force_cas=True 仍会先试 _login_cas_by_tgc，
                # 而那一步只看 /cas/login 是否 302 —— TGC 可以"半死"（能过那一步、
                # 却换不到 service ticket）。不删票就会在同一个坏 TGC 上再失败一次。
                if _cas_rejected(e):
                    self._invalidate_tgc()
                eams = await self._make_eams(force_cas=True)
                await self._notify_progress("✅ EAMS 会话重建完成")
            else:
                raise
        self._cached_eams = eams
        self._cached_eams_expires = time.monotonic() + EAMS_CACHE_TTL

    def _invalidate_tgc(self) -> None:
        """删掉缓存的 TGC，强制下次走账密登录。"""
        try:
            _TGC_FILE.unlink(missing_ok=True)
            _tgc_owner_path().unlink(missing_ok=True)
            logger.info("已清除失效的 CAS TGC 缓存，改走账密登录")
        except OSError as e:
            logger.warning("清除 TGC 缓存失败: %s", e)

    async def _invalidate_cached_eams(self) -> None:
        """关闭并清空 EAMS 缓存。"""
        if self._cached_eams is not None:
            try:
                await self._cached_eams.__aexit__(None, None, None)
            except Exception:
                pass
        self._cached_eams = None
        self._cached_eams_expires = 0.0

    async def _refresh_eams_session(self) -> bool:
        """经统一守卫刷新 EAMS 会话。"""
        from src.session_guard import refresh_sessions_guarded

        try:
            return await refresh_sessions_guarded(
                only_eams=True,
                reason="EAMS 会话自动续命",
                progress=self._notify_progress,
            )
        except Exception as e:
            logger.error(f"自动刷新 EAMS 会话失败: {e}")
            return False

    async def _is_eams_dead(self) -> bool:
        """CAS 已启用时，根据是否可以成功建立新 EAMS 会话判断死。

        本实现用轻量客户端（client_count=1）做一次真实换票+验证：
        成功 → 会话正常返回 False；失败返回 True（探针失败误判为
        死会触发一次刷新（刷新即重建，成本可控）。
        """
        try:
            eams = await EAMSClient.create(
                await self._ensure_cas(), client_count=1
            )
            await eams.__aenter__()
            await eams.__aexit__(None, None, None)
        except RuntimeError as e:
            return _eams_dead_signature(e)
        except Exception as e:
            if _eams_dead_signature(e):
                return True
            return False
        return False


    async def run_eams(self, fn, *, retries: int = 1):
        """在 EAMS 会话上执行查询，查询期会话失效时自愈重试。

        :param fn: async callable，接收可用 EAMSClient，返回查询结果。
        :param retries: 会话失效后的重试次数（默认 1，即最多跑 2 次）。
        流程：取会话 → 跑 fn → 失败时探针判定是否会话死 →
            会话死 → 作废缓存 + 经统一守卫刷新 → 重建会话重跑 fn。
        非认证类错误（网络/数据）不触发刷新，直接上抛。
        """
        last_exc: Optional[BaseException] = None
        for attempt in range(retries + 1):
            async with self._eams_build_lock:
                if (
                    self._cached_eams is None
                    or time.monotonic() >= self._cached_eams_expires
                ):
                    await self._build_eams()
                eams = self._cached_eams
            try:
                return await fn(eams)
            except Exception as e:
                last_exc = e
                if attempt >= retries:
                    raise
                if not await self._is_eams_dead():
                    raise
                logger.warning("EAMS 查询期会话失效，刷新会话后重试...")
                refreshed = await self._refresh_eams_session()
                if not refreshed:
                    raise RuntimeError(
                        "EAMS 会话已过期且自动刷新失败，请稍后重试"
                    ) from e
                await self._invalidate_cached_eams()
        assert last_exc is not None
        raise last_exc

    # ── YouthService（第二课堂 - ContextVar 敏感） ────

    async def create_youth_service(self) -> YouthService:
        """创建 YouthService 实例。

        优先复用缓存的 young token（文件，YOUNG_MAX_AGE_HOURS 内）；
        缺失/过期则换新并写回。注意：YouthService 内部使用
        ContextVar，必须在同一个 async 上下文中使用和关闭。
        """
        token = self._load_young_token()
        if not token:
            token = await self._refresh_young_token()
        return await self._start_young(token)

    def _load_young_token(self) -> str:
        try:
            if YOUNG_TOKEN_FILE.exists():
                age = time.time() - YOUNG_TOKEN_FILE.stat().st_mtime
                if age < YOUNG_MAX_AGE_HOURS * 3600:
                    data = json.loads(YOUNG_TOKEN_FILE.read_text(encoding="utf-8"))
                    token = data.get("token", "")
                    owner = data.get("username", "")
                    if token and (not owner or owner == self._username):
                        return token
                    if token:
                        logger.warning("young token 与当前账号不匹配，改为重新换取")
        except Exception:
            pass
        return ""

    async def _refresh_young_token(self) -> str:
        """换新 young token 并写回文件。"""
        cas = await self._ensure_cas()
        ys = YouthService()
        await ys.__aenter__()
        try:
            await ys.login(cas)
            token = getattr(ys, "_access_token", "")
        finally:
            await ys.__aexit__(None, None, None)
        if not token:
            raise RuntimeError(
                "二课 young token 换取失败 | 检查账号密码与网络后重试"
            )
        YOUNG_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {"token": token, "username": self._username}
        YOUNG_TOKEN_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        logger.info("young token 已更新")
        return token

    async def _start_young(self, token: str) -> YouthService:
        ys = YouthService.login_by_token(token)
        await ys.__aenter__()
        return ys

    async def refresh_young(self) -> str:
        """强制换新 young token（供统一守卫调用）。"""
        return await self._refresh_young_token()

    # ── CAS Ticket（场馆 sport 等外部服务） ───

    async def get_cas_ticket(self, service_url: str) -> str:
        """为指定 service 签发 CAS ST ticket。

        缓存的 CAS 会话可能已在服务端空闲失效，此时 CAS 会把登录页当结果返回，
        pyustc 抛 "Failed to get ticket"。这里强制重建一次会话再重签；重建会
        先试 TGC 票据，TGC 也失效时回退账密登录。
        """
        cas = await self._ensure_cas()
        try:
            return await cas.get_ticket(service_url)
        except RuntimeError as exc:
            if "Failed to get ticket" not in str(exc):
                raise
            logger.warning("CAS 票据签发失败（会话可能已失效），强制重建后重试一次")
            cas = await self._ensure_cas(force=True)
            return await cas.get_ticket(service_url)

    async def get_cas_client(self):
        """返回当前 CAS 客户端（供守卫/刷新器等内部路径使用）。"""
        return await self._ensure_cas()

    # ── 资源清理 ──────────────────────────────────────

    async def close(self):
        """关闭 CAS 会话和缓存的 EAMS 会话。"""
        await self._invalidate_cached_eams()
        await self._close_cas_async()
        logger.info("AuthService 已关闭")
