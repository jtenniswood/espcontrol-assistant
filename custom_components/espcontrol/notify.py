"""Expose notification-capable EspControl panels as Home Assistant targets."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from homeassistant.components.notify import NotifyEntity, NotifyEntityFeature
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.const import EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_DEVICE_ID, DOMAIN
from .device import ESPHOME_DOMAIN
from .panel_actions import resolve_native_panel

if TYPE_CHECKING:
    from . import EspControlConfigEntry

_NOTIFICATION_SUFFIX = "_send_quiet_notification"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EspControlConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add a target when the matching ESPHome panel registers its action."""
    tracker = entry.runtime_data.sources
    if tracker.mac is None:
        return

    display_id = entry.data[CONF_DEVICE_ID]
    devices = dr.async_get(hass).async_get_devices(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, display_id)}
    )
    if not devices:
        return
    device_id = devices[0].id
    target: EspControlNotify | None = None

    @callback
    def action() -> str:
        _, prefix = resolve_native_panel(hass, device_id)
        service = f"{prefix}{_NOTIFICATION_SUFFIX}"
        if not hass.services.has_service(ESPHOME_DOMAIN, service):
            raise HomeAssistantError("The display is unavailable for notifications")
        return service

    @callback
    def refresh(_event: Event | None = None) -> None:
        nonlocal target
        try:
            action()
        except HomeAssistantError:
            if target is not None:
                target.async_set_available(False)
            return
        if target is None:
            target = EspControlNotify(display_id, action)
            async_add_entities([target])
        else:
            target.async_set_available(True)

    @callback
    def entry_changed(_change: ConfigEntryChange, changed: ConfigEntry) -> None:
        if changed is entry or changed.domain == ESPHOME_DOMAIN:
            refresh()

    @callback
    def is_notification_action(data: dict[str, str]) -> bool:
        return data["domain"] == ESPHOME_DOMAIN and data["service"].endswith(
            _NOTIFICATION_SUFFIX
        )

    for event_type in (EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED):
        entry.async_on_unload(
            hass.bus.async_listen(event_type, refresh, event_filter=is_notification_action)
        )
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, entry_changed)
    )
    entry.async_on_unload(tracker.async_subscribe(refresh))


class EspControlNotify(NotifyEntity):
    """Deliver a text notification through the panel's registered ESPHome action."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = NotifyEntityFeature.TITLE

    def __init__(self, device_id: str, resolve_action: Callable[[], str]) -> None:
        self._attr_unique_id = f"{device_id}_notifications"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})
        self._resolve_action = resolve_action
        self._added = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._added = True

    async def async_will_remove_from_hass(self) -> None:
        self._added = False
        await super().async_will_remove_from_hass()

    @callback
    def async_set_available(self, available: bool) -> None:
        """Publish only availability changes."""
        if self._attr_available == available:
            return
        self._attr_available = available
        if self._added:
            self.async_write_ha_state()

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        title = title or ""
        if (
            not message.strip(" \t\r\n\f\v")
            or len(message.encode()) > 384
            or len(title.encode()) > 96
        ):
            raise HomeAssistantError(
                "Enter a message up to 384 UTF-8 bytes and an optional title up to 96 bytes"
            )
        await self.hass.services.async_call(
            ESPHOME_DOMAIN,
            self._resolve_action(),
            {"message": message, "title": title},
            blocking=True,
            context=self._context,
        )
