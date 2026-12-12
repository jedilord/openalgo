"""Read-only adoption of TradingEngine's Zerodha session.

Private-branch feature (docs/private/session_adoption.md, jedilord fork only).
TradingEngine is the only system that logs in to the broker: Zerodha allows one
live token per client, and a second mint invalidates the first (the #2023
lesson from the Atlas port: an Atlas mint made TradingEngine's profile start
failing nine seconds later). OpenAlgo therefore ADOPTS the session TradingEngine
already holds in Redis and never mints its own while adoption is enabled.

This module is the PURE part: key building, record parsing, expiry rules,
typed refusals and the per-process adopter coordinator. No I/O. The transport
is `redis_token_source.py`; the wiring and the periodic refresh live in
`services/session_adoption_service.py`.

Ported from atlas_core.brokers.adoption (#2032), trimmed for a single-user
platform: the per-account database settings machinery is gone and the operator
environment is the only configuration surface.

Safety properties kept from the original:

- Fail closed. An unrecognised mode blocks minting. An unreachable, slow or
  error-answering source is SourceUnavailable — never "no session". An expired
  or identity-mismatched record is refused, not adopted.
- No secret reaches a message, a repr or a log line. Errors name the broker,
  the account and the failing rule.
- Expiry is the earlier of the record's own expiry and Zerodha's derived daily
  invalidation (the next 06:00 IST strictly after the mint time), computed in
  the rule's zone — never by offset arithmetic.
"""

import hashlib
import json
import logging
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from datetime import time as dt_time
from enum import StrEnum
from typing import Protocol

logger = logging.getLogger(__name__)

#: The vault field (as the operator sets it) that selects the session source.
SESSION_SOURCE_ENV = "SESSION_ADOPT_MODE"
#: The environment variable NAMING the source URL is fixed; the URL itself is the secret.
SOURCE_URL_ENV = "SESSION_ADOPT_REDIS_URL"
#: The operator-only binding: a JSON object ``{"zerodha": "<Zerodha user id>"}``.
BINDINGS_ENV = "SESSION_ADOPT_BINDINGS"
#: How long a read of the source is trusted before the next adopt re-reads it,
#: so a token TradingEngine rotated at its morning login is picked up without
#: waiting for a broker rejection.
DEFAULT_REREAD_SECONDS = 60.0
DEFAULT_TIMEOUT_SECONDS = 3.0
#: A token record is a few hundred bytes; anything past this is not one.
MAX_REPLY_BYTES = 64 * 1024

#: The only broker the outgoing stack's cache is adopted for on this branch.
ADOPTABLE_BROKERS = frozenset({"zerodha"})

SOURCE_ADOPTED = "adopted"  # SessionAdopter.state for a session read from the source

#: Zerodha invalidates every token at this local (IST) time of day. Ported from
#: Atlas session.derive_expiry's rule table (marked unverified there too); the
#: earlier-of rule keeps a wrong estimate safe.
ZERODHA_INVALIDATION_LOCAL_TIME = dt_time(6, 0)

IST = timezone(timedelta(hours=5, minutes=30))


class SessionMode(StrEnum):
    MINT = "mint"  # today's behaviour: OpenAlgo logs in by itself
    ADOPT = "adopt"  # TradingEngine logs in; OpenAlgo reads its token and never mints
    INVALID = (
        "invalid"  # an unrecognised setting: blocked like ADOPT, and reported as misconfigured
    )


def resolve_session_mode(raw: object) -> SessionMode:
    """The mode. Absent/blank is ``mint`` (pre-existing behaviour, so an
    installation without the feature is unchanged); ``adopt`` adopts; ANYTHING
    ELSE is ``invalid`` and blocks minting — a typo must not re-enable the
    login that invalidates the owner's session."""
    if raw is None:
        return SessionMode.MINT
    text = str(raw).strip().lower()
    if not text or text == "mint":
        return SessionMode.MINT
    if text in ("adopt", "adopt_outgoing", "adopt-outgoing"):
        return SessionMode.ADOPT
    return SessionMode.INVALID


