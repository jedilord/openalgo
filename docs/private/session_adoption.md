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
3. On a broker rejection of the current token: refuse re-serving it; if Redis
   still holds the same token, report "TradingEngine has not renewed yet"
   instead of retrying.
4. Manual broker login in the OpenAlgo UI is refused while adoption is enabled,
   with a trader-friendly message — an accidental mint must never kick
   TradingEngine offline.

## Live configuration (2026-12-13, working)

- TradingEngine's Redis publishes on host port **6380** (`trading-engine-redis-1`); the
  OpenAlgo compose service adds `host.docker.internal:host-gateway` and the URL uses
  that host — from inside the container `127.0.0.1` is the container itself.
- The adopted account is the TradingEngine `ABHI_PERSONAL_KITE_*` Zerodha account
  (client id `MI5379`); `BROKER_API_KEY` / `BROKER_API_SECRET` are that same Kite
  Connect app's credentials, read from TradingEngine's `.env`.
- `VALID_BROKERS=zerodha` was set alongside (OpenAlgo had no broker configured).
- Verified working: startup log "Session adoption is on", the stored auth equals
  TradingEngine's live token (`api_key:access_token`), and authenticated broker
  calls through OpenAlgo return live account data. Refresh cycles take the silent
  "unchanged" path — that is the multi-session resume invariant doing its job
  ("preserving live WebSocket feed, skipping pool teardown").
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
