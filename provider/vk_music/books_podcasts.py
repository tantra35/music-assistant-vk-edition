"""Audiobooks and podcasts: chapters from digests, podcasts.getEpisodes."""
from __future__ import annotations

import time
from collections.abc import AsyncGenerator

from music_assistant_models.enums import ImageType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Audiobook,
    ItemMapping,
    MediaItemChapter,
    MediaItemImage,
    Playlist,
    Podcast,
    PodcastEpisode,
    Track,
    UniqueList,
)

from .base import ProviderContract
from .vendor.vkpymusic.vk_api import VkApiException
from .vendor.vkpymusic.vk_api.vk_api_request_builder import VkApiRequestBuilder

AUDIOBOOKS_FAVORITES_URL = (
    "https://vk.com/audio?section=audiobooks_favorites&block=audiobooks_favorites"
)
PODCAST_SUBSCRIPTIONS_URL = (
    "https://vk.com/audio?section=podcasts_subscriptions&block=subscriptions"
)
# Seconds a cached raw book dict (with its chapters) is served for details
# without re-reading the audiobooks_favorites digest from VK.
_BOOK_DETAILS_TTL = 5 * 60
# Minimum seconds between audiobooks_favorites digest fetches (coalesces a
# burst of get_audiobook / get_stream_details calls on the same refresh).
_BOOK_DIGEST_MIN_INTERVAL = 30
# Seconds a show's full episode list is reused across get_podcast_episodes /
# get_podcast_episode calls (MA itself caches the rendered listing for 15 min).
_PODCAST_EPISODES_CACHE_TTL = 5 * 60


