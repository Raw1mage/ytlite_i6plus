# BR_20260930_decouple-shared-opencode-gauth

- Status: open
- Reported: 2026-09-30 by user (ruling), spun off from BR_20260929_subscriptions-refresherror
- Owner: ytlite duty officer (★main)

## Problem

ytlite.sob.com.tw is a standalone site that now runs on dockerlab (192.168.100.141), yet its Google auth still depends on the opencode platform token from the WSL host:
- `webbox/src/middleware/main.py:116,280-364`: `get_shared_gauth_creds` reads opencode's gauth.json (GAUTH_PATH, `/app/data/gauth.json`, `/app/config/opencode/gauth.json`), and `get_creds` (~:366) prefers it over the user's own session login.
- `webbox/docker-compose.yml:70` mounts `/home/pkcs12/.config/opencode:/app/config/opencode:ro`. That path does not exist on dockerlab (checked 2026-09-30: the directory in the container is empty).
- `scripts/deploy.sh:139-148` scp's the WSL opencode gauth.json to dockerlab on every production deploy.

After the move, nothing keeps the dockerlab copy fresh, and the refresh token dies after 7 days (consent screen in Testing mode). The site cannot keep itself authenticated.

## User ruling (2026-09-30)

Remove the shared opencode login entirely. ytlite authenticates only through its own OAuth login flow (`/login`, session creds in SESSION_DIR). No dependency on WSL or opencode.

## Scope

- Delete the shared-gauth path: `get_shared_gauth_creds`, `_build_and_refresh_shared_creds`, the `_shared_creds_*` cache, `GAUTH_PATH`, and the shared branch in `get_creds`.
- Remove the opencode mount from `webbox/docker-compose.yml` and the gauth sync from `scripts/deploy.sh`.
- Remove stale docs and comments that describe the shared SSO (e.g. "SSOT on cms.thesmart.cc").
- Keep the phase 1-4 behaviour that still applies to session creds: RefreshError / 401 → auth_expired, login_required → /login link, scrubbed logs.
- Prod `/opt/ytlite_v3/user_db/gauth.json` is left in place until the user confirms own-login works, then removed (DO-authorized step).

## Acceptance

- No code path reads gauth.json; grep for `gauth` in webbox/ and scripts/ is empty or limited to comments explaining the removal.
- `/login` on https://ytlite.sob.com.tw completes the OAuth round trip: the redirect URI is registered for client 365331730319-nsn3…, and session creds are persisted in SESSION_DIR on dockerlab.
- After the user logs in, `/api/subscriptions` returns the list. Before login, it returns `login_required: true` and the UI shows the /login link.
- py_compile passes and `webbox/src/middleware/test_ai_studio.py` passes.
- Independent VANS review before commit.

## Handler result + DO check (2026-09-30)

- The code removal is done, uncommitted (5 files, +18/-119). DO confirmed: the shared-gauth functions and imports are gone; the opencode mount and the deploy sync are removed.
- DEPLOY BLOCKER, DO-verified:
  - The prod container has `CLIENT_BASE_URL=https://cms.thesmart.cc/ytlite`, from the defaults at `BUILD/compose.release.yaml:64`, `webbox/docker-compose.yml:74` and `main.py:100`. `/opt/ytlite/.env` has no override.
  - So `/login` sends `redirect_uri=https://cms.thesmart.cc/ytlite/oauth2callback`, and the OAuth return leg goes through the WSL gateway.
  - A login started on ytlite.sob.com.tw also loses its host-only session cookie, so the callback fails with "Session state missing".
  - This is masked today only because the shared gauth keeps get_creds valid.
- Required before deploy:
  - (a) The user registers `https://ytlite.sob.com.tw/ytlite/oauth2callback` on OAuth client 365331730319-nsn324jfgc9m19bpq88kj3p9920bul9h.
  - (b) `CLIENT_BASE_URL` defaults to `https://ytlite.sob.com.tw/ytlite` in both compose files and main.py:100.
- Also found, pre-existing: `main.py:88` `SessionMiddleware(secret_key="YOUR_SECRET_KEY_HERE")`. A hardcoded session-signing key becomes the only auth boundary once shared gauth is gone.