# ── typed refusals ───────────────────────────────────────────────────────────


class AdoptionError(Exception):
    """Base of every adoption refusal. ``code`` is a stable slug."""

    code = "adoption_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class SourceNotConfigured(AdoptionError):
    code = "source_not_configured"


class SourceUnavailable(AdoptionError):
    """The source could not ANSWER (network, auth, timeout, malformed reply).
    Not "no session"."""

    code = "source_unavailable"

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        #: True only for a TRANSPORT failure (timeout, refused, reset, closed
        #: connection): the source may answer on the next read. A wrong
        #: password or a malformed reply is an answer, not a transport fault.
        self.transient = transient


class NoLiveSession(AdoptionError):
    """The source answered and holds no usable session: the key is absent, or
    the record is expired. "TradingEngine has not logged in / has not renewed"."""

    code = "no_live_session"


class IdentityMismatch(AdoptionError):
    code = "identity_mismatch"


class BindingRefused(AdoptionError):
    """The (account, client id) pair is not in the operator's binding map:
    nothing was fetched."""

    code = "binding_refused"


class MalformedRecord(AdoptionError):
    code = "malformed_record"


# ── the record ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ExternalSession:
    """One adopted session. ``token`` never appears in a repr or a message."""

    token: str = field(repr=False)
    broker_type: str
    client_id: str
    expires_at: datetime | None  # tz-aware, or None when the record states none
    generated_at: datetime | None

    def __repr__(self) -> str:
        return (
            f"ExternalSession(broker_type={self.broker_type!r}, client_id={self.client_id!r}, "
            f"expires_at={self.expires_at!r})"
        )


_SANITISE = re.compile(r"[^a-zA-Z0-9_-]")
_BARE_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{8,4096}")


def outgoing_token_key(broker_type: str, client_id: str) -> str:
    """TradingEngine's key for a session: ``token:<broker>:<client_id>``, each
    part sanitised exactly as its ``token_cache_key`` sanitises (verified
    against TradingEngine source; this is THE one normaliser)."""
    return (
        f"token:{_SANITISE.sub('_', str(broker_type).lower())}:{_SANITISE.sub('_', str(client_id))}"
    )


