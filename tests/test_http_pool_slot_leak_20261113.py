"""Long-lived outbound HTTP clients must survive caller cancellation (0.6.9).

httpcore 1.0.9 (the current release; also seen with httpx 0.28.1 + anyio 4.16) can strand a
connection-pool slot when a caller's cancellation lands at the wrong instant inside a request. The
paid router's PaymentServiceClient / BillingServiceClient (and the bridge client) live for the whole
process and are used inside requests, where starlette's BaseHTTPMiddleware cancels the endpoint on
every client disconnect. Enough of those and every proxy call raises httpx.PoolTimeout until restart.
They were also never closed.

These tests pin DETERMINISTIC properties only. That a raw client strands slots is timing-dependent
and deliberately not asserted. What IS deterministic about the raw client, and used as the
counterfactual: a cancel mid-request tears its connection down (the next request opens a new TCP
connection), while the safe client lets the request finish and reuses the connection.

FIX tests fail against the 0.6.8 sources; GUARD tests pin behaviour that must hold on both.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import pathlib
import re
import socket
import time
from unittest.mock import patch

import fakeredis.aioredis
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ab0t_quota.billing.clients import BillingServiceClient, PaymentServiceClient
from ab0t_quota.bridge import BridgeClient
from ab0t_quota.http_clients import CancellationSafeAsyncClient, bounded_timeout, pool_stats

PKG_DIR = pathlib.Path(__file__).resolve().parents[1] / "ab0t_quota"


# ---------------------------------------------------------------- local server
class _Server:
    """Keep-alive HTTP/1.1 JSON server on 127.0.0.1 counting TCP connections and answered requests.
    A path containing `/ms/<n>` answers after n milliseconds."""

    def __init__(self) -> None:
        self.accepts = 0
        self.answered = 0
        self.base = ""
        self._server: asyncio.AbstractServer | None = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.accepts += 1
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                path = head.split(b" ", 2)[1].decode()
                match = re.search(r"/ms/(\d+)", path)
                if match:
                    await asyncio.sleep(int(match.group(1)) / 1000)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")
                await writer.drain()
                self.answered += 1
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    async def __aenter__(self) -> "_Server":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()


async def _drain(client: httpx.AsyncClient, limit: float = 120.0) -> None:
    """Wait (up to a generous ceiling; returns as soon as empty) for shielded requests to finish."""
    deadline = time.monotonic() + limit
    while client._transport._pool._requests and time.monotonic() < deadline:  # type: ignore[attr-defined]
        await asyncio.sleep(0.05)


# ================================================================ FIX tests (fail on 0.6.8)
@pytest.mark.parametrize("cls", [PaymentServiceClient, BillingServiceClient])
def test_paid_clients_are_cancellation_safe_with_a_short_pool_wait(cls):
    c = cls("http://svc.test", "k")
    assert isinstance(c.client, CancellationSafeAsyncClient)
    assert c.client.timeout.pool == 5.0, "pool wait used to be the full 15 s"
    assert (c.client.timeout.connect, c.client.timeout.read, c.client.timeout.write) == (15.0, 15.0, 15.0)
    short = cls("http://svc.test", "k", timeout=2.0)
    assert short.client.timeout.pool == 2.0, "the pool wait must never exceed the caller's timeout"


def test_bridge_client_is_cancellation_safe_and_keeps_its_auth_header():
    bc = BridgeClient("http://billing.test", "key-1", "svc-1")
    assert isinstance(bc._client, CancellationSafeAsyncClient)
    assert bc._client.headers["X-API-Key"] == "key-1"
    assert bc._client.timeout.pool == 5.0 and bc._client.timeout.read == 5.0


@pytest.mark.asyncio
async def test_cancelled_proxy_call_returns_at_once_and_keeps_its_connection():
    async with _Server() as server:
        billing = BillingServiceClient(server.base, "k")
        try:
            task = asyncio.create_task(billing._request("GET", "/billing/org-1/ms/300"))
            await asyncio.sleep(0.05)
            started = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert time.monotonic() - started < 0.2, "the caller must not wait for the shielded request"
            await _drain(billing.client)
            assert pool_stats(billing.client)["busy_connections"] == 0
            assert await billing._request("GET", "/billing/org-1/fast") == {}
            # The cancelled request completed upstream and its connection went back to the pool.
            # 0.6.8's plain httpx.AsyncClient tears the connection down on the cancel (accepts == 2).
            assert server.answered == 2
            assert server.accepts == 1, f"the cancel tore the pooled connection down ({server.accepts} TCP connections)"
        finally:
            await billing.close()


@pytest.mark.asyncio
async def test_close_paid_http_clients_closes_each_and_never_raises(caplog):
    from ab0t_quota.setup import _close_paid_http_clients

    class _Boom:
        async def close(self):
            raise RuntimeError("boom")

    payment = PaymentServiceClient("http://svc.test", "k")
    billing = BillingServiceClient("http://svc.test", "k")
    with caplog.at_level(logging.WARNING, logger="ab0t_quota"):
        await _close_paid_http_clients({"http_clients": [payment, _Boom(), billing]})
    assert payment.client.is_closed and billing.client.is_closed
    assert "paid-tier http client close failed" in caplog.text
    await _close_paid_http_clients(None)  # paid surface not wired: no-op
    await _close_paid_http_clients({})


LONG_LIVED_PLAIN_CLIENT = re.compile(r"^\s*(?:self\.\w+|_?\w+)\s*(?::[^=]+)?=\s*httpx\.AsyncClient\(", re.M)


def test_no_long_lived_plain_httpx_client_in_the_library():
    """Tripwire: a client kept beyond one call (attribute / module global) must be
    http_clients.CancellationSafeAsyncClient. Per-call `async with httpx.AsyncClient()` is fine."""
    offenders = []
    for path in PKG_DIR.rglob("*.py"):
        if "__pycache__" in path.parts or path.name == "http_clients.py":
            continue
        text = path.read_text(errors="replace")
        for match in LONG_LIVED_PLAIN_CLIENT.finditer(text):
            offenders.append(f"{path.relative_to(PKG_DIR.parent)}:{text[: match.start()].count(chr(10)) + 1}")
    assert not offenders, "long-lived plain httpx.AsyncClient (use ab0t_quota.http_clients):\n  " + "\n  ".join(offenders)


# ---------------------------------------------------------------- end-to-end: setup_quota closes them
CONFIG = {
    "storage": {"redis_url": "redis://test/0", "persistence_enabled": False},
    "tier_provider": {"type": "static", "default_tier": "starter"},
    "alerts": {"enabled": False},
    "enforcement": {"enabled": True},
    "billing_integration": {"cost_resource_key": "thing.concurrent"},
    "outbox": {"store": "redis", "redis_durability_confirmed": True},
    # Hermetic: no DynamoDB self-provision (the default would reach AWS with ambient credentials).
    "activations": {"store": "redis"},
    "reconcile": {"enabled": False},
    "resources": [{
        "service": "test-svc", "resource_key": "thing.concurrent", "display_name": "Things",
        "counter_type": "gauge", "unit": "things",
    }],
    "tiers": [{
        "tier_id": "starter", "display_name": "Starter", "sort_order": 1,
        "limits": {"thing.concurrent": 5}, "features": [],
    }],
}


_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_CLOSED_LOCAL_PORT = "http://127.0.0.1:9"  # discard port: nothing listens, connect is refused locally


def _refuse_non_loopback(monkeypatch) -> list:
    """Record and refuse every outbound contact that is not loopback. The paid surface's default
    mesh URLs are live services; this test must never reach one (asserted empty by the test)."""
    attempts: list = []
    real_connect, real_gai = socket.socket.connect, socket.getaddrinfo

    def connect(self, addr):
        host = addr[0] if isinstance(addr, tuple) else addr
        if host not in _LOOPBACK:
            attempts.append(("connect", addr))
            raise ConnectionRefusedError(f"test refuses non-loopback contact: {addr!r}")
        return real_connect(self, addr)

    def getaddrinfo(host, *a, **kw):
        if host not in _LOOPBACK:
            attempts.append(("getaddrinfo", host))
            raise socket.gaierror(f"test refuses non-loopback lookup: {host!r}")
        return real_gai(host, *a, **kw)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return attempts


@pytest_asyncio.fixture
async def paid_env(tmp_path, monkeypatch):
    r = fakeredis.aioredis.FakeRedis()
    path = tmp_path / "quota-config.json"
    path.write_text(json.dumps(CONFIG))
    monkeypatch.setenv("QUOTA_CONFIG_PATH", str(path))
    monkeypatch.setenv("AB0T_MESH_API_KEY", "mesh-key")
    monkeypatch.setenv("AB0T_CONSUMER_ORG_ID", "consumer-org")
    monkeypatch.setenv("AB0T_SERVICE_NAME", "test-svc")
    monkeypatch.setenv("AB0T_MESH_BILLING_URL", _CLOSED_LOCAL_PORT)
    monkeypatch.setenv("AB0T_MESH_PAYMENT_URL", _CLOSED_LOCAL_PORT)
    monkeypatch.delenv("AB0T_AUTH_WEBHOOK_SECRET", raising=False)
    attempts = _refuse_non_loopback(monkeypatch)
    with patch("redis.asyncio.Redis.from_url", side_effect=lambda *a, **kw: r):
        yield attempts
    with contextlib.suppress(Exception):
        await r.flushall()


def test_setup_quota_closes_every_paid_tier_client_at_shutdown(paid_env, monkeypatch):
    """Router payment + billing clients and the settlement client lived for the process and were
    never closed. They are closed by setup_quota's existing lifespan teardown now."""
    from ab0t_quota import setup_quota

    built = []
    for cls in (PaymentServiceClient, BillingServiceClient):
        original = cls.__init__

        def recording_init(self, *a, __original=original, **kw):
            __original(self, *a, **kw)
            built.append(self)

        monkeypatch.setattr(cls, "__init__", recording_init)

    app = FastAPI()
    setup_quota(app, enable_paid=True)
    kinds = sorted(type(c).__name__ for c in built)
    assert kinds == ["BillingServiceClient", "BillingServiceClient", "PaymentServiceClient"], kinds
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/api/payments/plans" in paths, "the paid router was not mounted; the test would prove nothing"
    with TestClient(app):
        assert not any(c.client.is_closed for c in built)
    still_open = [type(c).__name__ for c in built if not c.client.is_closed]
    assert not still_open, f"left open at shutdown: {still_open}"
    assert paid_env == [], f"the test reached outside the machine: {paid_env}"


