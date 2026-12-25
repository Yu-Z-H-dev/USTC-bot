"""pyustc 兼容垫片 — 在运行时补掉官方 PyPI pyustc（含 1.1.1）的已知 bug。

背景：官方 PyPI 最新版 pyustc 1.1.1 存在两个已在上游 git 修复但未发布的 bug：
  1. YouthService.login：cas.get_ticket(...) 少了 await，二课 checkSsoLogin 的参数
     加密时把 coroutine 塞进 json.dumps → TypeError（二课登录整体不可用）；
  2. GradeManager.__init__ 被错误声明为 async def：EAMSClient.get_grade_manager()
     返回未初始化对象（_client_pool 属性缺失）→ 成绩查询 AttributeError。

另原版没有 fork 版的 YouthService.login_by_token，这里补一个等价极简实现。

幂等且按需：先探测已安装版本是否有缺陷，仅在存在缺陷时打补丁——
已修复版本（含本仓库 fork）自动跳过；上游发布新版后垫片自然失效。

在 src/main.py 启动初期调用一次；src.auth 导入时也会调用（幂等）。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Optional

from pyustc._url import generate_url

logger = logging.getLogger(__name__)

_APPLIED = {
    "young_login": False,
    "login_by_token": False,
    "grade_manager": False,
    "young_request": False,
    "young_status": False,
    "activity_guards": False,
    "young_timeout": False,
    "get_participated": False,
    "cas_timeout": False,
    "eams_timeout": False,
    "eams_student_id": False,
}


def _service_url() -> str:
    return generate_url("young", "/login/sc-wisdom-group-learning/")


def _patch_young_login() -> None:
    """covers 缺陷 1：YouthService.login 缺 await。

    修复版（fork / 上游 HEAD）的 login 体里含 "await client.get_ticket"，
    据此跳过；否则用「内联重试版」整体替换（直接以 URL 参数形式请求
    checkSsoLogin，规避原版 request() 附带 json body 的坑）。
    """
    import pyustc.young.service as svc

    if _APPLIED["young_login"]:
        return
    try:
        src = inspect.getsource(svc.YouthService.login)
    except OSError:
        src = ""
    if "await client.get_ticket" in src or "await cas.get_ticket" in src:
        _APPLIED["young_login"] = True
        return

    async def login_fixed(self, client):
        service_url = _service_url()
        last_err: Optional[BaseException] = None
        for attempt in range(1, 4):
            try:
                ticket = await client.get_ticket(service_url)
                import time as _time
                ts = int(_time.time() * 1000)
                enc = self._encrypt(
                    {"ticket": ticket, "service": service_url}, ts
                )
                res = await self._client.get(
                    "/login/wisdom-group-learning-bg/cas/client/checkSsoLogin",
                    params={"requestParams": enc, "_t": ts},
                )
                if "json" not in (res.headers.get("content-type") or ""):
                    raise ValueError(f"non-json response ({res.status_code})")
                data = res.json()
                if not data.get("success"):
                    raise RuntimeError(data.get("message", "登录失败"))
                self._access_token: str = data["result"]["token"]
                self._client.headers.update(
                    {"X-Access-Token": self._access_token}
                )
                return self
            except Exception as e:  # noqa: BLE001 - 概率性拦截，重试
                last_err = e
                if attempt < 3:
                    await asyncio.sleep(1.5 * attempt)
        assert last_err is not None
        raise last_err

    svc.YouthService.login = login_fixed
    _APPLIED["young_login"] = True
    logger.info("pyustc 垫片：已修补 YouthService.login（补 await + 容错重试）")


def _patch_login_by_token() -> None:
    """为没有 login_by_token 的原版补极简实现（二课缓存 token 复用）。"""
    import pyustc.young.service as svc

    if _APPLIED["login_by_token"]:
        return
    if hasattr(svc.YouthService, "login_by_token"):
        _APPLIED["login_by_token"] = True
        return

    @classmethod
    def _login_by_token(cls, token: str):
        service = cls()
        service._access_token = token
        service._client.headers.update({"X-Access-Token": token})
        return service

    svc.YouthService.login_by_token = _login_by_token
    _APPLIED["login_by_token"] = True
    logger.info("pyustc 垫片：已补充 YouthService.login_by_token")


def _patch_activity_guards() -> None:
    """给官方版缺失的活动字段守卫补齐（fork 已加的防御）。

    fork 在 hold_time / apply_time 读到字段缺失时返回 None，官方 1.1.1
    会直接 KeyError。这里用同名方法替换，带 None 守卫；幂等跳过已补版本。
    """
    import pyustc.young.second_class as sc
    from pyustc.young.filter import TimePeriod

    if _APPLIED["activity_guards"]:
        return

    def hold_time(self):
        if self.data.get("st") is None or self.data.get("et") is None:
            return None
        return TimePeriod(self.data["st"], self.data["et"])

    def apply_time(self):
        if self.data.get("applySt") is None or self.data.get("applyEt") is None:
            return None
        return TimePeriod(self.data["applySt"], self.data["applyEt"])

    # 用源码判别是否已带守卫（避免重复包裹 / 影响已修复版）
    try:
        current = sc.SecondClass.hold_time
        target = current.fget if isinstance(current, property) else current
        src = inspect.getsource(target)
    except (OSError, TypeError):
        src = ""
    if "self.data.get('st') is None" in src or 'self.data.get("st") is None' in src:
        _APPLIED["activity_guards"] = True
        return

    sc.SecondClass.hold_time = property(hold_time)
    sc.SecondClass.apply_time = property(apply_time)
    _APPLIED["activity_guards"] = True
    logger.info("pyustc 垫片：已补齐活动字段守卫 (hold_time/apply_time 返回 None)")


def _patch_young_status() -> None:
    """补上官方 PyPI 版缺少的 Status 枚举成员。

    上游 git 在 82c1807（#2）为 Status 引入 ABNORMAL(-3)/PUBLISHED(10)，
    但该提交未随 1.1.1 wheel 发布；二课模块（view.py 等）与数据里
    都会用到这两个状态，缺了会 AttributeError。
    用 Enum 后补成员技术补齐（对已修复版本幂等跳过）。
    """
    import pyustc.young.second_class as sc_mod

    if _APPLIED["young_status"]:
        return
    Status = sc_mod.Status
    missing = {
        "ABNORMAL": (-3, "异常结项"),
        "PUBLISHED": (10, "发布"),
    }
    for name, value in missing.items():
        if hasattr(Status, name):
            continue
        member = object.__new__(Status)
        object.__setattr__(member, "_name_", name)
        object.__setattr__(member, "_value_", value)
        setattr(Status, name, member)
        Status._value2member_map_[value] = member
        Status._member_map_[name] = member
        if name not in Status._member_names_:
            Status._member_names_.append(name)
        logger.info("pyustc 垫片：补 Status.%s = %s", name, value)
    _APPLIED["young_status"] = True


def _patch_young_request() -> None:
    """校园外交互路径修正：请求 URL 补上 /login/wisdom-group-learning-bg 前缀。

    原版 request() 用 urljoin('/login/wisdom-group-learning-bg', '/mobile/...')
    时，第二个参数以 / 开头会把前缀整体丢弃，落到
    https://young.ustc.edu.cn/mobile/...；校外网该路径被 VPN 拦截页接管
    （返回 HTML，JSONDecodeError）。补上前缀请求青年平台网关路径即可。
    """
    import pyustc.young.service as svc

    if _APPLIED["young_request"]:
        return

    async def request_fixed(
        self, url: str, method: str, *, params=None, json=None, need_token: bool = True
    ):
        import time as _time
        from urllib.parse import urlparse

        if need_token and not hasattr(self, "_access_token"):
            raise RuntimeError("Not logged in")

        is_absolute = urlparse(url).scheme in ("http", "https")
        if not is_absolute and "wisdom-group-learning-bg" not in url.lstrip("/"):
            url = "/login/wisdom-group-learning-bg/" + url.lstrip("/")

        timestamp = int(_time.time() * 1000)
        return (
            await self._client.request(
                method,
                url,
                params={
                    "requestParams": self._encrypt(params or {}, timestamp),
                    "_t": timestamp,
                },
                json={"requestParams": self._encrypt(json or {}, timestamp)},
            )
        ).json()

    svc.YouthService.request = request_fixed
    _APPLIED["young_request"] = True
    logger.info("pyustc 垫片：已修正 YouthService.request 的网关路径")


def _patch_young_timeout() -> None:
    """给官方版 YouthService 的 httpx 客户端补上显式超时。

    官方 1.1.1 的 YouthService.__init__ 用
    ``AsyncClient(base_url=..., follow_redirects=True)`` 不设 timeout，
    httpx 默认 read=5.0s。young 部分接口（如 scParticipateItem/list，
    即 SecondClass.get_participated 用的已报名列表）高峰期响应 5~8s，
    会被默认超时掐断 → ReadTimeout（str(e) 为空串，日志表现为
    「获取已报名活动失败: 」后面什么也没有）→ enrolled 快照整表清空、
    /sc_info 无数据显示。补成 connect=10s / read=30s。
    """
    import httpx
    import pyustc.young.service as svc

    if _APPLIED["young_timeout"]:
        return

    orig_init = svc.YouthService.__init__

    def init_fixed(self, retry: int = 3):
        orig_init(self, retry)
        # 不带超时的默认客户端统一换成放宽版（幂等：已设过也一样覆盖）
        self._client.timeout = httpx.Timeout(30.0, connect=10.0)

    svc.YouthService.__init__ = init_fixed
    _APPLIED["young_timeout"] = True
    logger.info("pyustc 垫片：已为 YouthService 客户端设置超时 connect=10s/read=30s")


def _patch_get_participated() -> None:
    """get_participated: del applyNum -> pop, avoid KeyError on cached singleton data.

    Official 1.1.1 does del sc.data[...]; when the id-singleton-cached
    instance's data was restored from a DB row (no applyNum key), del raises
    KeyError and the enrolled snapshot is emptied. pop tolerates missing key.
    """
    import pyustc.young.second_class as sc_mod

    if _APPLIED["get_participated"]:
        return
    original = sc_mod.SecondClass.get_participated
    try:
        src = inspect.getsource(original.__func__)
    except (OSError, TypeError):
        src = ""
    if "del sc.data" not in src:
        _APPLIED["get_participated"] = True
        return

    async def get_participated_fixed(
        cls, name_or_filter=None, max: int = -1, size: int = 20,
    ):
        if not max:
            return
        async for sc in cls._fetch(
            cls._get_filter(name_or_filter), "/item/scParticipateItem/list", size
        ):
            sc.data.pop("applyNum", None)
            yield sc
            max -= 1
            if not max:
                break

    sc_mod.SecondClass.get_participated = classmethod(get_participated_fixed)
    _APPLIED["get_participated"] = True
    logger.info("pyustc 垫片：已修补 SecondClass.get_participated（del→pop 防 KeyError）")


def _patch_grade_manager() -> None:
    """covers 缺陷 2：get_grade_manager 返回 async __init__ 的未初始化实例。

    已修复版的 GradeManager.__init__ 是普通 def——若正常构造不返回
    coroutine 则无需处理。仅在返回 coroutine 时用 __new__ + 直接注入
    _client_pool（与上游最终修复等价，因为 origin async __init__ 只做
    状态初始化、无副作用）。
    """
    import pyustc.eams.client as ec
    from pyustc.eams import _grade

    if _APPLIED["grade_manager"]:
        return

    orig = ec.EAMSClient.get_grade_manager
    try:
        src = inspect.getsource(orig)
    except OSError:
        src = ""
    # 已处理过（我们打补丁的标记）或拿不到源码时保守跳过
    if "pyustc_compat" in src:
        _APPLIED["grade_manager"] = True
        return

    def fixed(self):
        # async __init__ 无法被同步调用构造（TypeError: __init__() should
        # return None），用 inspect 判定后走 __new__ 手动初始化；已修复版
        # 直接正常构造。
        if inspect.iscoroutinefunction(_grade.GradeManager.__init__):
            gm = _grade.GradeManager.__new__(_grade.GradeManager)
            gm._client_pool = self._client_pool
            return gm
        return _grade.GradeManager(self._client_pool)

    ec.EAMSClient.get_grade_manager = fixed
    _APPLIED["grade_manager"] = True
    logger.info("pyustc 垫片：已修补 EAMSClient.get_grade_manager")


def _patch_cas_timeout() -> None:
    """给 CASClient 的 httpx 客户端补上显式超时。

    官方 1.2.1 的 CASClient.__init__ 用 ``AsyncClient(base_url=...)``
    不设 timeout，httpx 默认 5.0s。CAS 登录链路（含多次跳转、AES 加密
    请求）高峰期可能超过 5s，导致登录误判失败。放宽为 connect=10s/read=30s。
    """
    import httpx
    import pyustc.cas.client as cas_mod

    if _APPLIED["cas_timeout"]:
        return

    orig_init = cas_mod.CASClient.__init__
    try:
        src = inspect.getsource(orig_init)
    except OSError:
        src = ""
    if "timeout" in src:
        _APPLIED["cas_timeout"] = True
        return

    def init_fixed(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._client.timeout = httpx.Timeout(30.0, connect=10.0)

    cas_mod.CASClient.__init__ = init_fixed
    _APPLIED["cas_timeout"] = True
    logger.info("pyustc 垫片：已为 CASClient 设置超时 connect=10s/read=30s")


def _patch_eams_timeout() -> None:
    """给 EAMSClient 的 httpx 客户端补上显式超时。

    官方 1.2.1 的 EAMSClient.create / create_from_cookies 创建 AsyncClient
    时不设 timeout，httpx 默认 5.0s。EAMS SSO 登录链路（约 13 跳）和
    成绩/选课查询高峰期可能超过 5s。在 __init__ 中统一为所有客户端
    设置 connect=10s/read=30s（登录在 __init__ 之前完成，但后续查询
    和 __aenter__ 的 course-table 请求均受益）。
    """
    import httpx
    import pyustc.eams.client as eams_mod

    if _APPLIED["eams_timeout"]:
        return

    orig_init = eams_mod.EAMSClient.__init__
    try:
        src = inspect.getsource(orig_init)
    except OSError:
        src = ""
    if "timeout" in src:
        _APPLIED["eams_timeout"] = True
        return

    _eams_timeout = httpx.Timeout(30.0, connect=10.0)

    def init_fixed(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        for c in getattr(self, "_clients", []):
            c.timeout = _eams_timeout

    eams_mod.EAMSClient.__init__ = init_fixed
    _APPLIED["eams_timeout"] = True
    logger.info("pyustc 垫片：已为 EAMSClient 设置超时 connect=10s/read=30s")


def _patch_eams_student_id() -> None:
    """兼容 EAMS 改版：/for-std/course-table 不再 302 到 /info/<studentId>。

    官方 1.2.1 的 EAMSClient.__aenter__ 从最终 URL 路径末段取 student id；
    2026-12 后该请求直接 200 停在 /for-std/course-table，页面里才带
    ``var studentId = <id>;`` / ``currentURI = '/for-std/course-table/info/<id>'``，
    原逻辑抛 "Failed to get student id"。这里在 URL 不是数字时回退到页面内解析，
    其余（校区/学期 option 解析）与上游保持一致。
    """
    import re

    import pyustc.eams.client as eams_mod

    if _APPLIED["eams_student_id"]:
        return

    try:
        src = inspect.getsource(eams_mod.EAMSClient.__aenter__)
    except OSError:
        src = ""
    if "studentId" in src:
        # 上游已自行修复（URL 之外也解析页面）时跳过
        _APPLIED["eams_student_id"] = True
        return

    async def aenter_fixed(self):
        results = await asyncio.gather(
            *(c.get("/for-std/course-table") for c in self._clients)
        )
        if not all(res.is_success for res in results):
            raise RuntimeError("Failed to get course table")

        student_id = results[0].url.path.split("/")[-1]
        if not student_id.isdigit():
            text = results[0].text
            m = re.search(r"var\s+studentId\s*=\s*(\d+)", text) or re.search(
                r"/for-std/course-table/info/(\d+)", text
            )
            student_id = m.group(1) if m else ""
        if not student_id.isdigit():
            raise RuntimeError("Failed to get student id")
        self._student_id = int(student_id)

        matches = re.finditer(
            r'<option([^>]*)value="(\d+)"[^>]*>(.+?)</option>', results[0].text
        )
        for match in matches:
            full_attr = match.group(1)
            value = int(match.group(2))
            semester = eams_mod.Semester.from_text(match.group(3))
            self._semesters[semester] = value
            if "selected" in full_attr:
                self._current_semester = value

        return self

    eams_mod.EAMSClient.__aenter__ = aenter_fixed
    _APPLIED["eams_student_id"] = True
    logger.info("pyustc 垫片：已修补 EAMSClient.__aenter__（student id 回退页面解析）")


def apply_pyustc_compat() -> None:
    """一次性应用全部垫片（幂等，可安全多次调用）。"""
    patches = (
        _patch_young_login,
        _patch_login_by_token,
        _patch_young_request,
        _patch_young_status,
        _patch_activity_guards,
        _patch_get_participated,
        _patch_grade_manager,
        _patch_young_timeout,
        _patch_cas_timeout,
        _patch_eams_timeout,
        _patch_eams_student_id,
    )
    for patch in patches:
        try:
            patch()
        except Exception as e:  # noqa: BLE001 - 单个垫片失败不阻断其余适配
            logger.warning("pyustc 垫片 %s 应用失败: %s", patch.__name__, e)


def compat_status() -> str:
    """返回垫片生效状态（诊断用）。"""
    return " | ".join(f"{k}={v}" for k, v in _APPLIED.items())


# 引入本模块即自动应用垫片（幂等），保证任何直接 import
# pyustc.young.second_class 之前的代码路径都已适配。
apply_pyustc_compat()
