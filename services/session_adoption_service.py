"""Adopt TradingEngine's live Zerodha session into OpenAlgo's auth store.

Private-branch feature (docs/private/session_adoption.md, jedilord fork only).
Idle unless ``SESSION_ADOPT_MODE=adopt`` is set: with the default ``mint``,
OpenAlgo behaves exactly as upstream ships, and no scheduler, thread or socket
is created.

When adoption is enabled:

- On startup (after the database and schedulers are up) one adopt cycle runs,
  then a refresh job re-reads TradingEngine's token store every
  ``SESSION_ADOPT_REREAD_SECONDS`` (60 s), so TradingEngine's morning
  re-login is picked up without waiting for a broker rejection.
- Each cycle: fetch the session record, verify identity and expiry, probe the
  broker once with a read-only profile call, and store
  ``upsert_auth(username, f"{api_key}:{token}", broker="zerodha")`` when the
  token differs from what is already stored. The existing token-change gate in
  ``upsert_auth`` then refreshes the pooled market feed automatically.
- A broker rejection of the adopted token re-reads the source once; if
  TradingEngine still serves the same token, the cycle reports that it has not
  renewed instead of retrying in a loop.

Heavy imports (database, httpx, apscheduler, flask) are inside functions so
the configuration helpers import cleanly in tests.
"""

import os
import threading
from datetime import UTC, datetime, timezone

from broker.zerodha.session_adoption import (
    BINDINGS_ENV,
    SESSION_SOURCE_ENV,
    SOURCE_URL_ENV,
    AdoptionBindings,
    AdoptionError,
    NoLiveSession,
    SessionAdopter,
    SessionMode,
    SourceNotConfigured,
    bindings_from_env,
    resolve_session_mode,
)
from utils.logging import get_logger

logger = get_logger(__name__)

KITE_PROFILE_URL = "https://api.kite.trade/user/profile"

#: Process state. Guarded by _state_lock; the critical section is in-memory
#: bookkeeping only (eventlet rule: nothing that can block inside the lock).
_state: dict = {
    "app": None,
    "adopter": None,
    "source": None,
    "username": None,
    "api_key": None,
    "scheduler": None,
    "initialized": False,
    "order_updates_started": False,
}
_state_lock = threading.Lock()


def resolve_mode() -> str:
    """The raw mode value as configured (env only; safe anywhere)."""
    return (os.environ.get(SESSION_SOURCE_ENV) or "").strip()


def adoption_enabled_for(broker: str) -> bool:
    """True when broker login must be refused because adoption governs the
    session: mode is ``adopt`` — or unrecognised (a typo must never silently
    re-enable the login that would kick TradingEngine offline)."""
    if str(broker).lower() != "zerodha":
        return False
    return resolve_session_mode(resolve_mode()) is not SessionMode.MINT


def mint_blocked_message() -> str | None:
    """The trader-facing refusal for a manual broker login while adoption is
    enabled, or None when manual login is allowed (mode mint)."""
    if not adoption_enabled_for("zerodha"):
        return None
    return (
        "Zerodha is set to use TradingEngine's login, so OpenAlgo does not log in "
        "to Zerodha by itself. Log in to Zerodha in TradingEngine; OpenAlgo picks "
        "up that session within a minute. Then sign in to OpenAlgo again and it "
        "opens on the dashboard. To log in from OpenAlgo instead, set "
        "SESSION_ADOPT_MODE=mint."
    )


def adoption_status() -> dict:
    """A secret-free status for the admin surface (ids, states and times only)."""
    adopter: SessionAdopter | None = _state["adopter"]
    status = {
        "mode": resolve_mode() or "mint (default)",
        "enabled": adoption_enabled_for("zerodha"),
        "initialized": bool(_state["initialized"]),
    }
    if adopter is not None:
        status.update(adopter.describe())
        # Whether OpenAlgo's own session logic counts this token as today's.
        # "adopted" with dated_today false is the state that made a sign-in
        # revoke a live token, so the two are reported side by side.
        try:
            from utils.broker_keys import token_issued_since_rollover

            status["dated_today"] = token_issued_since_rollover(_state["username"] or "", "zerodha")
        except Exception:  # noqa: BLE001 — the status surface must still answer
            status["dated_today"] = None
        last = adopter._last
        if last is not None:
            expires, derivation = adopter.expiry_of(last)
            if expires is not None:
                status["expires_at"] = _format_ist(expires)
            status["expiry_basis"] = derivation
    if _state["source"] is not None:
        status["source"] = _state["source"].describe()
    return status


