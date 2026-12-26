"""Stream URL resolution immediately before playback."""
from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from aiohttp import ClientError, ClientTimeout, hdrs, web
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import LoginFailed, MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

from .base import ProviderContract
from .vendor.vkpymusic.vk_api import VkApiException

if TYPE_CHECKING:
    from aiohttp import ClientResponse

_PART_STREAM_TIMEOUT = ClientTimeout(total=None, sock_connect=30, sock_read=45)
_PART_STREAM_HEADERS = (
    hdrs.ACCEPT_RANGES,
    hdrs.CONTENT_LENGTH,
    hdrs.CONTENT_RANGE,
    hdrs.CONTENT_TYPE,
)
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)
_RANGE_FULL_RE = re.compile(r"bytes=(\d+)-(\d*)$", re.IGNORECASE)


class StreamingMixin(ProviderContract):
    """get_stream_details with cache self-healing."""

    _STREAM_URL_TTL = 6 * 3600  # VK signed urls live well beyond this
    _ab_part_unregister: Callable[[], None] | None = None

    def _ensure_ab_part_route(self) -> None:
        """Register the audiobook part proxy route once (idempotent)."""
        if self._ab_part_unregister is None:
            self._ab_part_unregister = self.mass.streams.register_dynamic_route(
                f"/{self.instance_id}_ab_part", self._handle_audiobook_part_request
            )

    def unregister_ab_part_route(self) -> None:
        """Unregister the audiobook part proxy route on provider unload."""
        if self._ab_part_unregister is not None:
            self._ab_part_unregister()
            self._ab_part_unregister = None

    def _book_chapter_url(self, book_id: str, ch_index: int) -> tuple[str, dict] | None:
        """Return (stream_url, audio_file_dict) for a cached book chapter index."""
        book = self._book_cache.get(book_id)
        chapters = (book or {}).get("chapters") or []
        if 0 <= ch_index < len(chapters):
            audio_file = chapters[ch_index].get("audio_file") or {}
            if audio_file.get("url"):
                return str(audio_file["url"]), audio_file
        return None

    async def _open_part_upstream(
        self,
        book_id: str,
        ch_index: int,
        byte_pos: int,
        first: bool,
        range_end: int | None = None,
    ) -> ClientResponse:
        """Open VK chapter stream at byte_pos, refreshing signed urls when needed.

        Returns an open aiohttp response (caller closes). For byte_pos > 0 a
        partial (206) response matching byte_pos is required so the proxy never
        duplicates or skips bytes mid-file.
        """
        url = self._book_chapter_url(book_id, ch_index)
        if url is None:
            book = await self._refresh_book(book_id)
            url = self._book_chapter_url(book_id, ch_index)
            if url is None:
                raise MediaNotFoundError(f"VK chapter missing: {book_id}[{ch_index}]")
        last_err: Exception | None = None
        for _attempt in range(4):
            req_headers = (
                {"Range": f"bytes={byte_pos}-{range_end if range_end is not None else ''}"}
                if byte_pos > 0 or not first or range_end is not None
                else {}
            )
            try:
                resp = await self.mass.http_session.get(
                    url[0], headers=req_headers, timeout=_PART_STREAM_TIMEOUT
                )
            except (ClientError, asyncio.TimeoutError) as err:
                last_err = err
                continue
            if resp.status in (401, 403) or (byte_pos > 0 and resp.status != 206):
                # signed url expired/denied, or server ignored our Range: refresh once
                resp.close()
                await self._refresh_book(book_id)
                url = self._book_chapter_url(book_id, ch_index) or url
                last_err = ClientError(f"VK part returned HTTP {resp.status}")
                continue
            if byte_pos > 0 and resp.status == 206:
                m = _CONTENT_RANGE_RE.search(resp.headers.get(hdrs.CONTENT_RANGE, ""))
                if m and int(m.group(1)) != byte_pos:
                    resp.close()
                    last_err = ClientError("VK part Content-Range mismatch")
                    continue
            return resp
        raise last_err or ClientError(f"Could not open VK chapter {book_id}[{ch_index}]")

    async def _handle_audiobook_part_request(self, request: web.Request) -> web.StreamResponse:
        """Serve one book chapter to MA's ffmpeg, absorbing upstream VK drops.

        MA's concat helper does not pass HTTP reconnect options, so a single
        dropped VK connection mid-chapter aborts the whole book stream. Here a
        drop/stall on the VK side is resumed with a Range request from the last
        byte written downstream — ffmpeg's local connection never breaks.
        """
        book_id = request.query.get("book") or ""
        try:
            ch_index = int(request.query.get("ch") or "-1")
        except ValueError:
            ch_index = -1
        range_header = request.headers.get(hdrs.RANGE) or ""
        range_start = 0
        range_end: int | None = None
        m = _RANGE_FULL_RE.match(range_header)
        if m:
            range_start = int(m.group(1))
            range_end = int(m.group(2)) if m.group(2) else None
        elif range_header:
            return web.Response(status=416, text="Unsupported Range")

        first_resp = await self._open_part_upstream(
            book_id, ch_index, range_start, True, range_end
        )
        resp_headers = {
            name: first_resp.headers[name]
            for name in _PART_STREAM_HEADERS
            if name in first_resp.headers
        }
        resp_headers.setdefault(hdrs.CONTENT_TYPE, "audio/mpeg")
        total_size: int | None = None
        cm = _CONTENT_RANGE_RE.search(first_resp.headers.get(hdrs.CONTENT_RANGE, ""))
        if cm and cm.group(3).isdigit():
            total_size = int(cm.group(3))
        elif hdrs.CONTENT_LENGTH in first_resp.headers:
            total_size = range_start + int(first_resp.headers[hdrs.CONTENT_LENGTH])
        else:
            audio_file = self._book_chapter_url(book_id, ch_index)
            if audio_file and (audio_file[1].get("file_size")):
                total_size = int(audio_file[1]["file_size"])
        end_limit = (range_end + 1) if range_end is not None else total_size

        response = web.StreamResponse(status=first_resp.status, headers=resp_headers)
        cur: ClientResponse | None = first_resp
        try:
            await response.prepare(request)
            pos = range_start
            retries = 0
            while True:
                complete = False
                if cur is not None:
                    try:
                        async for chunk in cur.content.iter_chunked(64 * 1024):
                            await response.write(chunk)
                            pos += len(chunk)
                            retries = 0  # bytes are flowing: reset failure budget
                        complete = end_limit is None or pos >= end_limit
                    except (ClientError, asyncio.TimeoutError):
                        complete = False
                    cur.release()
                    cur = None
                    if complete:
                        break
                # upstream dropped or ended short of expected bytes: resume at pos
                retries += 1
                if retries > 12:
                    raise ClientError(f"VK audiobook part failed repeatedly at byte {pos}")
                self.logger.debug(
                    "VK audiobook part %s[%s] interrupted at byte %s; resuming (try %s)",
                    book_id, ch_index, pos, retries,
                )
                await asyncio.sleep(min(2.0, 0.3 * retries))
                try:
                    cur = await self._open_part_upstream(
                        book_id, ch_index, pos, False, range_end
                    )
                except (ClientError, asyncio.TimeoutError, MediaNotFoundError):
                    cur = None
            await response.write_eof()
        except Exception as err:
            # ffmpeg closed the connection (seek / stop) or upstream failed hard
            if not isinstance(err, (ConnectionError, RuntimeError)):
                self.logger.debug(
                    "VK audiobook part %s[%s] stream ended: %s", book_id, ch_index, err
                )
        finally:
            first_resp.release()
            if cur is not None:
                cur.release()
        return response

    async def _audiobook_stream_details(self, item_id: str) -> StreamDetails:
        """Build whole-book streamdetails: one MultiPartPath per chapter.

        Each part points at the provider's own resilient proxy endpoint (fresh
        signed VK urls fetched/refreshed on demand and upstream drops resumed
        via Range), so MA's ffmpeg stitches the chapters into one seekable
        whole-book flow without dying mid-chapter on a VK CDN disconnect.
        """
        book_id = item_id.removeprefix("book:")
        book = self._book_cache.get(book_id)
        if book is None or time.time() - self._book_cache_at.get(book_id, 0) > self._STREAM_URL_TTL:
            book = await self._refresh_book(book_id) or book
        if book is None:
            raise MediaNotFoundError(f"VK audiobook not found: {book_id}")
        self._ensure_ab_part_route()
        base_url = str(self.mass.streams.base_url).rstrip("/")
        parts: list[MultiPartPath] = []
        total = 0.0
        for ch_index, chapter in enumerate(book.get("chapters") or []):
            audio_file = chapter.get("audio_file") or {}
            url = audio_file.get("url")
            if not url:
                continue
            duration = max(0.0, float(audio_file.get("duration") or 0))
            part_url = f"{base_url}/{self.instance_id}_ab_part?book={book_id}&ch={ch_index}"
            parts.append(MultiPartPath(path=part_url, duration=duration))
            total += duration
        if not parts:
            raise MediaNotFoundError(f"VK audiobook has no playable chapters: {item_id}")
        # keep the per-chapter abch: caches fresh alongside the book stream
        self._render_book_chapters(book)
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            media_type=MediaType.AUDIOBOOK,
            audio_format=AudioFormat(content_type=ContentType.MP3),
            stream_type=StreamType.HTTP,
            duration=int(total) or max(0, int(book.get("duration") or 0)),
            path=parts[0].path if len(parts) == 1 else parts,
            can_seek=True,
            allow_seek=True,
        )

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Resolve a fresh stream URL immediately before playback."""
        try:
            if media_type == MediaType.AUDIOBOOK:
                return await self._audiobook_stream_details(item_id)
            cached_episode = self._episode_cache.get(item_id)
            if (
                cached_episode is not None
                and time.time() - cached_episode[1] > self._STREAM_URL_TTL
            ):
                # signed url expired: re-fetch the show's episodes
                await self._browse_podcast_episodes(item_id.partition("_")[0])
                cached_episode = self._episode_cache.get(item_id)
            if cached_episode is not None:
                # podcast episode: audio.getById does not serve episodes on
                # this token surface; reuse the url from podcasts.getEpisodes.
                # Episode urls (/s/v1/ac/) 302-redirect to an HLS playlist.
                url = cached_episode[0]
                is_hls = "/s/v1/ac/" in url or "m3u8" in url
                content_type = ContentType.try_parse(url.split("?", 1)[0]) or (
                    ContentType.AAC if is_hls else ContentType.MP3
                )
                return StreamDetails(
                    provider=self.instance_id,
                    item_id=item_id,
                    media_type=MediaType.TRACK,
                    audio_format=AudioFormat(content_type=content_type),
                    stream_type=StreamType.HLS if is_hls else StreamType.HTTP,
                    path=url,
                    can_seek=is_hls,
                    allow_seek=is_hls,
                )
            if item_id.startswith("abch:"):
                # audiobook chapter: the signed stream url was cached when the
                # chapter list was browsed; refresh the book on a cache miss or
                # an expired signed url (e.g. a queue persisted before restart)
                cached = self._chapter_cache.get(item_id)
                if cached is None or time.time() - cached[3] > self._STREAM_URL_TTL:
                    book = await self._refresh_book(item_id.split(":")[1])
                    if book:
                        self._render_book_chapters(book)
                    cached = self._chapter_cache.get(item_id)
                if cached is None:
                    raise MediaNotFoundError(
                        f"VK audiobook chapter stream expired, re-open the book: {item_id}"
                    )
                url = cached[0]
                content_type = ContentType.try_parse(url.split("?", 1)[0]) or ContentType.MP3
                return StreamDetails(
                    provider=self.instance_id,
                    item_id=item_id,
                    media_type=MediaType.TRACK,
                    audio_format=AudioFormat(content_type=content_type),
                    stream_type=StreamType.HTTP,
                    path=url,
                    can_seek=True,
                    allow_seek=True,
                )
            owner, separator, track = item_id.partition("_")
            if not separator or not owner or not track:
                raise MediaNotFoundError(f"Invalid VK track id: {item_id}")
            try:
                songs = await self._service.get_songs_by_id_async([f"{owner}_{track}"])
            except VkApiException as err:
                if getattr(err, "error_code", None) in (5, 201):
                    raise LoginFailed("VK denied access to this audio; check account entitlement") from err
                raise
            if not songs or not songs[0].url:
                if owner.startswith("-"):
                    # community audio that fails audio.getById may be a podcast
                    # episode — self-heal via podcasts.getEpisodes once
                    await self._browse_podcast_episodes(owner)
                    episode_url = self._episode_cache.get(item_id)
                    if episode_url:
                        url = episode_url[0]
                        is_hls = "/s/v1/ac/" in url or "m3u8" in url
                        content_type = ContentType.try_parse(
                            url.split("?", 1)[0]
                        ) or (ContentType.AAC if is_hls else ContentType.MP3)
                        return StreamDetails(
                            provider=self.instance_id,
                            item_id=item_id,
                            media_type=MediaType.TRACK,
                            audio_format=AudioFormat(content_type=content_type),
                            stream_type=StreamType.HLS if is_hls else StreamType.HTTP,
                            path=url,
                            can_seek=is_hls,
                            allow_seek=is_hls,
                        )
                raise MediaNotFoundError(f"VK did not provide an accessible stream for {item_id}")
            url = songs[0].url
            content_type = ContentType.try_parse(url.split("?", 1)[0])
            self.logger.debug(
                "VK stream metadata resolved for %s (content_type=%s)",
                item_id,
                content_type,
            )
            return StreamDetails(
                provider=self.instance_id,
                item_id=item_id,
                media_type=MediaType.TRACK,
                audio_format=AudioFormat(content_type=content_type),
                stream_type=StreamType.HTTP,
                path=url,
                can_seek=True,
                allow_seek=True,
            )
        except Exception as err:
            self.logger.exception(
                "VK playback stream resolution failed for %s (%s)",
                item_id,
                type(err).__name__,
            )
            raise
