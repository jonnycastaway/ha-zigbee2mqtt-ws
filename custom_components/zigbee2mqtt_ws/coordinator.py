"""Coordinator for Zigbee2MQTT WebSocket integration."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import DOMAIN, OPTIMISTIC_GRACE
from .websocket_client import Z2MWebSocketClient

_LOGGER = logging.getLogger(__name__)

SIGNAL_DEVICE_STATE_UPDATED = f"{DOMAIN}_device_state"
SIGNAL_DEVICE_AVAILABILITY = f"{DOMAIN}_availability"
SIGNAL_DEVICES_UPDATED = f"{DOMAIN}_devices"
SIGNAL_CONNECTION_STATE = f"{DOMAIN}_connection"

# Connection watchdog. The client reconnects every 5 s, so short hiccups must
# stay invisible. To tell a quiet night (no Zigbee traffic) apart from a dead
# link, a "health_check" request is sent to Zigbee2MQTT whenever the WebSocket
# has been silent for a while - the answer counts as traffic.
WATCHDOG_INTERVAL = 30
WATCHDOG_QUIET_AFTER = 60
WATCHDOG_STALE_AFTER = 150

NOTIFICATION_ID = f"{DOMAIN}_disconnected"


class Z2MCoordinator:
    """Manages connection to Z2M and dispatches updates to entities.

    Flow:
      1. async_start() registers the message listener and queues the connect task.
      2. __init__.py calls async_forward_entry_setups() → platforms register their
         SIGNAL_DEVICES_UPDATED listeners via async_dispatcher_connect().
      3. Once the WS connects, Z2M pushes bridge/devices; _handle_devices() fires
         the dispatcher so all platform listeners are already subscribed.
      4. If bridge/devices arrived before platforms finished loading (unlikely but
         possible), platforms call coordinator.devices in their setup and get the
         cached list directly.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: Z2MWebSocketClient,
        entry: ConfigEntry,
    ) -> None:
        self.hass = hass
        self.client = client
        self.entry = entry

        self.device_states: dict[str, dict[str, Any]] = {}
        # friendly_name -> (monotonic send time, expected state) of the last command
        self.pending_commands: dict[str, tuple[float, str]] = {}
        self.device_availability: dict[str, str] = {}
        self.devices: list[dict[str, Any]] = []
        self.device_map: dict[str, dict[str, Any]] = {}

        # True while the WebSocket delivers messages (see _watchdog_loop)
        self.connection_ok: bool = False
        # Whether the "disconnected" notification is currently shown
        self._notified_ok: bool = True

        self._connect_task: asyncio.Task | None = None
        self._watchdog_task: asyncio.Task | None = None

    async def async_start(self) -> None:
        """Register listener and kick off the WebSocket connection task."""
        self.client.add_listener(self._on_message)
        # Schedule the long-running connect loop as a background task.
        # Do NOT use eager_start – it was removed in HA 2025.x.
        self._connect_task = self.hass.async_create_background_task(
            self.client.connect(),
            name=f"z2m_ws_{self.entry.entry_id}",
        )
        self._watchdog_task = self.hass.async_create_background_task(
            self._watchdog_loop(),
            name=f"z2m_ws_watchdog_{self.entry.entry_id}",
        )

    async def async_stop(self) -> None:
        """Stop the connection and cancel the background tasks."""
        for task in (self._watchdog_task, self._connect_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await self.client.disconnect()

    # ── Connection watchdog ───────────────────────────────────────────────────

    async def _watchdog_loop(self) -> None:
        """Report a dead or silent WebSocket.

        Entity availability is intentionally left alone: Zigbee2MQTT already
        publishes per-device availability, and flipping every entity to
        unavailable on a transport hiccup has real side effects (e.g. alarm
        panels that treat unavailable sensors as triggered).
        """
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            age = self.client.last_message_age

            if self.client.connected and WATCHDOG_QUIET_AFTER <= (age or 0):
                # Quiet link (no Zigbee traffic): ask the bridge for a sign of
                # life so a hung connection cannot look healthy.
                await self.client.bridge_request("health_check", "")

            self._set_connection_state(
                self.client.connected
                and (age is None or age <= WATCHDOG_STALE_AFTER)
            )

    @callback
    def _set_connection_state(self, ok: bool) -> None:
        """Update the connection flag, the diagnostic entity and the notification."""
        if ok != self.connection_ok:
            self.connection_ok = ok
            if ok:
                _LOGGER.info("Z2M: connection to %s restored", self.entry.title)
            else:
                _LOGGER.warning(
                    "Z2M: no data from %s for more than %ds (connected=%s, queued=%d)",
                    self.entry.title,
                    WATCHDOG_STALE_AFTER,
                    self.client.connected,
                    self.client.queued_commands,
                )
            async_dispatcher_send(self.hass, SIGNAL_CONNECTION_STATE, ok)

        if ok == self._notified_ok:
            return
        self._notified_ok = ok
        self.hass.async_create_task(self._update_notification(ok))

    async def _update_notification(self, ok: bool) -> None:
        """Show or clear the persistent notification for a dead connection.

        ``async_create``/``async_dismiss`` are callbacks on current Home
        Assistant and coroutines on older versions - handle both.
        """
        if ok:
            result = persistent_notification.async_dismiss(self.hass, NOTIFICATION_ID)
        else:
            result = persistent_notification.async_create(
                self.hass,
                (
                    f"No data from **{self.entry.title}** for more than "
                    f"{WATCHDOG_STALE_AFTER} seconds.\n\n"
                    "Entities keep their last known state. Check that Zigbee2MQTT "
                    "is running and that its WebSocket port is reachable.\n\n"
                    "Commands issued while the connection was down are replayed "
                    "for up to 30 seconds."
                ),
                title="Zigbee2MQTT WebSocket disconnected",
                notification_id=NOTIFICATION_ID,
            )
        if asyncio.iscoroutine(result):
            await result

    @callback
    def _on_message(self, topic: str, payload: Any) -> None:
        """Dispatch incoming Z2M WebSocket messages (runs in the event loop)."""
        # Topics come WITHOUT base_topic prefix from Z2M WebSocket API
        # Examples: "bridge/devices", "bridge/state", "bridge/info", "friendly_name/availability"
        
        _LOGGER.debug("Z2M raw topic: %s, payload type: %s", topic, type(payload).__name__)

        if topic == "bridge/devices":
            self._handle_devices(payload)

        elif topic == "bridge/state":
            self._handle_bridge_state(payload)

        elif topic == "bridge/info":
            _LOGGER.info("Z2M bridge info: version=%s", payload.get("version", "unknown"))

        elif topic.endswith("/availability"):
            # friendly_name/availability
            friendly_name = topic[: -len("/availability")]
            self._handle_availability(friendly_name, payload)

        elif not topic.startswith("bridge/"):
            # Device state: "friendly_name" (not prefixed!)
            friendly_name = topic
            # Ignore sub-topics like .../set, .../get
            if "/" not in friendly_name or all(
                not friendly_name.endswith(s) for s in ("/set", "/get")
            ):
                self._handle_device_state(friendly_name, payload)

    def _handle_devices(self, devices: Any) -> None:
        """Process bridge/devices – build device registry + dispatch to platforms."""
        # Z2M sends the payload already parsed as a list when coming via WS.
        # Guard against unexpected formats.
        if not isinstance(devices, list):
            _LOGGER.warning("Z2M bridge/devices: expected list, got %s – ignoring", type(devices))
            return

        self.devices = devices
        self.device_map = {}

        dev_reg = dr.async_get(self.hass)

        for device in devices:
            ieee = device.get("ieee_address")
            friendly_name = device.get("friendly_name")
            if not ieee or not friendly_name:
                continue

            self.device_map[friendly_name] = device

            definition = device.get("definition") or {}
            dev_reg.async_get_or_create(
                config_entry_id=self.entry.entry_id,
                identifiers={(DOMAIN, ieee)},
                name=friendly_name,
                model=definition.get("model"),
                manufacturer=definition.get("vendor"),
            )

        _LOGGER.info("Z2M: received %d device(s) from bridge", len(devices))
        _LOGGER.debug("Z2M devices payload sample: %s", str(devices[0])[:500] if devices else "empty")
        # bridge/devices is pushed on every (re)connect - the link is alive.
        self._set_connection_state(True)
        async_dispatcher_send(self.hass, SIGNAL_DEVICES_UPDATED, devices)

    def _handle_bridge_state(self, payload: Any) -> None:
        if isinstance(payload, dict):
            state = payload.get("state", "")
        else:
            state = str(payload)
        _LOGGER.info("Z2M bridge state: %s", state)
        if state == "online":
            self._set_connection_state(True)

    def _handle_availability(self, friendly_name: str, payload: Any) -> None:
        if isinstance(payload, dict):
            state = payload.get("state", "offline")
        else:
            state = str(payload)
        self.device_availability[friendly_name] = state
        async_dispatcher_send(
            self.hass,
            f"{SIGNAL_DEVICE_AVAILABILITY}_{friendly_name}",
            state,
        )

    def _handle_device_state(self, friendly_name: str, payload: Any) -> None:
        """Merge an incoming device state payload and notify the entities.

        Every message Z2M sends is authoritative - with one exception: a ``state``
        that contradicts the command we sent a moment ago is an echo, not a device
        report (see :meth:`_filter_optimistic_echo`). Older versions tried to filter
        echoes more broadly, but that filter only looked at the ``state`` key. HA
        always sends ``{"state": "ON"}`` together with a brightness/color change, so
        the confirmation from Z2M looked like an "old" state and the dispatch was
        dropped - the entity then kept the previous brightness until the next
        reconnect. Never drop a dispatch: merge, and only skip the write when nothing
        actually changed.
        """
        if not isinstance(payload, dict):
            return

        payload = self._filter_optimistic_echo(friendly_name, payload)

        if not payload:
            return

        current = self.device_states.setdefault(friendly_name, {})

        if current and all(current.get(key) == value for key, value in payload.items()):
            return  # duplicate message - nothing to do

        current.update(payload)

        async_dispatcher_send(
            self.hass,
            f"{SIGNAL_DEVICE_STATE_UPDATED}_{friendly_name}",
            current,
        )

    def register_command(self, friendly_name: str, optimistic: dict[str, Any]) -> None:
        """Remember the ``state`` we just sent to a device.

        See :meth:`_filter_optimistic_echo` for why this is needed.
        """
        state = optimistic.get("state")
        if state is None:
            return
        self.pending_commands[friendly_name] = (time.monotonic(), str(state).upper())

    def _filter_optimistic_echo(self, friendly_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Drop a ``state`` that contradicts the command we just sent.

        Zigbee2MQTT publishes an optimistic state right after every ``/set`` and,
        with ``cache_state: true``, that message carries the *whole* cached state -
        including ``state: ON`` even when the command only changed a colour. A slow
        round trip can also deliver the echo of an older command after a newer one
        has already left. Both arrive within ``OPTIMISTIC_GRACE`` and must not undo
        what the user just did (otherwise a light that was switched off flips back
        on, and automations react to that phantom "on").

        Everything else in the payload (brightness, colour, ...) is kept, and once
        the grace window is over every message is accepted again - a device that
        really did not switch is corrected by its next report.
        """
        pending = self.pending_commands.get(friendly_name)
        if pending is None:
            return payload

        sent_at, expected_state = pending
        if time.monotonic() - sent_at > OPTIMISTIC_GRACE:
            self.pending_commands.pop(friendly_name, None)
            return payload

        if "state" not in payload:
            return payload

        if str(payload["state"]).upper() == expected_state:
            # The device confirmed the command - protection no longer needed.
            self.pending_commands.pop(friendly_name, None)
            return payload

        # Contradicting state inside the grace window: keep the rest of the message.
        return {key: value for key, value in payload.items() if key != "state"}

    # ── Accessors used by entity classes ──────────────────────────────────────

    def get_device_state(self, friendly_name: str) -> dict[str, Any]:
        return self.device_states.get(friendly_name, {})

    def get_device_availability(self, friendly_name: str) -> str:
        return self.device_availability.get(friendly_name, "online")

    def get_device_definition(self, friendly_name: str) -> dict | None:
        return self.device_map.get(friendly_name, {}).get("definition")
