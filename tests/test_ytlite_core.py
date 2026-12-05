"""Comprehensive offline unit tests for ytlite_core."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import sys
import time
import unittest
from typing import Any

import httpx

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ytlite_core
from ytlite_core import (
    AudioStreamInfo,
    CatalogSearchResult,
    ChannelDetails,
    ChannelPlaylistSummary,
    InvalidIdentifierError,
    LiveStreamUnsupportedError,
    MediaNotFoundError,
    ParsedYouTubeUrl,
    PlaylistDetails,
    PlaylistSearchResult,
    SearchResult,
    Track,
    UpstreamError,
    UpstreamTimeoutError,
    VideoMetadata,
    YtliteCoreClient,
    YtliteCoreConfig,
    extract_youtube_video_id,
    normalize_thumb,
    parse_youtube_url,
)

VID_A = "AAAAAAAAAAA"
VID_B = "BBBBBBBBBBB"
VID_C = "CCCCCCCCCCC"
VID_LIVE = "LLLLLLLLLLL"
VID_GONE = "GGGGGGGGGGG"
VID_NO140 = "NNNNNNNNNNN"
CHAN_ID = "UC1234567890123456789012"
CHAN_HANDLE = "@TestCreator_01"
PL_ID = "PL1234567890abcdef"


def _scratch_dir() -> pathlib.Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    path = pathlib.Path(base) / "scratch" / "ytlite-core" / "import-test"
    path.mkdir(parents=True, exist_ok=True)
    return path


class TestZeroSideEffectImport(unittest.TestCase):
    def test_clean_subprocess_import_has_no_side_effects(self) -> None:
        cwd = _scratch_dir()
        before_entries = set(os.listdir(cwd))
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "PYTHONPATH": str(REPO_ROOT),
        }
        # Deliberately omit SESSION_SECRET_KEY, INVIDIOUS_API_URL, etc.
        code = (
            "import json, sys, ytlite_core\n"
            "from ytlite_core import PlaylistSearchResult, CatalogSearchResult\n"
            "forbidden = [m for m in ('fastapi', 'jinja2', 'google', 'sqlalchemy', 'itsdangerous', 'yt_dlp') "
            "if m in sys.modules]\n"
            "print(json.dumps({'version': ytlite_core.__version__, 'forbidden': forbidden, "
            "'exports': [PlaylistSearchResult.__name__, CatalogSearchResult.__name__]}))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout.strip())
        self.assertEqual(payload["version"], "0.1.0")
        self.assertEqual(payload["forbidden"], [])
        self.assertEqual(payload["exports"], ["PlaylistSearchResult", "CatalogSearchResult"])
        self.assertEqual(set(os.listdir(cwd)), before_entries)


class TestUrlParsingAndThumbnails(unittest.TestCase):
    def test_parse_youtube_url_matrix(self) -> None:
        cases: list[tuple[str, dict[str, Any]]] = [
            (
                f"https://www.youtube.com/watch?v={VID_A}",
                {"kind": "video", "video_id": VID_A, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://www.youtube.com/watch?v={VID_A}&list={PL_ID}&index=3",
                {"kind": "video", "video_id": VID_A, "playlist_id": PL_ID, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://youtube.com/shorts/{VID_A}",
                {"kind": "video", "video_id": VID_A, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://www.youtube.com/live/{VID_A}?feature=share",
                {"kind": "video", "video_id": VID_A, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://www.youtube.com/embed/{VID_A}",
                {"kind": "video", "video_id": VID_A, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://www.youtube.com/v/{VID_A}",
                {"kind": "video", "video_id": VID_A, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://youtu.be/{VID_A}",
                {"kind": "video", "video_id": VID_A, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://youtu.be/{VID_A}?list={PL_ID}",
                {"kind": "video", "video_id": VID_A, "playlist_id": PL_ID, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://music.youtube.com/watch?v={VID_B}&list=RDAMVM{VID_B}",
                {"kind": "video", "video_id": VID_B, "playlist_id": f"RDAMVM{VID_B}", "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://music.youtube.com/playlist?list={PL_ID}",
                {"kind": "playlist", "video_id": None, "playlist_id": PL_ID, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://www.youtube.com/playlist?list={PL_ID}",
                {"kind": "playlist", "video_id": None, "playlist_id": PL_ID, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://www.youtube.com/channel/{CHAN_ID}",
                {"kind": "channel", "video_id": None, "playlist_id": None, "channel_id": CHAN_ID, "channel_handle": None},
            ),
            (
                f"https://www.youtube.com/{CHAN_HANDLE}",
                {"kind": "channel", "video_id": None, "playlist_id": None, "channel_id": None, "channel_handle": CHAN_HANDLE},
            ),
            (
                f"https://www.youtube.com/{CHAN_HANDLE}/videos",
                {"kind": "channel", "video_id": None, "playlist_id": None, "channel_id": None, "channel_handle": CHAN_HANDLE},
            ),
            (
                f"youtu.be/{VID_C}",
                {"kind": "video", "video_id": VID_C, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
            (
                f"https://example.com/watch?v={VID_A}",
                {"kind": "unknown", "video_id": None, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
            (
                "just a search query",
                {"kind": "unknown", "video_id": None, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
            (
                "",
                {"kind": "unknown", "video_id": None, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
            (
                "https://www.youtube.com/watch?v=too_short",
                {"kind": "unknown", "video_id": None, "playlist_id": None, "channel_id": None, "channel_handle": None},
            ),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                parsed = parse_youtube_url(url)
                self.assertIsInstance(parsed, ParsedYouTubeUrl)
                self.assertEqual(parsed.kind, expected["kind"])
                self.assertEqual(parsed.video_id, expected["video_id"])
                self.assertEqual(parsed.playlist_id, expected["playlist_id"])
                self.assertEqual(parsed.channel_id, expected["channel_id"])
                self.assertEqual(parsed.channel_handle, expected["channel_handle"])
                self.assertEqual(extract_youtube_video_id(url), expected["video_id"])
                self.assertEqual(parsed.to_dict()["kind"], expected["kind"])

    def test_normalize_thumb(self) -> None:
        hq = f"https://i.ytimg.com/vi/{VID_A}/hqdefault.jpg"
        self.assertEqual(normalize_thumb(VID_A, ""), hq)
        self.assertEqual(normalize_thumb(VID_A, f"/vi/{VID_A}/hqdefault.jpg"), hq)
        self.assertEqual(normalize_thumb(VID_A, f"http://invidious:3000/vi/{VID_A}/hqdefault.jpg"), hq)
        self.assertEqual(normalize_thumb(VID_A, f"http://localhost:1215/vi/{VID_A}/hqdefault.jpg"), hq)
        self.assertEqual(normalize_thumb(VID_A, f"https://i.ytimg.com/vi/{VID_A}/maxresdefault.jpg"), hq)
        self.assertEqual(
            normalize_thumb(VID_A, "https://i.test/custom.jpg"),
            "https://i.test/custom.jpg",
        )


class TestYtliteCoreClient(unittest.IsolatedAsyncioTestCase):
    def _make_invidious_transport(self, state: dict[str, Any]) -> httpx.MockTransport:
        async def handler(req: httpx.Request) -> httpx.Response:
            state["requests"].append((req.method, str(req.url), dict(req.url.params)))
            if req.url.host == "invidious.test":
                if state.get("fail_mode") == "connect":
                    raise httpx.ConnectError("connection refused", request=req)
                if state.get("fail_mode") == "timeout":
                    raise httpx.ReadTimeout("timed out", request=req)
                if state.get("fail_mode") == "500":
                    return httpx.Response(500, json={"error": "internal failure"})

                path = req.url.path
                if path == "/api/v1/search":
                    q_type = req.url.params.get("type")
                    if q_type == "channel":
                        return httpx.Response(
                            200,
                            json=[
                                {
                                    "type": "channel",
                                    "author": "Handle Creator",
                                    "authorId": CHAN_ID,
                                    "authorUrl": f"/{CHAN_HANDLE}",
                                }
                            ],
                        )
                    if q_type == "playlist":
                        if state.get("playlist_search_fail"):
                            return httpx.Response(500, json={"error": "playlist search down"})
                        page = req.url.params.get("page", "1")
                        if page == "2":
                            return httpx.Response(
                                200,
                                json=[
                                    {
                                        "type": "playlist",
                                        "playlistId": "PLpage2only00000001",
                                        "title": "Page 2 Playlist",
                                        "author": "Curator P2",
                                        "authorId": CHAN_ID,
                                        "videoCount": 18,
                                        "videos": [{"videoId": VID_C, "videoThumbnails": []}],
                                    }
                                ],
                            )
                        return httpx.Response(
                            200,
                            json=[
                                {
                                    "type": "playlist",
                                    "playlistId": PL_ID,
                                    "title": "Kids Sleep Mix",
                                    "author": "Curator 1",
                                    "authorId": CHAN_ID,
                                    "videoCount": 25,
                                    "playlistThumbnail": "https://i.test/pl1.jpg",
                                },
                                {"type": "video", "videoId": VID_A, "title": "Ignored Video"},
                                {
                                    "type": "playlist",
                                    "playlistId": "PLsecond0000000002",
                                    "title": "Lullaby Hits",
                                    "author": "Curator 2",
                                    "authorId": CHAN_ID,
                                    "videoCount": 14,
                                    "videos": [{"videoId": VID_B, "videoThumbnails": []}],
                                },
                            ],
                        )
                    page = req.url.params.get("page", "1")
                    if page == "2":
                        return httpx.Response(
                            200,
                            json=[
                                {
                                    "type": "video",
                                    "videoId": VID_C,
                                    "title": "Page 2 Track",
                                    "author": "Artist C",
                                    "authorId": CHAN_ID,
                                    "lengthSeconds": 185,
                                    "videoThumbnails": [
                                        {"quality": "maxres", "url": f"https://i.ytimg.com/vi/{VID_C}/maxresdefault.jpg"},
                                        {"quality": "high", "url": f"http://invidious:3000/vi/{VID_C}/hqdefault.jpg"},
                                    ],
                                }
                            ],
                        )
                    return httpx.Response(
                        200,
                        json=[
                            {
                                "type": "video",
                                "videoId": VID_A,
                                "title": "Track A",
                                "author": "Artist A",
                                "authorId": CHAN_ID,
                                "lengthSeconds": 210,
                                "liveNow": False,
                                "viewCount": 1234,
                                "videoThumbnails": [{"quality": "high", "url": "https://i.test/a.jpg"}],
                            },
                            {"type": "channel", "authorId": CHAN_ID},
                            {
                                "type": "video",
                                "videoId": VID_B,
                                "title": "Track B",
                                "author": "Artist B",
                                "authorId": CHAN_ID,
                                "lengthSeconds": 95,
                                "videoThumbnails": [],
                            },
                        ],
                    )

                if path == "/api/v1/resolveurl":
                    if state.get("resolveurl_404"):
                        return httpx.Response(404, json={"error": "not found"})
                    return httpx.Response(200, json={"ucid": CHAN_ID})

                if path == f"/api/v1/channels/{CHAN_ID}":
                    return httpx.Response(
                        200,
                        json={
                            "author": "Test Creator",
                            "authorId": CHAN_ID,
                            "description": "Channel bio",
                            "subCount": 5000,
                            "totalViews": 99999,
                            "authorBanners": [{"url": "https://i.test/banner.jpg"}],
                            "authorThumbnails": [{"url": "https://i.test/avatar.jpg"}],
                            "latestVideos": [
                                {
                                    "videoId": VID_A,
                                    "title": "Latest Upload",
                                    "lengthSeconds": 302,
                                    "viewCount": 420,
                                    "publishedText": "2 days ago",
                                    "videoThumbnails": [
                                        {"quality": "maxres", "url": f"https://i.ytimg.com/vi/{VID_A}/maxresdefault.jpg"}
                                    ],
                                }
                            ],
                        },
                    )

                if path == f"/api/v1/channels/{CHAN_ID}/playlists":
                    return httpx.Response(
                        200,
                        json={
                            "playlists": [
                                {
                                    "playlistId": PL_ID,
                                    "title": "Kids Songs",
                                    "playlistThumbnail": "https://i.test/pl.jpg",
                                    "videoCount": 12,
                                    "author": "Test Creator",
                                    "authorId": CHAN_ID,
                                }
                            ]
                        },
                    )

                if path == f"/api/v1/playlists/{PL_ID}":
                    page = req.url.params.get("page", "1")
                    if page == "2":
                        return httpx.Response(
                            200,
                            json={
                                "playlistId": PL_ID,
                                "title": "Kids Songs",
                                "author": "Test Creator",
                                "authorId": CHAN_ID,
                                "videoCount": 3,
                                "videos": [
                                    {
                                        "videoId": VID_C,
                                        "title": "Song 3 (Page 2)",
                                        "author": "Singer 3",
                                        "authorId": CHAN_ID,
                                        "lengthSeconds": 180,
                                        "index": 2,
                                        "videoThumbnails": [],
                                    }
                                ],
                            },
                        )
                    return httpx.Response(
                        200,
                        json={
                            "playlistId": PL_ID,
                            "title": "Kids Songs",
                            "author": "Test Creator",
                            "authorId": CHAN_ID,
                            "description": "Best hits",
                            "viewCount": 888,
                            "updated": 1700000000,
                            "videoCount": 2,
                            "playlistThumbnail": "https://i.test/pl.jpg",
                            "videos": [
                                {
                                    "videoId": VID_A,
                                    "title": "Song 1",
                                    "author": "Singer 1",
                                    "authorId": CHAN_ID,
                                    "lengthSeconds": 144,
                                    "index": 0,
                                    "videoThumbnails": [],
                                },
                                {
                                    "videoId": VID_B,
                                    "title": "Song 2",
                                    "author": "Singer 2",
                                    "authorId": CHAN_ID,
                                    "lengthSeconds": 255,
                                    "index": 1,
                                    "videoThumbnails": [{"quality": "high", "url": "https://i.test/b.jpg"}],
                                },
                            ],
                        },
                    )

                if path.startswith("/api/v1/videos/"):
                    vid = path.rsplit("/", 1)[-1]
                    state["video_calls"] = state.get("video_calls", 0) + 1
                    if state.get("video_delay_s"):
                        await asyncio.sleep(state["video_delay_s"])
                    if vid == VID_GONE:
                        return httpx.Response(500, json={"error": "This video is unavailable"})
                    if vid == VID_LIVE:
                        return httpx.Response(
                            200,
                            json={
                                "videoId": VID_LIVE,
                                "title": "Live Show",
                                "author": "Live Author",
                                "authorId": CHAN_ID,
                                "lengthSeconds": 0,
                                "liveNow": True,
                                "isUpcoming": False,
                                "hlsUrl": "https://gv.test/live.m3u8",
                                "adaptiveFormats": [],
                            },
                        )
                    if vid == VID_NO140:
                        return httpx.Response(
                            200,
                            json={
                                "videoId": VID_NO140,
                                "title": "Opus Only",
                                "adaptiveFormats": [
                                    {"itag": "251", "url": "https://gv.test/opus", "clen": "1000"}
                                ],
                            },
                        )
                    expire = int(time.time()) + 3600
                    clen = "" if state.get("omit_clen") else "4096"
                    return httpx.Response(
                        200,
                        json={
                            "videoId": vid,
                            "title": f"Video {vid}",
                            "author": "Test Creator",
                            "authorId": CHAN_ID,
                            "lengthSeconds": 199,
                            "description": "Detailed description",
                            "viewCount": 5555,
                            "liveNow": False,
                            "isUpcoming": False,
                            "hlsUrl": None,
                            "videoThumbnails": [{"quality": "high", "url": "https://i.test/v.jpg"}],
                            "recommendedVideos": [
                                {
                                    "videoId": VID_B,
                                    "title": "Related Video",
                                    "author": "Other",
                                    "authorId": CHAN_ID,
                                    "lengthSeconds": 120,
                                }
                            ],
                            "adaptiveFormats": [
                                {"itag": "251", "url": "https://gv.test/opus", "clen": "999"},
                                {
                                    "itag": "140",
                                    "url": f"https://gv.test/audio/{vid}?n={state['video_calls']}&expire={expire}",
                                    "clen": clen,
                                    "type": 'audio/mp4; codecs="mp4a.40.2"',
                                },
                            ],
                        },
                    )

            if req.url.host == "gv.test":
                if req.headers.get("range") == "bytes=0-0":
                    return httpx.Response(
                        206,
                        content=b"x",
                        headers={"Content-Range": "bytes 0-0/8192", "Content-Length": "1"},
                    )
                return httpx.Response(200, content=b"x" * 10, headers={"Content-Length": "10"})

            return httpx.Response(404)

        return httpx.MockTransport(handler)

    def _make_fake_ytdlp(self, calls: list[tuple[str, dict[str, Any]]]):
        def extractor(target: str, opts: dict[str, Any]) -> dict[str, Any]:
            calls.append((target, opts))
            if target.startswith("ytsearch"):
                return {
                    "entries": [
                        {
                            "id": VID_A,
                            "title": "Fallback Song 1",
                            "channel": "FB Artist 1",
                            "channel_id": CHAN_ID,
                            "duration": 180.4,
                            "thumbnail": f"https://i.ytimg.com/vi/{VID_A}/maxresdefault.jpg",
                        },
                        {
                            "id": VID_B,
                            "title": "Fallback Song 2",
                            "uploader": "FB Artist 2",
                            "uploader_id": CHAN_ID,
                            "duration": 240,
                        },
                        {
                            "id": VID_C,
                            "title": "Fallback Song 3",
                            "channel": "FB Artist 3",
                            "channel_id": CHAN_ID,
                            "duration": 300,
                        },
                    ]
                }
            if target.endswith("/videos"):
                return {
                    "channel_id": CHAN_ID,
                    "channel": "Fallback Channel",
                    "uploader_id": CHAN_HANDLE,
                    "description": "FB channel desc",
                    "channel_follower_count": 777,
                    "thumbnails": [{"id": "avatar_uncropped", "url": "https://i.test/fb_avatar.jpg"}],
                    "entries": [
                        {
                            "id": VID_A,
                            "title": "FB Upload",
                            "duration": 150,
                            "view_count": 321,
                        }
                    ],
                }
            if target.endswith("/playlists"):
                return {
                    "channel_id": CHAN_ID,
                    "channel": "Fallback Channel",
                    "entries": [
                        {
                            "id": PL_ID,
                            "title": "FB Playlist",
                            "playlist_count": 7,
                            "thumbnail": "https://i.test/fb_pl.jpg",
                        }
                    ],
                }
            if "sp=EgIQAw%3D%3D" in target:
                return {
                    "entries": [
                        {
                            "id": PL_ID,
                            "title": "YT Fallback Playlist 1",
                            "uploader": "FB Curator 1",
                            "channel_id": CHAN_ID,
                            "playlist_count": 15,
                            "thumbnail": "https://i.test/fb_pl1.jpg",
                        },
                        {
                            "id": "PLfb00000000000002",
                            "title": "YT Fallback Playlist 2",
                            "channel": "FB Curator 2",
                            "uploader_id": CHAN_ID,
                            "video_count": 22,
                            "thumbnails": [{"url": "https://i.test/fb_pl2.jpg"}],
                        },
                        {
                            "url": "https://www.youtube.com/playlist?list=PLfb00000000000003",
                            "title": "YT Fallback Playlist 3",
                            "author": "FB Curator 3",
                            "entry_count": 9,
                        },
                    ]
                }
            if "playlist?list=" in target:
                if "list=RD" in target:
                    return {
                        "id": "RDmix00000001",
                        "title": "Endless Mix",
                        "entries": [
                            {"id": VID_A, "title": "Mix 1", "duration": 120},
                            {"id": VID_B, "title": "Mix 2", "duration": 130},
                        ],
                    }
                return {
                    "id": PL_ID,
                    "title": "Fallback Playlist",
                    "channel": "FB Owner",
                    "channel_id": CHAN_ID,
                    "playlist_count": 3,
                    "entries": [
                        {"id": VID_A, "title": "FB Track 1", "duration": 111},
                        {"id": VID_B, "title": "FB Track 2", "duration": 222},
                        {"id": VID_C, "title": "FB Track 3", "duration": 333},
                    ],
                }
            if VID_LIVE in target:
                return {"id": VID_LIVE, "title": "FB Live", "is_live": True, "live_status": "is_live"}
            if VID_GONE in target:
                raise RuntimeError("ERROR: Video unavailable")
            if VID_NO140 in target:
                return {
                    "id": VID_NO140,
                    "title": "FB No M4A",
                    "formats": [
                        {"format_id": "251", "ext": "webm", "vcodec": "none", "acodec": "opus", "url": "https://gv.test/opus"}
                    ],
                }
            expire = int(time.time()) + 3600
            return {
                "id": VID_A,
                "title": "Fallback Video",
                "channel": "FB Author",
                "channel_id": CHAN_ID,
                "duration": 205,
                "description": "FB description",
                "view_count": 1000,
                "formats": [
                    {
                        "format_id": "91",
                        "ext": "mp4",
                        "protocol": "m3u8_native",
                        "url": "https://gv.test/bad.m3u8",
                    },
                    {
                        "format_id": "140",
                        "ext": "m4a",
                        "vcodec": "none",
                        "acodec": "mp4a.40.2",
                        "filesize": 6543,
                        "url": f"https://gv.test/ytdlp/{VID_A}?expire={expire}",
                    },
                ],
            }

        return extractor

    async def test_pooled_client_lifecycle_and_transport_swap(self) -> None:
        state: dict[str, Any] = {"requests": []}
        transport1 = self._make_invidious_transport(state)
        cfg = YtliteCoreConfig(invidious_url="http://invidious.test", transport=transport1)
        async with YtliteCoreClient(cfg) as client:
            c1 = await client._get_http_client()
            await client.search_videos("piano", limit=1)
            c2 = await client._get_http_client()
            self.assertIs(c1, c2)
            self.assertFalse(c1.is_closed)

            # Mutating _transport seam swaps the pooled client cleanly
            transport2 = self._make_invidious_transport(state)
            client._transport = transport2
            c3 = await client._get_http_client()
            self.assertIsNot(c1, c3)
            self.assertTrue(c1.is_closed)
            self.assertIs(client.config.transport, transport2)
        self.assertTrue(c3.is_closed)

    async def test_search_pagination_invidious_and_ytdlp_fallback(self) -> None:
        state: dict[str, Any] = {"requests": []}
        ytdlp_calls: list[tuple[str, dict[str, Any]]] = []
        cfg = YtliteCoreConfig(
            invidious_url="http://invidious.test",
            transport=self._make_invidious_transport(state),
            ytdlp_extractor=self._make_fake_ytdlp(ytdlp_calls),
        )
        async with YtliteCoreClient(cfg) as client:
            r1 = await client.search_videos("lullaby", page=1, limit=1)
            self.assertIsInstance(r1, SearchResult)
            self.assertEqual(r1.source, "invidious")
            self.assertTrue(r1.has_more)
            self.assertEqual(len(r1.tracks), 1)
            self.assertEqual(r1.tracks[0].video_id, VID_A)
            self.assertEqual(r1.tracks[0].length_seconds, 210)
            self.assertNotIn("page", state["requests"][-1][2])

            r2 = await client.search_videos("lullaby", page=2, limit=5)
            self.assertEqual(state["requests"][-1][2]["page"], "2")
            self.assertFalse(r2.has_more)
            self.assertEqual(r2.tracks[0].video_id, VID_C)
            self.assertEqual(r2.tracks[0].thumbnail, f"https://i.ytimg.com/vi/{VID_C}/hqdefault.jpg")
            self.assertEqual(r2.to_dict()["source"], "invidious")

            # Invidious 500 -> automatic yt-dlp fallback
            state["fail_mode"] = "500"
            fb = await client.search_videos("lullaby", page=1, limit=2)
            self.assertEqual(fb.source, "yt-dlp")
            self.assertTrue(fb.has_more)
            self.assertEqual([t.video_id for t in fb.tracks], [VID_A, VID_B])
            self.assertEqual(fb.tracks[0].thumbnail, f"https://i.ytimg.com/vi/{VID_A}/hqdefault.jpg")
            self.assertEqual(ytdlp_calls[-1][0], "ytsearch3:lullaby")

            # Page 2 via yt-dlp fallback slices cleanly and sets has_more=False
            fb2 = await client.search_videos("lullaby", page=2, limit=2)
            self.assertEqual([t.video_id for t in fb2.tracks], [VID_C])
            self.assertFalse(fb2.has_more)
            self.assertEqual(ytdlp_calls[-1][0], "ytsearch5:lullaby")

        # invidious_url=None directly uses yt-dlp
        direct_calls: list[tuple[str, dict[str, Any]]] = []
        async with YtliteCoreClient(
            YtliteCoreConfig(invidious_url=None, ytdlp_extractor=self._make_fake_ytdlp(direct_calls))
        ) as client:
            res = await client.search_videos("kids", page=1, limit=2)
            self.assertEqual(res.source, "yt-dlp")
            self.assertEqual(len(res.tracks), 2)
            self.assertTrue(res.has_more)

        # Disabled fallback propagates UpstreamError / UpstreamTimeoutError
        state["fail_mode"] = "timeout"
        async with YtliteCoreClient(
            YtliteCoreConfig(
                invidious_url="http://invidious.test",
                transport=self._make_invidious_transport(state),
                enable_ytdlp_fallback=False,
            )
        ) as client:
            with self.assertRaises(UpstreamTimeoutError):
                await client.search_videos("slow")

    async def test_video_channel_and_playlist_invidious_and_ytdlp(self) -> None:
        state: dict[str, Any] = {"requests": []}
        ytdlp_calls: list[tuple[str, dict[str, Any]]] = []
        cfg = YtliteCoreConfig(
            invidious_url="http://invidious.test",
            transport=self._make_invidious_transport(state),
            ytdlp_extractor=self._make_fake_ytdlp(ytdlp_calls),
        )
        async with YtliteCoreClient(cfg) as client:
            # 1. Video metadata (Invidious)
            vm = await client.get_video_metadata(VID_A)
            self.assertIsInstance(vm, VideoMetadata)
            self.assertEqual(vm.source, "invidious")
            self.assertEqual(vm.length_seconds, 199)
            self.assertEqual(len(vm.related_videos), 1)
            self.assertEqual(vm.related_videos[0].length_seconds, 120)
            self.assertEqual(vm.to_dict()["video_id"], VID_A)

            # 2. Channel details by UC... ID (Invidious)
            ch = await client.get_channel_details(CHAN_ID)
            self.assertIsInstance(ch, ChannelDetails)
            self.assertEqual(ch.channel_id, CHAN_ID)
            self.assertEqual(ch.videos[0].length_seconds, 302)
            self.assertEqual(ch.videos[0].thumbnail, f"https://i.ytimg.com/vi/{VID_A}/hqdefault.jpg")
            self.assertEqual(ch.to_dict()["channel_id"], CHAN_ID)

            # 3. Channel details by @handle (resolveurl -> UC...)
            ch_h = await client.get_channel_details(CHAN_HANDLE)
            self.assertEqual(ch_h.channel_id, CHAN_ID)
            self.assertEqual(ch_h.handle, CHAN_HANDLE)

            # 4. Channel details by @handle when resolveurl 404s -> search?type=channel
            state["resolveurl_404"] = True
            ch_h2 = await client.get_channel_details(CHAN_HANDLE)
            self.assertEqual(ch_h2.channel_id, CHAN_ID)

            # 5. Channel playlists (Invidious, both UC... and @handle)
            pls = await client.get_channel_playlists(CHAN_HANDLE)
            self.assertEqual(len(pls), 1)
            self.assertIsInstance(pls[0], ChannelPlaylistSummary)
            self.assertEqual(pls[0].playlist_id, PL_ID)
            self.assertEqual(pls[0].video_count, 12)
            self.assertEqual(pls[0].to_dict()["playlist_id"], PL_ID)

            # 6. Playlist expansion with length_seconds populated!
            pl = await client.get_playlist_details(PL_ID)
            self.assertIsInstance(pl, PlaylistDetails)
            self.assertEqual(pl.source, "invidious")
            self.assertEqual([t.length_seconds for t in pl.tracks], [144, 255])
            self.assertEqual(pl.to_dict()["playlist_id"], PL_ID)

            # 7. All four methods fall back cleanly to yt-dlp when Invidious is unreachable
            state["fail_mode"] = "connect"
            vm_fb = await client.get_video_metadata(VID_A)
            self.assertEqual(vm_fb.source, "yt-dlp")
            self.assertEqual(vm_fb.length_seconds, 205)

            ch_fb = await client.get_channel_details(CHAN_HANDLE)
            self.assertEqual(ch_fb.source, "yt-dlp")
            self.assertEqual(ch_fb.videos[0].length_seconds, 150)

            pls_fb = await client.get_channel_playlists(CHAN_ID)
            self.assertEqual(len(pls_fb), 1)
            self.assertEqual(pls_fb[0].playlist_id, PL_ID)
            self.assertEqual(pls_fb[0].video_count, 7)

            pl_fb = await client.get_playlist_details(PL_ID)
            self.assertEqual(pl_fb.source, "yt-dlp")
            self.assertEqual([t.length_seconds for t in pl_fb.tracks], [111, 222, 333])

    async def test_resolve_audio_stream_cache_coalescing_probe_errors_and_fallback(self) -> None:
        state: dict[str, Any] = {"requests": [], "video_calls": 0, "video_delay_s": 0.03}
        ytdlp_calls: list[tuple[str, dict[str, Any]]] = []
        cfg = YtliteCoreConfig(
            invidious_url="http://invidious.test",
            transport=self._make_invidious_transport(state),
            ytdlp_extractor=self._make_fake_ytdlp(ytdlp_calls),
            max_cache_entries=2,
        )
        async with YtliteCoreClient(cfg) as client:
            # Concurrent coalescing: 5 calls -> 1 Invidious request
            results = await asyncio.gather(*[client.resolve_audio_stream(VID_A) for _ in range(5)])
            self.assertEqual(state["video_calls"], 1)
            self.assertEqual(len({r.url for r in results}), 1)
            info = results[0]
            self.assertIsInstance(info, AudioStreamInfo)
            self.assertEqual(info.source, "invidious")
            self.assertEqual(info.content_length, 4096)
            self.assertEqual(info.mime_type, "audio/mp4")
            self.assertGreater(info.expires_at, time.time())
            self.assertEqual(info.to_dict()["video_id"], VID_A)

            # Cache hit -> still 1 Invidious call
            info2 = await client.resolve_audio_stream(VID_A)
            self.assertEqual(state["video_calls"], 1)
            self.assertEqual(info2.url, info.url)

            # Wrong URL invalidation is a no-op; matching URL invalidates
            self.assertFalse(client.invalidate_audio_stream(VID_A, "https://gv.test/other"))
            self.assertTrue(client.invalidate_audio_stream(VID_A, info.url))

            # Missing clen triggers bytes=0-0 Range probe -> 8192
            state["omit_clen"] = True
            state["video_delay_s"] = 0
            probed = await client.resolve_audio_stream(VID_A)
            self.assertEqual(state["video_calls"], 2)
            self.assertEqual(probed.content_length, 8192)
            state["omit_clen"] = False

            # Bounded cache eviction (max_cache_entries=2)
            await client.resolve_audio_stream(VID_B)
            await client.resolve_audio_stream(VID_C)
            self.assertEqual(len(client._audio_cache), 2)
            self.assertNotIn(VID_A, client._audio_cache)

            # Definitive media errors do NOT fall back to yt-dlp
            with self.assertRaises(LiveStreamUnsupportedError):
                await client.resolve_audio_stream(VID_LIVE)
            with self.assertRaises(MediaNotFoundError):
                await client.resolve_audio_stream(VID_GONE)
            with self.assertRaises(MediaNotFoundError):
                await client.resolve_audio_stream(VID_NO140)
            with self.assertRaises(InvalidIdentifierError):
                await client.resolve_audio_stream("bad")
            self.assertEqual(len(ytdlp_calls), 0)

            # Invidious outage -> falls back to yt-dlp
            state["fail_mode"] = "connect"
            client.clear_audio_cache()
            fb = await client.resolve_audio_stream(VID_A)
            self.assertEqual(fb.source, "yt-dlp")
            self.assertEqual(fb.content_length, 6543)
            self.assertEqual(fb.itag, "140")
            self.assertEqual(len(ytdlp_calls), 1)

            # yt-dlp live / unavailable / no-140 errors map cleanly
            with self.assertRaises(LiveStreamUnsupportedError):
                await client.resolve_audio_stream(VID_LIVE)
            with self.assertRaises(MediaNotFoundError):
                await client.resolve_audio_stream(VID_GONE)
            with self.assertRaises(MediaNotFoundError):
                await client.resolve_audio_stream(VID_NO140)

    async def test_search_playlists_invidious_and_ytdlp_fallback(self) -> None:
        state: dict[str, Any] = {"requests": []}
        ytdlp_calls: list[tuple[str, dict[str, Any]]] = []
        cfg = YtliteCoreConfig(
            invidious_url="http://invidious.test",
            transport=self._make_invidious_transport(state),
            ytdlp_extractor=self._make_fake_ytdlp(ytdlp_calls),
        )
        async with YtliteCoreClient(cfg) as client:
            with self.assertRaises(InvalidIdentifierError):
                await client.search_playlists("   ")
            with self.assertRaises(InvalidIdentifierError):
                await client.search_playlists("lullaby", page=0)
            with self.assertRaises(InvalidIdentifierError):
                await client.search_playlists("lullaby", limit=0)

            p1 = await client.search_playlists("lullaby", page=1, limit=1)
            self.assertIsInstance(p1, PlaylistSearchResult)
            self.assertEqual(p1.source, "invidious")
            self.assertTrue(p1.has_more)
            self.assertEqual(len(p1.playlists), 1)
            self.assertEqual(p1.playlists[0].playlist_id, PL_ID)
            self.assertEqual(p1.playlists[0].video_count, 25)
            self.assertEqual(p1.playlists[0].thumbnail, "https://i.test/pl1.jpg")
            self.assertEqual(state["requests"][-1][2]["type"], "playlist")
            self.assertNotIn("page", state["requests"][-1][2])

            p1_all = await client.search_playlists("lullaby", page=1, limit=10)
            self.assertEqual(len(p1_all.playlists), 2)
            self.assertEqual(
                p1_all.playlists[1].thumbnail,
                f"https://i.ytimg.com/vi/{VID_B}/hqdefault.jpg",
            )

            p2 = await client.search_playlists("lullaby", page=2, limit=5)
            self.assertEqual(state["requests"][-1][2]["page"], "2")
            self.assertFalse(p2.has_more)
            self.assertEqual(p2.playlists[0].playlist_id, "PLpage2only00000001")
            self.assertEqual(p2.to_dict()["playlists"][0]["playlist_id"], "PLpage2only00000001")

            # Invidious outage -> yt-dlp fallback with sp=EgIQAw%3D%3D
            state["fail_mode"] = "connect"
            fb1 = await client.search_playlists("kids songs", page=1, limit=2)
            self.assertEqual(fb1.source, "yt-dlp")
            self.assertTrue(fb1.has_more)
            self.assertEqual(
                [p.playlist_id for p in fb1.playlists],
                [PL_ID, "PLfb00000000000002"],
            )
            self.assertIn("search_query=kids+songs&sp=EgIQAw%3D%3D", ytdlp_calls[-1][0])
            self.assertEqual(ytdlp_calls[-1][1]["playlistend"], 3)

            fb2 = await client.search_playlists("kids songs", page=2, limit=2)
            self.assertFalse(fb2.has_more)
            self.assertEqual([p.playlist_id for p in fb2.playlists], ["PLfb00000000000003"])
            self.assertEqual(ytdlp_calls[-1][1]["playlistend"], 5)

    async def test_search_catalog_and_graceful_degradation(self) -> None:
        state: dict[str, Any] = {"requests": []}
        ytdlp_calls: list[tuple[str, dict[str, Any]]] = []
        cfg = YtliteCoreConfig(
            invidious_url="http://invidious.test",
            transport=self._make_invidious_transport(state),
            ytdlp_extractor=self._make_fake_ytdlp(ytdlp_calls),
        )
        async with YtliteCoreClient(cfg) as client:
            with self.assertRaises(InvalidIdentifierError):
                await client.search_catalog(" ", playlist_limit=2)
            with self.assertRaises(InvalidIdentifierError):
                await client.search_catalog("lullaby", playlist_limit=-1)

            cat = await client.search_catalog("lullaby", page=1, limit=5, playlist_limit=2)
            self.assertIsInstance(cat, CatalogSearchResult)
            self.assertEqual(cat.source, "invidious")
            self.assertEqual([t.video_id for t in cat.tracks], [VID_A, VID_B])
            self.assertEqual([p.playlist_id for p in cat.playlists], [PL_ID, "PLsecond0000000002"])
            self.assertEqual(len(cat.to_dict()["tracks"]), 2)
            self.assertEqual(len(cat.to_dict()["playlists"]), 2)

            # playlist_limit=0 skips playlist search entirely
            cat_no_pl = await client.search_catalog("lullaby", page=1, limit=5, playlist_limit=0)
            self.assertEqual(cat_no_pl.playlists, [])
            self.assertEqual(len(cat_no_pl.tracks), 2)

            # Playlist search fails while fallback disabled -> degrades to playlists=[]
            client_no_fb = YtliteCoreClient(
                YtliteCoreConfig(
                    invidious_url="http://invidious.test",
                    transport=self._make_invidious_transport(state),
                    enable_ytdlp_fallback=False,
                )
            )
            state["playlist_search_fail"] = True
            degraded = await client_no_fb.search_catalog("lullaby", limit=5, playlist_limit=3)
            self.assertEqual(len(degraded.tracks), 2)
            self.assertEqual(degraded.playlists, [])
            self.assertEqual(degraded.source, "invidious")

            # Both fail -> raises UpstreamError
            state["fail_mode"] = "500"
            with self.assertRaises(UpstreamError):
                await client_no_fb.search_catalog("lullaby")
            await client_no_fb.aclose()

            # With yt-dlp fallback enabled, both fall back cleanly
            fb_cat = await client.search_catalog("lullaby", page=1, limit=2, playlist_limit=2)
            self.assertEqual(fb_cat.source, "yt-dlp")
            self.assertEqual([t.video_id for t in fb_cat.tracks], [VID_A, VID_B])
            self.assertEqual([p.playlist_id for p in fb_cat.playlists], [PL_ID, "PLfb00000000000002"])

    async def test_get_playlist_details_pagination_and_rd_mix_bounds(self) -> None:
        state: dict[str, Any] = {"requests": []}
        ytdlp_calls: list[tuple[str, dict[str, Any]]] = []
        cfg = YtliteCoreConfig(
            invidious_url="http://invidious.test",
            transport=self._make_invidious_transport(state),
            ytdlp_extractor=self._make_fake_ytdlp(ytdlp_calls),
        )
        async with YtliteCoreClient(cfg) as client:
            with self.assertRaises(InvalidIdentifierError):
                await client.get_playlist_details(PL_ID, page=0)
            with self.assertRaises(InvalidIdentifierError):
                await client.get_playlist_details(PL_ID, max_tracks=0)

            # Invidious page=1 (no ?page param) + max_tracks=1
            p1 = await client.get_playlist_details(PL_ID, page=1, max_tracks=1)
            self.assertEqual([t.video_id for t in p1.tracks], [VID_A])
            self.assertNotIn("page", state["requests"][-1][2])

            # Invidious page=2
            p2 = await client.get_playlist_details(PL_ID, page=2)
            self.assertEqual(state["requests"][-1][2]["page"], "2")
            self.assertEqual([t.video_id for t in p2.tracks], [VID_C])
            self.assertEqual(p2.tracks[0].length_seconds, 180)

            # yt-dlp fallback: max_tracks & page slicing + playlistend bound
            state["fail_mode"] = "connect"
            fb_p1 = await client.get_playlist_details(PL_ID, page=1, max_tracks=2)
            self.assertEqual([t.video_id for t in fb_p1.tracks], [VID_A, VID_B])
            self.assertEqual(ytdlp_calls[-1][1]["playlistend"], 2)

            fb_p2 = await client.get_playlist_details(PL_ID, page=2, max_tracks=2)
            self.assertEqual([t.video_id for t in fb_p2.tracks], [VID_C])
            self.assertEqual(ytdlp_calls[-1][1]["playlistend"], 4)

            # Normal PL... with max_tracks=None remains uncapped (no playlistend)
            fb_all = await client.get_playlist_details(PL_ID)
            self.assertEqual([t.video_id for t in fb_all.tracks], [VID_A, VID_B, VID_C])
            self.assertNotIn("playlistend", ytdlp_calls[-1][1])

            # RD... Mix with max_tracks=None applies safety bound playlistend=50
            rd_mix = await client.get_playlist_details("RDmix00000001")
            self.assertEqual(ytdlp_calls[-1][1]["playlistend"], 50)
            self.assertEqual([t.video_id for t in rd_mix.tracks], [VID_A, VID_B])


if __name__ == "__main__":
    unittest.main(verbosity=2)
