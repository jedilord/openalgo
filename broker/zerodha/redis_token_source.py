"""Read-only Redis transport for session adoption.

Private-branch feature (docs/private/session_adoption.md). Reads TradingEngine's
token cache with exactly three Redis commands: ``AUTH``, ``SELECT`` and ``GET``
(:data:`_ALLOWED_COMMANDS`). There is no code path that issues a write, so no
configuration of this module can alter TradingEngine's token cache. A Redis
client library would expose every command; this fifty-line reader does not.

One short-lived connection per fetch, bounded by ``timeout`` on every socket
operation. Ported from atlas_core.brokers.adoption (#2032), where it was
verified against TradingEngine's ``token_cache_key`` writer.

Eventlet note: the socket is created, used and closed within a single call on
one green thread. Under gunicorn+eventlet the socket module is monkey-patched,
so the bounded waits yield to the hub; under the dev server it is a plain
blocking socket with the same timeouts. No thread is added by this module.
"""

import logging
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from broker.zerodha.session_adoption import (
    MAX_REPLY_BYTES,
    ExternalSession,
    MalformedRecord,
    SourceNotConfigured,
    SourceUnavailable,
    outgoing_token_key,
    parse_outgoing_record,
)

logger = logging.getLogger(__name__)

#: Every command this module can put on the wire. There is no write among them, by construction.
_ALLOWED_COMMANDS = frozenset({"AUTH", "SELECT", "GET"})


def _encode(*parts: str) -> bytes:
    if parts[0] not in _ALLOWED_COMMANDS:
        raise AssertionError(f"command {parts[0]!r} is not permitted on a read-only token source")
    out = [f"*{len(parts)}\r\n".encode()]
    for p in parts:
        b = p.encode("utf-8")
        out.append(f"${len(b)}\r\n".encode() + b + b"\r\n")
    return b"".join(out)


class _Reader:
    """Minimal RESP2 reader: lines, exact bulk payloads, error words."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock, self._buf = sock, b""

    def _fill(self) -> None:
        chunk = self._sock.recv(4096)
        if not chunk:
            raise SourceUnavailable("the token source closed the connection", transient=True)
        self._buf += chunk
        if len(self._buf) > MAX_REPLY_BYTES:
            raise SourceUnavailable("the token source reply exceeded the size bound")

    def line(self) -> bytes:
        while b"\r\n" not in self._buf:
            self._fill()
        out, self._buf = self._buf.split(b"\r\n", 1)
        return out

    def exactly(self, n: int) -> bytes:
        while len(self._buf) < n + 2:
            self._fill()
        out, self._buf = self._buf[:n], self._buf[n + 2 :]
        return out

    def reply(self) -> bytes | None:
        """One RESP2 reply: ``+OK``/bulk string -> bytes, nil -> None. An error
        reply raises: the first word (NOAUTH, WRONGPASS, ERR) is a safe
        diagnostic; the rest may echo a command, so it is dropped."""
        head = self.line()
        kind, rest = head[:1], head[1:]
        if kind == b"+":
            return rest
        if kind == b"-":
            word = rest.split(b" ", 1)[0].decode("ascii", "replace")[:24]
            raise SourceUnavailable(f"the token source answered an error reply ({word})")
        if kind == b"$":
            try:
                n = int(rest)
            except ValueError:
                raise SourceUnavailable("the token source sent a malformed bulk length") from None
            if n < 0:
                return None
            if n > MAX_REPLY_BYTES:
                raise SourceUnavailable("the token source reply exceeded the size bound")
            return self.exactly(n)
        raise SourceUnavailable("the token source sent an unexpected reply type")


@dataclass(frozen=True)
class RedisEndpoint:
    host: str
    port: int
    db: int
    username: str | None
    password: str | None = field(repr=False, default=None)
    tls: bool = False

    def describe(self) -> str:
        """``host:port/db`` only — never a username or a password."""
        return f"{self.host}:{self.port}/{self.db}"


def parse_redis_url(url: str) -> RedisEndpoint:
    """``redis[s]://[user:password@]host[:port][/db]`` -> endpoint. Raises
    SourceNotConfigured on junk, with a message that never echoes the URL (it
    carries the password)."""
    try:
        parts = urlsplit(url.strip())
        if parts.scheme not in ("redis", "rediss") or not parts.hostname:
            raise ValueError
        db = int(parts.path.lstrip("/") or 0)
        return RedisEndpoint(
            host=parts.hostname,
            port=parts.port or 6379,
            db=db,
            username=unquote(parts.username) if parts.username else None,
            password=unquote(parts.password) if parts.password else None,
            tls=parts.scheme == "rediss",
        )
    except ValueError:
        raise SourceNotConfigured(
            "the adoption source URL is not a valid redis:// or rediss:// URL"
        ) from None


class RedisTokenSource:
    """Reads TradingEngine's token cache with AUTH, SELECT and GET only. One
    short-lived connection per fetch, bounded by ``timeout`` on every socket
    operation. ``connect`` is injectable for tests."""

    def __init__(
        self,
        endpoint: RedisEndpoint,
        *,
        timeout: float = 3.0,
        connect: Callable | None = None,
    ) -> None:
        self._endpoint = endpoint
        self._timeout = timeout
        self._connect = connect or self._default_connect

    @staticmethod
    def _default_connect(ep: RedisEndpoint, timeout: float) -> socket.socket:
        sock = socket.create_connection((ep.host, ep.port), timeout=timeout)
        if ep.tls:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=ep.host)
        sock.settimeout(timeout)
        return sock

    def describe(self) -> str:
        return self._endpoint.describe()

    def fetch(self, broker_type: str, client_id: str) -> ExternalSession | None:
        ep = self._endpoint
        try:
            sock = self._connect(ep, self._timeout)
        except OSError as exc:
            raise SourceUnavailable(
                f"the token source {ep.describe()} is unreachable ({type(exc).__name__})",
                transient=True,
            ) from None
        try:
            with sock:
                reader = _Reader(sock)
                if ep.password is not None:
                    sock.sendall(
                        _encode("AUTH", *([ep.username] if ep.username else []), ep.password)
                    )
                    reader.reply()
                if ep.db:
                    sock.sendall(_encode("SELECT", str(ep.db)))
                    reader.reply()
                sock.sendall(_encode("GET", outgoing_token_key(broker_type, client_id)))
                raw = reader.reply()
        except SourceUnavailable:
            raise
        except (OSError, ssl.SSLError) as exc:  # timeout, reset, TLS failure
            raise SourceUnavailable(
                f"the token source {ep.describe()} failed ({type(exc).__name__})",
                transient=True,
            ) from None
        if raw is None:
            return None
        try:
            return parse_outgoing_record(raw, broker_type=broker_type, client_id=client_id)
        except MalformedRecord as exc:
            # The source answered, but what it holds is not a session record:
            # an answer, not a transport fault — never retried as "no session".
            raise SourceUnavailable(
                f"the token source gave an unusable record: {exc.message}"
            ) from exc
