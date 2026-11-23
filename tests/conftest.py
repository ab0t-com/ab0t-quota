"""Suite-wide operator assertion for the EMULATOR (the Redis topology guard).

The topology guard machine-checks `CLUSTER INFO` at startup and refuses to boot on
an unverifiable topology (unknown fails closed). **fakeredis does not implement the
`CLUSTER` command** — it answers `unknown command 'cluster'` — which is precisely
the "managed Redis that disables CLUSTER INFO" case the guard refuses.

The emulator is, by construction, not a cluster. So the assertion is TRUE, and it is
made ONCE, here, in the open — the same on-the-record assertion a client on a managed
Redis would write into `quota-config.json` (`storage.redis_cluster_confirmed_disabled`).
It is *not* a way to make the guard go away: the guard's own tests
(`test_cluster_topology_guard_d71_20260711.py`) clear this env explicitly and assert
the refusal, and a POSITIVE `cluster_enabled:1` is refused regardless of any assertion.

The counter-eviction guard needs the second assertion, for the same reason: **fakeredis does not implement
`CONFIG GET` either** (it answers `unknown command 'config|get'`), which is the
"ElastiCache disabled CONFIG" case the counter-eviction guard refuses. fakeredis does
not evict — it is an in-process dict. So the assertion is TRUE, and it is made once,
here, in the open, in exactly the on-the-record form a client on a managed Redis uses
(`storage.redis_durability_confirmed`). The guards' own tests clear both envs and assert
the refusals, and a policy the server actually REPORTS as `allkeys-*` is refused
regardless of any assertion.
"""
import os

os.environ.setdefault("AB0T_QUOTA_REDIS_CLUSTER_CONFIRMED_DISABLED", "true")
os.environ.setdefault("AB0T_QUOTA_REDIS_DURABILITY_CONFIRMED", "true")


# =============================================================================
# Hermetic-suite guard: NO TEST MAY OPEN A NON-LOOPBACK CONNECTION (added in 0.6.9).
#
# Why: `setup_quota(enable_paid=True)` defaults to the PRODUCTION mesh URLs (ab0t_quota/setup.py:106-107; correct for
# consumers). A test that forgot one override therefore reached https://billing.service.ab0t.com and called DynamoDB
# with whatever AWS credentials were in the environment (both were rejected, with no effect). A test must never be ONE
# missing override away from production.
#
# What: every socket connect and every DNS lookup to anything but loopback / a unix socket fails the test with a
# clear error. A test that genuinely needs the network declares it: `@pytest.mark.allow_network`.
# =============================================================================
import ipaddress  # noqa: E402
import socket  # noqa: E402

import pytest  # noqa: E402

_LOCAL_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost", ""}


def _is_loopback_host(host) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    host = str(host).strip("[]")
    if host.lower() in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


class NonHermeticTestError(AssertionError):
    """A test tried to reach a non-loopback host."""


def pytest_configure(config):
    config.addinivalue_line("markers", "allow_network: this test may open non-loopback connections (opt-out of the hermetic guard)")


@pytest.fixture(autouse=True)
def _hermetic_network_guard(request, monkeypatch):
    if request.node.get_closest_marker("allow_network"):
        yield
        return
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def _check(address, what):
        if isinstance(address, (str, bytes)):  # AF_UNIX path
            return
        host = address[0] if isinstance(address, tuple) and address else address
        if not _is_loopback_host(host):
            raise NonHermeticTestError(
                f"{request.node.nodeid} tried to {what} {host!r}. Tests must be hermetic (loopback only); "
                "override the URL, or mark the test @pytest.mark.allow_network if it truly needs the network."
            )

    def guarded_connect(self, address):
        _check(address, "connect to")
        return real_connect(self, address)

    def guarded_connect_ex(self, address):
        _check(address, "connect to")
        return real_connect_ex(self, address)

    def guarded_getaddrinfo(host, *args, **kwargs):
        _check((host,), "resolve")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    yield
