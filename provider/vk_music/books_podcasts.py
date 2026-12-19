"""Audiobooks and podcasts: chapters from digests, podcasts.getEpisodes."""
from __future__ import annotations

import time
from collections.abc import AsyncGenerator

from music_assistant_models.enums import ImageType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Audiobook,
    MediaItemChapter,
    MediaItemImage,
    Playlist,
    Track,
    UniqueList,
)

from .base import ProviderContract
from .vendor.vkpymusic.vk_api import VkApiException
from .vendor.vkpymusic.vk_api.vk_api_request_builder import VkApiRequestBuilder

AUDIOBOOKS_FAVORITES_URL = (
    "https://vk.com/audio?section=audiobooks_favorites&block=audiobooks_favorites"
)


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
        """Re-fetch the audiobooks digest to restore a book's chapters."""
        try:
            digest = await self._catalog_digest(AUDIOBOOKS_FAVORITES_URL)
        except Exception:
            return None
        for book in digest.get("audio_books", []):
            if book.get("chapters"):
                self._cache_book(book)
        return self._book_cache.get(book_id)

    async def _get_book(self, prov_playlist_id: str) -> dict:
        """Resolve a book:<id> playlist reference to its raw audiobook dict."""
        book_id = prov_playlist_id.removeprefix("book:")
        book = self._book_cache.get(book_id) or await self._refresh_book(book_id)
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

    async def get_library_audiobooks(self) -> AsyncGenerator[Audiobook]:
        """Yield «Мои аудиокниги» as library items (audiobooks_favorites digest)."""
        digest = await self._catalog_digest(AUDIOBOOKS_FAVORITES_URL)
        for book in digest.get("audio_books", []):
            if not book.get("chapters"):
                # books without embedded chapters cannot be played or streamed
                continue
            self._cache_book(book)
            yield self._parse_book_audiobook(book)

    async def get_audiobook(self, prov_audiobook_id: str) -> Audiobook:
        """Get full audiobook details (chapters + VK listening progress)."""
        book_id = prov_audiobook_id.removeprefix("book:")
        book = self._book_cache.get(book_id) or await self._refresh_book(book_id)
        if book is None:
            raise MediaNotFoundError(f"VK audiobook not found: {book_id}")
        return self._parse_book_audiobook(book)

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
            try:
                digest = await self._catalog_digest(
                    "https://vk.com/audio?section=podcasts_subscriptions&block=subscriptions"
                )
            except Exception:
                digest = {}
            for p in digest.get("podcasts", []):
                if p.get("owner_id"):
                    self._podcast_cache[str(p["owner_id"])] = p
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
