# Session adoption: OpenAlgo borrows TradingEngine's Zerodha login

Private-branch design record (jedilord fork, `local/main` only — never merged to
marketcalls). Status: implemented on this branch.

## Problem

TradingEngine is the only system that logs in to the Zerodha account. Zerodha
allows one live session per client: a second login invalidates the first
(Atlas #2023: an Atlas mint made TE's `/v2/profile` return 400 nine seconds
later). OpenAlgo must go live against the same account at the same time as
TradingEngine without a second login, and without asking the user to type
credentials again.

## Solution: adopt, never mint

OpenAlgo reads the live session token that TradingEngine already holds in Redis
and stores it as its own auth. It never mints its own Zerodha session while
adoption is enabled. OpenAlgo must be configured with the SAME Kite Connect app
credentials (`BROKER_API_KEY` / `BROKER_API_SECRET`) that TradingEngine logs in
with — the access token is bound to the app, so the adopted token then serves a
literally identical session for both systems, concurrently, with no broker-side
disruption.

Source of truth, verified against TradingEngine's source
(`backend/app/core/standardized_token_manager.py`):

- Redis key `token:<broker>:<client_id>`, each part sanitised with
  `[^a-zA-Z0-9_-]` -> `_` (broker name lower-cased first).
- Value: JSON object `{"access_token", "expires_at" (ISO-8601, IST),
  "generated_at", "broker_type", "client_id"}` — or a legacy bare token string.
- The key carries a TTL from the record's expiry. The token really dies at the
  daily invalidation; the working expiry is the earlier of the record's
  `expires_at` and `generated_at + 20h`.
- The Zerodha client id is the broker USER id.

