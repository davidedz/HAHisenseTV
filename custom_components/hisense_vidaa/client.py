"""Hardened wrapper around the vidaa-control client.

vidaa-control 1.1.0 has a few behaviours that make a long-lived connection
unreliable. They are fixed here, by overriding only the affected methods:

* an unexpected payload raises inside paho's network thread and kills it, while
  the client keeps reporting itself as connected;
* requests can be published before the response topics are subscribed, so the
  first state query and the token refresh can lose their answer;
* ``get_state`` returns the cached state when the TV does not answer, which
  hides a dead connection (and always waits for the full timeout when the state
  has not changed);
* after a token refresh, paho keeps using the old password to reconnect.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

from vidaa import AsyncVidaaTV
from vidaa.client import VidaaTV
from vidaa.topics import TOPIC_GET_STATE, TOPIC_STATE_RESPONSE, get_topic

_LOGGER = logging.getLogger(__name__)

# MQTT 3.1.1 CONNACK codes: bad user name or password / not authorized.
_REJECTED_CODES = (4, 5)

# How long to wait for an answer before asking for the state again.
_STATE_RETRY_SECONDS = 1.5


class _RobustVidaaTV(VidaaTV):
    """VidaaTV with a network thread that survives and honest answers."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.last_message: float | None = None
        self.rejected = False
        self._subscribed = threading.Event()
        self._state_received = threading.Event()
        super().__init__(*args, **kwargs)

    def connect(
        self,
        timeout: float = 10.0,
        auto_auth: bool = True,
        auto_refresh: bool = True,
        try_fallback: bool = True,
    ) -> bool:
        self.rejected = False
        self._subscribed.clear()
        # The refresh is done below, once the token topic is subscribed.
        if not super().connect(
            timeout=timeout,
            auto_auth=auto_auth,
            auto_refresh=False,
            try_fallback=try_fallback,
        ):
            return False
        self._subscribed.wait(5)
        if auto_refresh and self._pending_token_refresh:
            if self.refresh_token(timeout=timeout):
                self._client.username_pw_set(self._username, self._password)
        return self._connected

    def _on_connect(self, client: Any, userdata: Any, flags: Any, rc: Any) -> None:
        self.rejected = rc in _REJECTED_CODES
        super()._on_connect(client, userdata, flags, rc)
        if rc == 0:
            self._subscribed.set()

    def _on_message(self, client: Any, userdata: Any, msg: Any) -> None:
        self.last_message = time.monotonic()
        try:
            super()._on_message(client, userdata, msg)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Ignoring unexpected message on %s: %s", msg.topic, err)
        if not isinstance(self._state, dict):
            self._state = {}
        elif msg.topic == TOPIC_STATE_RESPONSE:
            self._state_received.set()

    def get_state(self, timeout: float = 5.0) -> dict | None:
        """Ask the TV for its state; None if it did not answer."""
        self._state_received.clear()
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            if not self._publish(get_topic(TOPIC_GET_STATE, self.client_id), ""):
                return None
            if self._state_received.wait(min(remaining, _STATE_RETRY_SECONDS)):
                return self._state
        return None


class VidaaClient(AsyncVidaaTV):
    """Async client built on the hardened sync client."""

    def _ensure_client(self) -> VidaaTV:
        if self._client is None:
            self._client = _RobustVidaaTV(**self._init_kwargs)
        return self._client

    @property
    def last_message(self) -> float | None:
        """time.monotonic() of the last message received from the TV."""
        return self._client.last_message if self._client else None

    @property
    def has_token(self) -> bool:
        """Whether the TV has issued (or storage holds) an access token."""
        return bool(self._client and self._client._access_token)

    @property
    def rejected(self) -> bool:
        """Whether the TV refused the credentials on the last attempt."""
        return self._client.rejected if self._client else False
