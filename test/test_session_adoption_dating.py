"""An adopted Zerodha session must count as today's session.

Regression for the morning of 2026-12-13. Adoption stored TradingEngine's live
token and the broker accepted it, but nothing recorded that the broker had
ISSUED it that day. OpenAlgo dates a token by its latest successful ``oauth``
login record (``utils.broker_keys.token_issued_since_rollover``), never by when
it was stored and without asking the broker, so every "is this token from
today?" check answered no: the platform reported no logged-in broker, and
signing in revoked the live token as expired and sent the trader to the broker
page, where adoption's own guard then refused the re-login.

The first four tests run on the real store: the auth tables on a file of their
own, the real ``upsert_auth``, the real login record, the real staleness check
and the real sign-in resume. Only the broker is a stand-in. The rest pin the
commit's shape with the store replaced, so the order of the slot, the writes
and the feed teardown can be read exactly.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytz
from flask import Flask, g, session

import blueprints.auth as auth_module
import database.auth_db as auth_db
import services.session_adoption_service as adoption
import utils.auth_utils as auth_utils
import utils.broker_keys as broker_keys
import utils.httpx_client as httpx_client
from broker.zerodha.session_adoption import (
    AdoptionBindings,
    ExternalSession,
    SessionAdopter,
    SessionMode,
)
from database.engine_factory import create_db_engine
from utils.session import last_rollover_boundary

pytestmark = pytest.mark.usefixtures("rollover_half_a_day_away")

IST = pytz.timezone("Asia/Kolkata")
USER = "trader"
CLIENT_ID = "AB1234"
API_KEY = "appkey"
STORED = f"{API_KEY}:tok-live"


# ── the real store ──────────────────────────────────────────────────────────


@pytest.fixture
def auth_store(tmp_path, monkeypatch):
    """The auth tables on a file of their own."""
    from sqlalchemy.orm import scoped_session, sessionmaker

    engine = create_db_engine(f"sqlite:///{(tmp_path / 'openalgo.db').as_posix()}")
    scoped = scoped_session(sessionmaker(autocommit=False, autoflush=False, bind=engine))
    monkeypatch.setattr(auth_db, "engine", engine)
    monkeypatch.setattr(auth_db, "db_session", scoped)
    # Swapped by hand: monkeypatch reads the old value with getattr, and a
    # query property read on the declarative base itself raises.
    previous = auth_db.Base.__dict__["query"]
    auth_db.Base.query = scoped.query_property()
    auth_db.Base.metadata.create_all(engine)
    auth_db._session_revocation_cache.invalidate()
    auth_db.auth_cache.clear()
    broker_keys.forget_logged_in_broker()
    # The feed teardown reaches the ZeroMQ bus and the proxy's pools; it is
    # recorded here, and pinned in order by the tests below.
    torn_down = []
    monkeypatch.setattr(auth_db, "_tear_down_feed", lambda *args: torn_down.append(args))
    try:
        yield SimpleNamespace(session=scoped, torn_down=torn_down)
    finally:
        auth_db._session_revocation_cache.invalidate()
        auth_db.auth_cache.clear()
        broker_keys.forget_logged_in_broker()
        auth_db.Base.query = previous
        scoped.remove()
        engine.dispose()


class _Broker:
    """Answers the profile probe as Zerodha would for the tokens it accepts."""

    def __init__(self, *accepted, user_id=CLIENT_ID):
        self.accepted = set(accepted)
        self.user_id = user_id
        self.probes = 0

    def client(self):
        broker = self

        class _Response:
            def __init__(self, status_code, payload):
                self.status_code, self._payload = status_code, payload

            def json(self):
                return self._payload

        class _Client:
            def get(self, url, headers=None, timeout=None):
                broker.probes += 1
                token = headers["Authorization"].split(":", 1)[1]
                if token not in broker.accepted:
                    return _Response(403, {"status": "error", "error_type": "TokenException"})
                return _Response(200, {"status": "success", "data": {"user_id": broker.user_id}})

        return _Client()


def _adopting(token):
    """The adopter and the session ``_verify_and_store`` receives for ``token``."""
    now = datetime.now(IST)
    adopter = SessionAdopter(
        mode=SessionMode.ADOPT,
        broker_type="zerodha",
        account_id="zerodha",
        client_id=CLIENT_ID,
        source=None,
        now=lambda: now,
        bindings=AdoptionBindings({"zerodha": CLIENT_ID}),
    )
    live = ExternalSession(
        token=token,
        broker_type="zerodha",
        client_id=CLIENT_ID,
        expires_at=None,
        generated_at=now,
    )
    return adopter, live


def _use(monkeypatch, broker):
    monkeypatch.setattr(httpx_client, "get_httpx_client", lambda: broker.client())


def _oauth_logins():
    return auth_db.LoginAttempt.query.filter_by(
        username=USER, broker="zerodha", login_type="oauth", status="success"
    )


def test_an_adopted_session_is_todays_session(auth_store, monkeypatch):
    broker = _Broker("tok-live")
    _use(monkeypatch, broker)

    assert adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live")) == "stored"

    row = auth_db.Auth.query.filter_by(name=USER).one()
    assert auth_db.decrypt_token(row.auth) == STORED
    # The two answers that were "no" and "none" all morning:
    assert broker_keys.token_issued_since_rollover(USER, "zerodha") is True
    assert broker_keys.token_still_current(USER, "zerodha") is True
    assert broker_keys.live_broker() == "zerodha"
    latest = auth_db.LoginAttempt.query.order_by(auth_db.LoginAttempt.id.desc()).first()
    assert (latest.status, latest.login_type, latest.broker) == ("success", "oauth", "zerodha")
    # Stored as IST wall-clock, the way every other login record is.
    assert latest.timestamp.tzinfo is None
    assert abs(latest.timestamp - datetime.now(IST).replace(tzinfo=None)) < timedelta(minutes=1)


def _sign_in(monkeypatch):
    """The resume a sign-in performs, with the broker's answer and the session
    set-up taken as given. Returns what it revoked and what it resumed."""
    revoked, resumed = [], []

    monkeypatch.setattr(auth_utils, "begin_broker_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(auth_module, "_token_check", lambda broker, token: ("valid", ""))

    def _revoke(*args):
        revoked.append(args)
        return True

    def _resume(**kwargs):
        resumed.append(kwargs)
        g.broker_login_completed = True

    monkeypatch.setattr(auth_module, "_revoke_dead_session", _revoke)
    monkeypatch.setattr(auth_utils, "handle_auth_success", _resume)

    app = Flask(__name__)
    app.secret_key = "test-secret"
    with app.test_request_context("/auth/login", method="POST"):
        session["user"] = USER
        response = auth_module._try_resume_broker_session(USER)
    return revoked, resumed, response


def test_a_sign_in_resumes_the_adopted_session_instead_of_revoking_it(auth_store, monkeypatch):
    _use(monkeypatch, _Broker("tok-live"))
    adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live"))

    revoked, resumed, response = _sign_in(monkeypatch)

    assert revoked == []
    assert response is not None and response[1] == 200
    assert response[0].json["redirect"] == "/dashboard"
    assert [call["auth_token"] for call in resumed] == [STORED]


def test_without_that_record_the_same_sign_in_revokes_the_live_session(auth_store, monkeypatch):
    """The control: the record is the whole difference, not the stored token.

    This is the morning of 2026-12-13 reproduced: a token the broker accepts,
    stored, and no record saying it was issued today."""
    _use(monkeypatch, _Broker("tok-live"))
    adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live"))
    _oauth_logins().delete()
    auth_store.session.commit()

    assert broker_keys.live_broker() is None
    revoked, resumed, response = _sign_in(monkeypatch)

    assert len(revoked) == 1 and revoked[0][3] == "token_expired"
    assert resumed == [] and response is None


def test_a_session_the_broker_still_accepts_stays_todays_past_the_rollover(auth_store, monkeypatch):
    """Zerodha lets a token outlive OpenAlgo's 03:00 rollover until it is really
    withdrawn. While the broker keeps accepting it, adoption keeps it dated, so
    the platform does not stop on the clock alone."""
    _use(monkeypatch, _Broker("tok-live"))
    adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live"))
    # The rollover passes: the record now dates from before it.
    latest = auth_db.LoginAttempt.query.order_by(auth_db.LoginAttempt.id.desc()).first()
    latest.timestamp = (last_rollover_boundary() - timedelta(minutes=1)).replace(tzinfo=None)
    auth_store.session.commit()
    assert broker_keys.token_still_current(USER, "zerodha") is False

    writes = []
    monkeypatch.setattr(auth_db, "upsert_auth", lambda *args, **kwargs: writes.append(args) or 1)
    outcome = adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live"))

    assert outcome == "unchanged"
    assert writes == []  # the token did not change: the feed is left alone
    assert broker_keys.token_still_current(USER, "zerodha") is True
    assert broker_keys.live_broker() == "zerodha"
    assert _oauth_logins().count() == 2


def test_a_token_the_broker_refuses_is_neither_stored_nor_dated(auth_store, monkeypatch):
    _use(monkeypatch, _Broker())  # accepts nothing

    assert adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live")) == "rejected"
    assert _oauth_logins().count() == 0
    assert auth_db.Auth.query.filter_by(name=USER).first() is None


# ── the commit's shape, with the store replaced ─────────────────────────────


class _Events:
    """Every write adoption can make, in the order it makes them, and the two
    answers it reads first: what is stored, and whether that is dated today."""

    def __init__(self):
        self.list = []
        self.stored = None
        self.dated = False


@pytest.fixture
def events(monkeypatch):
    """The store replaced by a recording of each write, in order. The broker
    slot is real, so a holder's refusal is the real refusal."""
    state = _Events()
    monkeypatch.setattr(auth_db, "get_auth_token", lambda name, **kwargs: state.stored)
    monkeypatch.setattr(
        auth_db, "log_login_attempt", lambda **kwargs: state.list.append(("date", kwargs))
    )
    monkeypatch.setattr(broker_keys, "token_issued_since_rollover", lambda *args: state.dated)

    def upsert(name, token, broker, defer=None, **kwargs):
        state.list.append(("upsert", token))
        if defer is not None:
            defer.append(lambda: state.list.append(("teardown",)))
        return 1

    real_hold, real_release = broker_keys.hold_login_slot, broker_keys.release_login_slot
    state.hold_slot, state.release_slot = real_hold, real_release

    def hold(broker, exclusive=False):
        holder = real_hold(broker, exclusive)  # may refuse: then nothing is held
        state.list.append(("hold", broker, exclusive))
        return holder

    def release(holder):
        state.list.append(("release",))
        real_release(holder)

    monkeypatch.setattr(auth_db, "upsert_auth", upsert)
    monkeypatch.setattr(broker_keys, "hold_login_slot", hold)
    monkeypatch.setattr(broker_keys, "release_login_slot", release)
    return state