# ================================================================ GUARD tests (hold on 0.6.8 and 0.6.9)
def test_attribute_replacement_keeps_working():
    """Consumers' tests swap `.client` / `._client` for a MockTransport client; keep the names."""
    c = PaymentServiceClient("http://svc.test", "k")
    assert hasattr(c, "client") and hasattr(BridgeClient("http://b.test", "k", "s"), "_client")


@pytest.mark.asyncio
async def test_streaming_sends_pass_through_unshielded():
    async with _Server() as server:
        client = CancellationSafeAsyncClient(timeout=bounded_timeout(5.0))
        try:
            async with client.stream("GET", f"{server.base}/fast") as response:
                assert response.status_code == 200
                assert await response.aread() == b"{}"
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_an_exhausted_pool_fails_fast_and_says_so(caplog):
    async with _Server() as server:
        client = CancellationSafeAsyncClient(
            timeout=bounded_timeout(10.0, pool=0.3), limits=httpx.Limits(max_connections=1), name="t",
        )
        try:
            holder = asyncio.create_task(client.get(f"{server.base}/ms/1500"))
            await asyncio.sleep(0.1)
            started = time.monotonic()
            with caplog.at_level(logging.WARNING, logger="ab0t_quota.http"), pytest.raises(httpx.PoolTimeout):
                await client.get(f"{server.base}/fast")
            assert time.monotonic() - started < 1.0
            assert "http_pool_exhausted pool=t" in caplog.text
            assert (await holder).status_code == 200
        finally:
            await client.aclose()


def test_offline_seam_still_sees_the_librarys_clients(monkeypatch):
    """The DND harness proves offline mode constructs no outbound client by patching the
    constructors. The subclass bypasses `httpx.AsyncClient`, so the harness patches
    http_clients.CancellationSafeAsyncClient too (same "httpx" seam)."""
    from tests.dnd_harness_20260721 import ContactAttempted, install_seam_recorders

    rec = install_seam_recorders(monkeypatch)
    with pytest.raises(ContactAttempted):
        BillingServiceClient("http://svc.test", "k")
    with pytest.raises(ContactAttempted):
        BridgeClient("http://b.test", "k", "s")
    assert len(rec.calls_for("httpx")) == 2
