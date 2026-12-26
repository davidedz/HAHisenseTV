"""Connection coordinator for the Hisense VIDAA TV integration."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from vidaa import TokenStorage
from vidaa.wol import wake_tv

from .client import VidaaClient
from .const import (
    CONF_HOST,
    CONF_MAC,
    CONF_PORT,
    DATA_AUTH_FAILURES,
    DEFAULT_PORT,
    TOKEN_FILE,
    UPDATE_INTERVAL_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

STATE_STANDBY = "fake_sleep_0"

PROBE_TIMEOUT = 3
CONNECT_TIMEOUT = 15
# Polls without any answer before the connection is considered dead.
MAX_SILENT_POLLS = 2
# Consecutive refusals/failed token refreshes before asking for a new pairing.
MAX_AUTH_FAILURES = 3
# Reconnect once a day so that an expiring token is refreshed in time.
MAX_CONNECTION_AGE = 24 * 60 * 60
# Attempts per connection to read the TV's input and app lists.
MAX_LIST_ATTEMPTS = 3
# After a failed connection, commands fail right away for this long.
COMMAND_RETRY_SECONDS = 3
# How long turn_on waits for the TV to show up after Wake-on-LAN.
WAKE_TIMEOUT = 25


class TvUnreachable(UpdateFailed):
    """The TV does not answer on the network (normally: it is off)."""


class VidaaCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Owns the TV client and keeps TV state fresh."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"hisense_vidaa {entry.data[CONF_HOST]}",
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
        )
        self.entry = entry
        self._host: str = entry.data[CONF_HOST]
        self._port: int = entry.data.get(CONF_PORT, DEFAULT_PORT)
        self._mac: str | None = entry.data.get(CONF_MAC)

        self._storage = TokenStorage(Path(hass.config.path(TOKEN_FILE)))
        self.tv = self._build_client()
        # Inputs and apps reported by the TV (None until it answers).
        self.sources: list[dict] | None = None
        self.apps: list[dict] | None = None

        self._connect_lock = asyncio.Lock()
        self._connected_at = 0.0
        self._last_failure: float | None = None
        self._silent_polls = 0
        self._list_attempts = 0
        self._needs_pairing = False
        self._closed = False
        # Kept outside the coordinator: a failed setup creates a new one.
        self._failures: dict[str, int] = hass.data.setdefault(DATA_AUTH_FAILURES, {})

    def _build_client(self) -> VidaaClient:
        return VidaaClient(
            host=self._host,
            port=self._port,
            mac_address=self._mac,
            use_dynamic_auth=True,
            auto_detect_protocol=True,
            enable_persistence=True,
            storage=self._storage,
            on_state_change=self._on_state_change,
        )

    @property
    def mac(self) -> str | None:
        """Return the TV MAC address if known."""
        return self._mac

    @property
    def host(self) -> str:
        """Return the TV host/IP."""
        return self._host

    # -- push updates from TV broadcasts --------------------------------
    def _on_state_change(self, state: dict) -> None:
        """Handle a broadcast state update (runs in paho's network thread)."""
        self.hass.loop.call_soon_threadsafe(self._apply_push, state)

    @callback
    def _apply_push(self, state: dict) -> None:
        if self._closed or not isinstance(state, dict):
            return
        self.async_set_updated_data(self._make_data(self._state_is_on(state), state))

    def _make_data(self, is_on: bool, state: dict | None = None) -> dict[str, Any]:
        return {
            "is_on": is_on,
            "state": state or {},
            "volume": self.tv.cached_volume,
            "muted": self.tv.is_muted,
        }

    @staticmethod
    def _state_is_on(state: dict) -> bool:
        return state.get("statetype") != STATE_STANDBY

    # -- lifecycle ------------------------------------------------------
    async def _async_is_reachable(self) -> bool:
        """Check whether the TV accepts TCP connections on the MQTT port."""
        try:
            async with asyncio.timeout(PROBE_TIMEOUT):
                _, writer = await asyncio.open_connection(self._host, self._port)
        except (OSError, TimeoutError):
            return False
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return True

    async def _async_drop_client(self) -> None:
        """Stop the current client, including paho's own reconnect loop."""
        try:
            await self.tv.async_disconnect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Error while disconnecting: %s", err)

    async def async_ensure_connected(self) -> None:
        """Connect with the saved token, unless already connected."""
        async with self._connect_lock:
            if self._closed:
                raise UpdateFailed("Integration is being unloaded")
            if self._needs_pairing:
                # Stay off the TV: a second session would break the pairing.
                raise ConfigEntryAuthFailed("Re-pairing with the TV required")
            if self.tv.is_connected:
                return
            try:
                await self._async_connect()
            except Exception:
                self._last_failure = time.monotonic()
                raise
            self._last_failure = None

    async def _async_connect(self) -> None:
        # Always start from a new client: credentials, token status and the
        # network thread are only set up when the client is created.
        await self._async_drop_client()
        if not await self._async_is_reachable():
            raise TvUnreachable(f"TV at {self._host}:{self._port} is not reachable")

        self.tv = self._build_client()
        # No fallback to other auth methods: it would replace the credentials
        # obtained at pairing with new ones the TV has never authorized.
        connected = await self.tv.async_connect(
            timeout=CONNECT_TIMEOUT, try_fallback=False
        )
        if connected and self.tv.is_authenticated:
            self._connected_at = time.monotonic()
            self._silent_polls = 0
            self._list_attempts = 0
            self._failures.pop(self.entry.entry_id, None)
            return

        rejected = connected or self.tv.rejected
        await self._async_drop_client()
        if not rejected:
            raise UpdateFailed(
                f"TV at {self._host}:{self._port} is reachable but did not "
                "complete the connection"
            )

        failures = self._failures.get(self.entry.entry_id, 0) + 1
        self._failures[self.entry.entry_id] = failures
        status = await self.hass.async_add_executor_job(
            self._storage.get_token_status, self._mac, self._host, self._port
        )
        if status["needs_reauth"] or failures >= MAX_AUTH_FAILURES:
            self._needs_pairing = True
            raise ConfigEntryAuthFailed(
                "TV rejected the saved token; re-pairing required"
            )
        raise UpdateFailed("TV refused the saved token, will try again")

    async def async_shutdown_tv(self) -> None:
        """Disconnect from the TV for good."""
        self._closed = True
        async with self._connect_lock:
            await self._async_drop_client()

    # -- commands -------------------------------------------------------
    async def async_command(self, method: str, *args: Any) -> None:
        """Run a client command, reconnecting first if needed."""
        if (
            not self.tv.is_connected
            and self._last_failure is not None
            and time.monotonic() - self._last_failure < COMMAND_RETRY_SECONDS
        ):
            raise HomeAssistantError(f"TV at {self._host} is not connected")
        was_connected = self.tv.is_connected
        try:
            await self.async_ensure_connected()
        except (UpdateFailed, ConfigEntryAuthFailed) as err:
            raise HomeAssistantError(f"Cannot send command: {err}") from err
        if not was_connected:
            # Do not wait for the next poll to show that the TV is back.
            self.hass.async_create_task(self.async_request_refresh())
        if not await getattr(self.tv, method)(*args):
            raise HomeAssistantError(f"TV at {self._host} did not accept the command")

    async def async_turn_on(self) -> None:
        """Wake the TV over the network and switch it on if in standby."""
        if self._mac:
            await self._async_wake()
        deadline = time.monotonic() + WAKE_TIMEOUT
        while True:
            try:
                await self.async_ensure_connected()
                break
            except ConfigEntryAuthFailed as err:
                raise HomeAssistantError(str(err)) from err
            except UpdateFailed as err:
                if not self._mac:
                    raise HomeAssistantError(
                        f"{err}. Turning it on from deep standby needs the MAC "
                        "address (Wake-on-LAN)"
                    ) from err
                if time.monotonic() > deadline:
                    raise HomeAssistantError(
                        f"TV did not answer to Wake-on-LAN: {err}"
                    ) from err
            await asyncio.sleep(2)
            await self._async_wake()

        # KEY_POWER is a toggle: send it only when the TV says it is in standby.
        # Right after waking up it may need a while before it answers.
        state = await self.tv.async_get_state(timeout=4)
        while state is None and time.monotonic() < deadline:
            await asyncio.sleep(1)
            state = await self.tv.async_get_state(timeout=4)
        if state is not None and not self._state_is_on(state):
            await self.async_command("async_send_key", "KEY_POWER")
        await self.async_request_refresh()

    async def _async_wake(self) -> None:
        octets = self._host.split(".")
        subnet = ".".join(octets[:3]) if len(octets) == 4 else None
        await self.hass.async_add_executor_job(wake_tv, self._mac, subnet)

    async def async_turn_off(self) -> None:
        """Put the TV in standby, if it is on."""
        try:
            await self.async_ensure_connected()
        except TvUnreachable:
            await self.async_request_refresh()
            return
        except (UpdateFailed, ConfigEntryAuthFailed) as err:
            raise HomeAssistantError(str(err)) from err
        state = await self.tv.async_get_state(timeout=3)
        is_on = (
            self._state_is_on(state)
            if state is not None
            else (self.data or {}).get("is_on")
        )
        if is_on:
            await self.async_command("async_send_key", "KEY_POWER")
        await self.async_request_refresh()

    # -- polling --------------------------------------------------------
    async def _async_update_data(self) -> dict[str, Any]:
        if (
            self.tv.is_connected
            and time.monotonic() - self._connected_at > MAX_CONNECTION_AGE
        ):
            await self._async_drop_client()

        try:
            await self.async_ensure_connected()
            data = await self._async_query()
            if data is None:
                self._silent_polls += 1
                if self._silent_polls < MAX_SILENT_POLLS and self.data:
                    return self.data
                # The connection looks open but the TV ignores it: open a new one.
                _LOGGER.debug("TV is not answering, reconnecting")
                await self._async_drop_client()
                await self.async_ensure_connected()
                data = await self._async_query()
        except TvUnreachable as err:
            # A TV that is off closes its broker: that is a normal state.
            _LOGGER.debug("%s, assuming it is off", err)
            data = None
        return data or self._make_data(False)

    async def _async_query(self) -> dict[str, Any] | None:
        """Ask the TV for state and volume; None if it does not answer at all."""
        asked_at = time.monotonic()
        state = await self.tv.async_get_state(timeout=5)
        if state is None or self._state_is_on(state):
            # Also refreshes tv.cached_volume and tv.is_muted.
            await self.tv.async_get_volume(timeout=4)

        last_message = self.tv.last_message
        if last_message is None or last_message < asked_at:
            return None
        self._silent_polls = 0

        # The TV may push a newer state while we were asking for the volume.
        state = self.tv.state
        # Talking but no state received yet: it is on, standby is announced.
        is_on = self._state_is_on(state)
        if is_on:
            await self._async_update_lists()
        return self._make_data(is_on, state)

    async def _async_update_lists(self) -> None:
        """Read inputs and apps once per connection."""
        if self._list_attempts >= MAX_LIST_ATTEMPTS:
            return
        self._list_attempts += 1
        sources = await self.tv.async_get_sources(timeout=5)
        apps = await self.tv.async_get_apps(timeout=5)
        if isinstance(sources, list) and sources:
            self.sources = [s for s in sources if isinstance(s, dict)]
        if isinstance(apps, list) and apps:
            self.apps = [a for a in apps if isinstance(a, dict)]
        if self.sources and self.apps:
            self._list_attempts = MAX_LIST_ATTEMPTS
