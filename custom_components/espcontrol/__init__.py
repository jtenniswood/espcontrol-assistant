"""Home Assistant companion to ESPHome displays."""

from functools import partial
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .bindings import async_register_binding_check
from .catalog_check import async_register_catalog_check
from .const import CONF_DAILY_BACKUPS, CONF_DEVICE_ID, CONF_HOST, CONF_WEB_PORT, DOMAIN, MIRROR_PLATFORMS
from .device import mac_from_entry, webserver_url
from .inventory import async_register_inventory_actions
from .legacy import LegacyCatalogAdapter
from .migrations import async_migrate_entry  # noqa: F401 -- HA lifecycle entry point
from .panel_actions import async_register_panel_actions
from .reminders import async_register_reminders
from .retained_reminders import REMINDER_CLEANUP, REMINDER_DISPATCH, RetainedReminderQueue, reminder_store
from .runtime import EspControlRuntime, async_delete_native_link_issue
from .sensor_history import async_register_history
from .services import async_register_catalog_action

type EspControlConfigEntry = ConfigEntry[EspControlRuntime]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = (*MIRROR_PLATFORMS, "notify")


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the native action and the contained legacy compatibility API."""
    legacy = LegacyCatalogAdapter(hass)
    hass.data[DOMAIN] = legacy
    legacy.async_setup()
    async_register_catalog_action(hass, async_register_catalog_check(hass))
    async_register_panel_actions(hass)
    async_register_history(hass)
    async_register_reminders(hass)
    async_register_inventory_actions(hass)
    async_register_binding_check(hass)
    return True


async def _async_update_entry(
    hass: HomeAssistant, entry: EspControlConfigEntry
) -> None:
    """Apply discovery and options changes to the runtime and EspControl Visit link."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: EspControlConfigEntry) -> bool:
    host = entry.options.get(CONF_HOST, entry.data[CONF_HOST])
    web_port = entry.options.get(CONF_WEB_PORT, entry.data.get(CONF_WEB_PORT, 80))
    mac = mac_from_entry(entry)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.data[CONF_DEVICE_ID])},
        configuration_url=webserver_url(host, web_port),
        name=entry.title,
        manufacturer="EspControl",
        model=entry.data.get("model"),
        connections={(dr.CONNECTION_NETWORK_MAC, mac)} if mac else set(),
    )
    entry.runtime_data = runtime = EspControlRuntime(hass, entry, host, web_port)
    entry.async_on_unload(runtime.async_stop)
    runtime.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if entry.options.get(CONF_DAILY_BACKUPS):
        runtime.backup.async_schedule_daily()
    runtime.retained_reminders = RetainedReminderQueue(hass, entry, hass.data[REMINDER_DISPATCH])
    await runtime.retained_reminders.async_start()
    entry.async_on_unload(partial(hass.data[REMINDER_CLEANUP], entry.entry_id))
    entry.async_on_unload(entry.add_update_listener(_async_update_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: EspControlConfigEntry) -> bool:
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].async_revoke(entry.data[CONF_DEVICE_ID])
        return True
    return False


async def async_remove_entry(hass: HomeAssistant, entry: EspControlConfigEntry) -> None:
    await reminder_store(hass, entry).async_remove()
    async_delete_native_link_issue(hass, entry.entry_id)
    if legacy := hass.data.get(DOMAIN):
        legacy.async_revoke(entry.data[CONF_DEVICE_ID])
