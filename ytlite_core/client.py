"""Headless async client for YouTube search, browsing, metadata, and M4A audio resolution."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qs, quote_plus, urlparse

import httpx

from .exceptions import (
    InvalidIdentifierError,
    LiveStreamUnsupportedError,
    MediaNotFoundError,
    UpstreamError,
    UpstreamTimeoutError,
)
from .models import (
    AudioStreamInfo,
    CatalogSearchResult,
    ChannelDetails,
    ChannelPlaylistSummary,
    PlaylistDetails,
    PlaylistSearchResult,
    SearchResult,
    Track,
    VideoMetadata,
)
from .parsing import (
    extract_youtube_video_id,
    is_valid_channel_handle,
    is_valid_channel_id,
    is_valid_playlist_id,
    is_valid_video_id,
    normalize_external_url,
    parse_youtube_url,
    select_thumbnail,
)

AUDIO_ITAG = "140"
AUDIO_MIME = "audio/mp4"
DEFAULT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
DEFAULT_REFERER = "https://www.youtube.com/"

_UNAVAILABLE_RE = re.compile(
    r"unavailable|not available|private|removed|deleted|terminated|does not exist|not found|404",
    re.I,
)
_LIVE_RE = re.compile(r"live event|premieres in|upcoming|is live", re.I)
_CONTENT_RANGE_TOTAL_RE = re.compile(r"bytes \d+-\d+/(\d+)$")

YtDlpExtractor = Callable[[str, dict[str, Any]], Any]


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _default_ytdlp_extract(target: str, opts: dict[str, Any]) -> Any:
    import yt_dlp

    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(target, download=False)


def _is_hls_format(fmt: dict[str, Any]) -> bool:
    proto = str(fmt.get("protocol") or "").lower()
    url = str(fmt.get("url") or "").lower()
    return "m3u8" in proto or "hls" in proto or ".m3u8" in url


@dataclass
class YtliteCoreConfig:
    """Dependency-injected configuration for YtliteCoreClient."""

    invidious_url: str | None = None
    transport: httpx.AsyncBaseTransport | None = None
    enable_ytdlp_fallback: bool = True
    timeout_s: float = 10.0
    connect_timeout_s: float = 5.0
    resolve_timeout_s: float = 20.0
    cache_ttl_s: float = 600.0
    url_expiry_margin_s: float = 300.0
    max_cache_entries: int = 512
    user_agent: str = DEFAULT_USER_AGENT
    referer: str = DEFAULT_REFERER
    ytdlp_extractor: YtDlpExtractor | None = None


class YtliteCoreClient:
    """Async headless client with pooled HTTP, per-ID resolve coalescing, and yt-dlp fallback."""

    def __init__(self, config: YtliteCoreConfig | None = None) -> None:
        self.config = config or YtliteCoreConfig()
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_transport: Any = object()
        self._http_client_loop: asyncio.AbstractEventLoop | None = None
        self._audio_cache: dict[str, tuple[AudioStreamInfo, float]] = {}
        self._audio_locks: dict[str, asyncio.Lock] = {}

    @property
    def invidious_url(self) -> str | None:
        raw = (self.config.invidious_url or "").strip().rstrip("/")
        return raw or None

    @property
    def _transport(self) -> httpx.AsyncBaseTransport | None:
        return self.config.transport

    @_transport.setter
    def _transport(self, value: httpx.AsyncBaseTransport | None) -> None:
        self.config.transport = value

    @property
    def ytdlp_extractor(self) -> YtDlpExtractor | None:
        return self.config.ytdlp_extractor

    @ytdlp_extractor.setter
    def ytdlp_extractor(self, value: YtDlpExtractor | None) -> None:
        self.config.ytdlp_extractor = value

    async def __aenter__(self) -> YtliteCoreClient:
        await self._get_http_client()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        client = self._http_client
        self._http_client = None
        self._http_client_transport = object()
        self._http_client_loop = None
        if client is not None and not client.is_closed:
            await client.aclose()

    def _default_headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.config.user_agent,
            "Referer": self.config.referer,
        }

    def _timeout(self, read_timeout_s: float | None = None) -> httpx.Timeout:
        total = self.config.timeout_s if read_timeout_s is None else read_timeout_s
        return httpx.Timeout(total, connect=min(self.config.connect_timeout_s, total))

    async def _get_http_client(self) -> httpx.AsyncClient:
        active_transport = self.config.transport
        current_loop = asyncio.get_running_loop()
        if (
            self._http_client is not None
            and not self._http_client.is_closed
            and self._http_client_transport is active_transport
            and self._http_client_loop is current_loop
        ):
            return self._http_client
        old_client = self._http_client
        old_loop = self._http_client_loop
        self._http_client = httpx.AsyncClient(
            timeout=self._timeout(),
            follow_redirects=True,
            headers=self._default_headers(),
            transport=active_transport,
        )
        self._http_client_transport = active_transport
        self._http_client_loop = current_loop
        if old_client is not None and not old_client.is_closed and old_loop is current_loop:
            await old_client.aclose()
        return self._http_client

    async def _invidious_get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        op_name: str = "request",
    ) -> httpx.Response:
        base = self.invidious_url
        if not base:
            raise UpstreamError("Invidious URL is not configured")
        client = await self._get_http_client()
        try:
            return await client.get(
                f"{base}{path}",
                params=params,
                timeout=self._timeout(timeout_s),
            )
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(f"upstream {op_name} timed out") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(f"upstream {op_name} failed ({type(exc).__name__})") from exc

    async def _run_ytdlp(self, target: str, opts: dict[str, Any]) -> dict[str, Any]:
        extractor = self.config.ytdlp_extractor or _default_ytdlp_extract
        try:
            if inspect.iscoroutinefunction(extractor):
                result = await extractor(target, dict(opts))
            else:
                result = await asyncio.to_thread(extractor, target, dict(opts))
                if inspect.isawaitable(result):
                    result = await result
        except (InvalidIdentifierError, MediaNotFoundError, LiveStreamUnsupportedError, UpstreamError):
            raise
        except TimeoutError as exc:
            raise UpstreamTimeoutError(f"yt-dlp timed out for {target}") from exc
        except Exception as exc:
            msg = str(exc)
            if _LIVE_RE.search(msg):
                raise LiveStreamUnsupportedError(msg) from exc
            if _UNAVAILABLE_RE.search(msg):
                raise MediaNotFoundError(msg) from exc
            raise UpstreamError(f"yt-dlp failed ({type(exc).__name__}): {msg}") from exc
        if not isinstance(result, dict):
            raise UpstreamError("yt-dlp returned a non-dict payload")
        return result

    def _should_fallback(self) -> bool:
        return bool(self.config.enable_ytdlp_fallback)

    # --- Normalizers ---------------------------------------------------------

    def _track_from_invidious(
        self,
        item: dict[str, Any],
        *,
        default_author: str = "",
        default_author_id: str = "",
        index: int | None = None,
    ) -> Track | None:
        vid = str(item.get("videoId") or "").strip()
        if not is_valid_video_id(vid):
            return None
        return Track(
            video_id=vid,
            title=str(item.get("title") or ""),
            author=str(item.get("author") or default_author or ""),
            author_id=str(item.get("authorId") or default_author_id or ""),
            length_seconds=max(0, _safe_int(item.get("lengthSeconds"))),
            thumbnail=select_thumbnail(vid, item.get("videoThumbnails")),
            live_now=bool(item.get("liveNow")),
            view_count=max(0, _safe_int(item.get("viewCount"))),
            published_text=str(item.get("publishedText") or ""),
            published=_safe_int(item.get("published")),
            index=index,
        )

    def _track_from_ytdlp(
        self,
        entry: dict[str, Any],
        *,
        default_author: str = "",
        default_author_id: str = "",
        index: int | None = None,
    ) -> Track | None:
        raw_id = str(entry.get("id") or "").strip()
        vid = raw_id if is_valid_video_id(raw_id) else extract_youtube_video_id(str(entry.get("url") or ""))
        if not vid or not is_valid_video_id(vid):
            return None
        author = str(entry.get("channel") or entry.get("uploader") or default_author or "")
        author_id = str(entry.get("channel_id") or entry.get("uploader_id") or default_author_id or "")
        live_status = str(entry.get("live_status") or "")
        return Track(
            video_id=vid,
            title=str(entry.get("title") or ""),
            author=author,
            author_id=author_id,
            length_seconds=max(0, _safe_int(entry.get("duration"))),
            thumbnail=select_thumbnail(
                vid,
                entry.get("thumbnails"),
                str(entry.get("thumbnail") or ""),
            ),
            live_now=bool(entry.get("is_live")) or live_status == "is_live",
            view_count=max(0, _safe_int(entry.get("view_count"))),
            published_text=str(entry.get("upload_date") or ""),
            published=_safe_int(entry.get("timestamp")),
            index=index,
        )

    def _normalize_channel_input(self, raw: str) -> tuple[str | None, str | None]:
        text = (raw or "").strip()
        if not text:
            raise InvalidIdentifierError("channel identifier must not be empty")
        parsed = parse_youtube_url(text)
        if parsed.channel_id:
            return parsed.channel_id, None
        if parsed.channel_handle:
            return None, parsed.channel_handle
        if is_valid_channel_id(text):
            return text, None
        if is_valid_channel_handle(text):
            return None, text
        raise InvalidIdentifierError(f"invalid channel ID or handle: {raw!r}")

    def _normalize_playlist_input(self, raw: str) -> str:
        text = (raw or "").strip()
        if not text:
            raise InvalidIdentifierError("playlist_id must not be empty")
        parsed = parse_youtube_url(text)
        if parsed.playlist_id:
            return parsed.playlist_id
        if is_valid_playlist_id(text):
            return text
        raise InvalidIdentifierError(f"invalid playlist_id: {raw!r}")

    def _normalize_video_input(self, raw: str) -> str:
        text = (raw or "").strip()
        if not text:
            raise InvalidIdentifierError("video_id must not be empty")
        if is_valid_video_id(text):
            return text
        raise InvalidIdentifierError(f"invalid video_id: {raw!r}")

    # --- 1. Search -----------------------------------------------------------

    async def search_videos(
        self,
        query: str,
        page: int = 1,
        limit: int = 20,
        *,
        sort_by: str | None = None,
        features: str | None = None,
    ) -> SearchResult:
        q = (query or "").strip()
        if not q:
            raise InvalidIdentifierError("query must not be empty")
        if page < 1:
            raise InvalidIdentifierError("page must be >= 1")
        if limit < 1:
            raise InvalidIdentifierError("limit must be >= 1")

        if self.invidious_url:
            try:
                return await self._search_videos_invidious(
                    q, page=page, limit=limit, sort_by=sort_by, features=features
                )
            except UpstreamError:
                if not self._should_fallback():
                    raise
        elif not self._should_fallback():
            raise UpstreamError("Invidious URL is not configured and yt-dlp fallback is disabled")

        return await self._search_videos_ytdlp(q, page=page, limit=limit)

    async def _search_videos_invidious(
        self,
        q: str,
        *,
        page: int,
        limit: int,
        sort_by: str | None,
        features: str | None,
    ) -> SearchResult:
        params: dict[str, Any] = {"q": q, "type": "video"}
        if page > 1:
            params["page"] = str(page)
        if sort_by:
            params["sort_by"] = sort_by
        if features:
            params["features"] = features

        resp = await self._invidious_get("/api/v1/search", params=params, op_name="search")
        if not resp.is_success:
            raise UpstreamError(f"upstream search returned HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, list):
            raise UpstreamError("upstream search returned a non-list body")

        all_tracks: list[Track] = []
        for item in data:
            if not isinstance(item, dict) or item.get("type", "video") != "video":
                continue
            track = self._track_from_invidious(item)
            if track is not None:
                all_tracks.append(track)

        tracks = all_tracks[:limit]
        has_more = len(all_tracks) > limit or (len(all_tracks) == limit and len(all_tracks) > 0)
        return SearchResult(
            query=q,
            page=page,
            limit=limit,
            has_more=has_more,
            tracks=tracks,
            source="invidious",
        )

    async def _search_videos_ytdlp(self, q: str, *, page: int, limit: int) -> SearchResult:
        start = (page - 1) * limit
        end = page * limit
        fetch_n = end + 1
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
        }
        info = await self._run_ytdlp(f"ytsearch{fetch_n}:{q}", opts)
        entries = info.get("entries") or []
        all_tracks: list[Track] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            track = self._track_from_ytdlp(entry)
            if track is not None:
                all_tracks.append(track)

        page_tracks = all_tracks[start:end]
        has_more = len(all_tracks) > end
        return SearchResult(
            query=q,
            page=page,
            limit=limit,
            has_more=has_more,
            tracks=page_tracks,
            source="yt-dlp",
        )

    async def search_playlists(
        self,
        query: str,
        page: int = 1,
        limit: int = 10,
    ) -> PlaylistSearchResult:
        q = (query or "").strip()
        if not q:
            raise InvalidIdentifierError("query must not be empty")
        if page < 1:
            raise InvalidIdentifierError("page must be >= 1")
        if limit < 1:
            raise InvalidIdentifierError("limit must be >= 1")

        if self.invidious_url:
            try:
                return await self._search_playlists_invidious(q, page=page, limit=limit)
            except UpstreamError:
                if not self._should_fallback():
                    raise
        elif not self._should_fallback():
            raise UpstreamError("Invidious URL is not configured and yt-dlp fallback is disabled")

        return await self._search_playlists_ytdlp(q, page=page, limit=limit)

    def _playlist_from_invidious(self, item: dict[str, Any]) -> ChannelPlaylistSummary | None:
        pid = str(item.get("playlistId") or "").strip()
        if not is_valid_playlist_id(pid):
            return None
        thumb = normalize_external_url(item.get("playlistThumbnail"))
        if not thumb:
            vids = item.get("videos") or []
            if isinstance(vids, list) and vids and isinstance(vids[0], dict):
                first = vids[0]
                first_vid = str(first.get("videoId") or "").strip()
                if is_valid_video_id(first_vid):
                    thumb = select_thumbnail(first_vid, first.get("videoThumbnails"))
        return ChannelPlaylistSummary(
            playlist_id=pid,
            title=str(item.get("title") or ""),
            thumbnail=thumb,
            video_count=max(0, _safe_int(item.get("videoCount"))),
            author=str(item.get("author") or ""),
            author_id=str(item.get("authorId") or ""),
        )

    async def _search_playlists_invidious(
        self,
        q: str,
        *,
        page: int,
        limit: int,
    ) -> PlaylistSearchResult:
        params: dict[str, Any] = {"q": q, "type": "playlist"}
        if page > 1:
            params["page"] = str(page)

        resp = await self._invidious_get("/api/v1/search", params=params, op_name="playlist search")
        if not resp.is_success:
            raise UpstreamError(f"upstream playlist search returned HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, list):
            raise UpstreamError("upstream playlist search returned a non-list body")

        all_playlists: list[ChannelPlaylistSummary] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type is not None and item_type != "playlist":
                continue
            summary = self._playlist_from_invidious(item)
            if summary is not None:
                all_playlists.append(summary)

        playlists = all_playlists[:limit]
        has_more = len(all_playlists) > limit or (
            len(all_playlists) == limit and len(all_playlists) > 0
        )
        return PlaylistSearchResult(
            query=q,
            page=page,
            limit=limit,
            has_more=has_more,
            playlists=playlists,
            source="invidious",
        )

    def _playlist_from_ytdlp(self, entry: dict[str, Any]) -> ChannelPlaylistSummary | None:
        raw_url = str(entry.get("url") or "").strip()
        parsed_url = parse_youtube_url(raw_url) if raw_url else None
        raw_id = str(entry.get("playlist_id") or entry.get("id") or "").strip()
        pid = (parsed_url.playlist_id if parsed_url and parsed_url.playlist_id else None) or (
            raw_id if is_valid_playlist_id(raw_id) else ""
        )
        if not pid:
            return None

        thumb = normalize_external_url(entry.get("thumbnail"))
        if not thumb:
            for t in entry.get("thumbnails") or []:
                if isinstance(t, dict):
                    cand = normalize_external_url(t.get("url"))
                    if cand:
                        thumb = cand
                        break

        return ChannelPlaylistSummary(
            playlist_id=pid,
            title=str(entry.get("title") or ""),
            thumbnail=thumb,
            video_count=max(
                0,
                _safe_int(
                    entry.get("playlist_count")
                    or entry.get("video_count")
                    or entry.get("entry_count")
                ),
            ),
            author=str(entry.get("uploader") or entry.get("channel") or entry.get("author") or ""),
            author_id=str(entry.get("channel_id") or entry.get("uploader_id") or ""),
        )

    async def _search_playlists_ytdlp(
        self,
        q: str,
        *,
        page: int,
        limit: int,
    ) -> PlaylistSearchResult:
        offset = (page - 1) * limit
        fetch_n = offset + limit + 1
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
            "playlistend": fetch_n,
        }
        target = f"https://www.youtube.com/results?search_query={quote_plus(q)}&sp=EgIQAw%3D%3D"
        info = await self._run_ytdlp(target, opts)
        entries = info.get("entries") or []
        all_playlists: list[ChannelPlaylistSummary] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            summary = self._playlist_from_ytdlp(entry)
            if summary is not None:
                all_playlists.append(summary)

        page_playlists = all_playlists[offset : offset + limit]
        has_more = len(all_playlists) > offset + limit
        return PlaylistSearchResult(
            query=q,
            page=page,
            limit=limit,
            has_more=has_more,
            playlists=page_playlists,
            source="yt-dlp",
        )

    async def search_catalog(
        self,
        query: str,
        page: int = 1,
        limit: int = 20,
        *,
        sort_by: str | None = None,
        playlist_limit: int = 6,
    ) -> CatalogSearchResult:
        q = (query or "").strip()
        if not q:
            raise InvalidIdentifierError("query must not be empty")
        if page < 1:
            raise InvalidIdentifierError("page must be >= 1")
        if limit < 1:
            raise InvalidIdentifierError("limit must be >= 1")
        if playlist_limit < 0:
            raise InvalidIdentifierError("playlist_limit must be >= 0")

        if playlist_limit == 0:
            vid_res = await self.search_videos(q, page=page, limit=limit, sort_by=sort_by)
            return CatalogSearchResult(
                query=q,
                page=page,
                limit=limit,
                has_more=vid_res.has_more,
                tracks=vid_res.tracks,
                playlists=[],
                source=vid_res.source,
            )

        vid_res, pl_res = await asyncio.gather(
            self.search_videos(q, page=page, limit=limit, sort_by=sort_by),
            self.search_playlists(q, page=page, limit=playlist_limit),
            return_exceptions=True,
        )

        if isinstance(vid_res, BaseException):
            if not isinstance(pl_res, BaseException) and pl_res.playlists:
                return CatalogSearchResult(
                    query=q,
                    page=page,
                    limit=limit,
                    has_more=pl_res.has_more,
                    tracks=[],
                    playlists=pl_res.playlists,
                    source=pl_res.source,
                )
            raise vid_res

        if isinstance(pl_res, BaseException):
            return CatalogSearchResult(
                query=q,
                page=page,
                limit=limit,
                has_more=vid_res.has_more,
                tracks=vid_res.tracks,
                playlists=[],
                source=vid_res.source,
            )

        source = vid_res.source if vid_res.source == pl_res.source else "mixed"
        return CatalogSearchResult(
            query=q,
            page=page,
            limit=limit,
            has_more=vid_res.has_more or pl_res.has_more,
            tracks=vid_res.tracks,
            playlists=pl_res.playlists,
            source=source,
        )

    # --- 2. Single Video Metadata -------------------------------------------

    async def get_video_metadata(self, video_id: str) -> VideoMetadata:
        vid = self._normalize_video_input(video_id)
        if self.invidious_url:
            try:
                return await self._get_video_metadata_invidious(vid)
            except UpstreamError:
                if not self._should_fallback():
                    raise
        elif not self._should_fallback():
            raise UpstreamError("Invidious URL is not configured and yt-dlp fallback is disabled")

        return await self._get_video_metadata_ytdlp(vid)

    async def _fetch_invidious_video_json(self, vid: str, op_name: str) -> dict[str, Any]:
        resp = await self._invidious_get(
            f"/api/v1/videos/{vid}",
            timeout_s=self.config.resolve_timeout_s,
            op_name=op_name,
        )
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not resp.is_success:
            err = str((data or {}).get("error") or "") if isinstance(data, dict) else ""
            if resp.status_code == 404 or (
                resp.status_code in (400, 500) and _UNAVAILABLE_RE.search(err)
            ):
                raise MediaNotFoundError("video not found or unavailable")
            raise UpstreamError(f"upstream {op_name} returned HTTP {resp.status_code}")
        if not isinstance(data, dict) or not data:
            raise UpstreamError(f"upstream {op_name} returned an empty or non-object body")
        return data

    async def _get_video_metadata_invidious(self, vid: str) -> VideoMetadata:
        data = await self._fetch_invidious_video_json(vid, op_name="video metadata")
        related: list[Track] = []
        for item in data.get("recommendedVideos") or []:
            if not isinstance(item, dict):
                continue
            track = self._track_from_invidious(item)
            if track is not None:
                related.append(track)

        resolved_vid = str(data.get("videoId") or vid)
        return VideoMetadata(
            video_id=resolved_vid,
            title=str(data.get("title") or ""),
            author=str(data.get("author") or ""),
            author_id=str(data.get("authorId") or ""),
            length_seconds=max(0, _safe_int(data.get("lengthSeconds"))),
            thumbnail=select_thumbnail(resolved_vid, data.get("videoThumbnails")),
            description=str(data.get("description") or ""),
            view_count=max(0, _safe_int(data.get("viewCount"))),
            live_now=bool(data.get("liveNow")),
            is_upcoming=bool(data.get("isUpcoming")),
            hls_url=str(data["hlsUrl"]) if data.get("hlsUrl") else None,
            related_videos=related,
            source="invidious",
        )

    async def _get_video_metadata_ytdlp(self, vid: str) -> VideoMetadata:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
        }
        info = await self._run_ytdlp(f"https://www.youtube.com/watch?v={vid}", opts)
        resolved_vid = str(info.get("id") or vid)
        live_status = str(info.get("live_status") or "")
        live_now = bool(info.get("is_live")) or live_status == "is_live"
        is_upcoming = live_status == "is_upcoming"
        return VideoMetadata(
            video_id=resolved_vid,
            title=str(info.get("title") or ""),
            author=str(info.get("channel") or info.get("uploader") or ""),
            author_id=str(info.get("channel_id") or info.get("uploader_id") or ""),
            length_seconds=max(0, _safe_int(info.get("duration"))),
            thumbnail=select_thumbnail(
                resolved_vid,
                info.get("thumbnails"),
                str(info.get("thumbnail") or ""),
            ),
            description=str(info.get("description") or ""),
            view_count=max(0, _safe_int(info.get("view_count"))),
            live_now=live_now,
            is_upcoming=is_upcoming,
            hls_url=str(info["manifest_url"]) if live_now and info.get("manifest_url") else None,
            related_videos=[],
            source="yt-dlp",
        )

    # --- 3. Channel Details & Channel Playlists ------------------------------

    async def _resolve_channel_id_invidious(self, handle: str) -> str:
        resp = await self._invidious_get(
            "/api/v1/resolveurl",
            params={"url": f"https://www.youtube.com/{handle}"},
            op_name="channel resolve",
        )
        if resp.is_success:
            try:
                data = resp.json()
            except ValueError:
                data = None
            if isinstance(data, dict):
                ucid = str(data.get("ucid") or data.get("authorId") or "").strip()
                if is_valid_channel_id(ucid):
                    return ucid
        elif resp.status_code >= 500:
            raise UpstreamError(f"upstream channel resolve returned HTTP {resp.status_code}")

        # Fallback to Invidious channel search when resolveurl does not match or returns 404.
        search_resp = await self._invidious_get(
            "/api/v1/search",
            params={"q": handle, "type": "channel"},
            op_name="channel handle search",
        )
        if not search_resp.is_success:
            raise UpstreamError(
                f"upstream channel handle search returned HTTP {search_resp.status_code}"
            )
        try:
            items = search_resp.json()
        except ValueError:
            items = None
        if not isinstance(items, list):
            raise UpstreamError("upstream channel handle search returned a non-list body")

        target_lower = handle.lower()
        fallback_ucid: str | None = None
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("type", "channel") != "channel":
                continue
            ucid = str(item.get("authorId") or "").strip()
            if not is_valid_channel_id(ucid):
                continue
            if fallback_ucid is None:
                fallback_ucid = ucid
            author_url = str(item.get("authorUrl") or "").lower()
            author_handle = str(item.get("authorHandle") or "").lower()
            if target_lower in author_url or author_handle == target_lower:
                return ucid

        if fallback_ucid:
            return fallback_ucid
        raise MediaNotFoundError(f"channel handle not found: {handle}")

    async def get_channel_details(self, channel_id_or_handle: str) -> ChannelDetails:
        channel_id, handle = self._normalize_channel_input(channel_id_or_handle)
        if self.invidious_url:
            try:
                return await self._get_channel_details_invidious(channel_id, handle)
            except UpstreamError:
                if not self._should_fallback():
                    raise
        elif not self._should_fallback():
            raise UpstreamError("Invidious URL is not configured and yt-dlp fallback is disabled")

        return await self._get_channel_details_ytdlp(channel_id, handle)

    async def _get_channel_details_invidious(
        self, channel_id: str | None, handle: str | None
    ) -> ChannelDetails:
        resolved_id = channel_id or await self._resolve_channel_id_invidious(handle or "")
        resp = await self._invidious_get(
            f"/api/v1/channels/{resolved_id}", op_name="channel details"
        )
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not resp.is_success:
            err = str((data or {}).get("error") or "") if isinstance(data, dict) else ""
            if resp.status_code == 404 or (
                resp.status_code in (400, 500) and _UNAVAILABLE_RE.search(err)
            ):
                raise MediaNotFoundError(f"channel not found: {resolved_id}")
            raise UpstreamError(f"upstream channel details returned HTTP {resp.status_code}")
        if not isinstance(data, dict) or not data:
            raise UpstreamError("upstream channel details returned an empty or non-object body")

        author_name = str(data.get("author") or "")
        author_id = str(data.get("authorId") or resolved_id)
        videos: list[Track] = []
        for item in data.get("latestVideos") or []:
            if not isinstance(item, dict):
                continue
            track = self._track_from_invidious(
                item,
                default_author=author_name,
                default_author_id=author_id,
            )
            if track is not None:
                videos.append(track)

        banner: str | None = None
        banners = data.get("authorBanners") or []
        if isinstance(banners, list) and banners and isinstance(banners[0], dict):
            banner = normalize_external_url(banners[0].get("url")) or None

        avatar = ""
        thumbs = data.get("authorThumbnails") or []
        if isinstance(thumbs, list) and thumbs and isinstance(thumbs[-1], dict):
            avatar = normalize_external_url(thumbs[-1].get("url"))

        resolved_handle = handle or (str(data.get("authorHandle") or "").strip() or None)
        return ChannelDetails(
            channel_id=author_id,
            title=author_name,
            handle=resolved_handle,
            description=str(data.get("description") or ""),
            subscriber_count=max(0, _safe_int(data.get("subCount"))),
            total_views=max(0, _safe_int(data.get("totalViews"))),
            banner=banner,
            avatar=avatar,
            videos=videos,
            source="invidious",
        )

    async def _get_channel_details_ytdlp(
        self, channel_id: str | None, handle: str | None
    ) -> ChannelDetails:
        if channel_id:
            url = f"https://www.youtube.com/channel/{channel_id}/videos"
        else:
            url = f"https://www.youtube.com/{handle}/videos"
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
            "playlistend": 30,
        }
        info = await self._run_ytdlp(url, opts)
        resolved_id = str(info.get("channel_id") or channel_id or info.get("id") or "")
        title = str(info.get("channel") or info.get("uploader") or info.get("title") or "")
        resolved_handle = handle
        if not resolved_handle:
            uploader_id = str(info.get("uploader_id") or "")
            if is_valid_channel_handle(uploader_id):
                resolved_handle = uploader_id

        videos: list[Track] = []
        for entry in info.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            track = self._track_from_ytdlp(
                entry,
                default_author=title,
                default_author_id=resolved_id,
            )
            if track is not None:
                videos.append(track)

        avatar = ""
        banner: str | None = None
        for t in info.get("thumbnails") or []:
            if not isinstance(t, dict):
                continue
            t_url = normalize_external_url(t.get("url"))
            if not t_url:
                continue
            tid = str(t.get("id") or "").lower()
            if "banner" in tid and banner is None:
                banner = t_url
            elif "avatar" in tid or not avatar:
                avatar = t_url

        return ChannelDetails(
            channel_id=resolved_id,
            title=title,
            handle=resolved_handle,
            description=str(info.get("description") or ""),
            subscriber_count=max(0, _safe_int(info.get("channel_follower_count"))),
            total_views=0,
            banner=banner,
            avatar=avatar,
            videos=videos,
            source="yt-dlp",
        )

    async def get_channel_playlists(
        self, channel_id_or_handle: str
    ) -> list[ChannelPlaylistSummary]:
        channel_id, handle = self._normalize_channel_input(channel_id_or_handle)
        if self.invidious_url:
            try:
                return await self._get_channel_playlists_invidious(channel_id, handle)
            except UpstreamError:
                if not self._should_fallback():
                    raise
        elif not self._should_fallback():
            raise UpstreamError("Invidious URL is not configured and yt-dlp fallback is disabled")

        return await self._get_channel_playlists_ytdlp(channel_id, handle)

    async def _get_channel_playlists_invidious(
        self, channel_id: str | None, handle: str | None
    ) -> list[ChannelPlaylistSummary]:
        resolved_id = channel_id or await self._resolve_channel_id_invidious(handle or "")
        resp = await self._invidious_get(
            f"/api/v1/channels/{resolved_id}/playlists",
            op_name="channel playlists",
        )
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not resp.is_success:
            err = str((data or {}).get("error") or "") if isinstance(data, dict) else ""
            if resp.status_code == 404 or (
                resp.status_code in (400, 500) and _UNAVAILABLE_RE.search(err)
            ):
                raise MediaNotFoundError(f"channel not found: {resolved_id}")
            raise UpstreamError(f"upstream channel playlists returned HTTP {resp.status_code}")

        if isinstance(data, dict) and isinstance(data.get("playlists"), list):
            items = data["playlists"]
        elif isinstance(data, list):
            items = data
        else:
            raise UpstreamError("upstream channel playlists returned an unexpected body")

        playlists: list[ChannelPlaylistSummary] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("playlistId") or "").strip()
            if not pid:
                continue
            playlists.append(
                ChannelPlaylistSummary(
                    playlist_id=pid,
                    title=str(item.get("title") or ""),
                    thumbnail=normalize_external_url(item.get("playlistThumbnail")),
                    video_count=max(0, _safe_int(item.get("videoCount"))),
                    author=str(item.get("author") or ""),
                    author_id=str(item.get("authorId") or resolved_id),
                )
            )
        return playlists

    async def _get_channel_playlists_ytdlp(
        self, channel_id: str | None, handle: str | None
    ) -> list[ChannelPlaylistSummary]:
        if channel_id:
            url = f"https://www.youtube.com/channel/{channel_id}/playlists"
        else:
            url = f"https://www.youtube.com/{handle}/playlists"
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
            "playlistend": 50,
        }
        info = await self._run_ytdlp(url, opts)
        default_author = str(info.get("channel") or info.get("uploader") or "")
        default_author_id = str(info.get("channel_id") or channel_id or "")
        playlists: list[ChannelPlaylistSummary] = []
        for entry in info.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            pid = str(entry.get("id") or entry.get("playlist_id") or "").strip()
            if not pid:
                parsed = parse_youtube_url(str(entry.get("url") or ""))
                pid = parsed.playlist_id or ""
            if not pid:
                continue
            thumb = normalize_external_url(entry.get("thumbnail"))
            if not thumb:
                for t in entry.get("thumbnails") or []:
                    if isinstance(t, dict):
                        cand = normalize_external_url(t.get("url"))
                        if cand:
                            thumb = cand
                            break
            playlists.append(
                ChannelPlaylistSummary(
                    playlist_id=pid,
                    title=str(entry.get("title") or ""),
                    thumbnail=thumb,
                    video_count=max(
                        0,
                        _safe_int(entry.get("playlist_count") or entry.get("video_count")),
                    ),
                    author=str(entry.get("channel") or entry.get("uploader") or default_author),
                    author_id=str(
                        entry.get("channel_id") or entry.get("uploader_id") or default_author_id
                    ),
                )
            )
        return playlists

    # --- 4. Playlist Expansion -----------------------------------------------

    async def get_playlist_details(
        self,
        playlist_id: str,
        *,
        page: int = 1,
        max_tracks: int | None = None,
    ) -> PlaylistDetails:
        if page < 1:
            raise InvalidIdentifierError("page must be >= 1")
        if max_tracks is not None and max_tracks < 1:
            raise InvalidIdentifierError("max_tracks must be >= 1")
        pid = self._normalize_playlist_input(playlist_id)
        if self.invidious_url:
            try:
                return await self._get_playlist_details_invidious(
                    pid, page=page, max_tracks=max_tracks
                )
            except UpstreamError:
                if not self._should_fallback():
                    raise
        elif not self._should_fallback():
            raise UpstreamError("Invidious URL is not configured and yt-dlp fallback is disabled")

        return await self._get_playlist_details_ytdlp(pid, page=page, max_tracks=max_tracks)

    async def _get_playlist_details_invidious(
        self,
        pid: str,
        *,
        page: int = 1,
        max_tracks: int | None = None,
    ) -> PlaylistDetails:
        params = {"page": str(page)} if page > 1 else None
        resp = await self._invidious_get(
            f"/api/v1/playlists/{pid}",
            params=params,
            op_name="playlist details",
        )
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not resp.is_success:
            err = str((data or {}).get("error") or "") if isinstance(data, dict) else ""
            if resp.status_code == 404 or (
                resp.status_code in (400, 500) and _UNAVAILABLE_RE.search(err)
            ):
                raise MediaNotFoundError(f"playlist not found: {pid}")
            raise UpstreamError(f"upstream playlist details returned HTTP {resp.status_code}")
        if not isinstance(data, dict) or not data:
            raise UpstreamError("upstream playlist details returned an empty or non-object body")

        pl_author = str(data.get("author") or "")
        pl_author_id = str(data.get("authorId") or "")
        tracks: list[Track] = []
        for idx, item in enumerate(data.get("videos") or []):
            if not isinstance(item, dict):
                continue
            item_index = _safe_int(item.get("index"), default=idx)
            track = self._track_from_invidious(
                item,
                default_author=pl_author,
                default_author_id=pl_author_id,
                index=item_index,
            )
            if track is not None:
                tracks.append(track)

        if max_tracks is not None:
            tracks = tracks[:max_tracks]

        thumb = normalize_external_url(data.get("playlistThumbnail"))
        if not thumb and tracks:
            thumb = tracks[0].thumbnail

        return PlaylistDetails(
            playlist_id=str(data.get("playlistId") or pid),
            title=str(data.get("title") or ""),
            author=pl_author,
            author_id=pl_author_id,
            description=str(data.get("description") or ""),
            view_count=max(0, _safe_int(data.get("viewCount"))),
            updated=data.get("updated", ""),
            video_count=max(len(tracks), _safe_int(data.get("videoCount"))),
            thumbnail=thumb,
            tracks=tracks,
            source="invidious",
        )

    async def _get_playlist_details_ytdlp(
        self,
        pid: str,
        *,
        page: int = 1,
        max_tracks: int | None = None,
    ) -> PlaylistDetails:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
        }
        offset = 0
        if max_tracks is not None:
            offset = (page - 1) * max_tracks
            opts["playlistend"] = offset + max_tracks
        elif pid.startswith("RD"):
            opts["playlistend"] = 50

        info = await self._run_ytdlp(f"https://www.youtube.com/playlist?list={pid}", opts)
        pl_author = str(info.get("channel") or info.get("uploader") or "")
        pl_author_id = str(info.get("channel_id") or info.get("uploader_id") or "")
        tracks: list[Track] = []
        for idx, entry in enumerate(info.get("entries") or []):
            if not isinstance(entry, dict):
                continue
            track = self._track_from_ytdlp(
                entry,
                default_author=pl_author,
                default_author_id=pl_author_id,
                index=idx,
            )
            if track is not None:
                tracks.append(track)

        if max_tracks is not None:
            tracks = tracks[offset : offset + max_tracks]

        thumb = normalize_external_url(info.get("thumbnail"))
        if not thumb:
            for t in info.get("thumbnails") or []:
                if isinstance(t, dict):
                    cand = normalize_external_url(t.get("url"))
                    if cand:
                        thumb = cand
                        break
        if not thumb and tracks:
            thumb = tracks[0].thumbnail

        return PlaylistDetails(
            playlist_id=str(info.get("id") or pid),
            title=str(info.get("title") or ""),
            author=pl_author,
            author_id=pl_author_id,
            description=str(info.get("description") or ""),
            view_count=max(0, _safe_int(info.get("view_count"))),
            updated=str(info.get("modified_date") or ""),
            video_count=max(len(tracks), _safe_int(info.get("playlist_count"))),
            thumbnail=thumb,
            tracks=tracks,
            source="yt-dlp",
        )

    # --- 5. Audio Stream Resolution + Cache + Coalescing ---------------------

    def _compute_deadline(self, url: str) -> tuple[float, float]:
        """Return (monotonic_deadline, unix_expires_at)."""
        mono_now = time.monotonic()
        wall_now = time.time()
        ttl = max(0.0, float(self.config.cache_ttl_s))
        exp = (parse_qs(urlparse(url).query).get("expire") or [""])[0]
        if exp.isdigit():
            url_ttl = max(0.0, int(exp) - wall_now - float(self.config.url_expiry_margin_s))
            ttl = min(ttl, url_ttl)
        return mono_now + ttl, wall_now + ttl

    def invalidate_audio_stream(self, video_id: str, url: str | None = None) -> bool:
        """Remove a cached audio stream entry (optionally only if URL matches)."""
        hit = self._audio_cache.get(video_id)
        if hit and (url is None or hit[0].url == url):
            self._audio_cache.pop(video_id, None)
            return True
        return False

    def clear_audio_cache(self) -> None:
        """Clear all cached audio stream entries and idle locks."""
        self._audio_cache.clear()
        for vid in [v for v, lk in self._audio_locks.items() if not lk.locked()]:
            self._audio_locks.pop(vid, None)

    def _prune_audio_cache(self) -> None:
        now = time.monotonic()
        for vid in [v for v, entry in self._audio_cache.items() if entry[1] <= now]:
            self._audio_cache.pop(vid, None)
        max_entries = max(1, int(self.config.max_cache_entries))
        while len(self._audio_cache) > max_entries:
            oldest_key = next(iter(self._audio_cache))
            self._audio_cache.pop(oldest_key, None)
        for vid in [
            v
            for v, lk in self._audio_locks.items()
            if v not in self._audio_cache and not lk.locked()
        ]:
            self._audio_locks.pop(vid, None)

    async def resolve_audio_stream(self, video_id: str) -> AudioStreamInfo:
        """Resolve a direct M4A / itag 140 stream URL with TTL caching and lock coalescing."""
        vid = self._normalize_video_input(video_id)
        hit = self._audio_cache.get(vid)
        if hit and hit[1] > time.monotonic():
            return hit[0]

        self._prune_audio_cache()
        lock = self._audio_locks.setdefault(vid, asyncio.Lock())
        async with lock:
            hit = self._audio_cache.get(vid)
            if hit and hit[1] > time.monotonic():
                return hit[0]
            info = await self._resolve_audio_uncached(vid)
            mono_deadline, expires_at = self._compute_deadline(info.url)
            info.expires_at = expires_at
            self._audio_cache[vid] = (info, mono_deadline)
            self._prune_audio_cache()
            return info

    async def _resolve_audio_uncached(self, vid: str) -> AudioStreamInfo:
        if self.invidious_url:
            try:
                return await self._resolve_audio_invidious(vid)
            except UpstreamError:
                if not self._should_fallback():
                    raise
        elif not self._should_fallback():
            raise UpstreamError("Invidious URL is not configured and yt-dlp fallback is disabled")

        return await self._resolve_audio_ytdlp(vid)

    async def _resolve_audio_invidious(self, vid: str) -> AudioStreamInfo:
        data = await self._fetch_invidious_video_json(vid, op_name="resolve")
        if data.get("liveNow") or data.get("isUpcoming") or data.get("hlsUrl"):
            raise LiveStreamUnsupportedError(
                "live, upcoming or HLS-only videos are not supported"
            )
        fmt = next(
            (
                f
                for f in data.get("adaptiveFormats") or []
                if isinstance(f, dict)
                and str(f.get("itag")) == AUDIO_ITAG
                and f.get("url")
            ),
            None,
        )
        if fmt is None:
            raise MediaNotFoundError("no itag 140 (audio/mp4 mp4a.40.2) stream for this video")
        url = str(fmt["url"])
        total = _safe_int(fmt.get("clen"))
        if total <= 0:
            total = await self._probe_content_length(url)
        return AudioStreamInfo(
            video_id=vid,
            url=url,
            content_length=total,
            mime_type=AUDIO_MIME,
            itag=AUDIO_ITAG,
            source="invidious",
        )

    async def _resolve_audio_ytdlp(self, vid: str) -> AudioStreamInfo:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "format": "140/bestaudio[ext=m4a]/bestaudio",
        }
        info = await self._run_ytdlp(f"https://www.youtube.com/watch?v={vid}", opts)
        live_status = str(info.get("live_status") or "")
        if info.get("is_live") or live_status in ("is_live", "is_upcoming"):
            raise LiveStreamUnsupportedError(
                "live, upcoming or HLS-only videos are not supported"
            )

        formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]
        chosen: dict[str, Any] | None = None

        # 1. Prefer exact itag 140 (non-HLS)
        for f in formats:
            if str(f.get("format_id")) == AUDIO_ITAG and f.get("url") and not _is_hls_format(f):
                chosen = f
                break

        # 2. Otherwise pick audio-only m4a / mp4a stream (non-HLS)
        if chosen is None:
            m4a_candidates = [
                f
                for f in formats
                if f.get("url")
                and not _is_hls_format(f)
                and str(f.get("vcodec") or "none") == "none"
                and (
                    str(f.get("ext") or "").lower() == "m4a"
                    or str(f.get("acodec") or "").lower().startswith("mp4a")
                )
            ]
            if m4a_candidates:
                m4a_candidates.sort(key=lambda f: float(f.get("abr") or f.get("tbr") or 0), reverse=True)
                chosen = m4a_candidates[0]

        # 3. Single-format payload from yt-dlp
        if chosen is None and info.get("url") and not _is_hls_format(info):
            fid = str(info.get("format_id") or "")
            ext = str(info.get("ext") or "").lower()
            acodec = str(info.get("acodec") or "").lower()
            if fid == AUDIO_ITAG or ext == "m4a" or acodec.startswith("mp4a"):
                chosen = info

        if chosen is None:
            raise MediaNotFoundError("no itag 140 / m4a audio stream found via yt-dlp")

        url = str(chosen["url"])
        total = _safe_int(chosen.get("filesize"))
        if total <= 0:
            total = await self._probe_content_length(url)

        return AudioStreamInfo(
            video_id=vid,
            url=url,
            content_length=total,
            mime_type=AUDIO_MIME,
            itag=str(chosen.get("format_id") or AUDIO_ITAG),
            source="yt-dlp",
        )

    async def _probe_content_length(self, url: str) -> int:
        """Determine total stream byte size via a bytes=0-0 Range probe."""
        client = await self._get_http_client()
        try:
            async with client.stream(
                "GET",
                url,
                headers={"Range": "bytes=0-0"},
                timeout=self._timeout(self.config.resolve_timeout_s),
            ) as resp:
                m = _CONTENT_RANGE_TOTAL_RE.match(resp.headers.get("content-range", ""))
                if resp.status_code == 206 and m:
                    return int(m.group(1))
                clen = resp.headers.get("content-length", "")
                if resp.status_code == 200 and clen.isdigit():
                    return int(clen)
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError("upstream audio size probe timed out") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(
                f"upstream audio size probe failed ({type(exc).__name__})"
            ) from exc
        raise UpstreamError("could not determine upstream audio size")


__all__ = [
    "AUDIO_ITAG",
    "AUDIO_MIME",
    "DEFAULT_USER_AGENT",
    "DEFAULT_REFERER",
    "YtDlpExtractor",
    "YtliteCoreConfig",
    "YtliteCoreClient",
]