## Correction: original setup (DO-measured 2026-09-30, user-confirmed)

- ytlite.sob.com.tw originally served at the ROOT, with its own OAuth client in GCP project Project-Raw (gen-lang-client-0547623915):
  - client `134400565981-4q4umuvvct9obp4gd728c231c10jv9no`;
  - Console redirect URIs: `https://ytlite.sob.com.tw/oauth2callback`, `http://localhost:1214/oauth2callback`, `http://127.0.0.1:1214/oauth2callback`.
  - Its consent screen is in Testing mode with 8 test users. Publish is disabled until the Branding page is completed.
- The `/ytlite` subpath and the Thesmart client were grafted on 2026-09-08:
  - commit 976e534 "migrate to OpenCode Gateway routing registry (/ytlite)" set `ROOT_PATH` default `/ytlite` and `CLIENT_BASE_URL` default `https://cms.thesmart.cc/ytlite`;
  - on dockerlab, `client_secret.json` (Thesmart client 365331730319-nsn3…) replaced the sob client, whose file is kept as `client_secret.json.bak_sob_com_tw` (both dated Sep 8 13:00).
- The Thesmart client (named "cms.thesmart.cc", consent screen In production) has no ytlite redirect URI registered. Session /login has therefore never worked in prod since 09-08; only the shared opencode gauth kept it alive.
- The phase-2 design (per-host allowlist `https://ytlite.sob.com.tw/ytlite,https://cms.thesmart.cc/ytlite`) is WRONG and must not be deployed as is.
  - Target: ytlite.sob.com.tw at root, with the Project-Raw client and redirect `https://ytlite.sob.com.tw/oauth2callback`.
  - Pending user ruling on whether the cms.thesmart.cc/ytlite route is kept.

## User ruling 2026-09-30 (supersedes the phase-5 "remove cms entry" direction)

- Two independent entries, served by ONE container with shared data:
  - `https://ytlite.sob.com.tw/`: root path, own login via the Project-Raw client, redirect `https://ytlite.sob.com.tw/oauth2callback`.
  - `https://cms.thesmart.cc/ytlite/`: the `/ytlite` subpath via the opencode gateway route. Auth is handled by the cms.thesmart.cc platform (gauth); ytlite does NOT manage it.
- Implication: the path prefix is derived per request (`/ytlite` when the request arrives with that prefix, else root), not from one global ROOT_PATH.
  - The gateway `/ytlite` route and registry entry stay.
  - The OAuth allowlist is `https://ytlite.sob.com.tw` only.
  - No gauth file or sync in ytlite.
- VANS R3 H1 (the first-migration tar overwrites the restored client) is to be fixed. H2 and H3 are moot, because /ytlite keeps working.

## VANS R4 + user ruling 2026-09-30 (phase 7)

- VANS R4: PASS-WITH-FINDINGS. The dual-entry refactor is correct.
  - J1: the gateway publishes `/ytlite` with `auth:0`, so the cms platform does not authenticate it. Without shared gauth, the cms entry has no credentials, and its /login links dead-end at 400.
  - J2, pre-existing since 976e534: non-fetch absolute URLs bypass the prefix on the cms entry: base.html:3008, :2449, :2452 and main.py:1104 `stream_url`.
- User ruling:
  - The cms entry KEEPS reading the platform gauth.json. ytlite.sob.com.tw uses its own login only.
  - Fix J2 in this BR.
- DO design constraints for phase 7:
  - Shared gauth is used ONLY for the cms entry. It is selected by an explicit base allowlist (e.g. `SHARED_GAUTH_BASE_URLS=https://cms.thesmart.cc/ytlite`), not by prefix alone, so the sob-host `/ytlite` mirror never gets the platform account.
  - The shared gauth token is issued by the Thesmart client (365331730319-nsn3...). It must be refreshed with that client's id/secret, NOT with client_secret.json, which becomes Project-Raw. The Thesmart client is kept on the remote as a fixed-name file.
  - On the cms entry, /login links are hidden, because login is not offered there.
  - How gauth.json reaches dockerlab: sync on every production deploy, as in 7b04b70. A periodic sync is pending a user ruling.
