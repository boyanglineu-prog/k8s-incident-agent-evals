import pytest

from agent.errors import ErrorKind, from_http_status, from_network, from_prometheus

T, P, H = ErrorKind.TRANSIENT, ErrorKind.PERMANENT, ErrorKind.REQUIRES_HUMAN


@pytest.mark.parametrize(
    "status,kind",
    [
        (401, H), (403, H),
        (400, P), (404, P), (405, P), (409, P), (410, P), (413, P), (422, P),
        (408, T), (425, T), (429, T), (500, T), (502, T), (503, T), (504, T),
    ],
)
def test_http_status(status, kind):
    assert from_http_status(status, "x").kind is kind


def test_http_keeps_retry_after_and_status_in_message():
    e = from_http_status(429, "slow down", retry_after=7)
    assert e.retry_after == 7
    assert "429" in e.message and "slow down" in e.message


@pytest.mark.parametrize(
    "error_type,kind",
    [("timeout", T), ("canceled", T), ("unavailable", T), ("internal", T),
     ("bad_data", P), ("execution", P), ("not_found", P)],
)
def test_prometheus_error_type(error_type, kind):
    assert from_prometheus(error_type, "x").kind is kind


def test_prometheus_unknown_type_falls_back_to_status():
    assert from_prometheus("weird", "x", status=503).kind is T
    assert from_prometheus("weird", "x", status=400).kind is P
    assert from_prometheus("weird", "x").kind is P


def test_network_errors_are_transient():
    e = from_network(ConnectionResetError("peer reset"))
    assert e.kind is T and "ConnectionResetError" in e.message