def parse_aware(raw: object, *, naive_zone: timezone = IST) -> datetime | None:
    """An ISO-8601 instant as a tz-aware datetime, or None when absent or
    unparseable. A NAIVE value is read in ``naive_zone`` (Asia/Kolkata):
    TradingEngine emits naive IST, and reading that as UTC is the #2023 bug
    that made a stored expiry five and a half hours late."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=naive_zone)


def derive_zerodha_expiry(minted_at: datetime) -> datetime | None:
    """When Zerodha really invalidates a token minted at ``minted_at``: the
    next 06:00 IST STRICTLY after the mint, computed by converting into IST —
    never by offset arithmetic, so a mint at 23:00 UTC lands on the right IST
    calendar day."""
    local = minted_at.astimezone(IST)
    candidate = local.replace(
        hour=ZERODHA_INVALIDATION_LOCAL_TIME.hour,
        minute=ZERODHA_INVALIDATION_LOCAL_TIME.minute,
        second=0,
        microsecond=0,
    )
    if candidate <= local:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


def adopted_expiry(session: ExternalSession, *, now: datetime) -> tuple[datetime | None, str]:
    """``(expires_at, derivation)`` for an adopted session.

    The record's own ``expires_at`` is an UPPER BOUND, not a fact: the really
    binding death is the daily invalidation. So the EARLIER of the record's
    expiry and the derived one (from the record's ``generated_at``, else from
    ``now``) is used. No expiry at all yields None, which every reader treats
    as expired (fail-closed)."""
    candidates: list[tuple[datetime, str]] = []
    if session.expires_at is not None:
        candidates.append((session.expires_at, "the session record's own expiry"))
    derived = derive_zerodha_expiry(session.generated_at or now)
    if derived is not None:
        candidates.append(
            (derived, "derived from the session's mint time: Zerodha's daily invalidation")
        )
    if not candidates:
        return None, "no expiry on the record and no derivation rule"
    chosen = min(candidates, key=lambda c: c[0])
    return chosen[0], f"adopted from TradingEngine: {chosen[1]}"


def parse_outgoing_record(
    raw: str | bytes,
    *,
    broker_type: str,
    client_id: str,
) -> ExternalSession:
    """Parse TradingEngine's cache value for one account, or refuse
    (fail-closed). Accepts the standardised JSON object and the legacy
    bare-token string. For the JSON form the record's own ``broker_type`` and
    ``client_id``, when present, MUST equal the configured account's (compared
    after the same sanitiser the key used)."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else raw
    text = text.strip()
    if not text:
        raise MalformedRecord(f"the {broker_type} session record is empty")
    if not text.startswith("{"):
        # Legacy form: a bare token. It carries no expiry and no identity; the
        # key already named the account. Anything that does not LOOK like a
        # token (JSON arrays, prose, whitespace) is refused, not adopted.
        bare = text.strip('"')
        if not _BARE_TOKEN.fullmatch(bare):
            raise MalformedRecord(
                f"the {broker_type} session record is neither a JSON object nor a bare token"
            )
        return ExternalSession(
            token=bare,
            broker_type=broker_type,
            client_id=client_id,
            expires_at=None,
            generated_at=None,
        )
    try:
        data = json.loads(text)
    except ValueError:
        raise MalformedRecord(f"the {broker_type} session record is not valid JSON") from None
    if not isinstance(data, dict):
        raise MalformedRecord(f"the {broker_type} session record is not an object")
    token = data.get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise MalformedRecord(f"the {broker_type} session record carries no access_token")
    rec_broker, rec_client = data.get("broker_type"), data.get("client_id")
    if rec_broker is not None and _SANITISE.sub("_", str(rec_broker).lower()) != _SANITISE.sub(
        "_", broker_type.lower()
    ):
        raise IdentityMismatch(
            f"the {broker_type} session record belongs to a different broker type"
        )
    if rec_client is not None and _SANITISE.sub("_", str(rec_client)) != _SANITISE.sub(
        "_", str(client_id)
    ):
        raise IdentityMismatch(f"the {broker_type} session record belongs to a different client id")
    return ExternalSession(
        token=token.strip(),
        broker_type=broker_type,
        client_id=client_id,
        expires_at=parse_aware(data.get("expires_at")),
        generated_at=parse_aware(data.get("generated_at")),
    )


# ── the operator-only binding ────────────────────────────────────────────────


def _norm_id(value: object) -> str:
    return str(value).strip().casefold()


class AdoptionBindings:
    """Which account may adopt which TradingEngine client id. Operator
    configuration only: identity comes from here, never from any store."""

    def __init__(self, mapping: Mapping[str, str] | None = None) -> None:
        self._map: dict[str, str] = {
            str(a).strip(): str(c).strip()
            for a, c in (mapping or {}).items()
            if str(a).strip() and str(c).strip()
        }

    def bound_client_id(self, account_id: str) -> str | None:
        return self._map.get(str(account_id).strip())

    def allows(self, account_id: str, client_id: object) -> bool:
        bound = self.bound_client_id(account_id)
        return (
            bound is not None and client_id is not None and _norm_id(bound) == _norm_id(client_id)
        )


_refusals: dict[str, int] = {}
_refusals_lock = threading.Lock()


def refusal_counts() -> dict[str, int]:
    """Process-wide count of binding refusals per account id (ids only)."""
    with _refusals_lock:
        return dict(_refusals)


