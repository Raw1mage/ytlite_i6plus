"""In-process checks for the service audio API (BR_20261203_baoserver-audio-api).

Invidious and googlevideo are replaced by an httpx.MockTransport, so no network
is used. Every negative (401/403/404/422/416/502) is paired with a positive
control in the same run, so "refused" can never be read as "nothing listening".

Run:  docker run --rm -v "$PWD":/app -w /app --entrypoint python \
          ytlite-middleware:<tag> test_audio_api.py
"""
import asyncio
import os
import sys

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import audio_api

FAILS = []
TOKEN = "t0k3n-for-tests"
GOOD_ID, LIVE_ID, NOAUDIO_ID, GONE_ID = "AAAAAAAAAAA", "LLLLLLLLLLL", "NNNNNNNNNNN", "GGGGGGGGGGG"
TOTAL = 3000
DATA = bytes(i % 251 for i in range(TOTAL))
STATE = {"inv_calls": 0, "expired_urls": set(), "search_params": None, "search_mode": "ok"}


def show(name, q, got, exp):
    ok = got == exp
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    print(f"        Q: {q}")
    print(f"        got={got!r} expected={exp!r}")
    if not ok:
        FAILS.append(name)


def video_json(vid, url):
    base = {"liveNow": False, "isUpcoming": False, "hlsUrl": None, "adaptiveFormats": [
        {"itag": "251", "url": "https://gv.test/opus", "clen": "999"},
        {"itag": "140", "url": url, "clen": str(TOTAL),
         "type": 'audio/mp4; codecs="mp4a.40.2"'}]}
    if vid == LIVE_ID:
        base["liveNow"] = True
    if vid == NOAUDIO_ID:
        base["adaptiveFormats"] = base["adaptiveFormats"][:1]
    return base


async def handler(req: httpx.Request):
    if req.url.host == "invidious":
        if req.url.path == "/api/v1/search":
            STATE["search_params"] = (dict(req.url.params), req.url.query.decode())
            mode = STATE["search_mode"]
            if mode == "500":
                return httpx.Response(500, json={"error": "boom"})
            if mode == "timeout":
                raise httpx.ReadTimeout("slow", request=req)
            return httpx.Response(200, json=[
                {"type": "video", "videoId": GOOD_ID, "title": "t1", "author": "a",
                 "authorId": "UC1", "lengthSeconds": 61, "liveNow": False,
                 "videoThumbnails": [{"quality": "high", "url": "https://i.test/1.jpg"}]},
                {"type": "channel", "authorId": "UC2"},
                {"type": "video", "videoId": "BBBBBBBBBBB", "title": "t2", "lengthSeconds": 5}])
        vid = req.url.path.rsplit("/", 1)[-1]
        STATE["inv_calls"] += 1
        await asyncio.sleep(0.05)   # widen the window for the coalescing check
        if vid == GONE_ID:
            return httpx.Response(500, json={"error": "This video is unavailable"})
        return httpx.Response(200, json=video_json(vid, f"https://gv.test/a?n={STATE['inv_calls']}"))
    if req.url.host == "gv.test":
        if str(req.url) in STATE["expired_urls"]:
            return httpx.Response(403)
        s, _, e = req.headers["range"].split("=", 1)[1].partition("-")
        s, e = int(s), int(e)
        return httpx.Response(206, content=DATA[s:e + 1], headers={
            "Content-Range": f"bytes {s}-{e}/{TOTAL}", "Content-Length": str(e - s + 1)})
    return httpx.Response(599)


def make_app():
    """Same middleware order as main.py: ProxyHeaders inside, PeerCapture outermost."""
    app = FastAPI()
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")
    app.include_router(audio_api.router)
    app.add_middleware(audio_api.PeerCaptureMiddleware)
    return app


def reset():
    audio_api._cache.clear()
    audio_api._locks.clear()
    STATE.update(inv_calls=0, expired_urls=set(), search_params=None, search_mode="ok")


audio_api.INVIDIOUS_API_URL = "http://invidious"
audio_api._transport = httpx.MockTransport(handler)
app = make_app()
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def client(peer="127.0.0.1"):
    return TestClient(app, client=(peer, 50000))


# --- A. auth -------------------------------------------------------------------
print("### A. auth")
os.environ.pop("YTLITE_SERVICE_TOKENS", None)
os.environ.pop("YTLITE_SERVICE_IP_ALLOWLIST", None)
c = client()
show("auth.unconfigured_503", "no token env: is every route 503 (fail closed)?",
     [c.get("/api/audio/search?q=x", headers=AUTH).status_code,
      c.get(f"/api/audio/{GOOD_ID}", headers=AUTH).status_code], [503, 503])

