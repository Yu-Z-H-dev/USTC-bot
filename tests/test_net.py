"""网络通模块离线测试：配置校验、策略判断、单次提交、回读失败不报成功。"""
import asyncio
import datetime as dt
import json
import stat
from types import SimpleNamespace

import httpx
import pytest

import modules.net as net
from modules.net import _migrate_legacy_policy, _notice
from modules.net.client import CAS_SERVICE, NetError, NetState, Session
from modules.net.policy import NetPolicy
from modules.net.scheduler import next_run, parse_time
from modules.net.service import NetService
from src.config.settings import NetConfig

ACCOUNT = "100001"  # 合成账户 ID，不对应真实用户
PATH = f"/account/{ACCOUNT}/out_school"
TOKEN = "csrf-token"
DAY = dt.date(2026, 12, 2)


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
    return Session(client, ACCOUNT)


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

    async def __aexit__(self, *args):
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
    return NetState(account_id=ACCOUNT, status=status, scope=scope, end_date=end)


# ── 页面读取与提交 ──────────────────────────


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


def test_account_id_is_detected_from_accounts_page():
    """首页只有 /accounts 链接时，回退到账户列表页识别 ID。"""
    def handler(request):
        if "caslogin" in str(request.url):
            return httpx.Response(302, headers={"Location": "/"})
        if request.url.path == "/":
            return response('<a href="/accounts">账户</a>')
        if request.url.path == "/accounts":
            return response(f'<a href="/account/{ACCOUNT}/out_school">出校</a>')
        return response("missing", 404)

    transport = httpx.MockTransport(handler)

    async def run():
        async with await Session.open(FakeAuth(), None, transport=transport) as session:
            return session.account_id

    assert asyncio.run(run()) == ACCOUNT


def test_account_id_is_detected_from_the_landing_page():
    site = Site()
    site_login = lambda request: response(f'<a href="/account/{ACCOUNT}/out_school">出校</a>')
    transport = httpx.MockTransport(
        lambda request: httpx.Response(302, headers={"Location": "/"})
        if "caslogin" in str(request.url) else site_login(request)
    )

    async def run():
        async with await Session.open(FakeAuth(), None, transport=transport) as session:
            return session.account_id

    assert asyncio.run(run()) == ACCOUNT


# ── 配置与策略 ──────────────────────────


def test_net_config_defaults_match_reference_policy():
    cfg = NetConfig({})
    assert (cfg.auto_start, cfg.check_time, cfg.cycle_days) == (False, "00:05", 2)
    assert (cfg.scope, cfg.notify) == ("domestic", True)
    policy = NetPolicy.from_config(cfg)
    assert policy.describe().startswith("每 2 天订阅一次")
    assert policy.scope_value == "2"


@pytest.mark.parametrize("data", [
    {"cycle_days": 0}, {"cycle_days": 61}, {"cycle_days": "abc"},
    {"cycle_days": True}, {"cycle_days": 2.5},
    {"scope": "global"},
    {"check_time": "25:00"}, {"check_time": "bad"}, {"check_time": "1:2:3"},
])
def test_net_config_rejects_invalid_values(data):
    with pytest.raises(ValueError):
        NetConfig(data)


def test_net_config_accepts_international_scope():
    policy = NetPolicy.from_config(NetConfig({"scope": "international",
                                              "cycle_days": 1,
                                              "check_time": "07:30"}))
    assert policy.scope_value == "3"
    assert "国际" in policy.describe() and "07:30" in policy.describe()


def test_policy_due_and_next_due():
    policy = NetPolicy(cycle_days=2)
    last = dt.date(2026, 12, 2)
    assert policy.is_due(dt.date(2026, 12, 3), last) is False
    assert policy.is_due(dt.date(2026, 12, 4), last) is True
    assert policy.next_due(dt.date(2026, 12, 3), last) == dt.date(2026, 12, 4)
    # 漏跑一天要补上：过期时下次就是今天
    assert policy.next_due(dt.date(2026, 12, 6), last) == dt.date(2026, 12, 6)


def test_policy_without_history_is_due_immediately():
    policy = NetPolicy(cycle_days=2)
    assert policy.is_due(DAY, None) is True
    assert policy.next_due(DAY, None) == DAY


def test_unknown_policy_values_fall_back_to_defaults():
    policy = NetPolicy(cycle_days=0, scope="x", account_status="9")
    assert (policy.cycle_days, policy.scope, policy.account_status) == (1, "domestic", "3")


# ── 巡检行为 ──────────────────────────


def seed(tmp_path, last):
    path = tmp_path / "net" / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"last_subscribed_on": last.isoformat()}), encoding="utf-8")
    return path


def make_service(tmp_path, session, policy=None, day=DAY):
    return NetService(None, policy=policy or NetPolicy(cycle_days=2),
                      state_file=tmp_path / "net" / "state.json",
                      opener=opener_for(session), clock=lambda: day)


