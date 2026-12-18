"""Exercise notifications through Home Assistant's registered ESPHome actions."""

from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Context, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_report_event
from test_mirror import MAC, add_native
from tests.ha_helpers import MockConfigEntry

from custom_components.espcontrol.const import DOMAIN


@pytest.fixture(autouse=True)
def native_entries(hass):
    """Release simulated ESPHome entries before HA tries to unload real hardware."""
    yield
    for entry in hass.config_entries.async_entries("esphome"):
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


def add_panel(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Kitchen",
        unique_id=MAC,
        data={"device_id": MAC, "host": "192.0.2.10"},
    )
    entry.add_to_hass(hass)
    return entry


class NativePanel:
    """Model the ESPHome config entry and its public actions."""

    def __init__(self, hass, mac=MAC, *, name="native-panel"):
        self.hass = hass
        self.entry, self.device = add_native(hass, mac)
        hass.config_entries.async_update_entry(self.entry, data={"device_name": name})
        self.entry.mock_state(hass, ConfigEntryState.LOADED)
        self.action = f"{name.replace('-', '_')}_send_quiet_notification"
        self.handler = AsyncMock()

    def advertise(self):
        self.hass.services.async_register("esphome", self.action, self.handler)

    def remove(self):
        self.hass.services.async_remove("esphome", self.action)


async def send(hass, entity_id, message, *, context=None, **kwargs):
    await hass.services.async_call(
        "notify",
        "send_message",
        {"entity_id": entity_id, "message": message, **kwargs},
        blocking=True,
        context=context,
    )


async def test_device_target_sends_title_and_respects_panel_defaults(hass):
    native = NativePanel(hass)
    native.advertise()
    foreign = NativePanel(hass, "11:22:33:44:55:66", name="hall-panel")
    foreign.advertise()
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    target = er.async_get(hass).async_get("notify.kitchen")
    assert target.config_entry_id == entry.entry_id
    assert (DOMAIN, MAC) in dr.async_get(hass).async_get(target.device_id).identifiers
    assert hass.states.get(target.entity_id).attributes["supported_features"] == 1

    context = Context()
    await send(hass, target.entity_id, "Dinner is ready", title="Kitchen timer", context=context)
    native.handler.assert_awaited_once()
    call = native.handler.await_args.args[0]
    assert call.service == native.action
    assert call.data == {"message": "Dinner is ready", "title": "Kitchen timer"}
    assert call.context is context
    first_notification = hass.states.get(target.entity_id).state
    native.handler.reset_mock()
    await send(hass, target.entity_id, "No title")
    native.handler.assert_awaited_once()
    assert native.handler.await_args.args[0].data == {"message": "No title", "title": ""}
    assert hass.states.get(target.entity_id).state >= first_notification
    foreign.handler.assert_not_awaited()

    native.handler.reset_mock()
    for invalid in ("  ", "洗" * 129):
        with pytest.raises(HomeAssistantError, match="up to 384 UTF-8 bytes"):
            await send(hass, target.entity_id, invalid)
    with pytest.raises(HomeAssistantError, match="up to 96 bytes"):
        await send(hass, target.entity_id, "Laundry", title="a" * 97)
    native.handler.assert_not_awaited()

    native.handler.side_effect = HomeAssistantError("The ESPHome action failed")
    last_notification = hass.states.get(target.entity_id).state
    with pytest.raises(HomeAssistantError, match="The ESPHome action failed"):
        await send(hass, target.entity_id, "This send failed")
    assert hass.states.get(target.entity_id).state == last_notification


async def test_target_tracks_late_action_and_reload_without_duplicate(hass):
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert registry.async_get("notify.kitchen") is None

    native = NativePanel(hass)
    hass.services.async_register("esphome", "native_panel_send_notification", AsyncMock())
    await hass.async_block_till_done()
    assert registry.async_get("notify.kitchen") is None

    native.advertise()
    await hass.async_block_till_done()
    target = registry.async_get("notify.kitchen")
    assert target is not None

    native.remove()
    await hass.async_block_till_done()
    assert hass.states.get(target.entity_id).state == STATE_UNAVAILABLE
    await send(hass, target.entity_id, "Offline")
    native.handler.assert_not_awaited()

    native.advertise()
    await hass.async_block_till_done()
    assert hass.states.get(target.entity_id).state != STATE_UNAVAILABLE
    await send(hass, target.entity_id, "Back online")
    native.handler.assert_awaited_once()
    assert native.handler.await_args.args[0].data == {"message": "Back online", "title": ""}

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass.states.get(target.entity_id).state == STATE_UNAVAILABLE
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(target.entity_id).id == target.id
    assert hass.states.get(target.entity_id).state != STATE_UNAVAILABLE


async def test_native_reload_without_service_events_updates_availability(hass):
    native = NativePanel(hass)
    native.advertise()
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    target = er.async_get(hass).async_get("notify.kitchen")

    native.entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
    await hass.async_block_till_done()
    assert hass.states.get(target.entity_id).state == STATE_UNAVAILABLE
    await send(hass, target.entity_id, "During unload")
    native.handler.assert_not_awaited()
    native.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    native.entry.mock_state(hass, ConfigEntryState.LOADED)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(target.entity_id).id == target.id
    assert hass.states.get(target.entity_id).state != STATE_UNAVAILABLE
    await send(hass, target.entity_id, "After reload")
    native.handler.assert_awaited_once()

    assert await hass.config_entries.async_unload(entry.entry_id)
    native.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    native.entry.mock_state(hass, ConfigEntryState.LOADED)
    await hass.async_block_till_done()
    assert hass.states.get(target.entity_id).state == STATE_UNAVAILABLE


async def test_unrelated_action_updates_do_not_republish_target(hass):
    native = NativePanel(hass)
    native.advertise()
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reports = []

    @callback
    def record_report(event):
        reports.append(event)

    unsubscribe = async_track_state_report_event(hass, "notify.kitchen", record_report)
    try:
        other = NativePanel(hass, "11:22:33:44:55:66", name="hall-panel")
        other.advertise()
        await hass.async_block_till_done()
        other.remove()
        await hass.async_block_till_done()
        assert not reports
    finally:
        unsubscribe()


async def test_normalized_duplicate_node_name_blocks_private_notification(hass):
    native = NativePanel(hass)
    native.advertise()
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("notify.kitchen").state != STATE_UNAVAILABLE

    # The other entry resolves to the same public action name before it advertises it.
    foreign = NativePanel(hass, "11:22:33:44:55:66", name="native_panel")
    await hass.async_block_till_done()
    assert hass.states.get("notify.kitchen").state == STATE_UNAVAILABLE
    await send(hass, "notify.kitchen", "Private message")
    native.handler.assert_not_awaited()
    foreign.handler.assert_not_awaited()
    foreign.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    await hass.async_block_till_done()
    assert hass.states.get("notify.kitchen").state != STATE_UNAVAILABLE


async def test_native_device_removal_and_rediscovery(hass):
    original = NativePanel(hass)
    original.advertise()
    entry = add_panel(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    target = er.async_get(hass).async_get("notify.kitchen")

    dr.async_get(hass).async_remove_device(original.device.id)
    await hass.async_block_till_done()
    assert hass.states.get(target.entity_id).state == STATE_UNAVAILABLE

    replacement = NativePanel(hass, name="replacement")
    replacement.advertise()
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(target.entity_id).id == target.id
    await send(hass, target.entity_id, "New connection")
    replacement.handler.assert_awaited_once()
    original.handler.assert_not_awaited()
