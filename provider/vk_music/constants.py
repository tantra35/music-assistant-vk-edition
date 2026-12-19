"""Shared constants of the VK Music provider."""
from __future__ import annotations

from music_assistant_models.enums import ProviderFeature

CONF_TOKEN = "token"
CONF_USER_AGENT = "user_agent"
# Long-lived credential minted by auth.getExchangeToken while the access
# token is still valid; auth.refreshTokens swaps it for a fresh access
# token even after the current one has expired (see token_refresh notes
# in __init__.py).
CONF_EXCHANGE_TOKEN = "exchange_token"
# Per-account cap on simultaneous source streams MA opens against VK;
# 0 removes the cap entirely (the core default for streaming providers is 5).
CONF_MAX_CONCURRENT_STREAMS = "max_concurrent_streams"
# VK API errors meaning the access token is no longer valid.
VK_AUTH_ERROR_CODES = frozenset({5, 28})
SUPPORTED_FEATURES = {
    ProviderFeature.SEARCH,
    ProviderFeature.BROWSE,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.RECOMMENDATIONS,
    ProviderFeature.SIMILAR_TRACKS,
    # push MA track favorites to VK («Моя музыка» = VK's like)
    ProviderFeature.FAVORITE_TRACKS_EDIT,
    # VK → MA favorites sync: «Моя музыка» yields liked tracks (favorite=True);
    # the agreed exception to the no-library-sync rule
    ProviderFeature.LIBRARY_TRACKS,
    # VK → MA playlists sync: the user's VK playlists become library playlists
    # (per-playlist track sync is MA's own opt-in library_sync_playlist_tracks)
    ProviderFeature.LIBRARY_PLAYLISTS,
    # playlist hearts: unlike = audio.deletePlaylist (own playlist leaves
    # «Мои плейлисты», liked tracks inside survive), like of a foreign
    # playlist = audio.followPlaylist (a copy lands in «Мои плейлисты»)
    ProviderFeature.FAVORITE_PLAYLISTS_EDIT,
    # VK → MA audiobooks: «Мои аудиокниги» (?section=audiobooks_favorites)
    # become real Audiobook items (chapters in metadata, whole-book
    # MultiPartPath stream); MA itself tracks resume position/fully_played
    ProviderFeature.LIBRARY_AUDIOBOOKS,
    # VK → MA podcasts: the user's VK podcast subscriptions become real
    # Podcast items (episodes as PodcastEpisode items with resume/played
    # tracked server-side by MA)
    ProviderFeature.LIBRARY_PODCASTS,
}

# VK catalog.getAudio understands only ?section=... links; ?catalog=...,
# vk.cc shortlinks, ?popup=... and /artist pages silently fall back to the
# default "Главная" digest, so they must not become browse folders.
_CATALOG_LINK_PREFIX = "https://vk.com/audio?section="
# VK catalog blocks are paginated via next_from. MA server >= 2.11 slices,
# sorts and searches browse listings SERVER-SIDE from a cache («other folders
# are browsed ONCE and served from the cache»), so the provider folds a whole
# block chain into ONE full listing and keeps no continuation folders. The
# cap below is a pure anti-runaway guard, not a UX page size.
_MAX_AGGREGATED_TRACKS = 2000
_MAX_AGGREGATED_PLAYLISTS = 1000
