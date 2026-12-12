"""Session adoption: the record parser, expiry rules and mode resolution.

The safety matrix ported from Atlas adoption (#2032), trimmed to the Zerodha
record format verified against TradingEngine's ``token_cache_key`` writer.
Pure tests: no network, no Redis, no app context.
"""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from broker.zerodha.session_adoption import (
    BINDINGS_ENV,
    IST,
    SOURCE_URL_ENV,
    AdoptionBindings,
    BindingRefused,
    ExternalSession,
    IdentityMismatch,
    MalformedRecord,
    NoLiveSession,
    SessionAdopter,
    SessionMode,
    SourceNotConfigured,
    SourceUnavailable,
    adopted_expiry,
    bindings_from_env,
    derive_zerodha_expiry,
    outgoing_token_key,
    parse_aware,
    parse_outgoing_record,
    resolve_session_mode,
)

UTC = UTC


def _utc(*args):
    return datetime(*args, tzinfo=UTC)


# ── the key ──────────────────────────────────────────────────────────────


def test_key_matches_tradingengines_token_cache_key():
    # The exact shape of TradingEngine's writer, sanitiser and all.
    assert outgoing_token_key("zerodha", "AB1234") == "token:zerodha:AB1234"
    assert outgoing_token_key("ZERODHA", "ab.1234") == "token:zerodha:ab_1234"
    assert outgoing_token_key("Zerodha", "a b/c") == "token:zerodha:a_b_c"


# ── mode resolution: fail closed ─────────────────────────────────────────


def test_mode_resolution():
    assert resolve_session_mode(None) is SessionMode.MINT
    assert resolve_session_mode("") is SessionMode.MINT
    assert resolve_session_mode("mint") is SessionMode.MINT
    assert resolve_session_mode("adopt") is SessionMode.ADOPT
    assert resolve_session_mode("ADOPT_OUTGOING") is SessionMode.ADOPT
    # A typo must never silently re-enable the login that kicks TE offline.
    assert resolve_session_mode("adppt") is SessionMode.INVALID
    assert resolve_session_mode("true") is SessionMode.INVALID


# ── the record ───────────────────────────────────────────────────────────


def _record(**overrides):
    body = {
        "access_token": "tok-abc123",
        "expires_at": "2026-12-12T06:00:00",
        "generated_at": "2026-12-11T10:00:00",
        "broker_type": "zerodha",
        "client_id": "AB1234",
    }
    body.update(overrides)
    import json

    return json.dumps(body)


def test_parses_the_standard_record_with_naive_ist_times():
    session = parse_outgoing_record(_record(), broker_type="zerodha", client_id="AB1234")
    assert session.token == "tok-abc123"
    # Naive timestamps are read as IST, never as UTC.
    assert session.expires_at == datetime(2026, 12, 12, 6, 0, tzinfo=IST)
    assert session.generated_at == datetime(2026, 12, 11, 10, 0, tzinfo=IST)


def test_parses_the_legacy_bare_token():
    session = parse_outgoing_record("eyABCDEF12345678", broker_type="zerodha", client_id="AB1234")
    assert session.token == "eyABCDEF12345678"
    assert session.expires_at is None


def test_refuses_records_that_are_not_tokens_or_json():
    with pytest.raises(MalformedRecord):
        parse_outgoing_record("not a token at all", broker_type="zerodha", client_id="AB1234")
    with pytest.raises(MalformedRecord):
        parse_outgoing_record('["tok-abc123"]', broker_type="zerodha", client_id="AB1234")
    with pytest.raises(MalformedRecord):
        parse_outgoing_record("   ", broker_type="zerodha", client_id="AB1234")
    with pytest.raises(MalformedRecord):
        parse_outgoing_record(_record(access_token="  "), broker_type="zerodha", client_id="AB1234")


def test_refuses_another_accounts_record():
    with pytest.raises(IdentityMismatch):
        parse_outgoing_record(
            _record(client_id="OTHER1"), broker_type="zerodha", client_id="AB1234"
        )
    with pytest.raises(IdentityMismatch):
        parse_outgoing_record(
            _record(broker_type="dhan"), broker_type="zerodha", client_id="AB1234"
        )