DATED = (
    "date",
    {
        "username": USER,
        "device_info": "session adopted from TradingEngine",
        "status": "success",
        "login_type": "oauth",
        "broker": "zerodha",
    },
)


def test_the_commit_holds_the_broker_slot_alone_and_tears_down_after_releasing_it(
    monkeypatch, events
):
    _use(monkeypatch, _Broker("tok-live"))

    assert adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live")) == "stored"

    assert events.list == [
        ("hold", "zerodha", True),
        ("upsert", STORED),
        DATED,
        ("release",),
        ("teardown",),
    ]


def test_an_unchanged_session_dated_today_writes_nothing_and_takes_no_slot(monkeypatch, events):
    _use(monkeypatch, _Broker("tok-live"))
    events.stored, events.dated = STORED, True

    assert adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live")) == "unchanged"
    assert events.list == []


def test_a_sign_in_in_progress_takes_precedence_and_the_commit_waits(monkeypatch, events):
    _use(monkeypatch, _Broker("tok-live"))
    # A resume holds the slot alone while it checks the stored session.
    theirs = events.hold_slot("zerodha", exclusive=True)
    try:
        outcome = adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live"))
    finally:
        events.release_slot(theirs)

    assert outcome == "deferred"
    assert events.list == []
    # The slot is the sign-in's no longer: the next cycle commits.
    assert adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live")) == "stored"
    assert events.list[:2] == [("hold", "zerodha", True), ("upsert", STORED)]


