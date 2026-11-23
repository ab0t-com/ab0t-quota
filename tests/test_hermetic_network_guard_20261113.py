"""The suite-wide hermetic guard (tests/conftest.py) must refuse production and allow loopback.

Why the guard exists: a non-hermetic test once reached https://billing.service.ab0t.com, because
setup_quota's defaults are the production mesh URLs (correct for consumers, dangerous in a test).
"""

import socket

import pytest

# NonHermeticTestError (tests/conftest.py) subclasses AssertionError; conftest is not importable as a module here.
NonHermeticTestError = AssertionError


def test_resolving_a_production_host_fails_the_test():
    with pytest.raises(NonHermeticTestError, match="billing.service.ab0t.com"):
        socket.getaddrinfo("billing.service.ab0t.com", 443)


def test_connecting_to_a_public_address_fails_the_test():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(NonHermeticTestError, match="Tests must be hermetic"):
            s.connect(("1.1.1.1", 443))
    finally:
        s.close()


def test_loopback_is_allowed():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect(server.getsockname())  # must not raise
        socket.getaddrinfo("localhost", 80)
    finally:
        client.close()
        server.close()


@pytest.mark.allow_network
def test_the_opt_out_marker_lifts_the_guard():
    # No real connection is made: only checks that the guard is not installed for marked tests.
    assert socket.socket.connect.__qualname__ != "_hermetic_network_guard.<locals>.guarded_connect"
