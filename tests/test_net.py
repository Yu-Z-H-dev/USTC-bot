"""网络通模块离线测试：缓冲判断、单次提交、回读失败不报成功。"""
import asyncio
import datetime as dt

import httpx
import pytest

from modules.net.client import CAS_SERVICE, NetError, NetState, Session
from modules.net.scheduler import next_run, parse_time
from modules.net.policy import NetPolicy
from modules.net.service import NetService

BASE = "https://zczx.ustc.edu.cn"
PATH = "/account/144065/out_school"
TOKEN = "csrf-token"


def form(status="3", scope="2", date="20261202", token=TOKEN,
         action=PATH, method="POST", radios=None):
    options = "".join(
        f'<option value="{value}"{" selected" if value == status else ""}>{label}</option>'
        for value, label in (("1", "用户中止"), ("2", "一直开通"), ("3", "预约中止"))
    )
    if status not in ("1", "2", "3"):
        options += f'<option value="{status}" selected>{status}</option>'
    if radios is None:
        radios = "".join(
            f'<input type="radio" name="scope" value="{value}"'
            f'{" checked" if value == scope else ""}>'
            for value in ("2", "3")
        )
    hidden = f'<input type="hidden" name="_token" value="{token}">' if token else ""
    return (
        f'<form id="out-school-form" action="{action}" method="{method}">{hidden}'
        f'<select name="account_status">{options}</select>{radios}'
        f'<input type="text" name="end_date" value="{date}"></form>'
    )


def response(html, code=200):
    return httpx.Response(code, text=html,
                          headers={"Content-Type": "text/html; charset=utf-8"})


class Site:
    def __init__(self, *, current=None, after=None, login_to="/", write_error=None,
                 post_to=None, post_status=200):
        self.current = form() if current is None else current
        self.after = form() if after is None else after
        self.login_to = login_to
        self.write_error = write_error
        self.post_to = post_to
        self.post_status = post_status
        self.writes = []

    def __call__(self, request):
        if str(request.url) == CAS_SERVICE + "?ticket=ST-1":
            return httpx.Response(302, headers={"Location": self.login_to})
        if request.url.path == "/" and request.method == "GET":
            return response(form())
        if request.url.path == PATH:
            if request.method == "GET":
                return response(self.current if not self.writes else self.after)
            self.writes.append(dict(httpx.QueryParams(request.content.decode())))
            if self.write_error is not None:
                raise self.write_error
            if self.post_to is not None:
                return httpx.Response(self.post_status, headers={"Location": self.post_to})
            return response(self.after)
        return response("missing", 404)


def session_for(site):
    client = httpx.AsyncClient(transport=httpx.MockTransport(site),
                               follow_redirects=False)
    return Session(client, "144065")


class FakeAuth:
    def __init__(self, ticket="ST-1"):
        self.ticket = ticket

    async def get_cas_ticket(self, service):
        assert service == CAS_SERVICE
        return self.ticket


class FakeSession:
    def __init__(self, state, *, applied=None, error=None):
        self.state = state
        self.applied = []
        self.result = applied or state
        self.error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def read(self):
        return TOKEN, self.state

    async def apply(self, *, end_date, scope="2", status="3"):
        self.applied.append((end_date, scope, status))
        if self.error is not None:
            raise self.error
        return self.result


def opener_for(session):
    async def opener(auth, account_id):
        return session
    return opener


def state(status="3", scope="2", end=None):
    return NetState(account_id="144065", status=status, scope=scope, end_date=end)


def test_read_parses_production_form_shape():
    site = Site(current=form(date="20261202"))

    async def run():
        async with session_for(site) as session:
            return await session.read()

    token, current = asyncio.run(run())
    assert token == TOKEN
    assert current.status == "3" and current.scope == "2"
    assert current.end_date == dt.date(2026, 12, 2)
    assert current.is_scheduled_stop
    assert "预约中止" in current.describe()


def test_apply_posts_once_and_confirms():
    site = Site(current=form(status="1"), after=form(status="3", date="20261202"))

    async def run():
        async with session_for(site) as session:
            return await session.apply(end_date=dt.date(2026, 12, 2))

    confirmed = asyncio.run(run())
    assert confirmed.end_date == dt.date(2026, 12, 2)
    assert site.writes == [{"_token": TOKEN, "account_status": "3",
                            "scope": "2", "end_date": "20261202"}]


def test_same_site_redirect_is_not_an_error():
    """提交后 302 到首页属于正常落地，成功与否以回读为准。"""
    site = Site(current=form(status="1"), after=form(status="3", date="20261202"),
                post_to="/", post_status=302)

    async def run():
        async with session_for(site) as session:
            return await session.apply(end_date=dt.date(2026, 12, 2))

    confirmed = asyncio.run(run())
    assert confirmed.end_date == dt.date(2026, 12, 2)
    assert len(site.writes) == 1


def test_login_redirect_on_write_is_reported_as_expired_session():
    site = Site(current=form(status="1"),
                post_to="https://id.ustc.edu.cn/cas/login?service=x", post_status=302)

    async def run():
        async with session_for(site) as session:
            await session.apply(end_date=dt.date(2026, 12, 2))

    with pytest.raises(NetError, match="登录态"):
        asyncio.run(run())
    assert len(site.writes) == 1


def test_unconfirmed_write_raises_instead_of_reporting_success():
    site = Site(current=form(status="1"), after=form(status="1"))

    async def run():
        async with session_for(site) as session:
            await session.apply(end_date=dt.date(2026, 12, 2))

    with pytest.raises(NetError, match="回读"):
        asyncio.run(run())
    assert len(site.writes) == 1


