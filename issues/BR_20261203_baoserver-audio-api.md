---
id: BR_20261203_baoserver-audio-api
title: Authenticated LAN audio API (search + Range-correct M4A stream) for baoserver
date: 2026-12-03
status: open
severity: medium
priority: P2
component: webbox/src/middleware/audio_api.py
family: feature-service-api
edges:
  - to: issues/BR_20260809_invidious_returns_200_empty_for_unknown_routes.md
    type: references-spec
    reason: Invidious answers unknown routes / some failures with 200-empty or 500+{"error"}; the audio API must classify upstream output instead of passing it through as success.
  - to: issues/closed/BR_20260930_decouple-shared-opencode-gauth.md
    type: references-spec
    reason: Must not touch the dual-entry (root + /ytlite), OAuth or shared-gauth logic landed there; ProxyHeadersMiddleware trusts "*" (noted there as out of scope), which drives the socket-peer IP decision here.
---

# BR_20261203: Authenticated LAN audio API for baoserver

- **Kind**: feature BR
- **Status**: OPEN
- **Priority**: P2
- **Custody**: session:ses_f124b171bffedBPHHQQx55UUBH (API Engineer); acceptance, commit and prod GO by ytlite ★main ses_f124d1f6dffew0mSwQ3kEpWYW2
- **Authorization**: pkcs12, 2026-12-03 02:08 +08 (relayed by baobao ★main ses_dd8579948ffe)
- **Landed Commit**: —

## §1 Background

baoserver (CT 510, 192.168.100.112) needs to search YouTube and play audio only, through ytlite (dockerlab CT 105, 192.168.100.141:1214).

- Its player (RockFFPlayer) issues Range requests, often 2 in parallel for the same file.
- The existing `/api/stream_proxy` is unusable for this, for four reasons:
  - it is unauthenticated;
  - it takes an arbitrary URL;
  - it answers upstream errors with `200` and an empty body;
  - it returns no `Content-Range` / `Content-Length`.

## §2 Gap analysis

ytlite has no service-to-service auth: every route is either public or session-cookie / OAuth based. It has no audio-only resolve path. It also has no Range-correct proxy that knows the total size and can answer 206/416 exactly.

## §3 Contract

All routes live in a new router module (`audio_api.py`). Existing routes, OAuth and the dual-entry logic are unchanged.

### A. Auth (every `/api/audio/*` route)

- **Tokens** come from `YTLITE_SERVICE_TOKENS`, a comma-separated list of `token` or `name:token` entries.
  - The client sends `Authorization: Bearer <token>`.
  - Tokens are compared with `hmac.compare_digest`, against every entry.
  - A missing or wrong token gets `401` with `WWW-Authenticate: Bearer`.
- **IP allowlist** comes from `YTLITE_SERVICE_IP_ALLOWLIST`, optional comma-separated IPs/CIDRs. When it is set and the client IP does not match, the request gets `403`.
- **Client IP** is the real socket peer, not `X-Forwarded-For`.
  - `ProxyHeadersMiddleware(trusted_hosts="*")` rewrites `scope["client"]` from XFF, so the module installs an outermost pure-ASGI middleware. It copies the untouched `scope["client"]` into `scope["ytlite.peer_ip"]` before any proxy-header processing.
  - uvicorn's own proxy-header handling trusts only `127.0.0.1` (default `forwarded_allow_ips`), i.e. in-container loopback.
- **Fail closed**: an empty or unparseable token env gives `503` for every `/api/audio/*` route.
- **Check order**: `503` (not configured), then `403` (IP), then `401` (token). Outsiders therefore cannot probe tokens.
- No session cookie, gauth or OAuth is involved.

### B. `GET /api/audio/search?q=&limit=1..20 (default 5)`

- Calls Invidious `/api/v1/search` with `httpx` `params=`, `type=video` and an explicit timeout.
- `200` returns `{"results":[{videoId,title,author,authorId,lengthSeconds,liveNow,thumbnail}]}`.
- Errors:
  - missing or blank `q`, or a bad `limit`: `422`;
  - Invidious non-2xx, non-JSON, a non-list body or a connection error: `502`;
  - timeout: `504`.

### C. `GET` / `HEAD /api/audio/{videoId}`

- **Validation**: `videoId` must match `^[A-Za-z0-9_-]{11}$`, else `422`.
- **Resolve** via Invidious `/api/v1/videos/{id}`:
  - `liveNow`, `isUpcoming` or `hlsUrl` present: `422`;
  - pick `adaptiveFormats` itag `140` (audio/mp4, mp4a.40.2) only; if it is absent, `404`, with no fallback to another format;
  - unknown or unavailable video: `404`;
  - Invidious failure: `502`; timeout: `504`.
- **Cache**: the upstream URL and total size (`clen`, else an upstream HEAD) are cached in memory per `videoId`.
  - The TTL is 10 min, below the URL expiry.
  - Concurrent resolves for one id are coalesced with a per-id lock, so there is one Invidious call.
- **Streaming**: the bytes stream through ytlite with `httpx` streaming and never redirect.
  - Range forms: `bytes=s-e`, `bytes=s-` and suffix `bytes=-n`. The end is clamped to the total.
  - With a Range: `206`, `Content-Range: bytes s-e/total`, an exact `Content-Length`, `Accept-Ranges: bytes` and `Content-Type: audio/mp4`.
  - Without a Range: `200` with the full `Content-Length`.
  - `HEAD`: the same headers and no body.
  - Unsatisfiable range: `416` with `Content-Range: bytes */total`.
  - A malformed or multi-range `Range` header is ignored, giving `200` full (RFC 9110 §14.2).
- **Upstream errors**:
  - upstream `403` / `410`: invalidate the cache, re-resolve once and retry, then `502`;
  - any other upstream non-2xx, or a byte count that does not match: `502`.
  - It never returns `200` with an empty body or `200` with `{"error"}`.
- **Connections**: upstream responses are closed in `finally` and on client disconnect, and close is logged with the bytes sent.

### D. Config

- `YTLITE_SERVICE_TOKENS` and `YTLITE_SERVICE_IP_ALLOWLIST` are passed through both compose files.
- `scripts/deploy.sh` preserves an existing token and never prints it. It generates one only with the explicit flag `--service-token=<name>`, and only when the key is absent or empty.
- Tokens stay out of git: `.env` is gitignored.

## §4 Verification and controls

- **Tests**: `webbox/src/middleware/test_audio_api.py` runs in-process with mocked Invidious and googlevideo transports. It covers:
  - auth `401` / `403` / `503`, plus the allow controls;
  - `422` id;
  - live `422`;
  - no itag 140: `404`;
  - Range: `bytes=0-`, `0-1023`, `1000-`, `-500` and the unsatisfiable `416`, with the exact bytes checked;
  - HEAD;
  - `403` re-resolve;
  - coalescing;
  - search encoding and `502`.
- **Staging receipts** (WSL compose):
  - `206` / `200` / HEAD / `401`;
  - 2 parallel `206`;
  - `ffprobe` aac mp4a.40.2;
  - search latency and audio TTFB.
- **Production receipts** after GO: from WSL, with a temporary allowlist entry that is then removed.
