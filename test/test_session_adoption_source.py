"""Session adoption: the read-only Redis transport.

Proves the transport speaks exactly AUTH, SELECT, GET, never anything that
could write to TradingEngine's cache, and classifies every reply the way the
fail-closed design needs. The socket is injected, so nothing here touches a
network.
"""

import socket

import pytest

from broker.zerodha.redis_token_source import (
    RedisEndpoint,
    RedisTokenSource,
    _encode,
    parse_redis_url,
)
from broker.zerodha.session_adoption import SourceNotConfigured, SourceUnavailable

ENDPOINT = RedisEndpoint(
    host="127.0.0.1", port=6379, db=2, username=None, password="sekrit", tls=False
)


class _FakeSocket:
    """A scripted Redis: records what was sent, answers what it was told to."""

    def __init__(self, replies):
        self.sent = []
        self.exited = False
        self._replies = list(replies)

    def sendall(self, data):
        self.sent.append(data.decode().replace("\r\n", "|"))

    def recv(self, _n):
        if not self._replies:
            raise OSError("script exhausted")
        return self._replies.pop(0)

    def settimeout(self, value):
        self.timeout = value

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.exited = True
        return False


def _connect_ok(replies):
    sock = _FakeSocket(replies)

    def connect(ep, timeout):
        return sock

    return sock, connect


def _ok():
    return b"+OK\r\n"


def _bulk(payload: bytes):
    return b"$" + str(len(payload)).encode() + b"\r\n" + payload + b"\r\n"


def test_the_wire_carries_only_auth_select_and_get():
    sock, connect = _connect_ok([_ok(), _ok(), _bulk(b'{"access_token": "tok"}')])
    source = RedisTokenSource(ENDPOINT, timeout=3.0, connect=connect)
    session = source.fetch("zerodha", "AB1234")
    assert session.token == "tok"
    # AUTH carries the password, SELECT the db, GET the exact cache key — and
    # nothing else was put on the wire. ("|" marks each CRLF terminator.)
    assert sock.sent[0] == "*2|$4|AUTH|$6|sekrit|"
    assert sock.sent[1] == "*2|$6|SELECT|$1|2|"
    assert sock.sent[2] == "*2|$3|GET|$20|token:zerodha:AB1234|"
    assert len(sock.sent) == 3


def test_a_nil_reply_is_no_session_not_an_error():
    _, connect = _connect_ok([_ok(), _ok(), b"$-1\r\n"])
    source = RedisTokenSource(ENDPOINT, timeout=3.0, connect=connect)
    assert source.fetch("zerodha", "AB1234") is None


def test_an_error_reply_is_an_answer_not_a_transport_fault():
    _, connect = _connect_ok([b"-WRONGPASS bad password\r\n"])
    source = RedisTokenSource(ENDPOINT, timeout=3.0, connect=connect)
    with pytest.raises(SourceUnavailable) as excinfo:
        source.fetch("zerodha", "AB1234")
    assert not excinfo.value.transient
    assert "WRONGPASS" in excinfo.value.message


def test_a_transport_failure_is_transient():
    def refused(ep, timeout):
        raise ConnectionRefusedError()

    source = RedisTokenSource(ENDPOINT, timeout=3.0, connect=refused)
    with pytest.raises(SourceUnavailable) as excinfo:
        source.fetch("zerodha", "AB1234")
    assert excinfo.value.transient


def test_an_oversized_reply_is_refused():
    _, connect = _connect_ok([_ok(), _ok(), b"$999999\r\n"])
    source = RedisTokenSource(ENDPOINT, timeout=3.0, connect=connect)
    with pytest.raises(SourceUnavailable):
        source.fetch("zerodha", "AB1234")


def test_an_unexpected_reply_type_is_refused():
    _, connect = _connect_ok([b":1000\r\n"])
    source = RedisTokenSource(ENDPOINT, timeout=3.0, connect=connect)
    with pytest.raises(SourceUnavailable):
        source.fetch("zerodha", "AB1234")


def test_the_encoder_refuses_any_write_command():
    with pytest.raises(AssertionError):
        _encode("SET", "token:zerodha:AB1234", "evil")
    with pytest.raises(AssertionError):
        _encode("DEL", "token:zerodha:AB1234")
    # The three permitted commands encode fine.
    assert _encode("GET", "token:zerodha:AB1234")


def test_describe_never_carries_the_password():
    assert ENDPOINT.describe() == "127.0.0.1:6379/2"
    assert "sekrit" not in ENDPOINT.describe()


def test_parse_redis_url_refuses_junk_without_echoing_it():
    secret = "redis://user:hunter2@127.0.0.1:6379/3"
    endpoint = parse_redis_url(secret)
    assert (endpoint.host, endpoint.port, endpoint.db) == ("127.0.0.1", 6379, 3)
    assert endpoint.password == "hunter2"
    with pytest.raises(SourceNotConfigured) as excinfo:
        parse_redis_url("https://example.com")
    assert "https://example.com" not in str(excinfo.value)


def test_the_configured_timeout_reaches_the_connect_callable():
    seen = {}

    def connect(ep, timeout):
        seen["timeout"] = timeout
        return _FakeSocket([_ok(), _ok(), b"$-1\r\n"])

    source = RedisTokenSource(ENDPOINT, timeout=2.5, connect=connect)
    source.fetch("zerodha", "AB1234")
    assert seen["timeout"] == 2.5


def test_one_fetch_uses_one_connection_and_closes_it():
    sock, connect = _connect_ok([_ok(), _ok(), _bulk(b'{"access_token": "tok"}')])
    source = RedisTokenSource(ENDPOINT, timeout=3.0, connect=connect)
    source.fetch("zerodha", "AB1234")
    # `with sock:` exited exactly once: one fetch, one connection, nothing left open.
    assert sock.exited is True
    assert len(sock.sent) == 3