def test_the_record_never_leaks_its_token_through_repr():
    session = parse_outgoing_record(_record(), broker_type="zerodha", client_id="AB1234")
    assert "tok-abc123" not in repr(session)


# ── expiry: earlier of record and daily invalidation ─────────────────────


def test_zerodha_invalidation_is_next_0600_ist_strictly_after_mint():
    # 23:00 UTC is 04:30 IST next day; the same IST day's 06:00 follows.
    assert derive_zerodha_expiry(_utc(2026, 12, 10, 23, 0)) == datetime(
        2026, 12, 11, 6, 0, tzinfo=IST
    )
    # Minted 07:00 IST: today's 06:00 has passed, so the next day's.
    assert derive_zerodha_expiry(_utc(2026, 12, 11, 7, 0)) == datetime(
        2026, 12, 12, 6, 0, tzinfo=IST
    )


def test_expiry_takes_the_earlier_bound():
    session = parse_outgoing_record(_record(), broker_type="zerodha", client_id="AB1234")
    # The record claims 06:00 on the 12th; the derivation from the 10:00 IST
    # mint says 06:00 on the 12th too. Either way the earlier one wins.
    expires, why = adopted_expiry(session, now=_utc(2026, 12, 11, 12, 0))
    assert expires == datetime(2026, 12, 12, 6, 0, tzinfo=IST)
    assert "TradingEngine" in why

    # A record with an absurdly late expiry is cut down by the derivation.
    session = parse_outgoing_record(
        _record(expires_at="2027-01-01T00:00:00"), broker_type="zerodha", client_id="AB1234"
    )
    expires, _ = adopted_expiry(session, now=_utc(2026, 12, 11, 12, 0))
    assert expires == datetime(2026, 12, 12, 6, 0, tzinfo=IST)


def test_an_expired_record_is_not_served():
    session = parse_outgoing_record(_record(), broker_type="zerodha", client_id="AB1234")
    later = _utc(2026, 12, 13, 0, 0)
    expires, _ = adopted_expiry(session, now=later)
    assert expires is not None and later >= expires


# ── bindings: operator-only identity ─────────────────────────────────────


def test_bindings_fail_closed(monkeypatch):
    monkeypatch.delenv(BINDINGS_ENV, raising=False)
    assert bindings_from_env().bound_client_id("zerodha") is None
    monkeypatch.setenv(BINDINGS_ENV, "{not json")
    assert bindings_from_env().bound_client_id("zerodha") is None
    monkeypatch.setenv(BINDINGS_ENV, '{"zerodha": "AB1234"}')
    bindings = bindings_from_env()
    assert bindings.bound_client_id("zerodha") == "AB1234"
    assert bindings.allows("zerodha", "AB1234")
    assert not bindings.allows("zerodha", "OTHER1")


# ── the coordinator ──────────────────────────────────────────────────────


class _FakeSource:
    def __init__(self, answer):
        self.answer = answer
        self.calls = 0

    def fetch(self, broker_type, client_id):
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _session(token="tok-abc123", generated=None):
    return ExternalSession(
        token=token,
        broker_type="zerodha",
        client_id="AB1234",
        expires_at=None,
        generated_at=generated,
    )


def _adopter(source_answer, *, bindings="default", now=None, reread=60.0):
    clock = {"now": now or _utc(2026, 12, 11, 12, 0)}

    def now_fn():
        return clock["now"]

    if bindings == "default":
        # Explicit, not env-derived: coordinator tests must not depend on
        # the operator environment.
        bindings = AdoptionBindings({"zerodha": "AB1234"})

    return (
        SessionAdopter(
            mode=SessionMode.ADOPT,
            broker_type="zerodha",
            account_id="zerodha",
            client_id="AB1234",
            source=source_answer
            if isinstance(source_answer, _FakeSource)
            else _FakeSource(source_answer),
            now=now_fn,
            reread_seconds=reread,
            bindings=bindings,
        ),
        clock,
    )


