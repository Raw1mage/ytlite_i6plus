"""Typed exception hierarchy for ytlite_core.

Designed so HTTP layers (ytlite audio_api.py, baoserver, etc.) can map
exceptions to status codes without parsing error strings:
  - InvalidIdentifierError    -> 422
  - LiveStreamUnsupportedError -> 422
  - MediaNotFoundError        -> 404
  - UpstreamTimeoutError      -> 504
  - UpstreamError             -> 502
"""


class YtliteCoreError(Exception):
    """Base error for all ytlite_core operations."""


class InvalidIdentifierError(YtliteCoreError):
    """Caller passed an empty or malformed video/playlist/channel ID or query."""


class MediaNotFoundError(YtliteCoreError):
    """Requested video, channel, playlist, or audio format does not exist or is unavailable."""


class LiveStreamUnsupportedError(YtliteCoreError):
    """Target media is live, upcoming, or HLS-only and cannot be served as VOD audio."""


class UpstreamError(YtliteCoreError):
    """Upstream provider (Invidious or yt-dlp) failed or returned malformed data."""


class UpstreamTimeoutError(UpstreamError):
    """Upstream provider timed out."""


__all__ = [
    "YtliteCoreError",
    "InvalidIdentifierError",
    "MediaNotFoundError",
    "LiveStreamUnsupportedError",
    "UpstreamError",
    "UpstreamTimeoutError",
]
