"""Authenticated LAN audio API for baoserver (BR_20261203_baoserver-audio-api).

Routes, all behind require_service_auth:
  GET       /api/audio/search?q=&limit=   JSON video search via Invidious
  GET|HEAD  /api/audio/{videoId}          itag 140 (audio/mp4, mp4a.40.2) streamed
                                          through ytlite with RFC 9110 Range handling

Independent of the session cookie, gauth and OAuth; no existing route changes.
"""
import asyncio
import hmac
import ipaddress
import os
import re
import time
from urllib.parse import parse_qs, urlparse

import anyio
import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

INVIDIOUS_API_URL = os.getenv("INVIDIOUS_API_URL", "http://invidious:3000").rstrip("/")
AUDIO_ITAG = "140"
AUDIO_MIME = "audio/mp4"
VIDEO_ID_PATTERN = r"^[A-Za-z0-9_-]{11}$"
CACHE_TTL = 600            # seconds; also capped by the URL's own expire= minus a margin
URL_EXPIRY_MARGIN = 300
UPSTREAM_CHUNK = 8 * 1024 * 1024   # googlevideo throttles very large single ranges
READ_CHUNK = 64 * 1024
RESOLVE_TIMEOUT = httpx.Timeout(20.0, connect=5.0)
SEARCH_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
STREAM_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
UPSTREAM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.youtube.com/",
}
PEER_SCOPE_KEY = "ytlite.peer_ip"
# Invidious reports an unknown/removed video as HTTP 500 + {"error": "..."}.
_UNAVAILABLE_RE = re.compile(
    r"unavailable|not available|private|removed|deleted|terminated|does not exist", re.I)

# Test hook: an httpx transport that replaces the network.
_transport = None


def _client(timeout):
    return httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                             headers=UPSTREAM_HEADERS, transport=_transport)


def _log(msg):
    print(f"[AudioAPI] {msg}", flush=True)


# --- A. auth ---------------------------------------------------------------

