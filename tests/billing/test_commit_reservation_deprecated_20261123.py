"""0.7.0 — `commit_reservation()` is documented as deprecated; its behaviour is unchanged.

Why: called without `actual_usage` (its default) billing cannot accept the request (pinned against
the real route in tests/test_commit_result_cross_house_20261123.py), and its `False` is the same
for "not found", "billing down" and "bad request". `commit_reservation_result()` says what happened.

Pinned: the docstring and the README say so and name the replacement; the wire body and the bool
contract did NOT change (a deprecation must not be a behaviour change).
"""

import json
from pathlib import Path

import httpx
import pytest

from ab0t_quota.billing.clients import BillingServiceClient

REPO = Path(__file__).resolve().parents[2]


def test_docstring_marks_it_deprecated_and_names_the_replacement():
    doc = BillingServiceClient.commit_reservation.__doc__ or ""
    assert "deprecated" in doc.lower() and "commit_reservation_result" in doc


def test_readme_says_so():
    text = (REPO / "README.md").read_text()
    assert "commit_reservation()` is **deprecated**" in text and "commit_reservation_result()" in text


@pytest.mark.asyncio
async def test_behaviour_unchanged():
    bodies, statuses = [], [200, 500]

    async def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(statuses.pop(0), json={"detail": "x"})

    c = BillingServiceClient("http://billing.test", "k")
    c.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await c.commit_reservation("org-1", "res-1") is True
    assert await c.commit_reservation("org-1", "res-1") is False
    assert bodies == [{"reservation_id": "res-1", "actual_usage": {}}] * 2
    await c.close()
