---
id: BR_20261203_baoserver-audio-api
title: Authenticated LAN audio API (search + Range-correct M4A stream) for baoserver
date: 2026-12-03
status: closed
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
- **Status**: CLOSED
- **Priority**: P2
- **Custody**: session:ses_f124b171bffedBPHHQQx55UUBH (API Engineer), session:ses_f38b33239ffeyjV20pR6j4OjgY (Deployer); acceptance, commit, prod GO, and closure by ytlite ★main ses_f124d1f6dffew0mSwQ3kEpWYW2
- **Authorization**: pkcs12, 2026-12-03 02:08 +08 & 07:58 +08 (relayed by baobao ★main ses_dd8579948ffe)
- **Landed Commit**: `00f764c`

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

## §5 Production Deployment & Verification Record

- **Deployed At**: `2026-12-03 08:01–08:04 +08`
- **Target**: `dockerlab` (CT 105, `192.168.100.141:1214`)
- **Commit / Image**: `00f764c` / `ytlite-middleware:00f764c` (image SHA256 verified identical to repo `audio_api.py` `84cf9a64...` and `main.py` `c380d0c0...`)
- **Authorization**: `pkcs12` (`2026-12-03 07:58 +08`, dispatched via `wo=YTLITE-baoserver-audio-api`)

### Blocker Root Cause (`/mnt/nas/ytlite` Permission Denied)
- `~/.ssh/config` aliases `dockerlab` with `user pkcs12` (`uid=1000`), while `/mnt/nas`, `/mnt/nas/ytlite -> /mnt/static/ytlite`, and `/opt/ytlite` (including `.env`, mode `0600`) are owned by `root:root` (matching `docs/runbooks/dockerlab-deployment.md`, which specifies `root` with `~/.ssh/id_ed25519`).
- Invoking `YTLITE_DEPLOY_HOST=root@192.168.100.141 bash scripts/deploy.sh production --no-build --service-token=baoserver --service-ip-allowlist=192.168.100.112` succeeded cleanly with no `sudo`, no `--allow-dirty`, and no script modifications.

### Live Verification Receipts (`http://192.168.100.141:1214`)
- **Peer-IP Check (Critical)**: Probed from WSL before allowlist update; `PeerCaptureMiddleware` observed real LAN source IP `192.168.100.10` (Windows NAT LAN IP, NOT a Docker bridge gateway IP):
  - `[AudioAPI] 403 peer=192.168.100.10 not in allowlist path=/api/audio/search`
  - Confirms CT 510 (`192.168.100.112`) arrives with its true LAN IP.
- **Temporarily allowed `192.168.100.112,192.168.100.10`**:
  - `GET /healthz`: `HTTP 200` (`4.4ms`, `{"status":"ok","service":"ytlite"}`)
  - `GET /api/audio/search?q=test` (no token): `HTTP 401 Unauthorized`, `www-authenticate: Bearer realm="ytlite-audio"`
  - `GET /api/audio/search?q=never+gonna+give+you+up&limit=3`: `HTTP 200`, latency `0.487s` (`ms=480` server), 3 results with fields `author`, `authorId`, `lengthSeconds`, `liveNow`, `thumbnail`, `title`, `videoId` (`dQw4w9WgXcQ`, `214`, `liveNow=False`, `'Rick Astley'`)
  - `GET /api/audio/dQw4w9WgXcQ` (`Range: bytes=0-1023`, cold resolve): `HTTP/1.1 206 Partial Content`, `content-range: bytes 0-1023/3449447`, `content-length: 1024`, `accept-ranges: bytes`, `content-type: audio/mp4`, `cache-control: no-store`, TTFB `1.159s` (`resolve ms=1068`, `stream ttfb_ms=85`)
  - `HEAD /api/audio/dQw4w9WgXcQ`: `HTTP/1.1 200 OK`, `content-length: 3449447`, `accept-ranges: bytes`, `content-type: audio/mp4`
  - `HEAD /api/audio/dQw4w9WgXcQ` (`Range: bytes=0-1023`): `HTTP/1.1 206 Partial Content`, `content-range: bytes 0-1023/3449447`, `content-length: 1024`
  - `GET /api/audio/dQw4w9WgXcQ` (`Range: bytes=0-`, warm cache): `HTTP/1.1 206 Partial Content`, `content-range: bytes 0-3449446/3449447`, `3449447` bytes, TTFB `0.035s`, total `0.081s`
  - 2x parallel `GET /api/audio/dQw4w9WgXcQ` (`Range: bytes=0-`): both `HTTP 206`, `3449447` bytes, TTFB `0.041s` / `0.044s`, byte-identical (`sha256: 51aa762a3254bcbad8813d2badff2f301ed0127a61643a0ab16f387c883e6394`, `cmp` clean)
  - `ffprobe`: `codec_name=aac`, `profile=LC`, `codec_tag_string=mp4a`, `sample_rate=44100`, `channels=2` (`stereo`), `duration=213.089524`, `size=3449447`, `bit_rate=129502`
- **Allowlist Restored to `192.168.100.112` Only**:
  - Plain WSL request: `HTTP 403` (`peer=192.168.100.10`)
  - Spoofed `X-Forwarded-For: 192.168.100.112` from WSL: `HTTP 403` (`[AudioAPI] 403 peer=192.168.100.10 not in allowlist`, confirming socket peer capture beats `ProxyHeadersMiddleware`)

### Regression & `.env` Security Checks
- `https://ytlite.sob.com.tw/`: `HTTP 200`
- `https://cms.thesmart.cc/ytlite/`: `HTTP 200`
- `https://cms.thesmart.cc/ytlite/api/subscriptions`: `HTTP 200`, valid JSON (`subscriptions` returned)
- `dockerlab:/opt/ytlite/.env`: mode `0600` (`root:root`), `YTLITE_SERVICE_IP_ALLOWLIST=192.168.100.112` (1 line), `YTLITE_SERVICE_TOKENS` (1 line, 1 entry: name `baoserver`, 64-char hex token; value never printed)

### Cleanup
- Stopped and removed WSL local staging compose stack (`webbox/docker-compose.yml`).
- Removed local scratch directories (`~/.cache/scratch/ytlite-audio-staging/`, `ytlite-audio-verify/`, `ytlite-deploy/`).
- CT 510 (`192.168.100.112`) untouched. No git commit made.