def test_write_transport_error_is_not_retried():
    site = Site(current=form(status="1"),
                write_error=httpx.ReadTimeout("timeout"))

    async def run():
        async with session_for(site) as session:
            await session.apply(end_date=dt.date(2026, 12, 2))

    with pytest.raises(NetError, match="未知"):
        asyncio.run(run())
    assert len(site.writes) == 1


def test_login_redirect_leaving_the_site_is_refused():
    site = Site(login_to="https://evil.example/landing")

    async def run():
        return await Session.open(FakeAuth(), None,
                                  transport=httpx.MockTransport(site))

    with pytest.raises(NetError, match="离开"):
        asyncio.run(run())


def test_account_id_is_detected_from_the_landing_page():
    site = Site()
    site_login = lambda request: response('<a href="/account/144065/out_school">出校</a>')
    transport = httpx.MockTransport(
        lambda request: httpx.Response(302, headers={"Location": "/"})
        if "caslogin" in str(request.url) else site_login(request)
    )

    async def run():
        async with await Session.open(FakeAuth(), None, transport=transport) as session:
            return session.account_id

    assert asyncio.run(run()) == "144065"


DAY = dt.date(2026, 12, 2)


def test_policy_due_and_next_due():
    policy = NetPolicy(cycle_days=2, last_subscribed_on=dt.date(2026, 12, 2))
    assert policy.is_due(dt.date(2026, 12, 3)) is False
    assert policy.is_due(dt.date(2026, 12, 4)) is True
    assert policy.next_due(dt.date(2026, 12, 3)) == dt.date(2026, 12, 4)
    # 漏跑一天要补上：过期时下次就是今天
    assert policy.next_due(dt.date(2026, 12, 6)) == dt.date(2026, 12, 6)


def test_policy_round_trips_through_json(tmp_path):
    path = tmp_path / "policy.json"
    policy = NetPolicy(cycle_days=3, path=path, last_subscribed_on=DAY)
    policy.save()
    loaded = NetPolicy.load(path)
    assert loaded.cycle_days == 3
    assert loaded.last_subscribed_on == DAY
    assert "每 3 天订阅一次" in loaded.describe()
    assert "国内" in loaded.describe() and "预约中止" in loaded.describe()


def test_service_skips_on_off_day(tmp_path):
    policy = NetPolicy(cycle_days=2, last_subscribed_on=dt.date(2026, 12, 1))
    session = FakeSession(state(end=dt.date(2026, 12, 1)))
    service = NetService(None, policy=policy, state_file=tmp_path / "state.json",
                         opener=opener_for(session), clock=lambda: DAY)
    record = asyncio.run(service.run(force=False))
    assert record["action"] == "skipped"
    assert "策略未到期" in record["message"]
    assert session.applied == []


def test_service_subscribes_on_due_day_and_marks(tmp_path):
    policy = NetPolicy(cycle_days=2, last_subscribed_on=dt.date(2026, 11, 30))
    session = FakeSession(state(end=dt.date(2026, 11, 30)),
                          applied=state(end=DAY))
    service = NetService(None, policy=policy, state_file=tmp_path / "state.json",
                         opener=opener_for(session), clock=lambda: DAY)
    record = asyncio.run(service.run(force=False))
    assert record["action"] == "subscribed"
    assert policy.last_subscribed_on == DAY
    assert session.applied and session.applied[0][1:] == ("2", "3")


def test_other_status_is_never_changed_automatically(tmp_path):
    for status in ("1", "2"):
        policy = NetPolicy(cycle_days=2, last_subscribed_on=dt.date(2026, 1, 1))
        session = FakeSession(state(status=status, end=dt.date(2026, 1, 1)))
        service = NetService(None, policy=policy, state_file=tmp_path / "state.json",
                             opener=opener_for(session), clock=lambda: DAY)
        record = asyncio.run(service.run(force=False))
        assert record["action"] == "skipped"
        assert "不是预约中止" in record["message"]
        assert session.applied == []


def test_force_subscribes_for_today(tmp_path):
    policy = NetPolicy(cycle_days=2, last_subscribed_on=DAY)
    session = FakeSession(state(end=dt.date(2026, 11, 30)),
                          applied=state(end=DAY))
    service = NetService(None, policy=policy, state_file=tmp_path / "state.json",
                         opener=opener_for(session), clock=lambda: DAY)
    record = asyncio.run(service.run(force=True))
    assert record["action"] == "subscribed"
    assert session.applied and session.applied[0][1:] == ("2", "3")


def test_service_records_failure_without_retry(tmp_path):
    policy = NetPolicy(cycle_days=2)
    session = FakeSession(state(end=dt.date(2026, 11, 30)),
                          error=NetError("提交后回读与目标不一致"))
    service = NetService(None, policy=policy, state_file=tmp_path / "state.json",
                         opener=opener_for(session), clock=lambda: DAY)
    record = asyncio.run(service.run(force=True))
    assert record["action"] == "failed"
    assert record["consecutive_failures"] == 1
    assert service.load_last()["action"] == "failed"
    # 失败不推进策略，明天仍会到期重试
    assert policy.last_subscribed_on is None


def test_check_time_falls_back_to_midnight_five():
    assert parse_time("00:05") == (0, 5)
    assert parse_time("bad") == (0, 5)
    assert parse_time("25:00") == (0, 5)


def test_next_run_rolls_over_to_tomorrow():
    now = dt.datetime(2026, 12, 2, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    target = next_run(now, "00:05")
    assert target.date() == dt.date(2026, 12, 3)