- Pre-existing exposure (unchanged by this BR): `auth:0` on the cms route means anyone reaching https://cms.thesmart.cc/ytlite/ acts as the platform account.

## Phase 7 + user rulings 2026-09-30

- User ruling: NO periodic gauth.json sync. The refresh_token self-renews the access token; re-sync only happens on a production deploy (e.g. after the platform re-logs in or the grant is revoked).
- No write-back of refreshed access tokens: accepted. The F2 in-memory cache refreshes once per process start, which costs one extra refresh call and nothing else.
- Project-Raw OAuth consent screen published by DO via VNC on 2026-09-30 (status 實際運作中, user type 外部, no verification demanded). Pre-publish check: https://ytlite.sob.com.tw/ and /privacy both returned 200.
- Phase 7 handler DONE: local, uncommitted. DO re-ran py_compile rc=0 and bash -n rc=0 and confirmed the symbols. Sent to VANS R5.

## VANS R5 (phase 7): PASS-WITH-FINDINGS

- All 5 user rulings hold (shared gauth cms-only with no fallback; sob session-only; no cms login link; J2 prefixes; per-deploy sync only).
- K1 LOW: shared creds built with a missing/wrong client_secret_cms.json are cached under a key that excludes the client file, so a manual client fix needs a restart or a gauth re-sync.
- K2 LOW UX: cms entry renders a Logout link that only clears the ytlite session; the platform account stays active.
- I1 INFO: shared-gauth selection is by Host + XFP; LAN clients can spoof it, which adds nothing beyond the public auth:0 route.
- I2 INFO unverified: the starlette default cookie name "session" may collide with a cms platform cookie.
- I3 INFO: the deploy.sh `status` target lost its gateway-route print.

## Phase 8 + VANS R6: PASS

- Phase 8 fixes R5 K1 (no cache without a loadable Thesmart client, main.py:426-430) and K2 (cms entry shows neither Login nor Logout, base.html:647/655/684/690).
- VANS R6: PASS. L1 INFO: index.html:83-85 has a dead, ungated 401 -> /login redirect (/api/videos never returns 401); optional follow-up.
- User authorized; DO committed 9583e37.

## Deploy 9583e37 (2026-09-30): OK

- Handler ran `scripts/deploy.sh production`, rc=0. It created client_secret_cms.json from the then-Thesmart client_secret.json, then restored the Project-Raw client_secret.json. .env holds SUBPATH_PREFIX=/ytlite, OAUTH_ALLOWED_BASE_URLS=https://ytlite.sob.com.tw and SHARED_GAUTH_BASE_URLS=https://cms.thesmart.cc/ytlite; ROOT_PATH was dropped. The container ytlite-middleware:9583e37 is healthy, and the gateway /ytlite route is published.
- DO independent live check:
  - sob / 200, /privacy 200;
  - sob /login 307 with client_id=134400565981-4q4umu... and redirect_uri=https://ytlite.sob.com.tw/oauth2callback;
  - cms /ytlite/ 200, /ytlite/login 400;
  - cms /ytlite/api/subscriptions returned 86 subscriptions with no error.
- Pending: user's real Google login on ytlite.sob.com.tw (subscriptions load and Logout shows). The first shared-gauth refresh with the real client_secret_cms.json has not happened yet, because the synced access token was still valid.

## Known constraint

The session refresh tokens issued by the same OAuth client are also subject to the 7-day Testing-mode lifetime. Publishing the consent screen (GCP project gen-lang-client-0857568615 / 365331730319) is still required to avoid weekly re-login.

## Closure (2026-09-30)

- User confirmed the real Google login on https://ytlite.sob.com.tw/ works ("沒問題了"): subscriptions load and Logout shows.
- Closed. Open follow-ups, not blocking:
  - the Thesmart project may still be in Testing mode, which gives a 7-day refresh-token limit; recovery is a production re-deploy;
  - dockerlab client_secret.json is mode 0644 (pre-existing);
  - index.html:83-85 has a dead, ungated 401 redirect (VANS R6 L1);
  - possible session-cookie name collision on cms.thesmart.cc (VANS R5 I2, unverified).