def init_session_adoption_service(app) -> None:
    """Wire the service. Called from app startup, inside the app context, after
    the database and schedulers are ready. A no-op unless adoption is enabled;
    a configuration error never crashes startup — it logs and leaves manual
    login blocked (fail closed)."""
    with _state_lock:
        if _state["initialized"]:
            return
        _state["initialized"] = True
        _state["app"] = app

    mode = resolve_session_mode(resolve_mode())
    if mode is SessionMode.MINT:
        logger.debug("Session adoption not configured (SESSION_ADOPT_MODE unset or mint)")
        return
    if mode is SessionMode.INVALID:
        logger.error(
            "SESSION_ADOPT_MODE is set to an unrecognised value (mint | adopt are valid). "
            "Zerodha login from OpenAlgo stays blocked until it is corrected."
        )
        return

    # Resolve the source. A malformed URL is an operator error: log it by name,
    # never by content, and stay enabled-but-unable (manual login stays blocked).
    from broker.zerodha.redis_token_source import parse_redis_url

    raw_url = (os.environ.get(SOURCE_URL_ENV) or "").strip()
    try:
        endpoint = parse_redis_url(raw_url) if raw_url else None
    except SourceNotConfigured as exc:
        logger.error("%s is set but unusable: %s", SOURCE_URL_ENV, exc.message)
        endpoint = None
    source = None
    if endpoint is not None:
        from broker.zerodha.redis_token_source import RedisTokenSource

        timeout = _env_seconds("SESSION_ADOPT_TIMEOUT_SECONDS", 3.0)
        source = RedisTokenSource(endpoint, timeout=timeout)

    bindings: AdoptionBindings = bindings_from_env()
    client_id = bindings.bound_client_id("zerodha")
    if client_id is None:
        logger.error(
            "%s does not bind the zerodha account to a TradingEngine client id; "
            "no session can be fetched until it is set.",
            BINDINGS_ENV,
        )

    username = _resolve_username(app)
    api_key = _resolve_api_key()
    if username is None or api_key is None:
        return

    reread = _env_seconds("SESSION_ADOPT_REREAD_SECONDS", 60.0)
    adopter = SessionAdopter(
        mode=mode,
        broker_type="zerodha",
        account_id="zerodha",
        client_id=client_id,
        source=source,
        now=lambda: datetime.now(UTC),
        reread_seconds=reread,
        bindings=bindings,
    )
    _state["adopter"] = adopter
    _state["source"] = source
    _state["username"] = username
    _state["api_key"] = api_key

    describe = endpoint.describe() if endpoint is not None else "not configured"
    logger.info(
        "Session adoption is on: OpenAlgo uses TradingEngine's Zerodha login "
        "(source %s, re-read every %ds). Logging in to Zerodha from OpenAlgo is disabled.",
        describe,
        int(reread),
    )

    # First adopt right away, then the refresh job. A failure here never
    # blocks startup: the login page and the status endpoint carry the reason.
    try:
        run_cycle()
    except Exception:  # noqa: BLE001 — startup must not die on adoption
        logger.exception("The first session adoption cycle failed")

    if source is None:
        return
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.interval import IntervalTrigger

        scheduler = BackgroundScheduler()
        scheduler.add_job(
            run_cycle,
            IntervalTrigger(seconds=max(5, int(reread))),
            id="session_adoption_refresh",
            coalesce=True,
            max_instances=1,
            misfire_grace_time=30,
        )
        scheduler.start()
        _state["scheduler"] = scheduler
    except Exception:  # noqa: BLE001 — startup must not die on adoption
        logger.exception("Could not start the session adoption refresh job")