class BooksPodcastsMixin(ProviderContract):
    """Book chapter and podcast episode resolution with stream-url caches."""

    def _cache_book(self, book: dict) -> None:
        """Store a raw audiobook dict and the fetch time of its signed urls."""
        book_id = str(book.get("id"))
        self._book_cache[book_id] = book
        self._book_cache_at[book_id] = time.time()

    def _parse_book_playlist(self, book: dict) -> Playlist:
        """Render an audiobook as a playlist item (cover + title)."""
        book_id = str(book.get("id"))
        item_id = f"book:{book_id}"
        playlist = Playlist(
            item_id=item_id,
            provider=self.instance_id,
            name=self._clean_title(book.get("title")) or f"Книга {book_id}",
            owner=self.instance_id,
            provider_mappings=self._mapping(item_id),
        )
        cover = sorted(
            (c for c in book.get("cover", []) if c.get("url")),
            key=lambda c: c.get("width") or 0,
            reverse=True,
        )
        if cover:
            playlist.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=str(cover[0]["url"]),
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        return playlist

    async def _refresh_book(self, book_id: str) -> dict | None:
        """Re-fetch the audiobooks digest to restore a book's chapters.

        Fetches are throttled by _BOOK_DIGEST_MIN_INTERVAL so opening a book
        card and resolving its stream right after do not hit VK twice.
        """
        now = time.time()
        if now - getattr(self, "_book_digest_at", 0.0) < _BOOK_DIGEST_MIN_INTERVAL:
            return self._book_cache.get(book_id)
        try:
            digest = await self._catalog_digest(AUDIOBOOKS_FAVORITES_URL)
        except Exception:
            return self._book_cache.get(book_id)
        self._book_digest_at = time.time()
        for book in digest.get("audio_books", []):
            if book.get("chapters"):
                self._cache_book(book)
        return self._book_cache.get(book_id)

    def _book_needs_refresh(self, book_id: str) -> bool:
        """Whether the cached raw book is missing, chapter-less or stale."""
        book = self._book_cache.get(book_id)
        return (
            book is None
            or not book.get("chapters")
            or time.time() - self._book_cache_at.get(book_id, 0) > _BOOK_DETAILS_TTL
        )

    async def _get_book(self, prov_playlist_id: str) -> dict:
        """Resolve a book:<id> playlist reference to its raw audiobook dict."""
        book_id = prov_playlist_id.removeprefix("book:")
        if self._book_needs_refresh(book_id):
            book = await self._refresh_book(book_id)
        else:
            book = self._book_cache.get(book_id)
        if book is None:
            raise MediaNotFoundError(f"VK audiobook not found: {book_id}")
        return book

    def _parse_book_audiobook(self, book: dict) -> Audiobook:
        """Render a raw VK audiobook dict as a real MA Audiobook item.

        Chapters become metadata.chapters (cumulative start/end offsets so MA
        can seek into the stitched whole-book stream), and VK's own listening
        progress seeds MA's resume point (MA applies provider-supplied resume
        state when the item first enters the library; afterwards its own
        playlog takes over).
        """
        book_id = str(book.get("id"))
        item_id = f"book:{book_id}"
        duration = max(0, int(book.get("duration") or 0))
        audiobook = Audiobook(
            item_id=item_id,
            provider=self.instance_id,
            name=self._clean_title(book.get("title")) or f"Книга {book_id}",
            duration=duration,
            provider_mappings=self._mapping(item_id),
        )
        if cover := self._best_image_url(book.get("cover") or []):
            audiobook.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=cover,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        if annotation := self._clean_title(book.get("annotation")):
            audiobook.metadata.description = annotation
        if publisher := (book.get("publisher") or {}).get("name"):
            audiobook.publisher = str(publisher)
        audiobook.authors = UniqueList(
            names
            for names in (
                self._clean_title(a.get("name"))
                for a in book.get("authors") or []
                if isinstance(a, dict) and a.get("name")
            )
            if names
        )
        audiobook.narrators = UniqueList(
            names
            for names in (
                self._clean_title(n.get("name"))
                for n in book.get("narrators") or []
                if isinstance(n, dict) and n.get("name")
            )
            if names
        )
        chapters: list[MediaItemChapter] = []
        start = 0.0
        for position, chapter in enumerate(book.get("chapters") or [], start=1):
            chapter_name = self._clean_title(chapter.get("title"))
            if not chapter_name:
                continue
            chapter_duration = float((chapter.get("audio_file") or {}).get("duration") or 0)
            end = start + chapter_duration
            chapters.append(
                MediaItemChapter(
                    position=position,
                    name=chapter_name,
                    start=start,
                    end=end,
                )
            )
            start = end
        if chapters:
            audiobook.metadata.chapters = chapters
        # VK-side listening progress (progress_percentage 0-100, access_status
        # e.g. 'started'); a finished book reports fully_played so MA shows it
        # as done, an in-progress book seeds the resume position
        progress_pct = book.get("progress_percentage")
        finished = book.get("access_status") == "finished" or (
            isinstance(progress_pct, (int, float)) and progress_pct >= 100
        )
        if finished:
            audiobook.fully_played = True
        elif isinstance(progress_pct, (int, float)) and 0 < progress_pct < 100 and duration:
            audiobook.resume_position_ms = int(duration * progress_pct / 100 * 1000)
        return audiobook

    async def get_audiobook(self, prov_audiobook_id: str) -> Audiobook:
        """Get full audiobook details (chapters + VK listening progress)."""
        book = await self._get_book(prov_audiobook_id)
        return self._parse_book_audiobook(book)

    async def get_library_audiobooks(self) -> AsyncGenerator[Audiobook]:
        """Yield the user's VK audiobooks for MA's Library → Audiobooks tab.

        One audiobooks_favorites digest brings every book with its chapters
        and VK progress in a single request — no per-book or per-chapter
        fetches. Opening a library card later calls get_audiobook(), which
        re-checks VK with a 5-minute TTL.
        """
        digest = await self._catalog_digest(AUDIOBOOKS_FAVORITES_URL)
        self._book_digest_at = time.time()
        seen: set[str] = set()
        for book in digest.get("audio_books", []):
            if not book.get("id"):
                continue
            self._cache_book(book)
            book_id = str(book["id"])
            if book_id in seen or not book.get("chapters"):
                continue
            seen.add(book_id)
            try:
                yield self._parse_book_audiobook(book)
            except Exception as err:
                self.logger.warning(
                    "Could not render audiobook %s for library: %s", book_id, err
                )

    def _parse_podcast_playlist(self, podcast: dict) -> Playlist:
        """Render a podcast show as a playlist item (cover + title)."""
        owner_id = str(podcast.get("owner_id"))
        item_id = f"podcast:{owner_id}"
        name = self._clean_title(podcast.get("podcast_title")) or f"Подкаст {owner_id}"
        playlist = Playlist(
            item_id=item_id,
            provider=self.instance_id,
            name=name,
            owner=owner_id,
            provider_mappings=self._mapping(item_id),
        )
        best = None
        for thumb in podcast.get("thumbs", []):
            for size in thumb.get("sizes", []):
                if size.get("src") and (best is None or (size.get("width") or 0) > (best.get("width") or 0)):
                    best = size
        if best:
            playlist.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=str(best["src"]),
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        return playlist

    async def _get_podcast(self, prov_playlist_id: str) -> dict:
        """Resolve a podcast:<owner_id> playlist reference to its raw show dict."""
        owner_id = prov_playlist_id.removeprefix("podcast:")
        podcast = self._podcast_cache.get(owner_id)
        if podcast is None:
            await self._fetch_podcast_subscriptions()
            podcast = self._podcast_cache.get(owner_id)
        if podcast is None:
            raise MediaNotFoundError(f"VK podcast not found: {owner_id}")
        return podcast

    async def _browse_podcast_episodes(self, owner_id: str) -> list[Track]:
        """Fetch podcast episodes via the app's podcasts.getEpisodes method.

        Best-effort self-heal: any VK error (e.g. 2301 «Podcasts is not
        available for this owner» for plain community audios) means the owner
        simply has no episodes — return empty instead of failing the caller.
        """
        try:
            data = await self._request_data(
                VkApiRequestBuilder.build_from_base_request(
                    method="get",
                    url="podcasts.getEpisodes",
                    params={"owner_id": owner_id, "count": 100},
                )
            )
        except VkApiException as err:
            self.logger.debug(
                "podcasts.getEpisodes failed for %s (%s) — treating as non-podcast",
                owner_id,
                getattr(err, "error_code", err),
            )
            return []
        raw_items = [i for i in data.get("items", []) if isinstance(i, dict)]
        for raw in raw_items:
            if raw.get("url") and raw.get("owner_id") and raw.get("id"):
                # podcast episodes are not served by audio.getById on this
                # token surface: keep the fresh signed url for playback
                self._episode_cache[f"{raw['owner_id']}_{raw['id']}"] = (
                    str(raw["url"]),
                    time.time(),
                    self._clean_title(raw.get("title")),
                )
        return await self._parse_raw_audios(raw_items)

    async def _fetch_podcast_episode(self, item_id: str) -> tuple[str, float, str] | None:
        """Fetch one podcast episode via podcasts.getEpisode and cache its url.

        Catalog blocks yield podcast episodes as plain tracks without filling
        _episode_cache, and audio.getById rejects episode ids (VK error 100).
        Unlike paging podcasts.getEpisodes (first page only in
        _browse_podcast_episodes), getEpisode finds episodes at any position
        in shows with hundreds of episodes. Returns (url, fetched_at, title).
        """
        owner_id, separator, episode_id = item_id.partition("_")
        if not separator or not owner_id.startswith("-") or not episode_id:
            return None
        try:
            raw = await self._podcast_call(
                "podcasts.getEpisode",
                {"owner_id": owner_id, "episode_id": episode_id},
            )
        except VkApiException as err:
            self.logger.debug("podcasts.getEpisode failed for %s: %s", item_id, err)
            raw = {}
        if raw.get("url"):
            entry = (str(raw["url"]), time.time(), self._clean_title(raw.get("title")))
            self._episode_cache[item_id] = entry
            return entry
        # fallback: walk the show's episode list (5-minute cached) in case
        # podcasts.getEpisode did not return a playable url for this episode
        for episode in await self._podcast_episode_raw_items(owner_id):
            if f"{episode.get('owner_id')}_{episode.get('id')}" == item_id:
                return self._episode_cache.get(item_id)
        return None

    # ------------------------------------------------------------------
    # Virtual podcasts: Browse cards resolved on demand (no DB sync)
    # ------------------------------------------------------------------

    async def _fetch_podcast_subscriptions(self) -> list[dict]:
        """Return the raw podcast entries of the user's VK subscriptions."""
        try:
            digest = await self._catalog_digest(PODCAST_SUBSCRIPTIONS_URL)
        except Exception:
            return []
        entries = []
        for p in digest.get("podcasts", []):
            if p.get("owner_id"):
                self._podcast_cache[str(p["owner_id"])] = p
                entries.append(p)
        return entries

    def _best_thumb_url(self, thumbs: list) -> str | None:
        """Largest src from a podcast thumbs list (nested thumbs[].sizes[])."""
        best = None
        for thumb in thumbs:
            for size in thumb.get("sizes", []):
                if size.get("src") and (best is None or (size.get("width") or 0) > (best.get("width") or 0)):
                    best = size
        return str(best["src"]) if best else None

    async def _podcast_call(self, method: str, params: dict) -> dict:
        """Call a podcasts.* VK method and return the raw response payload."""
        data = await self._request_data(
            VkApiRequestBuilder.build_from_base_request(method="get", url=method, params=params)
        )
        return data if isinstance(data, dict) else {}

    async def _podcast_show_name(self, owner_id: str) -> str:
        """Best-effort show title (podcast_title from the subscriptions digest)."""
        entry = self._podcast_cache.get(owner_id) or {}
        return self._clean_title(entry.get("podcast_title")) or f"Подкаст {owner_id}"

    def _parse_podcast_item(
        self,
        owner_id: str,
        name: str,
        cover_url: str | None = None,
        description: str | None = None,
        total_episodes: int | None = None,
    ) -> Podcast:
        """Build a real MA Podcast item for a VK show (podcast:<owner_id>)."""
        item_id = f"podcast:{owner_id}"
        podcast = Podcast(
            item_id=item_id,
            provider=self.instance_id,
            name=name,
            total_episodes=total_episodes,
            provider_mappings=self._mapping(item_id),
        )
        if cover_url:
            podcast.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=str(cover_url),
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        if description:
            podcast.metadata.description = description
        return podcast

    async def _podcast_episode_count(self, owner_id: str) -> int | None:
        """Total episode count without paging the whole show.

        Reuses the cached full episode list when fresh; otherwise asks VK
        for count=1 and reads the list envelope's `count` field.
        """
        cached = getattr(self, "_podcast_episodes_list_cache", {}).get(owner_id)
        if cached and time.time() - cached[0] < _PODCAST_EPISODES_CACHE_TTL:
            return len(cached[1]) or None
        try:
            data = await self._podcast_call(
                "podcasts.getEpisodes", {"owner_id": owner_id, "count": 1}
            )
        except VkApiException as err:
            self.logger.debug("podcasts.getEpisodes count failed for %s: %s", owner_id, err)
            return None
        count = data.get("count")
        return int(count) if isinstance(count, (int, float)) else None

    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get full podcast show details (name/cover/description/episode count)."""
        owner_id = prov_podcast_id.removeprefix("podcast:")
        name = await self._podcast_show_name(owner_id)
        description = None
        cover_url = None
        try:
            info = await self._podcast_call("podcasts.getGroupInfo", {"owner_id": owner_id})
        except VkApiException as err:
            self.logger.debug("podcasts.getGroupInfo failed for %s: %s", owner_id, err)
            info = {}
        if info:
            name = self._clean_title(info.get("name")) or name
            description = self._clean_title(info.get("podcast_description"))
            cover_url = self._best_image_url((info.get("podcast_cover") or {}).get("sizes") or [])
        total_episodes = await self._podcast_episode_count(owner_id)
        return self._parse_podcast_item(
            owner_id, name, cover_url or None, description, total_episodes
        )

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Yield the user's VK podcast subscriptions as Podcast cards for Library.

        Never pages episode lists: total_episodes comes from one count=1
        request per show (or from the warm 5-minute episode-list cache).
        Digest fetch errors propagate so a failed sync does not wipe library
        rows.
        """
        digest = await self._catalog_digest(PODCAST_SUBSCRIPTIONS_URL)
        for entry in digest.get("podcasts", []):
            owner_id = str(entry.get("owner_id") or "")
            if not owner_id:
                continue
            self._podcast_cache[owner_id] = entry
            name = (
                self._clean_title(entry.get("podcast_title"))
                or self._clean_title(entry.get("title"))
                or f"Подкаст {owner_id}"
            )
            cover_url = self._best_thumb_url(entry.get("thumbs") or [])
            total_episodes = await self._podcast_episode_count(owner_id)
            yield self._parse_podcast_item(
                owner_id, name, cover_url or None, None, total_episodes
            )

    async def _podcast_episode_raw_items(self, owner_id: str) -> list[dict]:
        """Fetch all episodes of a show (podcasts.getEpisodes, offset-paged).

        Cached for _PODCAST_EPISODES_CACHE_TTL seconds per show so listing +
        per-episode detail lookups share one VK walk.
        """
        cache = getattr(self, "_podcast_episodes_list_cache", None)
        if cache is None:
            cache = self._podcast_episodes_list_cache = {}
        cached = cache.get(owner_id)
        if cached and time.time() - cached[0] < _PODCAST_EPISODES_CACHE_TTL:
            return cached[1]
        raw_items: list[dict] = []
        seen: set[str] = set()
        offset = 0
        while True:
            try:
                data = await self._podcast_call(
                    "podcasts.getEpisodes",
                    {"owner_id": owner_id, "count": 100, "offset": offset},
                )
            except VkApiException as err:
                self.logger.debug("podcasts.getEpisodes failed for %s: %s", owner_id, err)
                break
            page = [i for i in data.get("items", []) if isinstance(i, dict)]
            fresh = [
                i
                for i in page
                if str(i.get("owner_id")) + "_" + str(i.get("id")) not in seen
            ]
            if not fresh:
                break
            for i in fresh:
                seen.add(str(i.get("owner_id")) + "_" + str(i.get("id")))
                if i.get("url"):
                    # not served by audio.getById on this token surface: keep
                    # the fresh signed url for playback
                    self._episode_cache[f"{i['owner_id']}_{i['id']}"] = (
                        str(i["url"]),
                        time.time(),
                        self._clean_title(i.get("title")),
                    )
            raw_items.extend(fresh)
            if len(page) < 100:
                break
            offset += len(page)
        cache[owner_id] = (time.time(), raw_items)
        return raw_items

    def _parse_podcast_episode(
        self,
        raw: dict,
        podcast_mapping: ItemMapping,
        position: int,
    ) -> PodcastEpisode:
        """Build a PodcastEpisode from a podcasts.getEpisodes audio object."""
        item_id = f"{raw['owner_id']}_{raw['id']}"
        episode = PodcastEpisode(
            item_id=item_id,
            provider=self.instance_id,
            name=self._clean_title(raw.get("title")) or f"Эпизод {raw.get('id')}",
            podcast=podcast_mapping,
            position=position,
            duration=max(0, int(raw.get("duration") or 0)),
            provider_mappings=self._mapping(item_id),
        )
        if cover := self._best_thumb_url(raw.get("thumbs") or []):
            episode.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=cover,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        return episode

    async def get_podcast_episodes(
        self, prov_podcast_id: str
    ) -> AsyncGenerator[PodcastEpisode]:
        """Yield the episodes of a VK show as PodcastEpisode items."""
        owner_id = prov_podcast_id.removeprefix("podcast:")
        show_name = await self._podcast_show_name(owner_id)
        mapping = ItemMapping(
            item_id=prov_podcast_id, provider=self.instance_id, name=show_name
        )
        for position, raw in enumerate(
            await self._podcast_episode_raw_items(owner_id), start=1
        ):
            yield self._parse_podcast_episode(raw, mapping, position)

    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get a single episode's details (walks its show's episode list)."""
        owner_id, separator, _episode_id = prov_episode_id.partition("_")
        if not separator or not owner_id.startswith("-"):
            raise MediaNotFoundError(f"Invalid VK podcast episode id: {prov_episode_id}")
        show_name = await self._podcast_show_name(owner_id)
        mapping = ItemMapping(
            item_id=f"podcast:{owner_id}", provider=self.instance_id, name=show_name
        )
        for position, raw in enumerate(
            await self._podcast_episode_raw_items(owner_id), start=1
        ):
            if str(raw.get("owner_id")) + "_" + str(raw.get("id")) == prov_episode_id:
                return self._parse_podcast_episode(raw, mapping, position)
        raise MediaNotFoundError(f"VK podcast episode not found: {prov_episode_id}")

    def _render_book_chapters(self, book: dict) -> list[Track]:
        """Render audiobook chapters as tracks and cache their stream urls."""
        items: list[Track] = []
        book_id = book.get("id")
        for index, chapter in enumerate(book.get("chapters", []), start=1):
            audio_file = chapter.get("audio_file") or {}
            url = audio_file.get("url")
            title = self._clean_title(chapter.get("title"))
            if not url or not title:
                continue
            item_id = f"abch:{book_id}:{chapter.get('id')}"
            duration = max(0, int(audio_file.get("duration") or 0))
            self._chapter_cache[item_id] = (
                str(url),
                duration,
                f"{index}. {title}",
                time.time(),
            )
            items.append(
                Track(
                    item_id=item_id,
                    provider=self.instance_id,
                    name=f"{index}. {title}",
                    duration=duration,
                    provider_mappings=self._mapping(item_id),
                )
            )
        return items
