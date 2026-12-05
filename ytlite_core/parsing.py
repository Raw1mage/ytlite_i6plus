"""Pure YouTube URL parsing, identifier validation, and thumbnail normalization."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .models import ParsedYouTubeUrl

VIDEO_ID_PATTERN = r"^[A-Za-z0-9_-]{11}$"
VIDEO_ID_RE = re.compile(VIDEO_ID_PATTERN)
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{20,}$")
CHANNEL_HANDLE_RE = re.compile(r"^@[A-Za-z0-9._-]{2,}$")
PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,}$")

YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
})
YOUTU_BE_HOSTS = frozenset({
    "youtu.be",
    "www.youtu.be",
})
ALL_YOUTUBE_HOSTS = YOUTUBE_HOSTS | YOUTU_BE_HOSTS

_INTERNAL_THUMB_HOSTS = frozenset({
    "invidious",
    "localhost",
    "127.0.0.1",
    "::1",
    "0.0.0.0",
})


def is_valid_video_id(value: str | None) -> bool:
    """Return True if value is a syntactically valid 11-char YouTube video ID."""
    return bool(value and VIDEO_ID_RE.match(value))


def is_valid_channel_id(value: str | None) -> bool:
    """Return True if value is a valid YouTube UC... channel ID."""
    return bool(value and CHANNEL_ID_RE.match(value))


def is_valid_channel_handle(value: str | None) -> bool:
    """Return True if value is a valid @handle."""
    return bool(value and CHANNEL_HANDLE_RE.match(value))


def is_valid_playlist_id(value: str | None) -> bool:
    """Return True if value is a valid YouTube playlist ID."""
    return bool(value and PLAYLIST_ID_RE.match(value))


def _is_unstable_or_internal_thumb(url: str) -> bool:
    if not url:
        return True
    s = url.strip()
    if not (s.startswith("http://") or s.startswith("https://")):
        return True
    lower = s.lower()
    if "maxresdefault" in lower:
        return True
    parsed = urlparse(s)
    host = (parsed.hostname or "").lower()
    if not host or host in _INTERNAL_THUMB_HOSTS:
        return True
    if "invidious:3000" in lower or "localhost:1215" in lower:
        return True
    return False


def normalize_thumb(video_id: str, thumb_url: str | None = "") -> str:
    """Normalize a video thumbnail URL so it is externally reachable and stable.

    Prefers https://i.ytimg.com/vi/{video_id}/hqdefault.jpg whenever thumb_url is
    missing, relative, points to an internal container/localhost host, or uses
    maxresdefault.jpg (which frequently 404s on YouTube CDN).
    """
    if not video_id:
        return (thumb_url or "").strip()
    fallback = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    if not thumb_url or _is_unstable_or_internal_thumb(thumb_url):
        return fallback
    return thumb_url.strip()


def select_thumbnail(
    video_id: str,
    thumbnails: list[dict[str, Any]] | None = None,
    fallback_url: str = "",
) -> str:
    """Pick the best stable thumbnail from an Invidious/yt-dlp thumbnail list."""
    if thumbnails:
        # First pass: preferred stable qualities (matches audio_api._thumb contract)
        for t in thumbnails:
            if not isinstance(t, dict):
                continue
            url = (t.get("url") or "").strip()
            quality = t.get("quality") or t.get("id") or ""
            if quality in ("high", "medium", "default") and not _is_unstable_or_internal_thumb(url):
                return url
        # Second pass: any externally reachable non-maxres URL
        for t in thumbnails:
            if not isinstance(t, dict):
                continue
            url = (t.get("url") or "").strip()
            if not _is_unstable_or_internal_thumb(url):
                return url
    return normalize_thumb(video_id, fallback_url)


def normalize_external_url(url: str | None) -> str:
    """Normalize a non-video image URL (avatar/banner/playlist thumbnail)."""
    if not url:
        return ""
    s = url.strip()
    if s.startswith("//"):
        return f"https:{s}"
    if not (s.startswith("http://") or s.startswith("https://")):
        return ""
    parsed = urlparse(s)
    host = (parsed.hostname or "").lower()
    if not host or host in _INTERNAL_THUMB_HOSTS:
        return ""
    return s


def _maybe_prepend_scheme(text: str) -> str:
    if "://" in text:
        return text
    first_seg = text.split("/", 1)[0].split("?", 1)[0].lower()
    if first_seg in ALL_YOUTUBE_HOSTS:
        return f"https://{text}"
    return text


def _clean_video_candidate(candidate: str) -> str | None:
    if not candidate:
        return None
    cand = candidate.strip()
    if VIDEO_ID_RE.match(cand):
        return cand
    return None


def parse_youtube_url(url: str) -> ParsedYouTubeUrl:
    """Parse YouTube URLs across youtube.com, youtu.be, and music.youtube.com.

    Supports:
      - watch?v=... (and combined watch?v=...&list=...)
      - shorts/<id>, live/<id>, embed/<id>, v/<id>
      - youtu.be/<id> (with optional ?list=...)
      - playlist?list=...
      - channel/UC...
      - /@handle (including /@handle/videos, /@handle/playlists)
    """
    raw = url if isinstance(url, str) else ""
    text = raw.strip()
    if not text:
        return ParsedYouTubeUrl(raw=raw, kind="unknown")

    candidate_url = _maybe_prepend_scheme(text)
    parsed = urlparse(candidate_url)
    host = (parsed.hostname or "").lower()
    if host not in ALL_YOUTUBE_HOSTS:
        return ParsedYouTubeUrl(raw=raw, kind="unknown")

    path = (parsed.path or "").strip("/")
    parts = [unquote(p) for p in path.split("/") if p]
    qs = parse_qs(parsed.query)

    raw_list = (qs.get("list") or [""])[0].strip()
    playlist_id = raw_list if is_valid_playlist_id(raw_list) else None

    video_id: str | None = None
    channel_id: str | None = None
    channel_handle: str | None = None

    if host in YOUTU_BE_HOSTS:
        if parts:
            video_id = _clean_video_candidate(parts[0])
        if video_id:
            return ParsedYouTubeUrl(
                raw=raw,
                kind="video",
                video_id=video_id,
                playlist_id=playlist_id,
            )
        if playlist_id:
            return ParsedYouTubeUrl(
                raw=raw,
                kind="playlist",
                playlist_id=playlist_id,
            )
        return ParsedYouTubeUrl(raw=raw, kind="unknown")

    # Standard youtube.com / m.youtube.com / music.youtube.com
    if parts == ["watch"]:
        video_id = _clean_video_candidate((qs.get("v") or [""])[0])
        if video_id:
            return ParsedYouTubeUrl(
                raw=raw,
                kind="video",
                video_id=video_id,
                playlist_id=playlist_id,
            )
        if playlist_id:
            return ParsedYouTubeUrl(
                raw=raw,
                kind="playlist",
                playlist_id=playlist_id,
            )
        return ParsedYouTubeUrl(raw=raw, kind="unknown")

    if len(parts) >= 2 and parts[0] in {"shorts", "live", "embed", "v"}:
        video_id = _clean_video_candidate(parts[1])
        if video_id:
            return ParsedYouTubeUrl(
                raw=raw,
                kind="video",
                video_id=video_id,
                playlist_id=playlist_id,
            )
        return ParsedYouTubeUrl(raw=raw, kind="unknown")

    if parts == ["playlist"]:
        if playlist_id:
            return ParsedYouTubeUrl(
                raw=raw,
                kind="playlist",
                playlist_id=playlist_id,
            )
        return ParsedYouTubeUrl(raw=raw, kind="unknown")

    if len(parts) >= 2 and parts[0] == "channel":
        cand_channel = parts[1].strip()
        if is_valid_channel_id(cand_channel):
            channel_id = cand_channel
            return ParsedYouTubeUrl(
                raw=raw,
                kind="channel",
                channel_id=channel_id,
            )
        return ParsedYouTubeUrl(raw=raw, kind="unknown")

    if len(parts) >= 1 and parts[0].startswith("@"):
        cand_handle = parts[0].strip()
        if is_valid_channel_handle(cand_handle):
            channel_handle = cand_handle
            return ParsedYouTubeUrl(
                raw=raw,
                kind="channel",
                channel_handle=channel_handle,
            )
        return ParsedYouTubeUrl(raw=raw, kind="unknown")

    return ParsedYouTubeUrl(raw=raw, kind="unknown")


def extract_youtube_video_id(raw: str) -> str | None:
    """Backward-compatible helper returning only the 11-char video ID or None."""
    return parse_youtube_url(raw).video_id


__all__ = [
    "VIDEO_ID_PATTERN",
    "VIDEO_ID_RE",
    "CHANNEL_ID_RE",
    "CHANNEL_HANDLE_RE",
    "PLAYLIST_ID_RE",
    "YOUTUBE_HOSTS",
    "YOUTU_BE_HOSTS",
    "is_valid_video_id",
    "is_valid_channel_id",
    "is_valid_channel_handle",
    "is_valid_playlist_id",
    "normalize_thumb",
    "select_thumbnail",
    "normalize_external_url",
    "parse_youtube_url",
    "extract_youtube_video_id",
]