def run_cycle() -> None:
    """One adoption cycle. Never raises. Safe as an APScheduler job: it wraps
    the app context itself, and releases the calling thread's scoped sessions
    — a scheduler job never reaches ``teardown_appcontext`` (fd-audit rule)."""
    from utils.db_sessions import session_cleanup

    app = _state["app"]
    if app is None:
        return
    with app.app_context(), session_cleanup():
        try:
            outcome = _adopt_once()
        except Exception:  # noqa: BLE001 — a cycle failure must not kill the job
            logger.exception("Session adoption cycle failed")
            return
        if outcome in ("stored", "unchanged"):
            _start_order_updates_once(_state["username"])


def _start_order_updates_once(username: str | None) -> None:
    """Start the order-update feed for an adopted session, once per process.

    The boot scan (``order_update_service.start_order_update_adapters_on_boot``)
    starts the feed only for a session that a device signed in to since the
    rollover: for an ordinary login that is how the stored token is known to be
    today's. Under adoption the broker session is live with nobody signed in to
    OpenAlgo, so after a restart nothing started it and order updates stayed
    off until the next token changed.

    Adoption has just had the broker accept the token, which is the fact the
    boot scan infers from a sign-in, so it starts the feed itself: once, and
    only when none is running (a token change starts it through
    ``upsert_auth`` already, and a restart would drop the socket).
    """
    if not username or _state["order_updates_started"]:
        return
    try:
        from services.order_update_service import (
            get_order_update_status,
            start_order_update_adapter,
        )

        if username not in get_order_update_status():
            if not start_order_update_adapter(username, "zerodha"):
                return  # disabled, or it could not connect: retried next cycle
            logger.info("Order updates are on for the adopted Zerodha session.")
        _state["order_updates_started"] = True
    except Exception:  # noqa: BLE001 — order updates are an enhancement, not a dependency
        logger.exception("Could not start order updates for the adopted Zerodha session")


def _adopt_once() -> str | None:
    """One adoption cycle. Returns what the store step decided: ``stored``,
    ``unchanged``, ``deferred``, ``rejected``, or None when no token was
    adopted."""
    adopter: SessionAdopter | None = _state["adopter"]
    if adopter is None:
        return None
    username = _state["username"]
    api_key = _state["api_key"]
    try:
        session = adopter.adopt()
    except NoLiveSession as exc:
        # The normal "TradingEngine has not logged in / has not renewed" state.
        logger.info("%s", exc.message)
        return None
    except AdoptionError as exc:
        logger.warning("%s", exc.message)
        return None

    outcome = _verify_and_store(username, api_key, adopter, session)
    if outcome != "rejected":
        return outcome
    # The broker refused the token; give TradingEngine one chance to have
    # renewed it, and serve or refuse accordingly.
    try:
        session = adopter.adopt(force_read=True, reject=session.token)
    except NoLiveSession as exc:
        logger.info("%s", exc.message)
        return None
    except AdoptionError as exc:
        logger.warning("%s", exc.message)
        return None
    return _verify_and_store(username, api_key, adopter, session)