os.environ["YTLITE_SERVICE_TOKENS"] = f"other:zzz,baoserver:{TOKEN}"
r = c.get("/api/audio/search?q=x")
show("auth.missing_401", "no Authorization header -> 401?", r.status_code, 401)
show("auth.missing_www_auth", "does 401 carry WWW-Authenticate: Bearer?",
     r.headers.get("www-authenticate", "").startswith("Bearer"), True)
show("auth.wrong_401", "wrong token -> 401?",
     c.get("/api/audio/search?q=x", headers={"Authorization": "Bearer nope"}).status_code, 401)
show("auth.scheme_401", "right token, Basic scheme -> 401?",
     c.get("/api/audio/search?q=x", headers={"Authorization": f"Basic {TOKEN}"}).status_code, 401)
show("auth.ok_control", "CONTROL: right named token -> 200?",
     c.get("/api/audio/search?q=x", headers=AUTH).status_code, 200)
os.environ["YTLITE_SERVICE_TOKENS"] = TOKEN
show("auth.bare_token_ok", "CONTROL: bare (unnamed) token form -> 200?",
     c.get("/api/audio/search?q=x", headers=AUTH).status_code, 200)

os.environ["YTLITE_SERVICE_IP_ALLOWLIST"] = "192.168.100.112,10.0.0.0/8"
show("auth.ip_403", "peer 127.0.0.1 not allowlisted -> 403 even with a valid token?",
     c.get("/api/audio/search?q=x", headers=AUTH).status_code, 403)
show("auth.ip_xff_spoof_403", "X-Forwarded-For: 192.168.100.112 from a non-allowed peer -> still 403?",
     c.get("/api/audio/search?q=x", headers={**AUTH, "X-Forwarded-For": "192.168.100.112"}).status_code, 403)
show("auth.ip_before_token", "non-allowed peer without token -> 403 (not 401: no token probing)?",
     c.get("/api/audio/search?q=x").status_code, 403)
show("auth.ip_ok_control", "CONTROL: allowlisted peer 192.168.100.112 -> 200?",
     client("192.168.100.112").get("/api/audio/search?q=x", headers=AUTH).status_code, 200)
show("auth.cidr_ok_control", "CONTROL: peer 10.1.2.3 inside 10.0.0.0/8 -> 200?",
     client("10.1.2.3").get("/api/audio/search?q=x", headers=AUTH).status_code, 200)
show("auth.ip_ok_no_token_401", "allowlisted peer, no token -> 401?",
     client("192.168.100.112").get("/api/audio/search?q=x").status_code, 401)
os.environ["YTLITE_SERVICE_IP_ALLOWLIST"] = "not-an-ip"
show("auth.bad_allowlist_503", "malformed allowlist -> 503 (fail closed)?",
     c.get("/api/audio/search?q=x", headers=AUTH).status_code, 503)
os.environ.pop("YTLITE_SERVICE_IP_ALLOWLIST")

# --- B. search -----------------------------------------------------------------
print("\n### B. search")
reset()
r = c.get("/api/audio/search", params={"q": "a&b c/中文", "limit": 1}, headers=AUTH)
show("search.200", "search -> 200?", r.status_code, 200)
show("search.params", "did Invidious receive q verbatim and type=video?",
     STATE["search_params"][0], {"q": "a&b c/中文", "type": "video"})
show("search.encoded", "is '&' percent-encoded in the upstream query (no param injection)?",
     "q=a%26b" in STATE["search_params"][1], True)
show("search.limit_and_shape", "limit=1 -> one result with the contract keys?",
     r.json(), {"results": [{"videoId": GOOD_ID, "title": "t1", "author": "a", "authorId": "UC1",
                             "lengthSeconds": 61, "liveNow": False,
                             "thumbnail": "https://i.test/1.jpg"}]})
show("search.skips_channels", "default limit: channel item dropped, 2 videos kept?",
     [x["videoId"] for x in c.get("/api/audio/search?q=x", headers=AUTH).json()["results"]],
     [GOOD_ID, "BBBBBBBBBBB"])
show("search.missing_q_422", "no q -> 422?", c.get("/api/audio/search", headers=AUTH).status_code, 422)
show("search.blank_q_422", "q='  ' -> 422?", c.get("/api/audio/search?q=%20%20", headers=AUTH).status_code, 422)
show("search.limit_422", "limit=21 -> 422?", c.get("/api/audio/search?q=x&limit=21", headers=AUTH).status_code, 422)
STATE["search_mode"] = "500"
show("search.upstream_502", "Invidious 500 -> 502?", c.get("/api/audio/search?q=x", headers=AUTH).status_code, 502)
STATE["search_mode"] = "timeout"
show("search.timeout_504", "Invidious timeout -> 504?", c.get("/api/audio/search?q=x", headers=AUTH).status_code, 504)

