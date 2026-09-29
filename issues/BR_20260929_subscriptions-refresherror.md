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

## Acceptance

- RCA names the exact OAuth error string from logs (`invalid_grant` / `unauthorized_client` / other) and which creds path (shared vs session) failed.
- Subscription list loads again on the live instance (port 1214) after fix/re-auth.
- UI message distinguishes "login expired, please sign in again" from "upstream unavailable".