def test_service_skips_on_off_day(tmp_path):
    seed(tmp_path, dt.date(2026, 12, 1))
    session = FakeSession(state(end=dt.date(2026, 12, 1)))
    record = asyncio.run(make_service(tmp_path, session).run())
    assert record["action"] == "skipped" and record["reason"] == "off_day"
    assert "策略未到期" in record["message"]
    assert session.applied == []


def test_service_subscribes_on_due_day_and_marks(tmp_path):
    seed(tmp_path, dt.date(2026, 11, 30))
    session = FakeSession(state(end=dt.date(2026, 11, 30)), applied=state(end=DAY))
    service = make_service(tmp_path, session)
    record = asyncio.run(service.run())
    assert record["action"] == "subscribed" and record["reason"] == "renewed"
    assert session.applied and session.applied[0][1:] == ("2", "3")
    assert service.last_subscribed_on() == DAY


def test_service_uses_configured_scope(tmp_path):
    seed(tmp_path, dt.date(2026, 11, 30))
    session = FakeSession(state(end=dt.date(2026, 11, 30)),
                          applied=state(scope="3", end=DAY))
    service = make_service(tmp_path, session,
                           policy=NetPolicy(cycle_days=2, scope="international"))
    record = asyncio.run(service.run())
    assert record["action"] == "subscribed"
    assert session.applied[0][1:] == ("3", "3")


def test_other_status_is_never_changed_automatically(tmp_path):
    for status in ("1", "2"):
        seed(tmp_path, dt.date(2026, 1, 1))
        session = FakeSession(state(status=status, end=dt.date(2026, 1, 1)))
        record = asyncio.run(make_service(tmp_path, session).run())
        assert record["action"] == "skipped" and record["reason"] == "other_status"
        assert "不是预约中止" in record["message"]
        assert session.applied == []


def test_already_covered_submits_nothing_but_marks_due_day(tmp_path):
    seed(tmp_path, dt.date(2026, 11, 30))
    session = FakeSession(state(end=DAY))
    service = make_service(tmp_path, session)
    record = asyncio.run(service.run())
    assert record["action"] == "already" and record["reason"] == "covered"
    assert session.applied == []
    assert service.last_subscribed_on() == DAY


def test_already_covered_on_off_day_keeps_history(tmp_path):
    seed(tmp_path, dt.date(2026, 12, 1))
    session = FakeSession(state(end=DAY))
    service = make_service(tmp_path, session)
    record = asyncio.run(service.run())
    assert record["action"] == "already"
    assert service.last_subscribed_on() == dt.date(2026, 12, 1)


def test_service_records_failure_without_retry(tmp_path):
    session = FakeSession(state(end=dt.date(2026, 11, 30)),
                          error=NetError("提交后回读与目标不一致"))
    service = make_service(tmp_path, session)
    record = asyncio.run(service.run())
    assert record["action"] == "failed" and record["reason"] == "error"
    assert record["consecutive_failures"] == 1
    assert service.load_last()["action"] == "failed"
    # 失败不推进上次订阅日期，明天仍会到期重试
    assert service.last_subscribed_on() is None
    assert asyncio.run(service.run())["consecutive_failures"] == 2


def test_state_file_is_private(tmp_path):
    service = make_service(tmp_path, FakeSession(state(end=DAY)))
    asyncio.run(service.run())
    path = tmp_path / "net" / "state.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_history_survives_a_new_service_instance(tmp_path):
    seed(tmp_path, dt.date(2026, 11, 30))
    first = make_service(tmp_path, FakeSession(state(end=dt.date(2026, 11, 30)),
                                              applied=state(end=DAY)))
    asyncio.run(first.run())
    second = make_service(tmp_path, FakeSession(state(end=DAY)))
    record = asyncio.run(second.run())
    assert record["action"] == "already" and second.last_subscribed_on() == DAY


# ── 提醒文案 ──────────────────────────


def test_notice_is_silent_when_nothing_changed():
    assert _notice({"action": "skipped", "reason": "off_day", "message": "策略未到期"}, {}) == ""
    assert _notice({"action": "already", "reason": "covered", "message": "未提交"}, {}) == ""


def test_notice_reports_subscription_and_failure_count():
    assert _notice({"action": "subscribed", "message": "已预约到 2026-12-02"}, {}).startswith("✅")
    text = _notice({"action": "failed", "message": "回读不一致", "consecutive_failures": 3}, {})
    assert "连续第 3 次" in text and "回读不一致" in text


def test_notice_for_other_status_is_not_repeated():
    record = {"action": "skipped", "reason": "other_status",
              "message": "当前是「一直开通」，不是预约中止，不自动改动"}
    assert "未改动" in _notice(record, {})
    assert _notice(record, record) == ""


