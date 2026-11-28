"""The golden files shared with the Go library must stay byte-identical.

Each `*_golden_*.json` below is read by both this library's tests and ab0t-quota-go's tests, so both libraries are held
to one contract. A copy that drifts (even in its description text) means the two suites no longer read the same file.
Skips when the Go library is not checked out next to this one.
"""
import os

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
GO_TESTDATA = os.path.abspath(os.path.join(HERE, "..", "..", "ab0t-quota-go", "testdata"))

SHARED = [
    "money_golden_20261123.json",
    "event_id_golden_20261126.json",
    "webhook_signature_golden_20261126.json",
    "price_list_golden_20261127.json",
    "member_joined_golden_20261127.json",
    "config_default_warnings_golden_20261127.json",
    "signup_gift_key_golden_20261127.json",
    "billing_models_golden_20261128.json",   # 0.7.3 / v0.3.2 — one billing_model name set
    "money_safety_golden_20261128.json",     # 0.7.3 / v0.3.2 — delivered events, JWT claim, 403, doctor --money
]


@pytest.mark.skipif(not os.path.isdir(GO_TESTDATA), reason="ab0t-quota-go is not checked out next to this repository")
@pytest.mark.parametrize("name", SHARED)
def test_shared_golden_is_byte_identical_to_the_go_copy(name):
    ours, theirs = os.path.join(HERE, name), os.path.join(GO_TESTDATA, name)
    assert os.path.isfile(ours), f"missing here: {name}"
    if not os.path.isfile(theirs):
        pytest.skip(f"{name} has no Go copy")
    with open(ours, "rb") as a, open(theirs, "rb") as b:
        assert a.read() == b.read(), f"{name} differs from ab0t-quota-go/testdata/{name}"
