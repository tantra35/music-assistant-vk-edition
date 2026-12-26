"""VK Music provider for Music Assistant 2.10.9.

Uses a token obtained by the interactive VK setup flow. The provider does not
store VK passwords or bypass service access controls.

The implementation lives in thematic mixin modules; this file wires them
together and keeps only the shared plumbing (auth init, request execution,
provider mapping). Setup flow: see setup_flow.py; auth helpers: auth.py; the
vendored vkpymusic fork: vendor/.
"""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, cast

from music_assistant.constants import (
    CONF_ENTRY_LIBRARY_SYNC_AUDIOBOOKS,
    CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS,
    CONF_ENTRY_LIBRARY_SYNC_PODCASTS,
    CONF_ENTRY_LIBRARY_SYNC_TRACKS,
)
from music_assistant.models.music_provider import (
    DEFAULT_MAX_CONCURRENT_STREAMS,
    MusicProvider,
)
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.errors import LoginFailed, SetupFailedError
from music_assistant_models.enums import ConfigEntryType, MediaType
from music_assistant_models.media_items import ProviderMapping

from .auth import VK_CLIENT_SECRET, VK_ID_CLIENT_ID
from .books_podcasts import BooksPodcastsMixin
from .catalog import CatalogBrowseMixin
from .constants import (
    CONF_EXCHANGE_TOKEN,
    CONF_MAX_CONCURRENT_STREAMS,
    CONF_TOKEN,
    CONF_USER_AGENT,
    SUPPORTED_FEATURES,
    VK_AUTH_ERROR_CODES,
)
from .media import MediaApiMixin
from .parsers import MediaParsersMixin
from .recommendations import RecommendationsMixin
from .search import SearchMixin
from .streaming import StreamingMixin
from .vendor.vkpymusic import Service
from .vendor.vkpymusic.vk_api import VkApiException
from .vendor.vkpymusic.vk_api.vk_api_extensions import make_request_async

# Re-mint the emergency exchange token daily while the access token works;
# auth.getExchangeToken needs a valid token, so the credential must exist
# BEFORE the token dies.
_EXCHANGE_REFRESH_INTERVAL = 24 * 3600