Precedent: `atlas_core/brokers/adoption.py` (#2032). The safety properties
ported from it: read-only transport (AUTH/SELECT/GET only, raw socket, no Redis
client library), fail-closed modes, operator-only bindings, 60 s re-read so a
morning re-login in TradingEngine is picked up without waiting for a broker
rejection, a rejection-loop guard, IST-aware naive datetime handling, and no
secret ever reaching a message, a repr or a log line.

## Modules on this branch

| Module | Role |
| --- | --- |
| `broker/zerodha/session_adoption.py` | Pure logic: key builder, record parsing, expiry rules, typed refusals, the adopter coordinator. No I/O. |
| `broker/zerodha/redis_token_source.py` | The read-only transport: AUTH/SELECT/GET only, one short-lived connection per fetch, 3 s timeout, 64 KB reply cap, closed in `finally`. |
| `services/session_adoption_service.py` | Orchestrator: env config, adopt-verify-store flow, the periodic refresh, the startup adopt, status surface. |
| `test/test_session_adoption_*.py` | The safety matrix, no network and no Redis needed (transport is injected). |

## Configuration (added to the private `.env`)

- `SESSION_ADOPT_MODE` — `mint` (default; today's behaviour, service idle),
  `adopt` (borrow from TradingEngine), anything else = blocked (fail closed).
- `SESSION_ADOPT_REDIS_URL` — `redis://[user:pass@]host[:port][/db]` of the
  TradingEngine token store. The URL carries the password: it is read from env
  only, never logged, and described as `host:port/db` only.
- `SESSION_ADOPT_BINDINGS` — operator-only JSON `{"zerodha": "<Zerodha user
  id>"}`. Identity comes from here, never from any store. Unset or malformed =
  nothing may be fetched.
- `SESSION_ADOPT_REREAD_SECONDS` (60) and `SESSION_ADOPT_TIMEOUT_SECONDS` (3).

`BROKER_API_KEY` / `BROKER_API_SECRET` must be TradingEngine's Kite Connect app
credentials for adoption to work; a mismatch is detected by the verification
probe and refused with a clear message.

## Runtime flow

1. App startup (after DB + schedulers) runs one adopt, then schedules the
   60 s re-read. Idle unless `SESSION_ADOPT_MODE=adopt`.
2. Each cycle: fetch the record, verify identity and expiry, run one read-only
   `/user/profile` probe through the shared httpx client. If the probe answers
   with the expected user id and the token differs from what is stored, write
   `upsert_auth(username, f"{BROKER_API_KEY}:{token}", broker="zerodha")` — the
   existing token-change gate then refreshes the pooled feed automatically.
   Either way, make sure the token is dated (next section).
3. On a broker rejection of the current token: refuse re-serving it; if Redis
   still holds the same token, report "TradingEngine has not renewed yet"
   instead of retrying.
4. Manual broker login in the OpenAlgo UI is refused while adoption is enabled,
   with a trader-friendly message — an accidental mint must never kick
   TradingEngine offline.

## Dating the token: an adopted session must count as today's

OpenAlgo does not ask the broker whether a stored token is from today. It dates
a token by the newest successful `oauth` row in `login_attempts`
(`utils/broker_keys.token_issued_since_rollover`): issued before the last
03:00 IST boundary means dead, whatever is stored. `token_still_current` feeds
the sign-in resume (`blueprints/auth._try_resume_broker_session`), the
order-update adapter's start at boot and `live_broker()`.

The first version of adoption stored the token and wrote no such row. The
result on 2026-12-13: the token was stored, unrevoked and accepted by Zerodha,
and `live_broker()` was still `None`; a sign-in logged "from before the
rollover", revoked the live token, redirected to the broker page, and the
adoption guard refused the re-login there. The platform was unusable while the
broker session was perfectly good.

So adoption leaves the same record a login does (`log_login_attempt`,
`login_type="oauth"`, `device_info="session adopted from TradingEngine"`):

- whenever it stores a changed token;
- whenever the stored token is unchanged, the broker has just accepted it in this
  cycle, and it is not dated today. Zerodha lets a token outlive the 03:00
  boundary until it actually withdraws it, and while the broker keeps accepting
  it the platform should not stop on the clock alone.

Both writes happen holding the broker slot alone (`hold_login_slot(...,
exclusive=True)`), the way a sign-in's resume does, and the feed teardown runs
after the slot is released. A sign-in holding the slot wins the instant; the
commit waits for the next cycle (`deferred`).

Guarded by `test/test_session_adoption_dating.py` on the real auth tables,
including the control that reproduces the morning: the same sign-in, with the
record removed, revokes the session.

## Order updates after a restart

The order-update feed (broker post-backs relayed to the dashboard) is started at
boot by `order_update_service.start_order_update_adapters_on_boot`, but only
for a session that a device signed in to since the rollover
(`utils/session.has_login_this_trading_session`): for an ordinary login that
sign-in is how the stored token is known to be today's. It is a third
predicate, separate from the two above.

Under adoption the broker session is live with nobody signed in to OpenAlgo, so
after a restart that scan started nothing, and order updates stayed off until
the next token changed (boot of 2026-12-13, 08:48). Adoption now starts the
feed itself, once per process, on the first cycle in which the broker accepts
the token (`_start_order_updates_once`): never restarting one the boot scan or
a sign-in already started, and retrying on a later cycle if the socket could
not open. A token change still starts it through `upsert_auth`.

The lesson generalises: adoption is the login, so anything a login triggers
the adopted session must trigger too. Three such things have been found so far
- dating the token, holding the broker slot, and the order-update feed - each
by a different predicate in a different module.

## The shape of a token's day (observed 13-Dec-2026)

TradingEngine renews Zerodha twice each morning, at about 04:00 and 06:00 IST
(it did so the day before adoption existed as well). Zerodha withdraws the
first one — observed between 05:08 and 05:09 IST that day — and the 06:00 one
lasts until the next morning's withdrawal.

- From TE's second renewal until the next withdrawal, OpenAlgo is on the live
  session, which covers the whole trading day.
- Between the withdrawal and TE's next renewal, OpenAlgo reports that
  TradingEngine has not renewed. Select Broker shows the session as ended.
  Nothing to fix on the OpenAlgo side: it follows TE within one re-read (60 s)
  of TE logging in.
- TE's first renewal lands before the withdrawal, so the token it mints is
  short-lived; and on that morning TE's own re-login for this account logged
  `zerodha_reauth login FAILED (success=True, message=Login successful)`. Both
  are TradingEngine's to look at; adoption only reads what TE publishes.

## Live configuration (2026-12-13)

- TradingEngine's Redis publishes on host port **6380** (`trading-engine-redis-1`); the
  OpenAlgo compose service adds `host.docker.internal:host-gateway` and the URL uses
  that host — from inside the container `127.0.0.1` is the container itself.
- The adopted account is the TradingEngine `ABHI_PERSONAL_KITE_*` Zerodha account
  (client id `MI5379`). OpenAlgo's own `BROKER_API_KEY` / `BROKER_API_SECRET` were
  already that same Kite Connect app's credentials; nothing about the broker keys
  changed. `VALID_BROKERS` is the original full list (29 brokers, Zerodha among
  them).
- **`.env` format.** Upstream writes keys as `NAME = 'value'` (spaces, quotes).
  A check for `^NAME=` does not find them, and appending a second `NAME=value`
  does not add a setting: `load_dotenv(override=True)` lets the last definition
  win, silently. On 2026-12-13 exactly that narrowed `VALID_BROKERS` from 29
  brokers to one until the duplicates were removed. Read the file with a pattern
  that allows the spaces, and never define a key twice.
- Verified working: startup log "Session adoption is on"; `live_broker()` is
  `zerodha` and `token_still_current` is true; a stored token equal to
  TradingEngine's live token; authenticated broker calls through OpenAlgo return
  live account data. Refresh cycles take the silent "unchanged" path — that is
  the multi-session resume invariant doing its job ("preserving live WebSocket
  feed, skipping pool teardown").
- After a sign-in that found no live broker session, **Open Dashboard** on the
  Zerodha card of Select Broker joins the adopted session
  (`POST /auth/broker/resume`). A Zerodha login from that page is refused by
  design while adoption is enabled.
- Enabling after a change: `docker compose up -d --build` (the .env is bind-mounted
  and read at process start; code changes need the rebuild).

## What it deliberately does not do

- No TOTP, no browser automation, no credential capture in OpenAlgo.
- No writes of any kind to TradingEngine's Redis (three read commands, by
  construction).
- No behaviour change unless `SESSION_ADOPT_MODE=adopt` is set.

## Failure posture (fail closed)

- Source down / wrong password / timeout / malformed: adoption refuses; the
  previously stored token keeps serving until it expires; no auto-revoke.
- No live session (TradingEngine has not logged in / token expired): the login
  page says TradingEngine is the one that logs in, and OpenAlgo picks it up
  within a minute of it appearing.
- TradingEngine down: trading pauses until it is back. TradingEngine owns the
  login; this is the accepted trade-off.
