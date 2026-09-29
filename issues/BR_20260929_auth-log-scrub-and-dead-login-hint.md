# BR_20260929_auth-log-scrub-and-dead-login-hint

- Status: open
- Reported: 2026-09-29, spun off from VANS R2 of BR_20260929_subscriptions-refresherror (findings R2-1, R2-4)
- Owner: ytlite duty officer (★main)

## R2-4 [LOW, pre-existing]: unscrubbed auth-adjacent logs and raw errors returned to the client

`webbox/src/middleware/main.py` (line numbers as of the phase-4 tree):
- :149 `Failed to get user ID: {e}` wraps an API call made with get_creds credentials, so a RefreshError message can be logged raw.
- :391 `Auth Error in get_creds: {e}`.
- :329 `Failed to load client_secret: {se}`.
- :649, :652 `Sub Action ... {e}`. :650 and :653 also return `str(e)` in the HTTP response.
- :379 prints `user_session_id`.

RefreshError bodies are `error: error_description` (google/oauth2/_client.py:63-74), so these lines are not known to leak tokens. The residual risk is HttpError or other exception text reaching logs and the browser.

## R2-1 [LOW]: dead login hint in index.html

`webbox/src/middleware/templates/index.html:92` checks `data.login_required`. The feed calls only `/api/videos` (index.html:80), and `/api/videos` never sets `login_required`: by DO ruling it stays an anonymous public feed. Either remove the dead check, or decide explicitly whether the home feed should hint at login.

## Acceptance

- Every listed log line goes through `scrub_secrets`, and the client responses at :650/:653 no longer echo raw exception text.
- index.html has no dead `login_required` branch, or has a working one, per ruling.
- py_compile passes and `webbox/src/middleware/test_ai_studio.py` passes.