def _record_binding_refusal(account_id: str) -> None:
    with _refusals_lock:
        _refusals[account_id] = _refusals.get(account_id, 0) + 1
        total = _refusals[account_id]
    # This is the misconfiguration signal, so it is a WARNING line, ids only.
    logger.warning(
        "adoption binding refused for account %s (refusal #%d); no token was fetched",
        account_id,
        total,
    )


def bindings_from_env(env: Mapping[str, str] | None = None) -> AdoptionBindings:
    """The bindings in force. Unset or malformed means NO binding, so nothing
    adopts (fail closed). A malformed value is an operator error: it is logged
    by name, never by content."""
    raw = (env if env is not None else __import__("os").environ).get(BINDINGS_ENV, "")
    if not raw.strip():
        return AdoptionBindings()
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("not a JSON object")
    except ValueError as exc:
        logger.error(
            "%s is set but unusable (%s): no account may adopt", BINDINGS_ENV, type(exc).__name__
        )
        return AdoptionBindings()
    return AdoptionBindings({k: v for k, v in parsed.items() if isinstance(v, (str, int))})


# ── the per-process coordinator ──────────────────────────────────────────────


class OutgoingTokenSource(Protocol):
    def fetch(self, broker_type: str, client_id: str) -> ExternalSession | None:
        """The session the outgoing stack holds for ``(broker_type, client_id)``,
        or None when it holds none. Raises on refusal; NEVER returns a stale or
        partial answer in place of an error."""
        ...  # pragma: no cover