def test_adopt_returns_a_live_session_and_caches_within_the_reread_window():
    source = _FakeSource(_session(generated=_utc(2026, 12, 11, 10, 0)))
    adopter, clock = _adopter(source)
    first = adopter.adopt()
    assert first.token == "tok-abc123"
    assert adopter.state == "adopted"
    clock["now"] = clock["now"] + timedelta(seconds=30)
    assert adopter.adopt() is first
    assert source.calls == 1


def test_a_reread_after_the_window_picks_up_a_rotated_token():
    source = _FakeSource(_session(token="tok-1x", generated=_utc(2026, 12, 11, 10, 0)))
    adopter, clock = _adopter(source)
    adopter.adopt()
    clock["now"] = clock["now"] + timedelta(seconds=61)
    source.answer = _session(token="tok-2y", generated=_utc(2026, 12, 12, 5, 0))
    assert adopter.adopt().token == "tok-2y"
    assert source.calls == 2


def test_source_absent_means_no_live_session():
    adopter, _ = _adopter(None)
    with pytest.raises(NoLiveSession):
        adopter.adopt()


def test_source_transport_failure_is_never_no_session():
    adopter, _ = _adopter(SourceUnavailable("unreachable", transient=True))
    with pytest.raises(SourceUnavailable):
        adopter.adopt()
    assert adopter.source_failures == 1


def test_an_unbound_account_never_fetches():
    seen = []

    class _Spy(_FakeSource):
        def fetch(self, broker_type, client_id):
            seen.append(client_id)
            return _session()

    adopter, _ = _adopter(_Spy([]), bindings=AdoptionBindings({"other": "AB1234"}))
    with pytest.raises(BindingRefused):
        adopter.adopt()
    assert seen == []


def test_a_rejected_token_is_not_reserved_until_the_source_serves_a_new_one():
    source = _FakeSource(_session(token="tok-dead", generated=_utc(2026, 12, 11, 10, 0)))
    adopter, clock = _adopter(source)
    with pytest.raises(NoLiveSession):
        # The broker just refused tok-dead; the source still serves it.
        adopter.adopt(force_read=True, reject="tok-dead")
    # A later plain re-read of the same token must not flip back to adopted.
    clock["now"] = clock["now"] + timedelta(seconds=61)
    with pytest.raises(NoLiveSession):
        adopter.adopt()
    # TradingEngine renewed: the new token supersedes the refusal.
    source.answer = _session(token="tok-live", generated=_utc(2026, 12, 12, 5, 30))
    assert adopter.adopt().token == "tok-live"


def test_identity_refusal_sticks_until_the_token_changes():
    source = _FakeSource(_session(token="tok-wrong", generated=_utc(2026, 12, 11, 10, 0)))
    adopter, clock = _adopter(source)
    adopter.refuse_identity("tok-wrong")
    with pytest.raises(IdentityMismatch):
        adopter.adopt()
    clock["now"] = clock["now"] + timedelta(seconds=61)
    source.answer = _session(token="tok-right", generated=_utc(2026, 12, 12, 5, 30))
    assert adopter.adopt().token == "tok-right"


def test_invalid_mode_blocks_even_a_valid_source():
    source = _FakeSource(_session(generated=_utc(2026, 12, 11, 10, 0)))
    adopter, _ = _adopter(source)
    adopter.mode = SessionMode.INVALID
    with pytest.raises(SourceNotConfigured):
        adopter.adopt()
    assert source.calls == 0


def test_describe_never_carries_the_token():
    source = _FakeSource(_session(token="tok-secret-xyz", generated=_utc(2026, 12, 11, 10, 0)))
    adopter, _ = _adopter(source)
    adopter.adopt()
    dumped = str(adopter.describe())
    assert "tok-secret-xyz" not in dumped


# ── env surface naming stays stable ──────────────────────────────────────


def test_env_variable_names_are_the_documented_ones():
    from broker.zerodha.session_adoption import (
        BINDINGS_ENV as B,
    )
    from broker.zerodha.session_adoption import (
        SESSION_SOURCE_ENV as M,
    )
    from broker.zerodha.session_adoption import (
        SOURCE_URL_ENV as U,
    )

    assert M == "SESSION_ADOPT_MODE"
    assert U == "SESSION_ADOPT_REDIS_URL"
    assert B == "SESSION_ADOPT_BINDINGS"
