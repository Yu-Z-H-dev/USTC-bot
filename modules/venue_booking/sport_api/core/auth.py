"""
认证模块
========
CAS 登录 / Token 管理
"""
import asyncio

from .client import USTCSportClient


def _cas_ticket(username: str, password: str) -> str:
    """CAS 账密登录并签发 sport 的 ST ticket（一次性的）。"""
    import pyustc

    async def _get():
        async with pyustc.CASClient.login_by_pwd(username, password) as cli:
            return await cli.get_ticket("https://sport.ustc.edu.cn/mp/cas")

    return asyncio.run(_get())


def _parse_cas(payload: dict) -> tuple[dict, dict, dict, str, str]:
    """返回 (data, cas_info, cas_player, open_id, token)。"""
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


def cas_login(username: str, password: str) -> USTCSportClient:
    """CAS 统一认证登录，自动获取 token 和 open_id。

    2026-12 站点改版后 /login/cas 只返回 cas_info.bind_token 和
    cas_player.open_id，不再直接发 token。必须再换一张 ticket、
    重新 /login/cas，然后 /login/join 带上 bind_token 才发 token。
    """
    print("[1/4] CAS 登录...")
    tmp = USTCSportClient()

    t1 = _cas_ticket(username, password)
    _, ci1, cp1, oid, token = _parse_cas(tmp.login_cas(t1))
    print(f"       用户: {cp1.get('nickname', '?')}")
    if token:
        print("[4/4] [OK] 已获取 token")
        return USTCSportClient(token, oid)
    if not oid:
        raise RuntimeError("sport /login/cas 没有返回 open_id")

    # 第二张 ticket：绑定上下文需要在 open_id 下重新换一次
    print("[2/4] 重新换取 ticket...")
    tmp.open_id = oid
    t2 = _cas_ticket(username, password)
    _, ci2, cp2, oid2, token = _parse_cas(tmp.login_cas(t2))
    if token:
        print("[4/4] [OK] 已获取 token")
        return USTCSportClient(token, oid2 or oid)
    if _identity(ci1) != ("", "") and _identity(ci2) != ("", "") and _identity(ci1) != _identity(ci2):
        raise RuntimeError("sport CAS 身份校验失败：两次登录不是同一账号")

    bind_token = ci2.get("bind_token") or ci1.get("bind_token") or ""
    profile = {
        "avatar": cp2.get("avatar", ""),
        "mobile": cp2.get("mobile", ""),
        "email": ci2.get("email", cp2.get("email", "")),
    }
    print("[3/4] 补全用户信息 (/login/join)...")
    jr = tmp.login_join(ci2, profile, cp2, bind_token)
    if jr.get("code") not in (0, "0"):
        raise RuntimeError(
            f"sport /login/join 失败: code={jr.get('code')} "
            f"msg={jr.get('message', '')}"
        )
    jd = jr.get("data") if isinstance(jr.get("data"), dict) else jr
    token = jd.get("token") or ""
    if not token:
        raise RuntimeError("sport /login/join 没有返回 token")

    print("[4/4] [OK] 已获取 token")
    return USTCSportClient(token, jd.get("open_id") or oid2 or oid)


# 动态绑定 CAS 登录相关方法（避免循环 import）
USTCSportClient.login_cas = lambda self, ticket, wl="", scene="": \
    self.post("/login/cas", {"ticket": ticket, "wl_code": wl, "scene": scene})
USTCSportClient.login_join = lambda self, ci, pi, cp, bind_token="": \
    self.post("/login/join", {
        "cas_info": ci,
        "player_info": pi,
        "cas_player": cp,
        # 2026-12 站点改版后 /login/cas 不再直接发 token，
        # /login/join 必须带回 cas_info.bind_token，否则 code=999。
        "bind_token": bind_token,
    })


def login_with_token(token: str, open_id: str) -> USTCSportClient:
    """使用已有的 Token 和 OpenID 登录"""
    return USTCSportClient(token, open_id)
