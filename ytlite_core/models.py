"""Normalized data models returned by ytlite_core."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class Track:
    """Normalized YouTube track metadata."""

    video_id: str
    title: str
    author: str
    author_id: str
    length_seconds: int
    thumbnail: str
    live_now: bool = False
    view_count: int = 0
    published_text: str = ""
    published: int = 0
    index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ParsedYouTubeUrl:
    """Result of parsing a YouTube URL."""

    raw: str
    kind: str  # "video" | "playlist" | "channel" | "unknown"
    video_id: str | None = None
    playlist_id: str | None = None
    channel_id: str | None = None
    channel_handle: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SearchResult:
    """Paginated YouTube video search response."""

    query: str
    page: int
    limit: int
    has_more: bool
    tracks: list[Track] = field(default_factory=list)
    source: str = "invidious"

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "page": self.page,
            "limit": self.limit,
            "has_more": self.has_more,
            "tracks": [t.to_dict() for t in self.tracks],
            "source": self.source,
        }


@dataclass(slots=True)
class VideoMetadata:
    """Normalized single-video metadata."""

    video_id: str
    title: str
    author: str
    author_id: str
    length_seconds: int
    thumbnail: str
    description: str = ""
    view_count: int = 0
    live_now: bool = False
    is_upcoming: bool = False
    hls_url: str | None = None
    related_videos: list[Track] = field(default_factory=list)
    source: str = "invidious"

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "title": self.title,
            "author": self.author,
            "author_id": self.author_id,
            "length_seconds": self.length_seconds,
            "thumbnail": self.thumbnail,
            "description": self.description,
            "view_count": self.view_count,
            "live_now": self.live_now,
            "is_upcoming": self.is_upcoming,
            "hls_url": self.hls_url,
            "related_videos": [t.to_dict() for t in self.related_videos],
            "source": self.source,
        }


@dataclass(slots=True)
class ChannelDetails:
    """Normalized channel profile and recent uploads."""

    channel_id: str
    title: str
    handle: str | None = None
    description: str = ""
    subscriber_count: int = 0
    total_views: int = 0
    banner: str | None = None
    avatar: str = ""
    videos: list[Track] = field(default_factory=list)
    source: str = "invidious"

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "title": self.title,
            "handle": self.handle,
            "description": self.description,
            "subscriber_count": self.subscriber_count,
            "total_views": self.total_views,
            "banner": self.banner,
            "avatar": self.avatar,
            "videos": [t.to_dict() for t in self.videos],
            "source": self.source,
        }


@dataclass(slots=True)
class ChannelPlaylistSummary:
    """Summary entry for a playlist belonging to a channel."""

    playlist_id: str
    title: str
    thumbnail: str = ""
    video_count: int = 0
    author: str = ""
    author_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class PlaylistSearchResult:
    """Paginated YouTube public playlist search response."""

    query: str
    page: int
    limit: int
    has_more: bool
    playlists: list[ChannelPlaylistSummary] = field(default_factory=list)
    source: str = "invidious"

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "page": self.page,
            "limit": self.limit,
            "has_more": self.has_more,
            "playlists": [p.to_dict() for p in self.playlists],
            "source": self.source,
        }


@dataclass(slots=True)
class CatalogSearchResult:
    """Combined video + public playlist search response."""

    query: str
    page: int
    limit: int
    has_more: bool
    tracks: list[Track] = field(default_factory=list)
    playlists: list[ChannelPlaylistSummary] = field(default_factory=list)
    source: str = "invidious"

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "page": self.page,
            "limit": self.limit,
            "has_more": self.has_more,
            "tracks": [t.to_dict() for t in self.tracks],
            "playlists": [p.to_dict() for p in self.playlists],
            "source": self.source,
        }


@dataclass(slots=True)
class PlaylistDetails:
    """Expanded YouTube playlist with normalized tracks."""

    playlist_id: str
    title: str
    author: str = ""
    author_id: str = ""
    description: str = ""
    view_count: int = 0
    updated: str | int = ""
    video_count: int = 0
    thumbnail: str = ""
    tracks: list[Track] = field(default_factory=list)
    source: str = "invidious"

    def to_dict(self) -> dict[str, Any]:
        return {
            "playlist_id": self.playlist_id,
            "title": self.title,
            "author": self.author,
            "author_id": self.author_id,
            "description": self.description,
            "view_count": self.view_count,
            "updated": self.updated,
            "video_count": self.video_count,
            "thumbnail": self.thumbnail,
            "tracks": [t.to_dict() for t in self.tracks],
            "source": self.source,
        }


@dataclass(slots=True)
class AudioStreamInfo:
    """Resolved direct M4A / itag 140 audio stream."""

    video_id: str
    url: str
    content_length: int
    mime_type: str = "audio/mp4"
    itag: str = "140"
    expires_at: float = 0.0
    source: str = "invidious"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


__all__ = [
    "Track",
    "ParsedYouTubeUrl",
    "SearchResult",
    "VideoMetadata",
    "ChannelDetails",
    "ChannelPlaylistSummary",
    "PlaylistSearchResult",
    "CatalogSearchResult",
    "PlaylistDetails",
    "AudioStreamInfo",
]
