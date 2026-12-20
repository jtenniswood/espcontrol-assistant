"""Backfill graphs without putting HA credentials on a device."""
import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch
import weakref

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import SupportsResponse
import pytest
from test_panel_actions import add_panel, reset_mock_native_entries  # noqa: F401

from custom_components.espcontrol.sensor_history import DAY_MINUTES, REQUEST, RecentReadings, read_history, series

END = 1800000000
SENSOR = "sensor.test_power"


def point(age, value):
    return {"last_changed": datetime.fromtimestamp(END - age, UTC).isoformat(), "state": value}


@pytest.mark.parametrize(("hours", "step", "count"), [(1, 60, 60), (6, 300, 72), (24, 1200, 72)])
def test_series(hours, step, count):
    rows = [point(4 * step, "-1"), point(3 * step, "unavailable"),
            point(2 * step, "0"), point(step, "3.5")]
    cells = series(rows, END, hours, "3.5").split(",")
    assert len(cells) == count
    assert cells[:5] == ["3.5", "0", "", "-1", ""]
    assert series([point(3660, "1")], END, 1, "20") == ""
    assert series([point(3600, "nan")], END, 1, "0") == ""
    assert series([], END, hours, "20") == ""
    assert series([point(10, "2"), point(30, "5")], END, hours, "5") == ""


async def test_only_linked_requester_receives_samples(hass, reset_mock_native_entries, freezer):
    freezer.move_to(datetime.fromtimestamp(END - 180, UTC))
    await add_panel(hass, "aa:bb:cc:dd:ee:11", "test-panel")
    entry = hass.config_entries.async_loaded_entries("espcontrol")[0]
    native = entry.runtime_data.sources.device_id
    hass.states.async_set(SENSOR, "8")
    deliveries = []

    async def reply(call):
        deliveries.append(call.data)
        return {"accepted": True}

    hass.services.async_register("esphome", "test_panel_sensor_history", reply,
                                 supports_response=SupportsResponse.OPTIONAL)
    request = {"device_id": native, "sensor_id": SENSOR, "hours": "1"}
    with (patch("custom_components.espcontrol.sensor_history.read_history",
                return_value=[point(180, "8")]) as history,
          patch("custom_components.espcontrol.sensor_history.time", SimpleNamespace(time=lambda: END))):
        for changes in ({"device_id": "other"}, {"hours": "2"}, {"sensor_id": "light.office"},
                        {"sensor_id": "sensor.bad&stuff"}, {}):
            hass.bus.async_fire(REQUEST, {**request, **changes})
        await hass.async_block_till_done()
        history.assert_awaited_once_with(hass, SENSOR, 1, END)
    assert len(deliveries) == 1
    assert deliveries[0]["samples"].split(",")[:4] == ["8", "8", "8", ""]
    assert deliveries[0]["sample_time"] == str(END)


class HistoryStub(HomeAssistantView):
    """Serve a minimal History response through real HA authentication."""

    url = "/api/history/period/{start}"
    name = "api:test-history"

    async def get(self, request, start):
        assert request.query["filter_entity_id"] == SENSOR
        assert request.query["skip_initial_state"] == "1"
        assert datetime.fromisoformat(start).timestamp() == END - 3660
        assert request.query["no_attributes"] == "1"
        assert request.query["minimal_response"] == "1"
        return web.json_response([[{"entity_id": SENSOR, **point(120, "9")}]])


@pytest.mark.parametrize("real_http", [True])
async def test_signed_local_history(hass, hass_client_no_auth, real_http):
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "http", {})
    hass.http.register_view(HistoryStub)
    client = await hass_client_no_auth()
    assert (await client.get("/api/history/period/start")).status == 401
    hass.config.components.add("history")
    with patch.object(hass.config, "api", SimpleNamespace(port=client.server.port, use_ssl=False)):
        rows = await read_history(hass, SENSOR, 1, END)
    assert rows == [{"entity_id": SENSOR, **point(120, "9")}]


@pytest.mark.parametrize(("hours", "minutes"), [(1, 1), (6, 5), (24, 20)])
def test_combine_history_with_observed_minutes(hours, minutes):
    step = minutes * 60
    minute = END // 60
    rows = [point(6 * step, "8"), point(4 * step, "7")]
    recent = {minute: 99, minute - minutes: 0, minute - 2 * minutes: 5,
              minute - 5 * minutes: None}
    cells = series(rows, END, hours, "7", recent, END - 1).split(",")
    assert cells[:7] == ["0", "5", "", "7", "", "8", ""]
    # The current value still comes directly from ESPHome.
    assert "99" not in cells
    assert series([point(hours * 3600 + step, "7")], END, hours, "7", {}, END - 1) == ""
    assert series([{"bad": "response"}], END, hours, "2", recent).split(",")[:3] == ["0", "5", ""]


