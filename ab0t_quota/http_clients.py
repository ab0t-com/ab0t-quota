"""Long-lived outbound HTTP clients that cannot leak pool slots on cancellation.

The problem (reproduced on httpx 0.28.1 + httpcore 1.0.9, the current release, + anyio 4.16):
httpcore can lose a connection-pool slot when a caller's cancellation lands at a particular instant
inside a request. The slot stays marked busy with no request behind it (or the pool keeps an orphaned
request whose caller is gone). One-off cancels are usually fine; a stream of them is not. A web
service produces that stream without trying: starlette's ``BaseHTTPMiddleware`` cancels the endpoint
whenever the client disconnects, and the billing/payment proxy calls this library makes run inside
the endpoint. After enough of them the long-lived pool is full of dead slots and every call raises
``httpx.PoolTimeout`` until the process restarts. Upgrading httpx/anyio does NOT fix it.

The fix: a caller's cancellation must never reach an in-flight pooled request.
``CancellationSafeAsyncClient.send`` runs each non-streaming request in its own task and awaits it
through ``asyncio.shield``. If the caller is cancelled, the caller sees ``CancelledError`` at once,
while the request finishes (or hits its own timeout) and returns its slot through httpcore's normal,
non-racy path. Trade-off, accepted: a cancelled request's upstream call still completes.

Second half: give the pool wait its own short timeout (``httpx.Timeout(t, pool=<short>)``) so an
exhausted pool fails fast instead of holding callers for the full request timeout. Use
``bounded_timeout`` for that.

Same implementation as ``ab0t_auth.http`` (ab0t-auth >= 0.1.6); kept here so this library does not
depend on the auth SDK. Only the logger differs (stdlib ``logging``, like the rest of this package).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict

import httpx

logger = logging.getLogger("ab0t_quota.http")

DEFAULT_POOL_TIMEOUT = 5.0
"""Seconds a request may wait for a free connection-pool slot before ``httpx.PoolTimeout``."""


def bounded_timeout(timeout: float, pool: float = DEFAULT_POOL_TIMEOUT) -> httpx.Timeout:
    """``httpx.Timeout(timeout)`` with the pool wait capped at ``pool`` (never longer than ``timeout``)."""
    return httpx.Timeout(timeout, pool=min(pool, timeout))


def _retrieve_outcome(task: "asyncio.Future[Any]") -> None:
    # A shielded request whose caller has gone: read its outcome so asyncio never
    # logs "exception was never retrieved". The response itself is already fully
    # read and its connection returned to the pool.
    if not task.cancelled():
        task.exception()


def pool_stats(client: httpx.AsyncClient) -> Dict[str, Any]:
    """Best-effort snapshot of the client's connection pool (private httpcore API)."""
    try:
        pool = client._transport._pool  # type: ignore[attr-defined]
        connections = list(pool.connections)
        busy = sum(1 for c in connections if not c.is_idle() and not c.is_closed())
        return {
            "connections": len(connections),
            "busy_connections": busy,
            "idle_connections": sum(1 for c in connections if c.is_idle()),
            "requests_in_pool": len(pool._requests),
        }
    except Exception:  # noqa: BLE001 - diagnostics must never break a request
        return {"unavailable": True}


class CancellationSafeAsyncClient(httpx.AsyncClient):
    """``httpx.AsyncClient`` whose non-streaming sends are shielded from caller cancellation.

    Every convenience method (``get``/``post``/``request``…) goes through ``send``,
    so all of them are covered. Streaming sends (``stream=True``) are passed through
    unchanged: the caller owns that response and must close it.
    """

    def __init__(self, *args: Any, name: str = "outbound", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._pool_name = name

    async def send(self, request: httpx.Request, *, stream: bool = False, **kwargs: Any) -> httpx.Response:
        if stream:
            return await super().send(request, stream=True, **kwargs)
        task = asyncio.ensure_future(super().send(request, stream=False, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(_retrieve_outcome)
            raise
        except httpx.PoolTimeout:
            logger.warning(
                "http_pool_exhausted pool=%s host=%s stats=%s",
                self._pool_name, request.url.host, pool_stats(self),
            )
            raise
