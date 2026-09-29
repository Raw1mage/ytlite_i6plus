# BR_20260929_subscriptions-refresherror

- Status: open
- Reported: 2026-09-29 by user
- Owner: ytlite duty officer (★main)

## Symptom

Web UI subscription list shows (verbatim):

> 無法載入影片訂閱清單暫時無法取得（RefreshError）這不是「沒有影片」——上游服務目前無法回應，請稍後再試。

`RefreshError` is `google.auth.exceptions.RefreshError`: the Google OAuth refresh of an expired access token failed.
The UI copy attributes it to "upstream service unavailable", which is misleading if the cause is a dead refresh token.

## Relevant code

- `webbox/src/middleware/main.py:299-305` — shared gauth (platform SSO file) refresh; errors only printed, returns None.
- `webbox/src/middleware/main.py:322-330` — session creds refresh; returns None on failure.
- Subscription endpoint surfaces `RefreshError` class name to UI (location TBD).

## Hypotheses (unverified)

1. Refresh token revoked/expired (`invalid_grant`) — e.g. OAuth consent screen in "Testing" status (7-day refresh-token lifetime), password change, or user revoked access.
2. Client ID/secret mismatch between the token issuer and `CLIENT_SECRETS_FILE` / env `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` (`unauthorized_client`).
3. Shared gauth file (cms.thesmart.cc SSO) stale — refreshed by another owner.
4. Python package outdated (user's question) — low prior; to be ruled in/out with evidence.

## RCA (handler ses_f124b171bffedBPHHQQx55UUBH, DO-reviewed 2026-09-29)

- Live instance is dockerlab (192.168.100.141) container `ytlite`, baked image.
- Log: `RefreshError ... invalid_grant: Token has been expired or revoked.`
- Failing path: shared gauth `/opt/ytlite_v3/user_db/gauth.json` (prod copy dated 2026-09-22).
- Cause: consent screen in Testing mode (`refresh_token_expires_in` ~6.9 days) + `scripts/deploy.sh:140-143` syncs gauth.json only if absent.
- Package outdated: ruled out (google-auth 2.58.0 prod; server-side invalid_grant).
- Design defects (open, pending DO/user ruling):
  - `get_shared_gauth_creds` builds Credentials without `expiry`, so stale shared token reads as valid and shadows session login; `/login` cannot recover.
  - deploy.sh sync-if-absent guarantees staleness.

## Code fix (uncommitted, DO-reviewed)

- UI copy on auth expiry says "please sign in again" (main.py, index.html, base.html; +31/-10). py_compile OK.
- Not yet deployed; not exercised live.

## Deploy + VANS R1 (2026-09-29)

- Commit 4d7bd05 deployed to dockerlab (image ytlite-middleware:4d7bd05, started 15:18:28Z). DO re-check: HTTP 200, count=86, 0 RefreshError.
- VANS R1 (ses_f123fd978ffeRdb4sn1pkD74B9): PASS-WITH-FINDINGS. Claims 1-3 correct.
  - F1 MEDIUM, open: live checks all ran inside the synced access token's TTL (expires ~15:44Z), so prod refresh with ytlite's OAuth client is unproven. Scheduled recheck at 15:50Z (cron 588e7d30).
  - F2 LOW-MED: once the TTL passes, every get_creds call does a synchronous token refresh (no in-process cache, no write-back).
  - F3 LOW: when the shared refresh fails, the UI shows "Not logged in" with no /login link. A 401 from a revoked access token is still classified as upstream failure.
  - F4 LOW, pre-existing: main.py:355 and :333 log exceptions without scrub_secrets.

## User ruling 2026-09-29 (F2-F4)

- Fix F2, F3 and F4 in this BR after the F1 recheck (cron 588e7d30, 15:50Z) reports.
- Route: same handler (ses_f124b171bffedBPHHQQx55UUBH) -> same VANS (ses_f123fd978ffeRdb4sn1pkD74B9, round R2) -> commit -> redeploy.
- The BR stays open until all of that is done.

## Phase 4 (F2-F4) + VANS R2 (2026-09-29)

- F1 closed: the 15:50Z prod recheck logged `Shared gauth refreshed successfully`, status=ok fetched=86.
- The F2-F4 fix is uncommitted on top of 4d7bd05. DO checked: diff read, py_compile rc=0, test_ai_studio.py passed, single uvicorn worker.
- VANS R2: PASS-WITH-FINDINGS. The cache, the 401 classification (httplib2 status is an int) and the scrubbing all hold.
  - R2-1 LOW: the index.html `login_required` check can never fire, because the feed uses /api/videos, which stays anonymous by DO ruling. It is harmless dead code. base.html is effective.
  - R2-2 INFO: google_auth_httplib2 can refresh the shared creds in place outside the lock. The effect is a redundant refresh; the token is never stale.
  - R2-3 INFO: stat-after-read TOCTOU. It self-heals at expiry.
  - R2-4 LOW, pre-existing: main.py:149, :329, :379, :391, :649/:652 are unscrubbed. :650/:653 return str(e) to the client.

## Deploy 7b04b70 (2026-09-29)

- User authorized the commit and deploy. The handler ran `scripts/deploy.sh production` unmodified: rc=0.
- DO re-checked at 16:00Z:
  - image ytlite-middleware:7b04b70, started 15:59:27Z, healthy; `_shared_creds_lock` is present in /app/main.py.
  - /api/subscriptions: HTTP 200, count=86.
  - 0 RefreshError or refresh FAILED lines in the last 10 min.
  - Prod refresh-token sha matches local.
- Not yet observed: the F2 post-TTL behaviour (one refresh, then reuse). The access token expires at 16:48:52Z; a recheck is scheduled for 16:55Z (cron 8484e016).
- F3 runtime paths are unexercised, because prod creds are healthy.
- Follow-up: BR_20260929_auth-log-scrub-and-dead-login-hint (R2-1, R2-4).
- Recurrence risk is outside code: the OAuth consent screen is in Testing mode, and the refresh token expires around 2026-10-06 unless it is published or redeployed.

## F2 post-TTL recheck (cron 8484e016, 2026-09-29 ~16:56Z): PASS

- 4 requests after token expiry: all HTTP 200, count=86.
- Logs: exactly 1 `[Auth] Shared gauth refreshed successfully` in 20 min; 0 refresh FAILED; 0 RefreshError. The cache serves the rest.

## Disposition

- Verified and effective on prod (7b04b70).
- The shared-gauth mechanism this BR hardened is being removed entirely by BR_20260930_decouple-shared-opencode-gauth (user ruling 2026-09-30). The remaining work continues there, together with BR_20260929_auth-log-scrub-and-dead-login-hint.

## Acceptance

- RCA names the exact OAuth error string from logs (`invalid_grant` / `unauthorized_client` / other) and which creds path (shared vs session) failed.
- Subscription list loads again on the live instance (port 1214) after fix/re-auth.
- UI message distinguishes "login expired, please sign in again" from "upstream unavailable".