# --- C. audio ------------------------------------------------------------------
print("\n### C. audio")
reset()
show("audio.bad_id_422", "videoId 'short' -> 422?", c.get("/api/audio/short", headers=AUTH).status_code, 422)
show("audio.bad_id_chars_422", "videoId 'AAAAAAAAAA!' -> 422?",
     c.get("/api/audio/AAAAAAAAAA%21", headers=AUTH).status_code, 422)
show("audio.live_422", "liveNow video -> 422?", c.get(f"/api/audio/{LIVE_ID}", headers=AUTH).status_code, 422)
show("audio.no140_404", "no itag 140 (only 251) -> 404, no fallback?",
     c.get(f"/api/audio/{NOAUDIO_ID}", headers=AUTH).status_code, 404)
show("audio.gone_404", "Invidious 500 'unavailable' -> 404?",
     c.get(f"/api/audio/{GONE_ID}", headers=AUTH).status_code, 404)

reset()
r = c.get(f"/api/audio/{GOOD_ID}", headers=AUTH)
show("audio.full_200", "no Range -> 200, full length, exact bytes, audio/mp4?",
     (r.status_code, r.headers.get("content-length"), r.content == DATA,
      r.headers.get("content-type"), r.headers.get("accept-ranges")),
     (200, str(TOTAL), True, "audio/mp4", "bytes"))
for rng, s, e in (("bytes=0-", 0, TOTAL - 1), ("bytes=0-1023", 0, 1023), ("bytes=1000-", 1000, TOTAL - 1),
                  ("bytes=-500", TOTAL - 500, TOTAL - 1), ("bytes=2990-99999", 2990, TOTAL - 1)):
    r = c.get(f"/api/audio/{GOOD_ID}", headers={**AUTH, "Range": rng})
    show(f"audio.range[{rng}]", f"{rng} -> 206 with exact Content-Range/Length and bytes?",
         (r.status_code, r.headers.get("content-range"), r.headers.get("content-length"),
          r.content == DATA[s:e + 1]),
         (206, f"bytes {s}-{e}/{TOTAL}", str(e - s + 1), True))
for rng in ("bytes=3000-", "bytes=5000-6000", "bytes=-0"):
    r = c.get(f"/api/audio/{GOOD_ID}", headers={**AUTH, "Range": rng})
    show(f"audio.416[{rng}]", f"{rng} -> 416 with Content-Range bytes */total?",
         (r.status_code, r.headers.get("content-range")), (416, f"bytes */{TOTAL}"))
r = c.get(f"/api/audio/{GOOD_ID}", headers={**AUTH, "Range": "bytes=0-1,5-9"})
show("audio.multirange_full", "multi-range (unsupported) -> ignored, 200 full?",
     (r.status_code, len(r.content)), (200, TOTAL))
r = c.head(f"/api/audio/{GOOD_ID}", headers={**AUTH, "Range": "bytes=0-1023"})
show("audio.head_range", "HEAD + Range -> 206 headers, no body?",
     (r.status_code, r.headers.get("content-range"), r.headers.get("content-length"), r.content),
     (206, f"bytes 0-1023/{TOTAL}", "1024", b""))
r = c.head(f"/api/audio/{GOOD_ID}", headers=AUTH)
show("audio.head_full", "HEAD -> 200, full Content-Length, no body?",
     (r.status_code, r.headers.get("content-length"), r.content), (200, str(TOTAL), b""))
show("audio.cache_one_resolve", "all the above for one id used exactly 1 Invidious resolve?",
     STATE["inv_calls"], 1)

# 403 on the cached URL -> invalidate, re-resolve once, succeed
STATE["expired_urls"].add(audio_api._cache[GOOD_ID][0])
r = c.get(f"/api/audio/{GOOD_ID}", headers={**AUTH, "Range": "bytes=0-99"})
show("audio.expired_reresolve", "upstream 403 -> re-resolve once -> 206 with right bytes?",
     (r.status_code, r.content == DATA[:100], STATE["inv_calls"]), (206, True, 2))
# both the old and the re-resolved URL rejected -> 502, never an empty 200
STATE["expired_urls"].add(audio_api._cache[GOOD_ID][0])
STATE["expired_urls"].add("https://gv.test/a?n=3")
r = c.get(f"/api/audio/{GOOD_ID}", headers={**AUTH, "Range": "bytes=0-99"})
show("audio.expired_twice_502", "403 again after re-resolve -> 502 (not 200/206 empty)?",
     r.status_code, 502)


# Coalescing: N concurrent resolves for one uncached id -> 1 Invidious call
async def burst():
    reset()
    return await asyncio.gather(*[audio_api.resolve(GOOD_ID) for _ in range(5)])
res = asyncio.run(burst())
show("audio.coalesce", "5 concurrent resolves of one id -> 1 Invidious call, same URL?",
     (STATE["inv_calls"], len({u for u, _ in res})), (1, 1))

print("\nRESULT:", "all audio API checks passed" if not FAILS else f"FAILED: {FAILS}")
sys.exit(1 if FAILS else 0)