async def test_sampler_shared_bounded_and_expires(hass, reset_mock_native_entries):
    await add_panel(hass, "aa:bb:cc:dd:ee:11", "test-panel")
    entry = hass.config_entries.async_loaded_entries("espcontrol")[0]
    native = entry.runtime_data.sources.device_id
    cache = RecentReadings(hass)
    cache.watch(native, SENSOR, 24, END)
    cache.watch(native, SENSOR, 1, END)
    hass.states.async_set(SENSOR, "7")
    for i in range(DAY_MINUTES + 2):
        now = END + i * 60
        if i in (1, 2):
            hass.states.async_set(SENSOR, str(i))
        if i == DAY_MINUTES - 1:
            cache.watch(native, SENSOR, 1, now)
        cache.capture(datetime.fromtimestamp(now, UTC))
    assert len(cache.samples[SENSOR]) == DAY_MINUTES + 1
    daily = cache.snapshot(SENSOR, now, 24)
    assert len(daily) == 72
    assert daily[END // 60 + 1] == 1
    assert len(cache.snapshot(SENSOR, now, 1)) == 60
    cache.capture(datetime.fromtimestamp(END + 26 * 3600, UTC))
    assert not cache.samples
    assert not cache.expires


async def test_sampling_gaps_and_clock_changes(hass, reset_mock_native_entries):
    await add_panel(hass, "aa:bb:cc:dd:ee:11", "test-panel")
    native = hass.config_entries.async_loaded_entries("espcontrol")[0].runtime_data.sources.device_id
    cache = RecentReadings(hass)
    cache.watch(native, SENSOR, 24, END)

    def capture(offset, value):
        hass.states.async_set(SENSOR, value)
        cache.capture(datetime.fromtimestamp(END + offset * 60, UTC))

    capture(0, "1.23456789")
    capture(2, "unavailable")
    capture(3, "4")
    capture(3, "0")
    minute = END // 60
    # A missed tick can use History. An observed outage must stay blank.
    recent = cache.snapshot(SENSOR, END + 245, 1)
    assert recent == {minute: 1.23456789, minute + 2: None, minute + 3: 0}
    rows = [point(-60, "7"), point(-120, "6")]
    assert series(rows, END + 245, 1, "4", recent).split(",")[:4] == ["0", "", "7", "1.2345679"]
    capture(2, "8")
    assert cache.snapshot(SENSOR, END + 240, 1) == {minute: 1.23456789, minute + 2: 8}
    later = END + 2 * DAY_MINUTES * 60
    cache.watch(native, SENSOR, 1, later)
    capture(2 * DAY_MINUTES, "9")
    assert len(cache.samples[SENSOR]) == 1
    cache.capture(datetime.fromtimestamp(later + 3600, UTC))


async def test_complete_local_chart_skips_history(hass, reset_mock_native_entries, freezer):
    freezer.move_to(datetime.fromtimestamp(END - 7201, UTC))
    await add_panel(hass, "aa:bb:cc:dd:ee:11", "test-panel")
    native = hass.config_entries.async_loaded_entries("espcontrol")[0].runtime_data.sources.device_id
    request = {"device_id": native, "sensor_id": SENSOR, "hours": "1"}
    deliveries = []

    async def reply(call):
        deliveries.append(call.data["samples"])
        return {"accepted": True}

    hass.services.async_register("esphome", "test_panel_sensor_history", reply,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.states.async_set(SENSOR, "3")
    clock = SimpleNamespace(time=lambda: END - 3600)
    module = "custom_components.espcontrol.sensor_history"
    with (patch(f"{module}.read_history") as history,
          patch(f"{module}.time", clock),
          patch(f"{module}.async_track_utc_time_change") as schedule):
        hass.bus.async_fire(REQUEST, request)
        await hass.async_block_till_done()
        capture = schedule.call_args.args[1]
        for age in range(3600, 0, -60):
            capture(datetime.fromtimestamp(END - age, UTC))
        freezer.move_to(datetime.fromtimestamp(END, UTC))
        hass.states.async_set(SENSOR, "5")
        clock.time = lambda: END
        hass.bus.async_fire(REQUEST, request)
        await hass.async_block_till_done()
        history.assert_not_awaited()
    assert deliveries == [",".join(["3"] * 60)] * 2


async def test_history_rows_released_before_slow_replies(hass, reset_mock_native_entries, freezer):
    freezer.move_to(datetime.fromtimestamp(END, UTC))
    await add_panel(hass, "aa:bb:cc:dd:ee:11", "test-panel")
    native = hass.config_entries.async_loaded_entries("espcontrol")[0].runtime_data.sources.device_id
    waiting = asyncio.Event()
    resume = asyncio.Event()
    rows_seen = []
    deliveries = []

    class Rows(list):
        """Weak-referenceable History response."""

    async def history(hass, sensor, hours, end):
        rows = Rows([point(60, "8")])
        rows_seen.append(weakref.ref(rows))
        return rows

    async def reply(call):
        deliveries.append(call.data["sensor_id"])
        if len(deliveries) == 3:
            waiting.set()
        await resume.wait()
        return {"accepted": True}

    hass.services.async_register("esphome", "test_panel_sensor_history", reply,
                                 supports_response=SupportsResponse.OPTIONAL)
    module = "custom_components.espcontrol.sensor_history"
    with (patch(f"{module}.read_history", history),
          patch(f"{module}.time", SimpleNamespace(time=lambda: END)),
          patch(f"{module}.async_track_utc_time_change")):
        try:
            for i in range(3):
                sensor = f"{SENSOR}_{i}"
                hass.states.async_set(sensor, "7")
                hass.bus.async_fire(REQUEST, {"device_id": native, "sensor_id": sensor, "hours": "1"})
            await asyncio.wait_for(waiting.wait(), timeout=5)
            assert len(rows_seen) == 3
            assert all(ref() is None for ref in rows_seen)
        finally:
            resume.set()
            await hass.async_block_till_done()


async def test_reconnect_during_history_outage(hass, reset_mock_native_entries, freezer):
    freezer.move_to(datetime.fromtimestamp(END - 300, UTC))
    await add_panel(hass, "aa:bb:cc:dd:ee:11", "test-panel")
    entry = hass.config_entries.async_loaded_entries("espcontrol")[0]
    native = entry.runtime_data.sources.device_id
    request = {"device_id": native, "sensor_id": SENSOR, "hours": "1"}
    deliveries = []

    async def reply(call):
        deliveries.append(call.data)
        return {"accepted": True}

    hass.services.async_register("esphome", "test_panel_sensor_history", reply,
                                 supports_response=SupportsResponse.OPTIONAL)
    clock = SimpleNamespace(time=lambda: END - 300)
    module = "custom_components.espcontrol.sensor_history"
    with (patch(f"{module}.read_history", side_effect=[[], TimeoutError()]),
          patch(f"{module}.time", clock),
          patch(f"{module}.async_track_utc_time_change") as schedule):
        hass.states.async_set(SENSOR, "6")
        hass.bus.async_fire(REQUEST, request)
        await hass.async_block_till_done()
        assert deliveries == []
        capture = schedule.call_args.args[1]
        for age, value in [(240, "6"), (180, "unavailable"), (60, "0")]:
            hass.states.async_set(SENSOR, value)
            capture(datetime.fromtimestamp(END - age, UTC))
        freezer.tick(300)
        clock.time = lambda: END
        hass.states.async_set(SENSOR, "22")
        hass.bus.async_fire(REQUEST, request)
        await hass.async_block_till_done()
        schedule.assert_called_once()
    assert len(deliveries) == 1
    assert deliveries[0]["samples"].split(",")[:5] == ["0", "", "", "6", ""]


def test_only_backfill_confirmed_steady_period():
    cells = series([], END, 1, "51", {}, END - 145).split(",")
    assert cells[:4] == ["51", "51", "", ""]
    assert series([], END, 1, "unavailable", {}, END - 145) == ""
    assert series([], END, 1, "51", {}, END - 59) == ""


@pytest.mark.parametrize(("hours", "step"), [(1, 60), (6, 300), (24, 1200)])
def test_history_resumes_without_repeating_old_value(hours, step):
    rows = [point(48 * step + 5, "402"), point(48 * step + 1, "400"),
            point(3 * step + 3, "2100"), point(2 * step + 1, "2300"),
            point(2 * step, "unavailable"), point(1, "400")]
    recent = {END // 60 - 8 * step // 60: 1720.0}
    samples = series(rows, END, hours, "400", recent, END - 1).split(",")
    assert {i: s for i, s in enumerate(samples, 1) if s} == {
        3: "2100", 8: "1720", 48: "400",
    }


def test_oldest_bucket_uses_only_its_own_observations():
    rows = [point(3660, "300"), point(3659, "301"), point(3600, "302")]
    cells = series(rows, END, 1, "3", {}, END - 4).split(",")
    assert cells[-1] == "302"
    assert not any(cells[:-1])
