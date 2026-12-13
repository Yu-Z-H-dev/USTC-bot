"""CAS 票据签发：会话失效时强制重建一次，其余错误原样抛出。"""
import asyncio

import pytest

from src.auth import AuthService

SERVICE = "https://zczx.ustc.edu.cn/caslogin"


class FakeCas:
    def __init__(self, error=None, ticket="ST-1"):
        self.error = error
        self.ticket = ticket
        self.calls = 0

    async def get_ticket(self, service):
        self.calls += 1
        assert service == SERVICE
        if self.error is not None:
            raise self.error
        return self.ticket


def service_with(*clients):
    auth = AuthService("u", "p")
    seen = []

    async def ensure(force=False):
        seen.append(force)
        return clients[min(len(seen) - 1, len(clients) - 1)]

    auth._ensure_cas = ensure
    return auth, seen


def test_stale_session_is_rebuilt_once():
    first, second = FakeCas(RuntimeError("Failed to get ticket")), FakeCas()
    auth, seen = service_with(first, second)
    assert asyncio.run(auth.get_cas_ticket(SERVICE)) == "ST-1"
    assert seen == [False, True]
    assert first.calls == 1 and second.calls == 1


def test_second_failure_propagates():
    auth, seen = service_with(FakeCas(RuntimeError("Failed to get ticket")))
    with pytest.raises(RuntimeError, match="Failed to get ticket"):
        asyncio.run(auth.get_cas_ticket(SERVICE))
    assert seen == [False, True]


def test_other_errors_are_not_retried():
    auth, seen = service_with(FakeCas(RuntimeError("Failed to get info")))
    with pytest.raises(RuntimeError, match="Failed to get info"):
        asyncio.run(auth.get_cas_ticket(SERVICE))
    assert seen == [False]