if TYPE_CHECKING:
    from music_assistant import MusicAssistant
    from music_assistant.models import ProviderInstanceType
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider and its secure account configuration."""
    # VKMusicProvider's resolvable MRO part (mixins) has only object.__init__,
    # the real one comes from the (unresolved-in-IDE) MusicProvider base
    return VKMusicProvider(mass, manifest, config, SUPPORTED_FEATURES)  # type: ignore[arg-type]


class VKMusicProvider(
    MediaParsersMixin,
    SearchMixin,
    MediaApiMixin,
    CatalogBrowseMixin,
    BooksPodcastsMixin,
    StreamingMixin,
    RecommendationsMixin,
    MusicProvider,
):
    """VK track search, artist discovery and playlist/album browsing."""

    _service: Service

    @property
    def is_streaming_provider(self) -> bool:
        """VK is an online music provider."""
        return True

    @property
    def max_concurrent_streams(self) -> int | None:
        """Per-account stream limit from the provider settings; 0 removes the cap."""
        limit = int(
            self.get_config_value(CONF_MAX_CONCURRENT_STREAMS, DEFAULT_MAX_CONCURRENT_STREAMS)
            or 0
        )
        # <=0 lifts the cap entirely (negative values would trip the core's
        # init assertion "max_concurrent_streams must be at least 1 or None")
        return limit if limit > 0 else None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Expose the adjustable provider settings."""
        return (
            CONF_ENTRY_LIBRARY_SYNC_TRACKS,
            CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS,
            CONF_ENTRY_LIBRARY_SYNC_AUDIOBOOKS,
            CONF_ENTRY_LIBRARY_SYNC_PODCASTS,
            ConfigEntry(
                key=CONF_MAX_CONCURRENT_STREAMS,
                type=ConfigEntryType.INTEGER,
                label="Одновременных потоков воспроизведения",
                description=(
                    "Сколько плееров одновременно могут открывать аудио-стримы VK. "
                    "Когда лимит исчерпан, ядро Music Assistant ждёт освобождения "
                    "слота до 15 секунд. 0 — без ограничения."
                ),
                default_value=DEFAULT_MAX_CONCURRENT_STREAMS,
                required=False,
                requires_reload=True,
            ),
        )

    async def handle_async_init(self) -> None:
        """Create the API client and validate the saved token."""
        token = str(self.get_setup_value(CONF_TOKEN) or "")
        user_agent = str(self.get_setup_value(CONF_USER_AGENT) or "")
        if not token or not user_agent:
            raise LoginFailed("VK access token and User-Agent are required")
        self._service = Service(user_agent=user_agent, token=token)
        # Long-lived credential for auth.refreshTokens; minted while the
        # access token is valid and kept in provider config, so an expired
        # access token can be rotated without a new interactive login.
        self._exchange_token = str(self.get_setup_value(CONF_EXCHANGE_TOKEN) or "")
        self._exchange_keeper_task: asyncio.Task | None = None
        # book_id -> raw audiobook dict (with chapters), refreshed on each
        # browse of a section containing audio_books blocks
        self._book_cache: dict[str, dict] = {}
        # book_id -> time the raw dict (and its signed chapter urls) was fetched
        self._book_cache_at: dict[str, float] = {}
        # podcast owner_id -> raw show dict, refreshed on each browse of a
        # section containing podcasts blocks
        self._podcast_cache: dict[str, dict] = {}
        # podcast owner_id -> (fetched_at, raw episode dicts); short TTL so
        # get_podcast_episodes and repeated get_podcast_episode calls share
        # one VK walk instead of re-paging the whole show per call
        self._podcast_episodes_list_cache: dict[str, tuple[float, list[dict]]] = {}
        # last successful audiobooks_favorites digest fetch (throttle)
        self._book_digest_at = 0.0
        # podcast episode item_id -> (fresh signed stream url, fetched_at)
        # (audio.getById does not serve podcast episodes on this surface)
        self._episode_cache: dict[str, tuple[str, float, str]] = {}
        # chapter item_id -> (stream url, duration, title, fetched_at);
        # urls are signed and expire, so get_stream_details refreshes stale
        # entries before playback
        self._chapter_cache: dict[str, tuple[str, int, str, float]] = {}
        # keep an emergency exchange token around for future rotations
        self._exchange_keeper_task = asyncio.create_task(
            self._exchange_token_keeper()
        )
        if not self._exchange_token:
            try:
                await self._mint_exchange_token()
            except Exception as err:
                self.logger.warning("Could not mint exchange token: %s", err)
        try:
            valid = await self._service.is_token_valid_async()
        except Exception as err:
            raise SetupFailedError(
                f"Could not validate VK credentials ({type(err).__name__})"
            ) from err
        if not valid:
            # A stored exchange token can still rescue the session even when
            # the access token is dead (auth.refreshTokens needs no access
            # token), so try the rotation before failing the setup.
            if not await self._rotate_token():
                raise LoginFailed("VK access token is invalid or expired")
        # pre-warm the liked-keys snapshot so playlist hearts are correct
        # (and fast) on the first render
        try:
            await self._ensure_liked_keys()
        except Exception as err:
            self.logger.warning("Liked-keys prewarm failed: %s", err)
        self._migrate_books_podcasts_sync_schedule()

    def get_default_library_sync_schedule(self, media_type: MediaType) -> TaskSchedule:
        """Default recurring library sync schedule for a media type.

        MA's default is 12 hours, which left newly added VK books invisible
        in Library for half a day. Books and podcasts sync hourly here; their
        content is fetched lazily on open anyway.
        """
        if media_type in (MediaType.AUDIOBOOK, MediaType.PODCAST):
            return TaskSchedule.hourly(every=1)
        return super().get_default_library_sync_schedule(media_type)

    def _migrate_books_podcasts_sync_schedule(self) -> None:
        """One-time move of existing 12h default book/podcast tasks to 1h.

        MA persists task state (`every`) and merges it over our default on
        restart, so changing the default alone never reaches existing installs.
        Runs once per instance (flag in config); afterwards the user's choice
        in Settings → Tasks is respected.
        """
        config = getattr(getattr(self, "mass", None), "config", None)
        if config is None:
            return
        try:
            flag_key = f"core/vk_music/books_podcasts_sync_1h_migrated_{self.instance_id}"
            if config.get(flag_key, False):
                return
            state_path = "core/tasks/scheduled_task_states"
            states = config.get(state_path, {}) or {}
            for mt in (MediaType.AUDIOBOOK, MediaType.PODCAST):
                task_id = f"music_sync_{self.instance_id}_{mt.value}"
                state = states.get(task_id) if isinstance(states, dict) else None
                schedule = state.get("schedule") if isinstance(state, dict) else None
                if (
                    isinstance(schedule, dict)
                    and schedule.get("type") == "hourly"
                    and schedule.get("every") == 12
                ):
                    config.set(
                        f"{state_path}/{task_id}/schedule/every", 1, immediate=True
                    )
                    self.logger.info("Moved library sync %s from 12h to hourly", task_id)
            config.set(flag_key, True, immediate=True)
        except Exception as err:
            self.logger.warning("Could not migrate book/podcast sync schedule: %s", err)

    async def unload(self, is_removed: bool = False) -> None:
        """Stop the background exchange-token keeper and part proxy route."""
        if self._exchange_keeper_task:
            self._exchange_keeper_task.cancel()
            self._exchange_keeper_task = None
        self.unregister_ab_part_route()
        await super().unload(is_removed)

    async def _exchange_token_keeper(self) -> None:
        """Keep a fresh exchange token around while the access token works.

        auth.getExchangeToken needs a valid access token, so the emergency
        credential must be minted in advance; this task re-mints it daily
        (multiple exchange tokens coexist server-side, minting never
        invalidates the access token).
        """
        while True:
            try:
                await asyncio.sleep(_EXCHANGE_REFRESH_INTERVAL)
                await self._mint_exchange_token()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # never let the keeper die
                self.logger.debug("Exchange-token keeper skipped: %s", err)

    async def _mint_exchange_token(self) -> None:
        """Mint an exchange token with the (still valid) access token."""
        exchange = await self._service.get_exchange_token_async()
        if not exchange:
            return
        self._exchange_token = exchange
        # setup_data is the encrypted store the setup flow also uses;
        # get_setup_value transparently reads it back
        self._update_setup_data(CONF_EXCHANGE_TOKEN, exchange)

    async def _rotate_token(self) -> bool:
        """Swap the access token for a fresh one via auth.refreshTokens.

        Uses the stored exchange token and needs no valid access token, so it
        works reactively after VK has expired the current one. Returns True
        and persists the new token on success.
        """
        if not self._exchange_token:
            return False
        self.logger.info("VK token expired, rotating via auth.refreshTokens")
        try:
            new_token = await self._service.refresh_tokens_async(
                self._exchange_token,
                int(VK_ID_CLIENT_ID),
                VK_CLIENT_SECRET,
            )
        except VkApiException as err:
            self.logger.error("Token rotation failed: VK error %s", err.error_code)
            return False
        except Exception as err:
            self.logger.error("Token rotation failed: %s", type(err).__name__)
            return False
        if not new_token:
            self.logger.error("Token rotation returned no token")
            return False
        self._service.update_token(new_token)
        self.logger.info("VK token rotated successfully")
        # persist so the rotation survives restarts (encrypted setup_data)
        self._update_setup_data(CONF_TOKEN, new_token)
        return True

    def _mapping(self, item_id: str, url: str | None = None) -> set[ProviderMapping]:
        return {
            ProviderMapping(
                item_id=item_id,
                provider_domain=self.domain,
                provider_instance=self.instance_id,
                url=url,
            )
        }

    async def _request_raw(self, request):
        """Execute a prepared VK API request; return response.data unchanged.

        VK auth errors (5/28) trigger one token rotation attempt (no device_id
        involved; the exchange token does it alone) and a single retry with
        the fresh token. If rotation is impossible, raise LoginFailed so the
        UI shows that a new interactive login is needed.
        """
        self._service.fill_user_agent_and_token(request)
        self.logger.debug(
            "VK call %s %s entering", request.method, request.url
        )
        _t0 = time.time()
        try:
            response = await make_request_async(request)
        except VkApiException as err:
            if err.error_code not in VK_AUTH_ERROR_CODES:
                raise
            self.logger.warning(
                "VK call %s failed with auth error %s", request.method, err.error_code
            )
            if not await self._rotate_token():
                raise LoginFailed(
                    "VK access token expired and auto-refresh failed — "
                    "запустите настройку провайдера VK Music заново"
                ) from err
            self._service.fill_user_agent_and_token(request)
            response = await make_request_async(request)
        self.logger.debug(
            "VK call %s %s done in %.2fs", request.method, request.url, time.time() - _t0
        )
        return cast("dict | list", response.data)

    async def _request_data(self, request) -> dict:
        """Execute a prepared VK API request and return its raw data dict."""
        data = await self._request_raw(request)
        return data if isinstance(data, dict) else {}
