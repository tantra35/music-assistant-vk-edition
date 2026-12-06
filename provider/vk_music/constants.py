"""Shared constants of the VK Music provider."""
from __future__ import annotations

import re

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
}

# VK catalog.getAudio understands only ?section=... links; ?catalog=...,
# vk.cc shortlinks, ?popup=... and /artist pages silently fall back to the
# default "Главная" digest, so they must not become browse folders.
_CATALOG_LINK_PREFIX = "https://vk.com/audio?section="
# VK catalog blocks are paginated via next_from, but MA's browse API has no
# server-side paging (the frontend fetches a folder in ONE request and then
# virtual-scrolls locally), so pages are folded into one listing. The first
# view is bounded; if the block chain still has more, a single stateless
# continuation folder «Ещё треки <chain_pos>» is appended — the count in the
# path segment re-resolves the position by re-walking the chain, so it
# survives provider restarts (no server-side cache). A mid-chain VK error
# returns the partial listing instead of failing the whole browse.
_MAX_AGGREGATED_TRACKS = 50
_MAX_AGGREGATED_PLAYLISTS = 1000
_MORE_TRACKS_RE = re.compile(r"^Ещё треки(?: (\d+)(?:-(\d+))?)?$")
