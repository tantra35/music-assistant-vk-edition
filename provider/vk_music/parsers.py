"""Parsing of raw VK API objects into Music Assistant media items."""
from __future__ import annotations

import base64
import json

from music_assistant_models.enums import ImageType, MediaType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Album,
    Artist,
    ItemMapping,
    MediaItemImage,
    Playlist,
    Track,
    UniqueList,
)

from .base import ProviderContract
from .vendor.vkpymusic.models import Song as VKSong


class MediaParsersMixin(ProviderContract):
    """VK object -> MA item converters."""

    def _parse_song(self, song, thumb: str | None = None, raw: dict | None = None) -> Track:
        """Convert VK audio metadata into a Music Assistant track."""
        item_id = f"{song.owner_id}_{song.track_id}"
        artist_items: list[Artist | ItemMapping] = []
        raw_artists = (raw or {}).get("main_artists") or []
        raw_artist_names = [
            str(a.get("name")).strip()
            for a in raw_artists
            if isinstance(a, dict) and a.get("name")
        ]
        for name in raw_artist_names or ([song.artist] if song.artist else []):
            artist_items.append(
                ItemMapping(
                    item_id=f"artist:{name.casefold()}",
                    provider=self.instance_id,
                    name=name,
                    media_type=MediaType.ARTIST,
                )
            )
        track = Track(
            item_id=item_id,
            provider=self.instance_id,
            name=song.title or "Unknown title",
            artists=UniqueList(artist_items),
            duration=max(0, int(song.duration or 0)),
            provider_mappings=self._mapping(
                item_id, url=f"https://vk.com/audio{item_id}"
            ),
            album=self._album_from_raw(raw or {}),
        )
        if thumb:
            track.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=thumb,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        # the app's heart state lives on the raw audio object; a liked track
        # is one that has a copy in «Моя музыка» (see set_favorite in media.py).
        # ONLY «Моя музыка» listings carry the like flag — playlist, search
        # and getById raws have no (usable) value, so for those fall back to
        # the cached liked-keys snapshot kept by _ensure_liked_keys (media.py).
        raw_like = (raw or {}).get("like")
        if raw_like is not None:
            track.favorite = bool(raw_like)
        else:
            cache = getattr(self, "_liked_keys_cache", None)
            if cache:
                _, keys = cache
                file_id = (raw or {}).get("file_id")
                track.favorite = bool(
                    item_id in keys
                    or (
                        (raw or {}).get("track_id")
                        and f"tid:{raw['track_id']}" in keys
                    )
                    or (file_id and f"fid:{file_id}" in keys)
                )
        return track

    @staticmethod
    def _thumb_from_raw(raw: dict) -> str | None:
        """Extract a cover url from a raw VK audio dict (album.thumb)."""
        album = raw.get("album")
        if isinstance(album, dict):
            thumb = album.get("thumb")
            if isinstance(thumb, dict):
                for key in ("photo_600", "photo_300", "photo_68"):
                    if thumb.get(key):
                        return str(thumb[key])
        return None

    async def _parse_raw_audios(self, items: list) -> list[Track]:
        """Parse raw VK audio dicts into tracks, keeping album covers."""
        # keep the liked-keys snapshot warm: hearts of playlist/search/getById
        # tracks resolve against it (their raws carry no ``like`` flag)
        await self._ensure_liked_keys()
        tracks: list[Track] = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            try:
                song = VKSong.from_json(raw)
            except (KeyError, TypeError, ValueError):
                # audio.get can return entries without url/access
                continue
            tracks.append(self._parse_song(song, self._thumb_from_raw(raw), raw))
        return tracks

    def _album_from_raw(self, raw: dict) -> ItemMapping | None:
        """Build an album mapping from a raw audio's ``album`` dict.

        The vk: collection id follows the same scheme as search albums, so the
        album card on the track page resolves through ``get_album``.
        """
        album = raw.get("album")
        if not isinstance(album, dict):
            return None
        owner = album.get("owner_id")
        playlist = album.get("id")
        key = album.get("access_key")
        title = self._clean_title(album.get("title"))
        if not owner or not playlist or not key:
            return None
        photo = self._thumb_from_raw(raw)
        payload = {
            "owner": str(owner),
            "playlist": str(playlist),
            "key": str(key),
            "name": title,
            "description": "",
            "photo": photo or "",
            "type": MediaType.ALBUM.value,
        }
        packed = base64.urlsafe_b64encode(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        ).decode().rstrip("=")
        return ItemMapping(
            item_id=f"vk:{packed}",
            provider=self.instance_id,
            name=title or "VK album",
            media_type=MediaType.ALBUM,
        )

    def _parse_artist(self, name: str, image: str | None = None) -> Artist:
        """Represent a VK artist by a normalized search identity."""
        item_id = f"artist:{name.casefold()}"
        artist = Artist(
            item_id=item_id,
            provider=self.instance_id,
            name=name,
            provider_mappings=self._mapping(item_id),
        )
        if image:
            artist.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=image,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        return artist

    def _parse_vk_collection(self, entry, media_type: MediaType) -> Album | Playlist:
        """Convert the VK library's playlist-shaped album and playlist objects."""
        item_id = self._encode_collection_id(entry, media_type)
        mapping = self._mapping(item_id)
        if media_type == MediaType.ALBUM:
            item = Album(
                item_id=item_id,
                provider=self.instance_id,
                name=entry.title or "Untitled album",
                provider_mappings=mapping,
            )
        else:
            item = Playlist(
                item_id=item_id,
                provider=self.instance_id,
                name=entry.title or "Untitled playlist",
                owner=str(entry.owner_id),
                provider_mappings=mapping,
            )
        if description := getattr(entry, "description", None):
            item.metadata.description = description
        if photo := getattr(entry, "photo", None):
            item.metadata.images = UniqueList(
                [MediaItemImage(type=ImageType.THUMB, path=photo, provider=self.instance_id, remotely_accessible=True)]
            )
        return item

    @staticmethod
    def _best_image_url(images: list) -> str | None:
        """Pick the largest url from a VK image list ({url, width, ...})."""
        best = max(
            (i for i in images if isinstance(i, dict) and i.get("url")),
            key=lambda i: i.get("width") or 0,
            default=None,
        )
        return str(best["url"]) if best else None

    @staticmethod
    def _encode_collection_id(entry, media_type: MediaType) -> str:
        """Encode VK collection identifiers and metadata without exposing delimiters."""
        payload = {
            "owner": str(entry.owner_id),
            "playlist": str(entry.playlist_id),
            "key": str(entry.access_key),
            "name": str(entry.title or ""),
            "description": str(getattr(entry, "description", "") or ""),
            "photo": str(getattr(entry, "photo", "") or ""),
            "type": media_type.value,
        }
        packed = base64.urlsafe_b64encode(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        ).decode().rstrip("=")
        return f"vk:{packed}"

    @staticmethod
    def _decode_collection_id(item_id: str) -> dict[str, str]:
        """Decode a VK collection id and its cached descriptive metadata."""
        try:
            packed = item_id.removeprefix("vk:")
            packed += "=" * (-len(packed) % 4)
            payload = json.loads(base64.urlsafe_b64decode(packed).decode())
            if not payload.get("owner") or not payload.get("playlist") or "key" not in payload:
                raise ValueError("missing collection fields")
            return payload
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as err:
            raise MediaNotFoundError("Invalid VK collection identifier") from err

    def _apply_collection_metadata(self, item: Album | Playlist, payload: dict[str, str]) -> None:
        """Restore collection text and artwork saved with a provider item id."""
        if description := payload.get("description"):
            item.metadata.description = description
        if photo := payload.get("photo"):
            item.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=photo,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
