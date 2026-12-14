"""网络通（zczx）出校访问协议：兑换登录态、读取预约页、单次提交并回读。

页面结构来自现网实测：表单 id 为 out-school-form，提交字段为 _token、
account_status（1 用户中止 / 2 一直开通 / 3 预约中止）、scope（2 国内 / 3 国际）
和 end_date（YYYYMMDD）。
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE_URL = "https://zczx.ustc.edu.cn"
CAS_SERVICE = BASE_URL + "/caslogin"
CAMPUS_TZ = dt.timezone(dt.timedelta(hours=8))
PAGE_PATH = "/account/{account_id}/out_school"
ACCOUNTS_PATH = "/accounts"

STATUS_LABELS = {"1": "用户中止", "2": "一直开通", "3": "预约中止"}
SCOPE_LABELS = {"2": "国内", "3": "国际"}

_MAX_HOPS = 5
_ACCOUNT_ID = re.compile(r"/account/(\d+)/")
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


class NetError(RuntimeError):
    """网络通操作失败；消息可直接展示给用户。"""


@dataclass(frozen=True)
class NetState:
    """预约页当前的账户状态。"""

    account_id: str
    status: str
    scope: str
    end_date: dt.date | None

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, f"未知({self.status})")

    @property
    def scope_label(self) -> str:
        return SCOPE_LABELS.get(self.scope, f"未知({self.scope})")

    @property
    def is_scheduled_stop(self) -> bool:
        return self.status == "3"

    def describe(self) -> str:
        until = f"{self.end_date:%Y-%m-%d}" if self.end_date else "无"
        return f"{self.status_label}（{self.scope_label}），预约日期 {until}"


def _login_form(text: str) -> bool:
    soup = BeautifulSoup(text, "html.parser")
    return soup.select_one('form[action*="cas/login"]') is not None


def _check(response: httpx.Response) -> None:
    if response.status_code in (401, 403) or _login_form(response.text):
        raise NetError("网络通登录态失效，请重试或检查 CAS 账号")
    if response.status_code >= 400:
        raise NetError(f"网络通返回 HTTP {response.status_code}")


def _login_url(url: str) -> bool:
    """CAS 登录地址（会话失效时服务端会把人踢到这里）。"""
    parsed = httpx.URL(url)
    return (parsed.host in ("id.ustc.edu.cn", "passport.ustc.edu.cn")
            or parsed.path.startswith("/cas/login"))


def _same_site(url: str) -> bool:
    parsed = httpx.URL(url)
    return (parsed.scheme == "https" and parsed.host == "zczx.ustc.edu.cn"
            and parsed.port is None and not parsed.userinfo)


async def _redeem(client: httpx.AsyncClient, ticket: str) -> str:
    """用 CAS ticket 兑换会话，只跟随同源 HTTPS 跳转。返回落地页 HTML。"""
    url = CAS_SERVICE
    params: dict[str, str] | None = {"ticket": ticket}
    for _ in range(_MAX_HOPS + 1):
        try:
            response = await client.get(url, params=params)
        except httpx.HTTPError as exc:
            raise NetError("访问网络通失败，请检查网络") from exc
        params = None
        if not response.is_redirect:
            _check(response)
            return response.text
        target = urljoin(str(response.url), response.headers["location"])
        if not _same_site(target):
            raise NetError("登录跳转离开了校园站点，已中止")
        url = target
    raise NetError("登录跳转次数过多")


def _detect_account_id(landing: str) -> str | None:
    match = _ACCOUNT_ID.search(landing)
    return match.group(1) if match else None


async def _detect_account_id_from_accounts(client: httpx.AsyncClient) -> str | None:
    """首页通常只有 /accounts 链接，账户 ID 在账户列表页里。"""
    try:
        response = await client.get(BASE_URL + ACCOUNTS_PATH)
    except httpx.HTTPError:
        return None
    _check(response)
    return _detect_account_id(response.text)


def _single(form, selector: str) -> str:
    nodes = form.select(selector)
    if len(nodes) != 1:
        raise NetError("预约页结构已变化，未找到唯一字段：" + selector)
    value = nodes[0].get("value")
    if value is None:
        raise NetError("预约页字段没有取值：" + selector)
    return value


def _parse(html: str, account_id: str, page_url: str) -> tuple[str, NetState]:
    soup = BeautifulSoup(html, "html.parser")
    forms = soup.select("form#out-school-form")
    if len(forms) != 1:
        raise NetError("预约页结构已变化，未找到预约表单")
    form = forms[0]
    action = (form.get("action") or "").strip()
    if (form.get("method") or "").lower() != "post" or not action \
            or urljoin(page_url, action) != page_url:
        raise NetError("预约表单的提交地址与页面不一致")

    token = _single(form, 'input[name="_token"]').strip()
    if not token:
        raise NetError("预约表单缺少 CSRF 令牌")

    statuses = [item for item in form.select('select[name="account_status"] option')
                if item.has_attr("selected")]
    scopes = [item for item in form.select('input[type="radio"][name="scope"]')
              if item.has_attr("checked")]
    if len(statuses) != 1 or len(scopes) != 1:
        raise NetError("预约表单的开通状态或范围不唯一")

    raw_date = _single(form, 'input[name="end_date"]').strip()
    end_date = None
    if raw_date:
        try:
            end_date = dt.datetime.strptime(raw_date, "%Y%m%d").date()
        except ValueError as exc:
            raise NetError("预约页的预约日期无法解析") from exc

    state = NetState(
        account_id=account_id,
        status=str(statuses[0].get("value")),
        scope=str(scopes[0].get("value")),
        end_date=end_date,
    )
    return token, state


class Session:
    """一次网络通会话；持有自己的 HTTP 客户端和 cookie。"""

    def __init__(self, client: httpx.AsyncClient, account_id: str) -> None:
        self._client = client
        self.account_id = account_id

    @classmethod
    async def open(cls, auth, account_id: str | None = None, *,
                   transport: httpx.AsyncBaseTransport | None = None) -> "Session":
        ticket = await auth.get_cas_ticket(CAS_SERVICE)
        client = httpx.AsyncClient(timeout=15, follow_redirects=False, transport=transport,
                                   headers={"User-Agent": _USER_AGENT})
        try:
            landing = await _redeem(client, ticket)
        except BaseException:
            await client.aclose()
            raise
        account = (account_id or "").strip() or _detect_account_id(landing)
        if not account:
            account = await _detect_account_id_from_accounts(client)
        if not account or not account.isdigit():
            await client.aclose()
            raise NetError("未找到网络通账户 ID，请确认该账号已开通出校访问")
        return cls(client, account)

    async def __aenter__(self) -> "Session":
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.aclose()

    @property
    def page_url(self) -> str:
        return BASE_URL + PAGE_PATH.format(account_id=self.account_id)

    async def read(self) -> tuple[str, NetState]:
        """读取预约页；返回（CSRF 令牌，当前状态）。只读。"""
        try:
            response = await self._client.get(self.page_url)
        except httpx.HTTPError as exc:
            raise NetError("读取网络通预约页失败，请检查网络") from exc
        _check(response)
        return _parse(response.text, self.account_id, self.page_url)

    async def apply(self, *, end_date: dt.date, scope: str = "2",
                    status: str = "3") -> NetState:
        """提交一次预约并回读确认；结果不明时抛 NetError，不重试。"""
        token, _ = await self.read()
        payload = {
            "_token": token,
            "account_status": status,
            "scope": scope,
            "end_date": end_date.strftime("%Y%m%d"),
        }
        try:
            response = await self._client.post(self.page_url, data=payload,
                                               headers={"Referer": self.page_url})
        except httpx.HTTPError as exc:
            raise NetError("提交结果未知（网络错误）；请到网络通页面核对，不要重复提交") from exc

        location = response.headers.get("location", "").strip()
        target = urljoin(self.page_url, location) if location else ""
        if response.status_code in (302, 303) and target:
            # 站点常见的落地页是首页或 /accounts，只要还在校内就不算异常；
            # 真正的成功与否由下面的回读判定。
            if _login_url(target):
                raise NetError("提交时登录态已失效；请检查账号后重新 /net start，不要重复提交")
            if not _same_site(target):
                raise NetError("提交后跳转到校外地址，结果未知；请到网络通页面核对")
        elif response.status_code != 200:
            raise NetError(
                f"提交响应异常（HTTP {response.status_code}）；"
                "请到网络通页面核对，不要重复提交")

        try:
            _, state = await self.read()
        except NetError as exc:
            raise NetError("提交后无法确认结果；请到网络通页面核对，不要重复提交") from exc
        if (state.status != status or state.scope != scope
                or (status == "3" and state.end_date != end_date)):
            raise NetError("提交后回读与目标不一致；请到网络通页面核对，不要重复提交")
        return state
