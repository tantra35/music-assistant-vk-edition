"""MA media API surface: tracks, albums, playlists, artists."""
from __future__ import annotations

import time
from typing import AsyncGenerator, cast

from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import Album, Artist, Playlist, Track

from .base import ProviderContract
from .vendor.vkpymusic.vk_api.vk_api_request_builder import VkApiRequestBuilder


class MediaApiMixin(ProviderContract):
    """get_track / get_album / get_playlist and friends."""

    # seconds a «Моя музыка» liked-keys snapshot stays valid; hearts of
    # tracks parsed from playlist/search/getById raws resolve against it
    _LIKED_KEYS_TTL = 300

    async def get_track(self, prov_track_id: str) -> Track:
        """Retrieve current metadata for a VK track."""
        if prov_track_id.startswith("abch:"):
            # audiobook chapter: metadata comes from the cached chapter list
            cached = self._chapter_cache.get(prov_track_id)
            if cached is None:
                book_id = prov_track_id.split(":")[1]
                book = await self._refresh_book(book_id)
                if book:
                    self._render_book_chapters(book)
                cached = self._chapter_cache.get(prov_track_id)
            if cached is None:
                raise MediaNotFoundError(f"VK audiobook chapter not found: {prov_track_id}")
            _url, duration, title = cached[:3]
            return Track(
                item_id=prov_track_id,
                provider=self.instance_id,
                name=title,
                duration=duration,
                provider_mappings=self._mapping(prov_track_id),
            )
        cached_episode = self._episode_cache.get(prov_track_id)
        if cached_episode is None:
            # a queue persisted before a provider restart, or an episode
            # played from a catalog block: fetch the single episode directly
            # (audio.getById does not serve podcast episodes on this surface)
            await self._fetch_podcast_episode(prov_track_id)
            cached_episode = self._episode_cache.get(prov_track_id)
        if cached_episode is not None:
            # podcast episode: audio.getById does not serve episodes on this
            # token surface — rebuild metadata from the cached stream url
            url, _ts, ep_title = cached_episode
            return Track(
                item_id=prov_track_id,
                provider=self.instance_id,
                name=ep_title or prov_track_id,
                duration=0,
                provider_mappings=self._mapping(prov_track_id),
            )
        owner, separator, track = prov_track_id.partition("_")
        if not separator or not owner or not track:
            raise MediaNotFoundError(f"Invalid VK track id: {prov_track_id}")
        request = VkApiRequestBuilder.build_req_get_by_id([prov_track_id])
        # audio.getById returns a LIST envelope — _request_data would coerce
        # it to {}, so use _request_raw and normalise here
        data = await self._request_raw(request)
        items = data if isinstance(data, list) else data.get("items", [])
        tracks = await self._parse_raw_audios([i for i in items if isinstance(i, dict)])
        if not tracks:
            raise MediaNotFoundError(f"VK track not found: {prov_track_id}")
        return tracks[0]

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Resolve an artist identity referenced by VK tracks."""
        name = prov_artist_id.removeprefix("artist:").strip()
        if not name:
            raise MediaNotFoundError("Invalid VK artist identifier")
        return self._parse_artist(name)

    async def get_album(self, prov_album_id: str) -> Album:
        """Resolve an album selected from VK search."""
        payload = self._decode_collection_id(prov_album_id)
        item = Album(
            item_id=prov_album_id,
            provider=self.instance_id,
            name=payload.get("name") or f"VK album {payload['playlist']}",
            provider_mappings=self._mapping(prov_album_id),
        )
        self._apply_collection_metadata(item, payload)
        return item

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Resolve a playlist selected from VK search or the audiobooks catalog."""
        if prov_playlist_id.startswith("book:"):
            book = await self._get_book(prov_playlist_id)
            return self._parse_book_playlist(book)
        if prov_playlist_id.startswith("podcast:"):
            podcast = await self._get_podcast(prov_playlist_id)
            return self._parse_podcast_playlist(podcast)
        payload = self._decode_collection_id(prov_playlist_id)
        item = Playlist(
            item_id=prov_playlist_id,
            provider=self.instance_id,
            name=payload.get("name") or f"VK playlist {payload['playlist']}",
            owner=payload["owner"],
            provider_mappings=self._mapping(prov_playlist_id),
        )
        self._apply_collection_metadata(item, payload)
        return item

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Fetch the tracks belonging to a VK album."""
        return await self._fetch_collection_tracks(prov_album_id, offset=0)

    async def _fetch_collection_tracks(self, prov_collection_id: str, offset: int = 0) -> list[Track]:
        """Fetch one page of a VK playlist/album with cover-preserving parsing."""
        payload = self._decode_collection_id(prov_collection_id)
        owner, playlist, access_key = int(payload['owner']), int(payload['playlist']), payload['key']
        request = VkApiRequestBuilder.build_req_get(
            owner, count=100, offset=offset, playlist_id=playlist, access_key=access_key
        )
        data = await self._request_data(request)
        return await self._parse_raw_audios(
            [i for i in data.get("items", []) if isinstance(i, dict)]
        )

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Fetch one page of a VK playlist."""
        self.logger.debug("get_playlist_tracks %s page=%s entering", prov_playlist_id, page)
        if prov_playlist_id.startswith("book:"):
            # audiobook: chapters arrive whole (page 0 only)
            if page:
                return []
            book = await self._get_book(prov_playlist_id)
            return self._render_book_chapters(book)
        if prov_playlist_id.startswith("podcast:"):
            # podcast episodes via the app's podcasts.getEpisodes
            if page:
                return []
            return await self._browse_podcast_episodes(
                prov_playlist_id.removeprefix("podcast:")
            )
        return await self._fetch_collection_tracks(prov_playlist_id, offset=page * 100)

    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Search VK albums using the artist name."""
        name = prov_artist_id.removeprefix("artist:")
        entries = await self._service.search_albums_by_text_async(name, count=30)
        return cast(
            "list[Album]",
            [self._parse_vk_collection(item, MediaType.ALBUM) for item in entries],
        )

    async def get_artist_toptracks(self, prov_artist_id: str, limit: int = 25) -> list[Track]:
        """Search for the artist's tracks."""
        name = prov_artist_id.removeprefix("artist:")
        raw_items = await self._search_raw_items(
            "audio.search", name, count=min(limit, 30)
        )
        return await self._parse_raw_audios(raw_items)

    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Similar tracks: the VK app's «микс по треку» (audio.getRecommendations).

        Falls back to the artist's own catalogue when VK returns no mix
        (obscure/community tracks).
        """
        request = VkApiRequestBuilder.build_req_get_recommendations(
            target_audio=prov_track_id, count=min(limit + 5, 100), offset=0
        )
        data = await self._request_raw(request)
        items = data.get("items", []) if isinstance(data, dict) else data
        tracks = await self._parse_raw_audios(
            [i for i in (items or []) if isinstance(i, dict)]
        )
        tracks = [t for t in tracks if t.item_id != prov_track_id]
        if tracks:
            return tracks[:limit]
        # fallback: no track mix available — the artist's own catalogue
        track = await self.get_track(prov_track_id)
        if not track.artists:
            return []
        raw_items = await self._search_raw_items(
            "audio.search", track.artists[0].name, count=min(limit + 5, 30)
        )
        tracks = await self._parse_raw_audios(raw_items)
        return [t for t in tracks if t.item_id != prov_track_id][:limit]

    async def set_favorite(self, prov_item_id: str, media_type: MediaType, favorite: bool) -> None:
        """Sync a favorite to VK.

        Tracks: a «like» is the track's copy in «Моя музыка».
        Playlists: unlike = audio.deletePlaylist (the playlist leaves
        «Мои плейлисты»; liked TRACKS are separate audio copies and
        survive), like of a foreign playlist = audio.followPlaylist.

        Live-verified semantics (2026-11-29/30):
        - raw audio objects carry a ``like`` flag = the app's heart state;
        - audio.add on an already-liked track does NOT error, it creates a
          DUPLICATE copy in «Моя музыка» — always check ``like`` first;
        - audio.delete only works on the USER'S OWN copy (owner_id = self,
          audio_id = the copy id audio.add returned); deleting via the
          foreign original id silently does nothing.
        """
        if media_type is MediaType.PLAYLIST:
            await self._set_playlist_favorite(prov_item_id, favorite)
            return
        if media_type is not MediaType.TRACK:
            return
        owner, separator, audio_id = prov_item_id.partition("_")
        if not separator or not owner.lstrip("-").isdigit() or not audio_id.isdigit():
            # audiobook chapters (abch:) and podcast episodes have no like surface
            self.logger.warning("Cannot sync favorite for VK item %s", prov_item_id)
            return
        user_id = await self._vk_user_id()
        if int(owner) == user_id:
            # the item IS the user's own copy (browsed from «Моя музыка»):
            # it is in the library by definition
            if not favorite:
                await self._service.delete_audio_async(user_id, int(audio_id))
                # copy keys (tid/fid of the original) unknown here —
                # force a full snapshot refresh on the next parse
                self._liked_keys_cache = (0.0, set())
            return
        # foreign/original track id: guard on the like flag to avoid duplicates
        request = VkApiRequestBuilder.build_req_get_by_id([prov_item_id])
        data = await self._request_raw(request)
        items = data if isinstance(data, list) else data.get("items", [])
        raw = items[0] if items and isinstance(items[0], dict) else {}
        if favorite:
            if raw.get("like"):
                return  # already liked (e.g. from the VK app)
            await self._service.add_audio_async(int(owner), int(audio_id))
            added = set()
            if raw.get("track_id"):
                added.add(f"tid:{raw['track_id']}")
            if raw.get("file_id"):
                added.add(f"fid:{raw['file_id']}")
            self._liked_keys_mutate(add=added)
            return
        if not raw.get("like"):
            return  # not liked — nothing to remove
        copy_id = await self._find_liked_copy_id(raw)
        if copy_id is not None:
            await self._service.delete_audio_async(user_id, copy_id)
            discarded = set()
            if raw.get("track_id"):
                discarded.add(f"tid:{raw['track_id']}")
            if raw.get("file_id"):
                discarded.add(f"fid:{raw['file_id']}")
            discarded.add(f"{user_id}_{copy_id}")
            self._liked_keys_mutate(discard=discarded)
        else:
            self.logger.warning(
                "Cannot unlike VK track %s: no own copy found in «Моя музыка»",
                prov_item_id,
            )

    async def _ensure_liked_keys(self) -> None:
        """Keep a cached snapshot of keys identifying liked tracks.

        The raw ``like`` flag only exists on «Моя музыка» listings
        (audio.get for the user's own library) — playlist, search and
        audio.getById raws carry none, so hearts of those tracks resolve
        against this snapshot: owner_id_id item ids plus global track_id
        and file_id keys (copies share them with the original).
        """
        now = time.monotonic()
        cache = getattr(self, "_liked_keys_cache", None)
        if cache and now - cache[0] < self._LIKED_KEYS_TTL:
            return
        keys: set[str] = set()
        try:
            user_id = await self._vk_user_id()
            offset = 0
            while True:
                request = VkApiRequestBuilder.build_req_get(user_id, count=1000, offset=offset)
                data = await self._request_data(request)
                items = [i for i in data.get("items", []) if isinstance(i, dict)]
                if not items:
                    break
                for item in items:
                    keys.add(f"{item.get('owner_id')}_{item.get('id')}")
                    if item.get("track_id"):
                        keys.add(f"tid:{item['track_id']}")
                    if item.get("file_id"):
                        keys.add(f"fid:{item['file_id']}")
                if len(items) < 1000:
                    break
                offset += len(items)
        except Exception as err:
            self.logger.warning("Cannot refresh liked-keys cache: %s", err)
        self._liked_keys_cache = (now, keys)

    def _liked_keys_mutate(
        self,
        add: set[str] | None = None,
        discard: set[str] | None = None,
    ) -> None:
        """Apply a like/unlike to the cached liked-keys snapshot (best effort)."""
        cache = getattr(self, "_liked_keys_cache", None)
        if not cache:
            return
        _ts, keys = cache
        if add:
            keys |= add
        if discard:
            keys -= discard
        self._liked_keys_cache = (cache[0], keys)

    async def _set_playlist_favorite(self, prov_playlist_id: str, favorite: bool) -> None:
        """Sync a playlist heart to VK.

        A playlist in «Мои плейлисты» IS the like: unlike deletes the
        playlist there (its liked tracks are separate audio copies and
        survive), liking a foreign playlist follows it so a copy lands
        in «Мои плейлисты». Audiobook/podcast pseudo-playlists have no
        VK playlist object and are ignored.
        """
        if prov_playlist_id.startswith(("book:", "podcast:")):
            self.logger.warning(
                "Cannot sync favorite for VK item %s", prov_playlist_id
            )
            return
        try:
            payload = self._decode_collection_id(prov_playlist_id)
        except MediaNotFoundError:
            self.logger.warning(
                "Cannot sync favorite for VK item %s", prov_playlist_id
            )
            return
        owner = int(payload["owner"])
        playlist = int(payload["playlist"])
        user_id = await self._vk_user_id()
        if favorite:
            if owner == user_id:
                return  # own playlist — in «Мои плейлисты» by definition
            params: dict[str, str | int] = {"owner_id": owner, "playlist_id": playlist}
            if payload.get("key"):
                params["access_key"] = payload["key"]
            await self._request_data(
                VkApiRequestBuilder.build_from_base_request(
                    method="get", url="audio.followPlaylist", params=params
                )
            )
            return
        if owner != user_id:
            # a foreign playlist we do not hold — nothing to remove
            return
        await self._request_data(
            VkApiRequestBuilder.build_from_base_request(
                method="get",
                url="audio.deletePlaylist",
                params={"owner_id": user_id, "playlist_id": playlist},
            )
        )

    async def _vk_user_id(self) -> int:
        """Return (and cache) the authenticated VK user id."""
        cached = getattr(self, "_vk_user_id_cache", None)
        if cached:
            return int(cached)
        # users.get returns a LIST envelope — _request_data would coerce it
        data = await self._request_raw(
            VkApiRequestBuilder.build_from_base_request(method="get", url="users.get", params={})
        )
        items = data if isinstance(data, list) else data.get("items", [])
        user_id = int(items[0]["id"]) if items and isinstance(items[0], dict) else 0
        if not user_id:
            raise MediaNotFoundError("Cannot resolve VK user id")
        self._vk_user_id_cache = user_id
        return user_id

    async def _find_liked_copy_id(self, raw: dict) -> int | None:
        """Find the user's copy of a liked track in «Моя музыка».

        Copies share the original's ``track_id`` (catalog id) and ``file_id``.
        Walks up to 7000 library entries before giving up.
        """
        user_id = await self._vk_user_id()
        track_id = str(raw.get("track_id") or "")
        file_id = str(raw.get("file_id") or "")
        offset = 0
        for _page in range(7):
            request = VkApiRequestBuilder.build_req_get(user_id, count=1000, offset=offset)
            data = await self._request_data(request)
            items = [i for i in data.get("items", []) if isinstance(i, dict)]
            if not items:
                break
            for item in items:
                if (track_id and str(item.get("track_id")) == track_id) or (
                    file_id and str(item.get("file_id")) == file_id
                ):
                    return int(item["id"])
            offset += len(items)
        return None

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Yield «Моя музыка» — in VK a like IS a library entry.

        This is the VK → MA direction of the favorites sync (the agreed
        exception to the no-library-sync rule): every entry carries
        favorite=True, so MA's periodic library sync turns VK likes into
        MA favorites and clears them again when the like is removed.
        """
        user_id = await self._vk_user_id()
        offset = 0
        while True:
            request = VkApiRequestBuilder.build_req_get(user_id, count=1000, offset=offset)
            data = await self._request_data(request)
            items = [i for i in data.get("items", []) if isinstance(i, dict)]
            if not items:
                break
            tracks = await self._parse_raw_audios(items)
            for track in tracks:
                # everything in «Моя музыка» is a like by definition
                track.favorite = True
                yield track
            if len(items) < 1000:
                break
            offset += len(items)

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Yield the user's VK playlists into the MA library (playlists sync)."""
        user_id = await self._vk_user_id()
        offset = 0
        while True:
            # VK caps audio.getPlaylists at count=100
            entries = await self._service.get_playlists_by_userid_async(
                user_id, count=100, offset=offset
            )
            if not entries:
                break
            for entry in entries:
                playlist = self._parse_vk_collection(entry, MediaType.PLAYLIST)
                # a playlist in «Мои плейлисты» is a like by definition:
                # it arrives in the MA library favorited, and removing it
                # from VK (audio.deletePlaylist) drops it from the library
                playlist.favorite = True
                yield playlist
            if len(entries) < 100:
                break
            offset += len(entries)

    # ------------------------------------------------------------------
    # VK catalog (catalog.getAudio / catalog.getBlockItems) navigation.
    #
    # The catalog is a lazy tree of "digests": every catalog.getAudio call
    # returns all section tabs plus the resolved content (blocks + object
    # pools) of exactly one section (id == catalog.default_section).
    # Descending one level = one more HTTP request with the url of the
    # next node (section url, or a link url from a links block).
    # ------------------------------------------------------------------