def _verify_and_store(username, api_key, adopter: SessionAdopter, session) -> str:
    """Probe the broker with the adopted token (read-only) and store it when it
    is new and accepted. Returns "stored", "unchanged" or "rejected"."""
    try:
        from utils.httpx_client import get_httpx_client

        client = get_httpx_client()
        response = client.get(
            KITE_PROFILE_URL,
            headers={
                "X-Kite-Version": "3",
                "Authorization": f"token {api_key}:{session.token}",
            },
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001 — the probe is best-effort
        logger.warning(
            "Could not verify the adopted Zerodha session with the broker (%s); "
            "it was not stored this cycle.",
            type(exc).__name__,
        )
        return "rejected"

    if response.status_code in (401, 403):
        return "rejected"
    data = None
    try:
        data = response.json()
    except ValueError:
        return "rejected"
    if response.status_code != 200 or not isinstance(data, dict) or data.get("status") != "success":
        logger.warning(
            "The adopted Zerodha session was not accepted by the broker; it was "
            "not stored this cycle."
        )
        return "rejected"

    profile = data.get("data") or {}
    broker_user_id = str(profile.get("user_id") or "").strip()
    bound = adopter.bound_client_id()
    if bound and broker_user_id and str(bound).strip().casefold() != broker_user_id.casefold():
        adopter.refuse_identity(session.token)
        logger.warning(
            "The broker identified the adopted token as belonging to a different "
            "account than the one bound in %s; it was refused and not stored.",
            BINDINGS_ENV,
        )
        return "rejected"

    auth_value = f"{api_key}:{session.token}"

    # The broker has just accepted this token in this very cycle.
    from database.auth_db import get_auth_token
    from utils.broker_keys import token_issued_since_rollover

    current = get_auth_token(username)
    changed = current != auth_value
    if not changed and token_issued_since_rollover(username, "zerodha"):
        adopter.state = "adopted"
        return "unchanged"

    # Commit it the way a login commits: holding the broker slot alone, so no
    # sign-in is mid-way through checking the stored session while it changes.
    from utils.broker_keys import BrokerKeysRefused, hold_login_slot, release_login_slot

    try:
        holder = hold_login_slot("zerodha", exclusive=True)
    except BrokerKeysRefused:
        # A login or a resume holds the slot this instant; it wins. The next
        # cycle (within the re-read interval) commits instead.
        logger.info(
            "A broker login is in progress; the adopted session is stored on the next cycle"
        )
        return "deferred"
    try:
        from database.auth_db import upsert_auth

        teardown = []
        if changed:
            # The feed teardown is deferred past the slot: network and process
            # work, run once the session is released, as a login does.
            upsert_auth(username, auth_value, "zerodha", defer=teardown)
        # Stored, or already stored but not dated today: date it now.
        _date_the_token(username)
    finally:
        release_login_slot(holder)
    for after in teardown:
        after()

    expires, derivation = adopter.expiry_of(session)
    if changed:
        logger.info(
            "Adopted TradingEngine's Zerodha login. The session is expected to stay "
            "valid until %s (%s).",
            _format_ist(expires),
            derivation,
        )
        return "stored"
    logger.info(
        "The adopted Zerodha login is accepted by the broker but was not recorded "
        "as today's session; recorded it now. It is expected to stay valid until %s.",
        _format_ist(expires),
    )
    return "unchanged"


def _date_the_token(username: str) -> None:
    """Record that the broker issued the stored Zerodha token this trading day.

    OpenAlgo dates a token by its latest successful ``oauth`` login record
    (``utils.broker_keys.token_issued_since_rollover``): not by when it was
    stored, and without asking the broker. An adopted token is one the broker
    has just accepted, so adoption leaves the same record a login does.

    Without it every "is this token from today?" check answers no. A sign-in
    then revoked the live token as expired and sent the trader to the broker
    page, where adoption's own guard refused the re-login (2026-12-13).
    """
    from database.auth_db import log_login_attempt

    log_login_attempt(
        username=username,
        device_info="session adopted from TradingEngine",
        status="success",
        login_type="oauth",
        broker="zerodha",
    )


def _resolve_username(app) -> str | None:
    """The platform's single user. OpenAlgo is single-user by design; the
    admin row is the one the adopted session is stored under."""
    try:
        from database.user_db import find_user_by_username

        with app.app_context():
            user = find_user_by_username()
        if user is None or not getattr(user, "username", ""):
            logger.error("No admin user exists yet; session adoption cannot store a session.")
            return None
        return user.username
    except Exception:  # noqa: BLE001 — visible, non-fatal
        logger.exception("Could not resolve the user for session adoption")
        return None


def _resolve_api_key() -> str | None:
    """The Kite Connect app api key from the same source the manual login uses.
    It MUST be TradingEngine's app key: the adopted token is bound to it, and a
    mismatch is caught by the broker probe, not guessed here."""
    try:
        from utils.config import get_broker_api_key

        api_key = (get_broker_api_key() or "").strip()
    except Exception:  # noqa: BLE001 — visible, non-fatal
        logger.exception("Could not read the broker api key for session adoption")
        return None
    if not api_key:
        logger.error(
            "BROKER_API_KEY is not set; session adoption cannot store a Zerodha "
            "session. Set it to TradingEngine's Kite Connect app key."
        )
        return None
    return api_key


def _env_seconds(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s is not a number; using the default of %gs.", name, default)
        return default
    return value if value > 0 else default


def _format_ist(expires) -> str:
    if expires is None:
        return "an unknown time"
    from broker.zerodha.session_adoption import IST

    return expires.astimezone(IST).strftime("%d-%b %Y %H:%M IST")