# ── 命令入口 ──────────────────────────


def test_handler_exposes_only_start_and_stop():
    handler = net.NetHandler()
    usage = handler.get_usage()
    assert "/net start" in usage and "/net stop" in usage
    for removed in ("policy", "once", "status"):
        assert removed not in usage
    assert asyncio.run(handler.handle([])) == usage
    reply = asyncio.run(handler.handle(["policy", "2"]))
    assert "未知子命令" in reply and "/net start|stop" in reply


class _FakeService:
    def __init__(self, record):
        self.policy = NetPolicy(cycle_days=2)
        self._record = record

    async def run(self):
        return self._record

    def last_subscribed_on(self):
        return dt.date(2026, 12, 1)


class _FakeRunner:
    def __init__(self, run, hhmm):
        self.time_str = hhmm
        self.next_at = None
        self._running = False

    @property
    def running(self):
        return self._running

    def start(self):
        self._running = True
        self.next_at = dt.datetime(2026, 12, 3, 0, 5)

    def stop(self):
        if not self._running:
            return False
        self._running = False
        return True


def test_start_reports_immediate_check_and_stop_is_per_run(monkeypatch):
    record = {"action": "subscribed", "message": "已预约到 2026-12-02（国内、预约中止）"}
    monkeypatch.setattr(net, "DailyRunner", _FakeRunner)
    monkeypatch.setattr(net, "_service_instance", lambda: _FakeService(record))
    monkeypatch.setattr(net, "get_settings",
                        lambda: SimpleNamespace(net=NetConfig({"auto_start": False})))
    monkeypatch.setattr(net, "today", lambda: DAY)
    monkeypatch.setattr(net, "_runner", None)

    text = asyncio.run(net._start_text())
    assert "已开启每日巡检" in text and "每天 00:05" in text
    assert record["message"] in text
    assert "下次订阅：2026-12-03" in text
    assert "net.auto_start" in text

    stopped = net._stop_text()
    assert "已停止" in stopped and "重启后不会自动开启" in stopped
    assert net._runner is None
    assert "本来就没有在运行" in net._stop_text()


# ── 旧策略文件迁移 ──────────────────────────


def test_legacy_policy_moves_last_subscribed_on(tmp_path):
    state = tmp_path / "net" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"action": "skipped", "message": "旧记录"}), encoding="utf-8")
    legacy = tmp_path / "net" / "policy.json"
    legacy.write_text(json.dumps({"cycle_days": 2, "enabled": False,
                                  "last_subscribed_on": "2026-12-12"}), encoding="utf-8")
    _migrate_legacy_policy(state)
    data = json.loads(state.read_text(encoding="utf-8"))
    assert data["last_subscribed_on"] == "2026-12-12"
    assert data["action"] == "skipped"  # 原有记录保留
    assert legacy.exists()  # 原文件不删除
    assert stat.S_IMODE(state.stat().st_mode) == 0o600


def test_legacy_policy_does_not_overwrite_state(tmp_path):
    state = tmp_path / "net" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"last_subscribed_on": "2026-12-01"}), encoding="utf-8")
    (tmp_path / "net" / "policy.json").write_text(
        json.dumps({"last_subscribed_on": "2026-12-12"}), encoding="utf-8")
    _migrate_legacy_policy(state)
    assert json.loads(state.read_text(encoding="utf-8"))["last_subscribed_on"] == "2026-12-01"


def test_broken_legacy_policy_is_ignored(tmp_path):
    state = tmp_path / "net" / "state.json"
    state.parent.mkdir()
    (tmp_path / "net" / "policy.json").write_text("{not json", encoding="utf-8")
    _migrate_legacy_policy(state)
    assert not state.exists()


def test_legacy_enabled_policy_warns_about_auto_start(tmp_path, monkeypatch, caplog):
    state = tmp_path / "net" / "state.json"
    state.parent.mkdir()
    (tmp_path / "net" / "policy.json").write_text(
        json.dumps({"enabled": True, "last_subscribed_on": "2026-12-12"}), encoding="utf-8")
    monkeypatch.setattr(net, "get_settings",
                        lambda: SimpleNamespace(net=NetConfig({"auto_start": False})))
    with caplog.at_level("WARNING"):
        _migrate_legacy_policy(state)
    assert any("auto_start" in r.getMessage() for r in caplog.records)


# ── 调度 ──────────────────────────


def test_check_time_falls_back_to_midnight_five():
    assert parse_time("00:05") == (0, 5)
    assert parse_time("bad") == (0, 5)
    assert parse_time("25:00") == (0, 5)


def test_next_run_rolls_over_to_tomorrow():
    now = dt.datetime(2026, 12, 2, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    target = next_run(now, "00:05")
    assert target.date() == dt.date(2026, 12, 3)
