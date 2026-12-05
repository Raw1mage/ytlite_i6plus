"""ytlite_core: Headless YouTube search, browsing, URL parsing, and M4A audio resolution."""

from .client import (
    AUDIO_ITAG,
    AUDIO_MIME,
    DEFAULT_REFERER,
    DEFAULT_USER_AGENT,
    YtliteCoreClient,
    YtliteCoreConfig,
)
from .exceptions import (
    InvalidIdentifierError,
    LiveStreamUnsupportedError,
    MediaNotFoundError,
    UpstreamError,
    UpstreamTimeoutError,
    YtliteCoreError,
)
from .models import (
    AudioStreamInfo,
    CatalogSearchResult,
    ChannelDetails,
    ChannelPlaylistSummary,
    ParsedYouTubeUrl,
    PlaylistDetails,
    PlaylistSearchResult,
    SearchResult,
    Track,
    VideoMetadata,
)
from .parsing import (
    CHANNEL_HANDLE_RE,
    CHANNEL_ID_RE,
    PLAYLIST_ID_RE,
    VIDEO_ID_PATTERN,
    VIDEO_ID_RE,
    extract_youtube_video_id,
    is_valid_channel_handle,
    is_valid_channel_id,
    is_valid_playlist_id,
    is_valid_video_id,
    normalize_external_url,
    normalize_thumb,
    parse_youtube_url,
    select_thumbnail,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    # Client & config
    "AUDIO_ITAG",
    "AUDIO_MIME",
    "DEFAULT_USER_AGENT",
    "DEFAULT_REFERER",
    "YtliteCoreConfig",
    "YtliteCoreClient",
    # Exceptions
    "YtliteCoreError",
    "InvalidIdentifierError",
    "MediaNotFoundError",
    "LiveStreamUnsupportedError",
    "UpstreamError",
    "UpstreamTimeoutError",
    # Models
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
    # Parsing & normalization
    "VIDEO_ID_PATTERN",
    "VIDEO_ID_RE",
    "CHANNEL_ID_RE",
    "CHANNEL_HANDLE_RE",
    "PLAYLIST_ID_RE",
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