def test_an_undated_unchanged_session_is_dated_under_the_slot_without_a_rewrite(
    monkeypatch, events
):
    _use(monkeypatch, _Broker("tok-live"))
    events.stored, events.dated = STORED, False

    assert adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live")) == "unchanged"
    assert events.list == [("hold", "zerodha", True), DATED, ("release",)]


def test_a_refused_token_takes_no_slot_and_writes_nothing(monkeypatch, events):
    _use(monkeypatch, _Broker())

    assert adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live")) == "rejected"
    assert events.list == []


def test_the_slot_is_released_even_when_the_dating_write_fails(monkeypatch, events):
    _use(monkeypatch, _Broker("tok-live"))

    def failing(**kwargs):
        raise RuntimeError("the login record could not be written")

    monkeypatch.setattr(auth_db, "log_login_attempt", failing)
    with pytest.raises(RuntimeError):
        adoption._verify_and_store(USER, API_KEY, *_adopting("tok-live"))

    assert events.list == [("hold", "zerodha", True), ("upsert", STORED), ("release",)]
    # Free again: the next sign-in is not refused by a holder left behind.
    theirs = events.hold_slot("zerodha", exclusive=True)
    events.release_slot(theirs)


# ── order updates: adoption is the login, so it starts what a login starts ──
#
# The boot scan starts the order-update feed only for a session a device
# signed in to since the rollover. Under adoption the broker session is live
# with nobody signed in to OpenAlgo, so after a restart the feed stayed off
# until the next token changed (2026-12-13, 08:48 boot).


