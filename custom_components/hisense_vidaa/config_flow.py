"""Config flow for the Hisense VIDAA TV integration."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv

from vidaa import TokenStorage

from .client import VidaaClient
from .const import (
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PIN,
    CONF_PORT,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
    TOKEN_FILE,
)

_LOGGER = logging.getLogger(__name__)


def _normalize_mac(mac: str | None) -> str | None:
    if not mac:
        return None
    cleaned = mac.strip().lower().replace("-", ":")
    return cleaned or None


class VidaaConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the Hisense VIDAA TV config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._host: str | None = None
        self._port: int = DEFAULT_PORT
        self._mac: str | None = None
        self._name: str = DEFAULT_NAME
        self._tv: VidaaClient | None = None

    # -- user step ------------------------------------------------------
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            self._host = user_input[CONF_HOST].strip()
            self._port = user_input.get(CONF_PORT, DEFAULT_PORT)
            self._mac = _normalize_mac(user_input.get(CONF_MAC))
            self._name = user_input.get(CONF_NAME, DEFAULT_NAME).strip() or DEFAULT_NAME

            await self.async_set_unique_id(self._mac or self._host)
            self._abort_if_unique_id_configured()

            try:
                await self._async_close_client()
                self._tv = self._build_client()
                connected = await self._tv.async_connect(timeout=15)
                if not connected:
                    errors["base"] = "cannot_connect"
                elif self._tv.is_authenticated:
                    return await self._create_entry()
                else:
                    await self._tv.async_start_pairing()
                    return await self.async_step_pair()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error connecting to VIDAA TV")
                errors["base"] = "cannot_connect"

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=self._host or ""): cv.string,
                vol.Optional(CONF_MAC, default=self._mac or ""): cv.string,
                vol.Optional(CONF_PORT, default=self._port): cv.port,
                vol.Optional(CONF_NAME, default=self._name): cv.string,
            }
        )
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )

    # -- pairing step ---------------------------------------------------
    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None and self._tv is not None:
            pin = str(user_input[CONF_PIN]).strip()
            try:
                ok = await self._tv.async_authenticate(pin, timeout=12)
                if ok or self._tv.is_authenticated:
                    return await self._create_entry()
                errors["base"] = "invalid_auth"
                # Issue a fresh PIN for the next attempt.
                await self._tv.async_start_pairing()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error during pairing")
                errors["base"] = "invalid_auth"

        schema = vol.Schema({vol.Required(CONF_PIN): cv.string})
        return self.async_show_form(
            step_id="pair", data_schema=schema, errors=errors
        )

    # -- reauth ---------------------------------------------------------
    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        self._host = entry_data[CONF_HOST]
        self._port = entry_data.get(CONF_PORT, DEFAULT_PORT)
        self._mac = entry_data.get(CONF_MAC)
        self._name = entry_data.get(CONF_NAME, DEFAULT_NAME)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        try:
            if self._tv is None:
                # First display, or the previous attempt could not connect.
                if not await self._async_connect_for_reauth():
                    errors["base"] = "cannot_connect"
                elif self._tv.is_authenticated:
                    return await self._async_finish_reauth()
                else:
                    await self._tv.async_start_pairing()
            elif user_input is not None:
                pin = str(user_input[CONF_PIN]).strip()
                ok = await self._tv.async_authenticate(pin, timeout=12)
                if ok or self._tv.is_authenticated:
                    return await self._async_finish_reauth()
                errors["base"] = "invalid_auth"
                await self._tv.async_start_pairing()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error during re-pairing")
            await self._async_close_client()
            errors["base"] = "cannot_connect"

        # Without a connection there is no PIN on screen: submitting retries.
        pin_field = vol.Required if self._tv is not None else vol.Optional
        schema = vol.Schema({pin_field(CONF_PIN): cv.string})
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=schema, errors=errors
        )

    async def _async_connect_for_reauth(self) -> bool:
        """Connect, discarding the saved token if the TV refuses it."""
        self._tv = self._build_client()
        if await self._tv.async_connect(timeout=15, try_fallback=False):
            return True
        rejected = self._tv.rejected
        await self._async_close_client()
        if not rejected:
            return False
        storage = TokenStorage(Path(self.hass.config.path(TOKEN_FILE)))
        await self.hass.async_add_executor_job(
            storage.delete_token, self._mac, self._host, self._port
        )
        self._tv = self._build_client()
        if await self._tv.async_connect(timeout=15):
            return True
        await self._async_close_client()
        return False

    async def _async_finish_reauth(self) -> ConfigFlowResult:
        # Free the session before the integration opens its own: with the same
        # client id they would keep disconnecting each other.
        await self._async_wait_token()
        await self._async_close_client()
        self.hass.config_entries.async_schedule_reload(self.context["entry_id"])
        return self.async_abort(reason="reauth_successful")

    # -- helpers --------------------------------------------------------
    @callback
    def async_remove(self) -> None:
        """Release the TV when the flow ends or is dismissed."""
        if self._tv is not None:
            self.hass.async_create_task(self._async_close_client())

    async def _async_close_client(self) -> None:
        tv, self._tv = self._tv, None
        if tv is not None:
            try:
                await tv.async_disconnect()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Error while disconnecting: %s", err)

    async def _async_wait_token(self) -> None:
        """Wait for the token, which the TV sends after accepting the PIN."""
        for _ in range(20):
            if self._tv is None or self._tv.has_token:
                return
            await asyncio.sleep(0.25)
        _LOGGER.warning("The TV accepted the PIN but did not send a token")

    def _build_client(self) -> VidaaClient:
        storage = TokenStorage(Path(self.hass.config.path(TOKEN_FILE)))
        return VidaaClient(
            host=self._host,
            port=self._port,
            mac_address=self._mac,
            use_dynamic_auth=True,
            auto_detect_protocol=True,
            enable_persistence=True,
            storage=storage,
        )

    async def _create_entry(self) -> ConfigFlowResult:
        await self._async_wait_token()
        await self._async_close_client()
        return self.async_create_entry(
            title=self._name,
            data={
                CONF_HOST: self._host,
                CONF_PORT: self._port,
                CONF_MAC: self._mac,
                CONF_NAME: self._name,
            },
        )