class SessionAdopter:
    """Holds one account's adoption state: the mode, the source, the last
    answer. Pure with respect to the broker — it only reads the source and the
    injected clock.

    ``adopt()`` returns the live ExternalSession or raises an AdoptionError.
    The last outcome is kept as ``state`` / ``reason`` for the status surface
    (codes and names, never secrets)."""

    def __init__(
        self,
        *,
        mode: SessionMode,
        broker_type: str,
        account_id: str,
        client_id: str | None,
        source: OutgoingTokenSource | None,
        now: Callable[[], datetime],
        reread_seconds: float = DEFAULT_REREAD_SECONDS,
        bindings: AdoptionBindings | None = None,
    ) -> None:
        self._bindings = bindings  # None = read the operator env at adopt time
        self._refused_identity_fp: str | None = None
        self.mode = mode
        self.broker_type = broker_type
        self.account_id = account_id
        self._client_id = client_id
        self._source = source
        self._now = now
        self._reread = timedelta(seconds=reread_seconds)
        self._last: ExternalSession | None = None
        self._last_at: datetime | None = None
        self._rejected_fp: str | None = None  # hash of a token the broker refused; never the token
        self.state: str = "not_read"
        self.reason: str | None = None
        self.source_failures = 0  # a source that keeps failing must be visible, not silent

    @property
    def active(self) -> bool:
        """True for ADOPT and INVALID: every mint path is blocked."""
        return self.mode is not SessionMode.MINT

    def _fail(self, exc: AdoptionError) -> AdoptionError:
        self.state, self.reason = exc.code, exc.message
        if isinstance(exc, SourceUnavailable):
            self.source_failures += 1
            logger.error(
                "adoption source failure for %s (%s), failure #%d: %s",
                self.account_id,
                self.broker_type,
                self.source_failures,
                exc.message,
            )
        return exc

    def adopt(self, *, force_read: bool = False, reject: str | None = None) -> ExternalSession:
        """The session to use now. ``force_read`` bypasses the re-read interval;
        ``reject`` names a token the broker just refused — if the source still
        serves exactly that token the answer is NoLiveSession ("TradingEngine
        has not renewed"), never the dead token again."""
        if self.mode is SessionMode.INVALID:
            raise self._fail(
                SourceNotConfigured(
                    f"{self.account_id}: session mode is not a recognised value (mint | adopt) — "
                    f"login is blocked until it is corrected"
                )
            )
        if self._client_id is None or not str(self._client_id).strip():
            raise self._fail(
                SourceNotConfigured(
                    f"{self.account_id}: no client id is bound to look TradingEngine's session up by"
                )
            )
        bindings = self._bindings if self._bindings is not None else bindings_from_env()
        if not bindings.allows(self.account_id, self._client_id):
            _record_binding_refusal(self.account_id)
            raise self._fail(
                BindingRefused(
                    f"{self.account_id}: this account is not bound to that client id by the operator "
                    f"({BINDINGS_ENV}); nothing was fetched"
                )
            )
        if self._source is None:
            raise self._fail(
                SourceNotConfigured(
                    f"{self.account_id}: adopt mode is set but no token source is configured "
                    f"({SOURCE_URL_ENV} is unset)"
                )
            )
        now = self._now()
        last = self._last
        if (
            not force_read
            and last is not None
            and reject is None
            and self._last_at is not None
            and now - self._last_at < self._reread
        ):
            expires, _ = adopted_expiry(last, now=now)
            if expires is None or now < expires:
                return last
        try:
            fetched = self._source.fetch(self.broker_type, str(self._client_id))
        except AdoptionError as exc:
            self._last = None  # an answer we could not refresh is not served stale
            raise self._fail(exc) from None
        if fetched is None:
            self._last = None
            raise self._fail(
                NoLiveSession(
                    f"{self.account_id}: TradingEngine holds no {self.broker_type} session "
                    f"for this account (it has not logged in)"
                )
            )
        if (
            self._refused_identity_fp is not None
            and self._fp(fetched.token) != self._refused_identity_fp
        ):
            self._refused_identity_fp = None
        if self._refused_identity_fp is not None:
            self._last = None
            raise self._fail(
                IdentityMismatch(
                    f"{self.account_id}: the broker reported a different client id for this token; refused"
                )
            )
        if reject is not None:
            self._rejected_fp = self._fp(reject)
        if self._rejected_fp is not None and self._fp(fetched.token) != self._rejected_fp:
            self._rejected_fp = (
                None  # TradingEngine renewed: a different token supersedes the refusal
            )
        if self._rejected_fp is not None:
            # the broker refused this exact token; a later re-read of it must
            # not flip the state back to "adopted"
            self._last = None
            raise self._fail(
                NoLiveSession(
                    f"{self.account_id}: the broker rejected TradingEngine's current "
                    f"{self.broker_type} token and it has not renewed it"
                )
            )
        expires, derivation = adopted_expiry(fetched, now=now)
        if expires is None or now >= expires:
            self._last = None
            raise self._fail(
                NoLiveSession(
                    f"{self.account_id}: TradingEngine's {self.broker_type} session is expired "
                    f"({derivation})"
                )
            )
        self._last, self._last_at = fetched, now
        self.state, self.reason = SOURCE_ADOPTED, derivation
        return fetched

    @staticmethod
    def _fp(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def bound_client_id(self) -> str | None:
        bindings = self._bindings if self._bindings is not None else bindings_from_env()
        return bindings.bound_client_id(self.account_id)

    def refuse_identity(self, token: str) -> None:
        """The broker's own profile named another client id for this token:
        refuse it, and every re-read of it, until the source serves a different
        one. Records the fault (never the token)."""
        self._refused_identity_fp = self._fp(token)
        self._last = None
        self.state = IdentityMismatch.code
        self.reason = (
            f"{self.account_id}: the broker reported a different client id for this token; refused"
        )

    def expiry_of(self, session: ExternalSession) -> tuple[datetime | None, str]:
        return adopted_expiry(session, now=self._now())

    def describe(self) -> dict:
        """A secret-free status for the readiness surface."""
        return {
            "mode": self.mode.value,
            "state": self.state,
            "reason": self.reason,
            "source_failures": self.source_failures,
            "bound_client_id": self.bound_client_id(),
        }