@pytest.fixture
def process(monkeypatch):
    """A fresh adoption process state, restored afterwards, and a stand-in for
    the order-update registry."""
    import services.order_update_service as order_update_service

    saved = dict(adoption._state)
    adoption._state.update(app=None, username=USER, order_updates_started=False)
    feed = SimpleNamespace(running={}, started=[])

    def start(user, broker):
        feed.started.append((user, broker))
        feed.running[user] = {"broker": broker, "connected": True}
        return True

    monkeypatch.setattr(order_update_service, "get_order_update_status", lambda: dict(feed.running))
    monkeypatch.setattr(order_update_service, "start_order_update_adapter", start)
    yield feed
    adoption._state.clear()
    adoption._state.update(saved)


def test_a_live_adopted_session_starts_order_updates_once_per_process(process):
    adoption._start_order_updates_once(USER)
    adoption._start_order_updates_once(USER)
    adoption._start_order_updates_once(USER)

    assert process.started == [(USER, "zerodha")]
    assert adoption._state["order_updates_started"] is True


def test_a_feed_the_boot_scan_already_started_is_not_restarted(process):
    process.running[USER] = {"broker": "zerodha", "connected": True}

    adoption._start_order_updates_once(USER)

    assert process.started == []
    assert adoption._state["order_updates_started"] is True


def test_a_feed_that_could_not_start_is_retried_on_a_later_cycle(process, monkeypatch):
    import services.order_update_service as order_update_service

    attempts = []
    monkeypatch.setattr(
        order_update_service,
        "start_order_update_adapter",
        lambda user, broker: attempts.append(user) or len(attempts) > 1,
    )

    adoption._start_order_updates_once(USER)
    assert adoption._state["order_updates_started"] is False
    adoption._start_order_updates_once(USER)

    assert attempts == [USER, USER]
    assert adoption._state["order_updates_started"] is True


def test_the_feed_starts_only_once_the_broker_has_accepted_the_token(process, monkeypatch):
    _use(monkeypatch, _Broker("tok-live"))
    outcomes = iter(["rejected", None, "deferred", "unchanged", "stored", "unchanged"])
    monkeypatch.setattr(adoption, "_adopt_once", lambda: next(outcomes))
    app = Flask(__name__)
    adoption._state["app"] = app

    # Refused, no live session, then a sign-in holding the slot: nothing is
    # known live, so nothing starts.
    for _ in range(3):
        adoption.run_cycle()
    assert process.started == []

    # The first cycle the broker accepts the token starts it.
    adoption.run_cycle()
    assert process.started == [(USER, "zerodha")]

    # A later change and later quiet cycles leave the socket alone.
    adoption.run_cycle()
    adoption.run_cycle()
    assert process.started == [(USER, "zerodha")]