class PeerCaptureMiddleware:
    """Pure ASGI. Must be the OUTERMOST middleware (added last in main.py), so it
    records the real socket peer before ProxyHeadersMiddleware(trusted_hosts="*")
    rewrites scope["client"] from X-Forwarded-For."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and PEER_SCOPE_KEY not in scope:
            client = scope.get("client")
            scope[PEER_SCOPE_KEY] = client[0] if client else None
        await self.app(scope, receive, send)


def parse_tokens(raw):
    """"tok" or "name:tok", comma-separated -> [(name, tok)]."""
    out = []
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, tok = item.partition(":")
        if not sep:
            name, tok = "default", item
        if tok.strip():
            out.append((name.strip() or "default", tok.strip()))
    return out


def parse_allowlist(raw):
    """Comma-separated IPs/CIDRs. Raises ValueError on a bad entry."""
    return [ipaddress.ip_network(x.strip(), strict=False)
            for x in raw.split(",") if x.strip()]


def ip_allowed(peer, nets):
    if not peer:
        return False
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return any(ip in n for n in nets)


def _unauthorized(detail, invalid=False):
    challenge = 'Bearer realm="ytlite-audio"'
    if invalid:
        challenge += ', error="invalid_token"'
    return HTTPException(401, detail, headers={"WWW-Authenticate": challenge})


async def require_service_auth(request: Request):
    tokens = parse_tokens(os.getenv("YTLITE_SERVICE_TOKENS", ""))
    if not tokens:
        raise HTTPException(503, "audio API not configured")
    allow_raw = os.getenv("YTLITE_SERVICE_IP_ALLOWLIST", "").strip()
    if allow_raw:
        try:
            nets = parse_allowlist(allow_raw)
        except ValueError:
            _log("YTLITE_SERVICE_IP_ALLOWLIST is malformed; refusing every request")
            raise HTTPException(503, "audio API misconfigured")
        peer = request.scope.get(PEER_SCOPE_KEY)
        if not ip_allowed(peer, nets):
            _log(f"403 peer={peer} not in allowlist path={request.url.path}")
            raise HTTPException(403, "client address not allowed")
    scheme, _, presented = request.headers.get("authorization", "").partition(" ")
    presented = presented.strip()
    if scheme.lower() != "bearer" or not presented:
        raise _unauthorized("bearer token required")
    who = None
    for name, tok in tokens:   # compare against every token; no early exit
        if hmac.compare_digest(presented.encode(), tok.encode()) and who is None:
            who = name
    if who is None:
        raise _unauthorized("invalid token", invalid=True)
    request.state.service_consumer = who


router = APIRouter(dependencies=[Depends(require_service_auth)])


# --- B. search ---------------------------------------------------------------

def _thumb(vid, thumbs):
    for t in thumbs or []:
        url = (t or {}).get("url") or ""
        if url.startswith("http") and (t.get("quality") in ("high", "medium", "default")):
            return url
    return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"


@router.get("/api/audio/search")
async def audio_search(q: str = Query(...), limit: int = Query(5, ge=1, le=20)):
    if not q.strip():
        raise HTTPException(422, "q must not be empty")
    t0 = time.monotonic()
    try:
        async with _client(SEARCH_TIMEOUT) as c:
            r = await c.get(f"{INVIDIOUS_API_URL}/api/v1/search",
                            params={"q": q, "type": "video"})
    except httpx.TimeoutException:
        raise HTTPException(504, "upstream search timed out")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"upstream search failed ({type(e).__name__})")
    if not r.is_success:
        raise HTTPException(502, f"upstream search returned HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError:
        data = None
    if not isinstance(data, list):
        raise HTTPException(502, "upstream search returned a non-list body")
    results = []
    for item in data:
        if not isinstance(item, dict) or item.get("type", "video") != "video":
            continue
        vid = item.get("videoId") or ""
        if not re.match(VIDEO_ID_PATTERN, vid):
            continue
        results.append({
            "videoId": vid,
            "title": item.get("title") or "",
            "author": item.get("author") or "",
            "authorId": item.get("authorId") or "",
            "lengthSeconds": int(item.get("lengthSeconds") or 0),
            "liveNow": bool(item.get("liveNow")),
            "thumbnail": _thumb(vid, item.get("videoThumbnails")),
        })
        if len(results) >= limit:
            break
    _log(f"search n={len(results)} limit={limit} ms={int((time.monotonic() - t0) * 1000)}")
    return {"results": results}


# --- C. resolve + cache --------------------------------------------------------

_cache = {}   # videoId -> (url, total, monotonic deadline)
_locks = {}   # videoId -> asyncio.Lock (coalesces concurrent resolves)


def _deadline(url):
    now = time.monotonic()
    deadline = now + CACHE_TTL
    exp = (parse_qs(urlparse(url).query).get("expire") or [""])[0]
    if exp.isdigit():
        deadline = min(deadline, now + max(0.0, int(exp) - time.time() - URL_EXPIRY_MARGIN))
    return deadline


def invalidate(vid, url=None):
    hit = _cache.get(vid)
    if hit and (url is None or hit[0] == url):
        _cache.pop(vid, None)


def _prune():
    now = time.monotonic()
    for vid in [v for v, e in _cache.items() if e[2] <= now]:
        _cache.pop(vid, None)
    for vid in [v for v, lk in _locks.items() if v not in _cache and not lk.locked()]:
        _locks.pop(vid, None)


async def resolve(vid):
    """(url, total) for itag 140. One Invidious call per id per TTL."""
    hit = _cache.get(vid)
    if hit and hit[2] > time.monotonic():
        return hit[0], hit[1]
    _prune()
    lock = _locks.setdefault(vid, asyncio.Lock())
    async with lock:
        hit = _cache.get(vid)
        if hit and hit[2] > time.monotonic():
            return hit[0], hit[1]
        url, total = await _resolve_uncached(vid)
        _cache[vid] = (url, total, _deadline(url))
        return url, total


async def _resolve_uncached(vid):
    t0 = time.monotonic()
    try:
        async with _client(RESOLVE_TIMEOUT) as c:
            r = await c.get(f"{INVIDIOUS_API_URL}/api/v1/videos/{vid}")
            try:
                data = r.json()
            except ValueError:
                data = None
            if not r.is_success:
                err = str((data or {}).get("error") or "") if isinstance(data, dict) else ""
                if r.status_code == 404 or (r.status_code in (400, 500) and _UNAVAILABLE_RE.search(err)):
                    raise HTTPException(404, "video not found or unavailable")
                raise HTTPException(502, f"upstream resolve returned HTTP {r.status_code}")
            if not isinstance(data, dict) or not data:
                raise HTTPException(502, "upstream resolve returned an empty or non-object body")
            if data.get("liveNow") or data.get("isUpcoming") or data.get("hlsUrl"):
                raise HTTPException(422, "live, upcoming or HLS-only videos are not supported")
            fmt = next((f for f in data.get("adaptiveFormats") or []
                        if str((f or {}).get("itag")) == AUDIO_ITAG and f.get("url")), None)
            if fmt is None:
                raise HTTPException(404, "no itag 140 (audio/mp4 mp4a.40.2) stream for this video")
            url = fmt["url"]
            total = int(fmt.get("clen") or 0)
            if total <= 0:
                total = await _probe_total(c, url)
    except httpx.TimeoutException:
        raise HTTPException(504, "upstream resolve timed out")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"upstream resolve failed ({type(e).__name__})")
    _log(f"resolve id={vid} total={total} ms={int((time.monotonic() - t0) * 1000)}")
    return url, total


async def _probe_total(c, url):
    """Total size when Invidious gave no clen: bytes=0-0 -> Content-Range */N."""
    async with c.stream("GET", url, headers={"Range": "bytes=0-0"}) as r:
        m = re.match(r"bytes \d+-\d+/(\d+)$", r.headers.get("content-range", ""))
        if r.status_code == 206 and m:
            return int(m.group(1))
        if r.status_code == 200 and r.headers.get("content-length", "").isdigit():
            return int(r.headers["content-length"])
    raise HTTPException(502, "could not determine upstream audio size")


# --- C. Range ------------------------------------------------------------------

_RANGE_RE = re.compile(r"^\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$", re.I)


def parse_range(header, total):
    """RFC 9110 single byte range.

    Returns None  -> serve the full body (no header, malformed, or multi-range),
            (s, e) -> inclusive satisfiable range,
            "416"  -> syntactically valid but unsatisfiable.
    """
    if not header:
        return None
    m = _RANGE_RE.match(header)
    if not m:
        return None
    first, last = m.group(1), m.group(2)
    if first == "" and last == "":
        return None
    if first == "":                      # suffix: last N bytes
        n = int(last)
        if n == 0 or total == 0:
            return "416"
        return (max(0, total - n), total - 1)
    s = int(first)
    if last != "" and int(last) < s:
        return None                      # invalid -> ignore
    if s >= total:
        return "416"
    e = total - 1 if last == "" else min(int(last), total - 1)
    return (s, e)


# --- C. streaming --------------------------------------------------------------

class _Expired(Exception):
    """Upstream rejected the signed URL (403/410): re-resolve once."""


async def _open_segment(client, url, s, e):
    """Open upstream bytes s..e (inclusive) as a stream; verify it IS that range."""
    try:
        resp = await client.send(
            client.build_request("GET", url, headers={"Range": f"bytes={s}-{e}"}),
            stream=True)
    except httpx.TimeoutException:
        raise HTTPException(504, "upstream audio timed out")
    except httpx.HTTPError as ex:
        raise HTTPException(502, f"upstream audio failed ({type(ex).__name__})")
    ok = (
        (resp.status_code == 206
         and resp.headers.get("content-range", "").startswith(f"bytes {s}-{e}/"))
        or (resp.status_code == 200 and s == 0
            and resp.headers.get("content-length") == str(e + 1))
    )
    if ok:
        return resp
    status, crange = resp.status_code, resp.headers.get("content-range", "")
    await resp.aclose()
    if status in (403, 410):
        raise _Expired(status)
    raise HTTPException(502, f"upstream audio returned HTTP {status} range={crange!r}")


async def _open_with_retry(client, vid, cur, s, e):
    """cur = {"url", "total"}; on 403/410 invalidate + re-resolve exactly once."""
    try:
        return await _open_segment(client, cur["url"], s, e)
    except _Expired as ex:
        _log(f"upstream {ex} for id={vid}; invalidating cache and re-resolving once")
    invalidate(vid, cur["url"])
    url, total = await resolve(vid)
    if total != cur["total"]:
        raise HTTPException(502, "upstream audio size changed on re-resolve")
    cur["url"] = url
    try:
        return await _open_segment(client, url, s, e)
    except _Expired as ex:
        invalidate(vid, url)
        raise HTTPException(502, f"upstream audio URL rejected ({ex}) after re-resolve")


class _ProxiedAudio(StreamingResponse):
    """Runs the closer on every exit path, including client disconnect and
    cancellation, so no upstream connection outlives the client."""

    def __init__(self, body, closer, **kw):
        super().__init__(body, **kw)
        self._closer = closer

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._closer()


@router.api_route("/api/audio/{video_id}", methods=["GET", "HEAD"])
async def audio_stream(request: Request,
                       video_id: str = Path(..., pattern=VIDEO_ID_PATTERN)):
    url, total = await resolve(video_id)
    rng = parse_range(request.headers.get("range"), total)
    if rng == "416":
        return Response(status_code=416, headers={
            "Content-Range": f"bytes */{total}", "Accept-Ranges": "bytes"})
    if rng is None:
        s, e, status = 0, total - 1, 200
    else:
        (s, e), status = rng, 206
    length = e - s + 1
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(length),
               "Content-Type": AUDIO_MIME, "Cache-Control": "no-store"}
    if status == 206:
        headers["Content-Range"] = f"bytes {s}-{e}/{total}"
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers)

    cur = {"url": url, "total": total}
    state = {"resp": None, "sent": 0, "t0": time.monotonic(), "ttfb": None}
    client = _client(STREAM_TIMEOUT)
    try:
        # Open the first segment BEFORE committing to a status line, so an
        # upstream failure becomes 502/504 instead of a 200/206 with no body.
        state["resp"] = await _open_with_retry(
            client, video_id, cur, s, min(e, s + UPSTREAM_CHUNK - 1))
    except BaseException:
        await client.aclose()
        raise

    async def body():
        seg_start = s
        while True:
            resp = state["resp"]
            seg_end = min(e, seg_start + UPSTREAM_CHUNK - 1)
            got = 0
            async for chunk in resp.aiter_bytes(READ_CHUNK):
                room = (seg_end - seg_start + 1) - got
                chunk = chunk[:room]
                if not chunk:
                    break
                got += len(chunk)
                state["sent"] += len(chunk)
                if state["ttfb"] is None:
                    state["ttfb"] = time.monotonic() - state["t0"]
                yield chunk
            await resp.aclose()
            state["resp"] = None
            if got != seg_end - seg_start + 1:
                raise RuntimeError(f"upstream short read {got}/{seg_end - seg_start + 1}")
            if seg_end >= e:
                return
            seg_start = seg_end + 1
            state["resp"] = await _open_with_retry(
                client, video_id, cur, seg_start, min(e, seg_start + UPSTREAM_CHUNK - 1))

    async def closer():
        if state["resp"] is not None:
            await state["resp"].aclose()
        await client.aclose()
        ttfb = "-" if state["ttfb"] is None else f"{state['ttfb'] * 1000:.0f}"
        _log(f"stream id={video_id} status={status} range={s}-{e}/{total} "
             f"sent={state['sent']}/{length} ttfb_ms={ttfb} "
             f"{'complete' if state['sent'] == length else 'ABORTED'}")

    return _ProxiedAudio(body(), closer, status_code=status, headers=headers,
                         media_type=AUDIO_MIME)
