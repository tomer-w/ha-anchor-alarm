"""Home Assistant integration tests for the main anchor_alarm domain."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import itertools
import logging
import re

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.anchor_alarm import const as c
from custom_components.anchor_alarm.geometry import destination

from .conftest import LAT, LON, TRACKER, FakeClock, set_fix, setup_boat

_NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
_LAT_KEY = re.compile(r"(?:^|_)lat(?:itude)?(?:$|_)", re.IGNORECASE)
_LON_KEY = re.compile(r"(?:^|_)(?:lon|lng|longitude)(?:$|_)", re.IGNORECASE)


def _close(a: float, b: float) -> bool:
    return abs(a - b) < 1e-7


def _scalars(value) -> list[float]:
    """Numbers in a scalar value, including numbers written inside a string."""
    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [float(value)]
    if isinstance(value, str):
        return [float(m) for m in _NUMBER.findall(value)]
    return []


def _adjacent(numbers: list[float], lat: float, lon: float) -> bool:
    return any(_close(a, lat) and _close(b, lon) for a, b in itertools.pairwise(numbers))


def _position_leaks(data, lat: float, lon: float) -> list[str]:
    """Places where ``(lat, lon)`` appears together as a position, with a path for the message."""
    found: list[str] = []

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            lat_hit = any(
                isinstance(k, str) and _LAT_KEY.search(k) and any(_close(n, lat) for n in _scalars(v))
                for k, v in node.items()
            )
            lon_hit = any(
                isinstance(k, str) and _LON_KEY.search(k) and any(_close(n, lon) for n in _scalars(v))
                for k, v in node.items()
            )
            if lat_hit and lon_hit:
                found.append(path or "<root>")
            for k, v in node.items():
                walk(v, f"{path}.{k}")
        elif isinstance(node, (list, tuple)):
            if _adjacent([n for item in node for n in _scalars(item)], lat, lon):
                found.append(path or "<root>")
            for i, item in enumerate(node):
                walk(item, f"{path}[{i}]")
        elif isinstance(node, str) and _adjacent(_scalars(node), lat, lon):
            found.append(path or "<root>")

    walk(data, "")
    return found


def _all_numbers(data) -> list[float]:
    if isinstance(data, dict):
        return [n for k, v in data.items() for n in _all_numbers(k) + _all_numbers(v)]
    if isinstance(data, (list, tuple, set)):
        return [n for item in data for n in _all_numbers(item)]
    return _scalars(data)


def assert_no_position(data, *positions: tuple[float, float]) -> None:
    """Fail if a position leaks into ``data``.

    A latitude and longitude count as a position only when they belong together: lat/lon-named
    fields of the same dict, adjacent items of a list, or adjacent numbers in one string. Unrelated
    numbers elsewhere (a 36.0 m distance, a -5.0 degree angle) don't count. A coordinate with
    distinctive decimals is a leak wherever it appears, even on its own.
    """
    numbers = _all_numbers(data)
    for lat, lon in positions:
        assert not _position_leaks(data, lat, lon), ((lat, lon), _position_leaks(data, lat, lon))
        for value in (lat, lon):
            if abs(value - round(value, 2)) > 1e-6:
                assert not any(_close(n, value) for n in numbers), value


def eid(hass: HomeAssistant, platform: str, key: str, entry) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, c.DOMAIN, f"{entry.entry_id}:{key}")
    assert entity_id, key
    return entity_id


async def press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)


async def move(hass: HomeAssistant, clock: FakeClock, bearing: float, dist: float, dt: float = 1.0) -> None:
    clock.tick(dt)
    lat, lon = destination(LAT, LON, bearing, dist)
    set_fix(hass, lat, lon)
    await hass.async_block_till_done()


async def anchor(hass: HomeAssistant, clock: FakeClock, entry) -> None:
    await press(hass, eid(hass, "button", "drop_anchor", entry))
    await move(hass, clock, 270, 30)
    await press(hass, eid(hass, "button", "anchor_set", entry))
    await move(hass, clock, 270, 20)
    await hass.async_block_till_done()


async def test_setup_creates_entities(hass: HomeAssistant, clock: FakeClock) -> None:
    entry = await setup_boat(hass)
    state = hass.states.get(eid(hass, "sensor", "anchor_watch_state", entry))
    assert state.state == c.MODE_IDLE
    assert hass.states.get(eid(hass, "sensor", "alarm_level", entry)).state == c.LEVEL_OFF
    assert hass.states.get(eid(hass, "select", "zone_shape", entry)).state == "circle"
    loc = hass.states.get(eid(hass, "sensor", "anchor_location", entry))
    assert "latitude" not in loc.attributes
    ent_count = len(er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id))
    # no depth/wind/AWA sensors: no suggested rode, wind shift, AWA or re-baseline;
    # plus the 4 AIS entities, since AIS is on by default
    assert ent_count == 11 + 6 + 6 + 2 + 3 + 4 + 2
    reg = er.async_get(hass)
    for platform, key in (
        ("sensor", "suggested_rode"),
        ("sensor", "wind_shift_delta"),
        ("binary_sensor", "wind_shift"),
        ("binary_sensor", "awa_out_of_window"),
        ("button", "rebaseline_wind"),
    ):
        assert reg.async_get_entity_id(platform, c.DOMAIN, f"{entry.entry_id}:{key}") is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_full_watch_flow_with_notifications(hass: HomeAssistant, clock: FakeClock) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    events = async_capture_events(hass, c.EVENT_LEVEL_CHANGED)
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["notify.phone"]})
    await anchor(hass, clock, entry)
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, "sensor", "anchor_watch_state", entry)).state == c.MODE_ANCHORED
    assert float(hass.states.get(eid(hass, "sensor", "rode_length", entry)).state) == pytest.approx(
        30.0, abs=0.1
    )
    loc = hass.states.get(eid(hass, "sensor", "anchor_location", entry))
    assert loc.state == "set"
    assert loc.attributes["latitude"] == pytest.approx(LAT)
    assert loc.attributes["zone"]["shape"] == "circle"
    assert any("Anchor Watch Active" in call.data["message"] for call in calls)
    assert events[-1].data["level"] == c.LEVEL_OK

    # drag out: two outside fixes at least 5 s apart -> critical
    await move(hass, clock, 270, 45)
    await move(hass, clock, 270, 46, dt=c.CONFIRM_SECONDS)
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, "sensor", "alarm_level", entry)).state == c.LEVEL_CRITICAL
    assert hass.states.get(eid(hass, "binary_sensor", "position_alarm", entry)).state == "on"
    critical = [call for call in calls if "CRITICAL" in call.data["message"]]
    assert len(critical) == 1
    assert critical[0].data["data"]["channel"] == "alarm_stream"  # not only mobile_app targets
    assert "latitude" not in events[-1].data
    assert events[-1].data["level"] == c.LEVEL_CRITICAL

    # back inside: stays critical until the return is confirmed, then warning, then all clear
    await move(hass, clock, 270, 20)
    assert hass.states.get(eid(hass, "sensor", "alarm_level", entry)).state == c.LEVEL_CRITICAL
    for _ in range(5):
        await move(hass, clock, 270, 20)
    assert hass.states.get(eid(hass, "sensor", "alarm_level", entry)).state == c.LEVEL_WARNING
    assert not any("All clear" in call.data["message"] for call in calls)
    for _ in range(30):
        await move(hass, clock, 270, 20)
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, "sensor", "alarm_level", entry)).state == c.LEVEL_OK
    assert sum("All clear" in call.data["message"] for call in calls) == 1

    # lift needs two presses
    lift = eid(hass, "button", "lift_anchor", entry)
    await press(hass, lift)
    assert hass.states.get(eid(hass, "sensor", "anchor_watch_state", entry)).state == c.MODE_ANCHORED
    await press(hass, lift)
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, "sensor", "anchor_watch_state", entry)).state == c.MODE_IDLE
    assert events[-1].data["cause"] == "session_ended"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_missing_notify_target_raises_fault_and_repair(hass: HomeAssistant, clock: FakeClock) -> None:
    from homeassistant.helpers import issue_registry as ir

    calls = async_mock_service(hass, "notify", "phone")
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["phone", "notify.ghost"]})
    fault = eid(hass, "binary_sensor", "notification_fault", entry)
    issue_id = f"notify_targets_{entry.entry_id}"
    assert hass.states.get(fault).state == "off"  # idle: not checked
    await anchor(hass, clock, entry)
    await hass.async_block_till_done()
    state = hass.states.get(fault)
    assert state.state == "on" and state.attributes["missing_targets"] == ["ghost"]
    issue = ir.async_get(hass).async_get_issue(c.DOMAIN, issue_id)
    assert issue and issue.translation_key == "notify_targets_missing"
    assert any("notify.ghost" in call.data["message"] for call in calls)
    async_mock_service(hass, "notify", "ghost")  # phone comes back
    await hass.async_block_till_done()
    assert hass.states.get(fault).state == "off"
    assert ir.async_get(hass).async_get_issue(c.DOMAIN, issue_id) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_no_notify_targets_while_armed(hass: HomeAssistant, clock: FakeClock) -> None:
    from homeassistant.helpers import issue_registry as ir

    entry = await setup_boat(hass)
    fault = eid(hass, "binary_sensor", "notification_fault", entry)
    issue_id = f"notify_targets_{entry.entry_id}"
    await anchor(hass, clock, entry)
    assert hass.states.get(fault).state == "on"
    issue = ir.async_get(hass).async_get_issue(c.DOMAIN, issue_id)
    assert issue and issue.translation_key == "notify_targets_none"
    await hass.services.async_call(
        c.DOMAIN,
        "lift",
        {"entity_id": eid(hass, "sensor", "alarm_level", entry), "confirm": True},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(fault).state == "off"
    assert ir.async_get(hass).async_get_issue(c.DOMAIN, issue_id) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_critical_repeat(hass: HomeAssistant, clock: FakeClock, freezer) -> None:

    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["mobile_app_phone"]})
    await anchor(hass, clock, entry)
    await move(hass, clock, 270, 50)
    await move(hass, clock, 270, 51, dt=c.CONFIRM_SECONDS)
    await hass.async_block_till_done()
    first = [call for call in calls if "CRITICAL" in call.data["message"]]
    assert len(first) == 1
    assert first[0].data["data"]["priority"] == "high"
    for _ in range(2):
        clock.tick(121)
        set_fix(hass, *destination(LAT, LON, 270, 51))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    repeats = [call for call in calls if "Still critical" in call.data["message"]]
    assert len(repeats) == 2
    await hass.services.async_call(
        c.DOMAIN,
        "lift",
        {"entity_id": eid(hass, "sensor", "alarm_level", entry), "confirm": True},
        blocking=True,
    )
    clock.tick(300)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len([call for call in calls if "Still critical" in call.data["message"]]) == 2
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_gps_dropout_via_tick(hass: HomeAssistant, clock: FakeClock, freezer) -> None:

    entry = await setup_boat(hass)
    await anchor(hass, clock, entry)
    level = eid(hass, "sensor", "alarm_level", entry)
    for seconds, expected in ((30, c.LEVEL_WARNING), (30, c.LEVEL_CRITICAL)):
        clock.tick(seconds)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(level).state == expected
    await move(hass, clock, 270, 20)
    assert hass.states.get(level).state == c.LEVEL_OK
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_victron_stationary_tracker_and_sog(
    hass: HomeAssistant, clock: FakeClock, victron_tracker
) -> None:
    tracker, attrs = victron_tracker
    hass.states.async_set(tracker, "not_home", attrs)
    entry = await setup_boat(hass, data={c.CONF_TRACKER: tracker})
    rt = entry.runtime_data
    await hass.services.async_call(
        c.DOMAIN, "marina_mode", {"entity_id": eid(hass, "sensor", "alarm_level", entry)}, blocking=True
    )
    assert rt.snapshot.sog == pytest.approx(1.0, abs=0.001)
    assert rt.snapshot.sog_source == "tracker"
    assert rt.snapshot.true_heading is None
    assert not rt.snapshot.low_accuracy
    initial = hass.states.get(tracker).last_updated

    for _ in range(3):
        clock.tick(25)
        hass.states.async_set(tracker, "not_home", attrs)
        await hass.async_block_till_done()
        state = hass.states.get(tracker)
        assert state.last_updated == initial < state.last_reported
        assert rt.snapshot.gps_status == "ok"
        assert rt.snapshot.gps_age == 0
    for seconds, expected in ((29, c.LEVEL_OK), (1, c.LEVEL_WARNING), (30, c.LEVEL_CRITICAL)):
        clock.tick(seconds)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert rt.snapshot.level == expected
        if expected != c.LEVEL_OK:
            assert rt.snapshot.sog is None

    hass.states.async_set(tracker, "not_home", {**attrs, "speed": 0})
    await hass.async_block_till_done()
    assert rt.snapshot.sog == 0
    assert rt.snapshot.sog_source == "tracker"
    # Core clears its coordinates on explicit fix loss; both platforms can go offline.
    if er.async_get(hass).async_get(tracker).platform == "victron_gx":
        hass.states.async_set(
            tracker, "unknown", {"source_type": "gps", "altitude": None, "course": None, "speed": None}
        )
        await hass.async_block_till_done()
        assert rt.snapshot.gps_status == "unavailable"
        assert rt.snapshot.sog is None
    hass.states.async_set(tracker, "unavailable")
    await hass.async_block_till_done()
    assert rt.snapshot.gps_status == "unavailable"
    assert rt.snapshot.sog is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_victron_configured_sog_takes_precedence(
    hass: HomeAssistant, clock: FakeClock, victron_tracker
) -> None:
    tracker, attrs = victron_tracker
    hass.states.async_set(tracker, "not_home", attrs)
    hass.states.async_set("sensor.sog", "2", {"unit_of_measurement": "kn"})
    entry = await setup_boat(hass, options={c.CONF_SOG: "sensor.sog"}, data={c.CONF_TRACKER: tracker})
    await hass.services.async_call(
        c.DOMAIN, "marina_mode", {"entity_id": eid(hass, "sensor", "alarm_level", entry)}, blocking=True
    )
    assert entry.runtime_data.snapshot.sog == 2
    assert entry.runtime_data.snapshot.sog_source == "sensor"
    hass.states.async_set("sensor.sog", "unavailable")
    await hass.async_block_till_done()
    assert entry.runtime_data.snapshot.sog is None
    assert entry.runtime_data.snapshot.sog_source == "sensor"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_generic_tracker_speed_used_as_sog(hass: HomeAssistant, clock: FakeClock) -> None:
    tracker = "device_tracker.phone"
    hass.states.async_set(tracker, "not_home", {"latitude": LAT, "longitude": LON, "speed": 1.028888})
    entry = await setup_boat(hass, data={c.CONF_TRACKER: tracker})
    await hass.services.async_call(
        c.DOMAIN, "marina_mode", {"entity_id": eid(hass, "sensor", "alarm_level", entry)}, blocking=True
    )
    assert entry.runtime_data.snapshot.sog == pytest.approx(2.0, abs=0.001)
    assert entry.runtime_data.snapshot.sog_source == "tracker"
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("speed", [-1, "fast", True, None])
async def test_invalid_tracker_speed_falls_back_to_derived(
    hass: HomeAssistant, clock: FakeClock, speed: object
) -> None:
    tracker = "device_tracker.phone"
    attrs = {"latitude": LAT, "longitude": LON, "source_type": "gps", "speed": speed}
    hass.states.async_set(tracker, "not_home", attrs)
    entry = await setup_boat(hass, data={c.CONF_TRACKER: tracker})
    await hass.services.async_call(
        c.DOMAIN, "marina_mode", {"entity_id": eid(hass, "sensor", "alarm_level", entry)}, blocking=True
    )
    for _ in range(2):
        clock.tick(5)
        hass.states.async_set(tracker, "not_home", attrs)
        await hass.async_block_till_done()
    assert entry.runtime_data.snapshot.sog == 0
    assert entry.runtime_data.snapshot.sog_source == "derived"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_services_validation(hass: HomeAssistant, clock: FakeClock) -> None:
    entry = await setup_boat(hass)
    target = {"entity_id": eid(hass, "sensor", "alarm_level", entry)}
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(c.DOMAIN, "anchor_set", target, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(c.DOMAIN, "drop_anchor", {}, blocking=True)
    await hass.services.async_call(c.DOMAIN, "drop_anchor", {**target, "depth_m": 8}, blocking=True)
    assert float(hass.states.get(eid(hass, "sensor", "depth_at_drop", entry)).state) == 8
    await hass.services.async_call(
        c.DOMAIN, "set_anchor", {**target, "bearing": 90, "distance_m": 10}, blocking=True
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(c.DOMAIN, "lift", {**target, "confirm": False}, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(c.DOMAIN, "test_notification", target, blocking=True)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_zone_controls_and_samples_ws(hass: HomeAssistant, clock: FakeClock, hass_ws_client) -> None:
    entry = await setup_boat(hass)
    await anchor(hass, clock, entry)
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": eid(hass, "select", "zone_shape", entry), "option": "wind_shaped"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert entry.options[c.CONF_ZONE_SHAPE] == "wind_shaped"
    loc = hass.states.get(eid(hass, "sensor", "anchor_location", entry))
    assert loc.attributes["effective_shape"] == "wind_shaped"
    assert loc.attributes["zone"]["axis"] == pytest.approx(270, abs=0.1)
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": eid(hass, "number", "fixed_sector_bearing", entry), "value": 200},
        blocking=True,
    )
    await hass.async_block_till_done()
    loc = hass.states.get(eid(hass, "sensor", "anchor_location", entry))
    assert loc.attributes["zone"]["axis"] == 200

    for step in range(3):
        await move(hass, clock, 200, 10 + step, dt=11)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{c.DOMAIN}/map_positions", "entry_id": entry.entry_id})
    msg = await client.receive_json()
    assert msg["success"]
    result = msg["result"]
    assert result["replace"] is True
    assert len(result["samples"]) >= 3
    assert result["zone"]["shape"] == "wind_shaped"
    last = result["samples"][-1][0]
    await client.send_json_auto_id(
        {
            "type": f"{c.DOMAIN}/map_positions",
            "entry_id": entry.entry_id,
            "since_seq": last,
            "session_id": result["session_id"],
        }
    )
    msg = await client.receive_json()
    assert msg["result"]["samples"] == [] and msg["result"]["replace"] is False
    # Deleting the anchor sensor must not lock the map out; access then follows the tracker.
    er.async_get(hass).async_remove(eid(hass, "sensor", "anchor_location", entry))
    await client.send_json_auto_id({"type": f"{c.DOMAIN}/map_positions", "entry_id": entry.entry_id})
    msg = await client.receive_json()
    assert msg["success"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_restart_restores_session(hass: HomeAssistant, clock: FakeClock) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["phone"]})
    await anchor(hass, clock, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, "sensor", "anchor_watch_state", entry)).state == c.MODE_ANCHORED
    latest = entry.runtime_data.recent_decisions()
    assert len(latest) == 1
    assert (latest[0]["event"], latest[0]["mode"]) == ("startup", c.MODE_ANCHORED)
    assert any("restarted" in call.data["message"] for call in calls)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def _restart_without_notify(hass: HomeAssistant, clock: FakeClock):
    """Arm a watch, then restart while the notify service is not registered yet."""
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["phone"]})
    await anchor(hass, clock, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_restart_notification_waits_for_notify_service(hass: HomeAssistant, clock: FakeClock) -> None:
    entry = await _restart_without_notify(hass, clock)
    calls = async_mock_service(hass, "notify", "phone")  # notify loads after this integration
    await hass.async_block_till_done()
    await asyncio.sleep(0)
    await hass.async_block_till_done()
    assert [call for call in calls if "restarted" in call.data["message"]]
    assert hass.states.get(eid(hass, "binary_sensor", "notification_fault", entry)).state == "off"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_restart_notification_never_delivered_sets_fault(hass: HomeAssistant, clock: FakeClock) -> None:
    entry = await _restart_without_notify(hass, clock)
    clock.tick(c.RESTART_NOTIFY_TIMEOUT_S + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await asyncio.sleep(0)
    await hass.async_block_till_done()
    calls = async_mock_service(hass, "notify", "phone")  # too late for the restart message
    await hass.async_block_till_done()
    fault = hass.states.get(eid(hass, "binary_sensor", "notification_fault", entry))
    assert fault.state == "on" and fault.attributes["failed_targets"] == ["phone"]
    assert not calls
    assert await hass.config_entries.async_unload(entry.entry_id)


async def _go_critical(hass: HomeAssistant, clock: FakeClock, entry) -> None:
    await anchor(hass, clock, entry)
    await move(hass, clock, 270, 50)
    await move(hass, clock, 270, 51, dt=c.CONFIRM_SECONDS)
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, "sensor", "alarm_level", entry)).state == c.LEVEL_CRITICAL


async def test_zone_fallback_not_announced_during_startup_grace(
    hass: HomeAssistant, clock: FakeClock
) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    hass.states.async_set("sensor.twd", "90", {"unit_of_measurement": "°"})
    hass.states.async_set("sensor.tws", "12", {"unit_of_measurement": "kn"})
    entry = await setup_boat(
        hass,
        options={
            c.CONF_NOTIFY_TARGETS: ["phone"],
            c.CONF_WIND_DIR: "sensor.twd",
            c.CONF_WIND_SPEED: "sensor.tws",
            c.CONF_ZONE_SHAPE: c.SHAPE_WIND_SHAPED,
            c.CONF_DIRECTION_MODE: c.DIRECTION_FOLLOW_WIND,
        },
    )
    await anchor(hass, clock, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set("sensor.twd", "unavailable")  # wind input not loaded yet at start-up
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    calls.clear()
    rt = entry.runtime_data

    def zone_messages() -> list[str]:
        return [m for call in calls if "wind-shaped zone" in (m := call.data["message"])]

    await move(hass, clock, 270, 20)
    assert rt.snapshot.fallback_reason == "direction_unavailable"
    hass.states.async_set("sensor.twd", "90", {"unit_of_measurement": "°"})  # loaded shortly after
    await move(hass, clock, 270, 20, dt=10)
    assert rt.snapshot.fallback_reason is None
    await move(hass, clock, 270, 20, dt=c.STARTUP_INPUT_GRACE_S)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert not zone_messages()  # the start-up blip and its recovery are not announced
    hass.states.async_set("sensor.twd", "unavailable")  # a real loss after the grace period
    await move(hass, clock, 270, 20)
    assert zone_messages() == ["The wind-shaped zone fell back to a circle (wind direction unavailable)."]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_snooze_silences_repeats_but_keeps_alarm(
    hass: HomeAssistant, clock: FakeClock, freezer
) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["phone"]})
    level = eid(hass, "sensor", "alarm_level", entry)
    snooze = eid(hass, "button", "snooze_alarm", entry)
    with pytest.raises(ServiceValidationError):
        await press(hass, snooze)  # nothing to snooze
    await _go_critical(hass, clock, entry)
    critical = [call.data["message"] for call in calls if "CRITICAL" in call.data["message"]]
    assert len(critical) == 1
    assert "near the edge" not in critical[0] and "confirming" not in critical[0]
    await hass.services.async_call(
        c.DOMAIN, "snooze_alarm", {"entity_id": level, "minutes": 5}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(level).attributes["snoozed_until"]
    assert any("snoozed for 5 min" in call.data["message"] for call in calls)

    def repeats() -> int:
        return sum("Still critical" in call.data["message"] for call in calls)

    for _ in range(2):  # 4 minutes: repeats are silent, the alarm stays critical
        clock.tick(121)
        set_fix(hass, *destination(LAT, LON, 270, 51))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert repeats() == 0
    assert hass.states.get(level).state == c.LEVEL_CRITICAL
    clock.tick(60)
    set_fix(hass, *destination(LAT, LON, 270, 51))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert repeats() == 1  # snooze over, still critical: repeats resume
    assert hass.states.get(level).attributes["snoozed_until"] is None

    await press(hass, snooze)  # snooze ends with the critical episode
    assert hass.states.get(level).attributes["snoozed_until"]
    for _ in range(int(c.CONFIRM_SECONDS) + 1):
        await move(hass, clock, 270, 20)
    assert hass.states.get(level).state != c.LEVEL_CRITICAL
    assert hass.states.get(level).attributes["snoozed_until"] is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_gps_lost_critical_message_has_no_stale_accuracy(
    hass: HomeAssistant, clock: FakeClock, freezer
) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["phone"]})
    await anchor(hass, clock, entry)
    for _ in range(2):
        clock.tick(30)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    message = next(call.data["message"] for call in calls if "CRITICAL" in call.data["message"])
    assert "No GPS fix for 60 s" in message and "accuracy" not in message
    assert "GPS stale" not in message  # implied by GPS lost
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_imperial_units_in_notifications_and_numbers(hass: HomeAssistant, clock: FakeClock) -> None:
    from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

    hass.config.units = US_CUSTOMARY_SYSTEM
    calls = async_mock_service(hass, "notify", "phone")
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["phone"]})
    await anchor(hass, clock, entry)
    await hass.async_block_till_done()
    message = next(call.data["message"] for call in calls if "Anchor Watch Active" in call.data["message"])
    assert "radius 148 ft, rode 98 ft" in message  # 45 m and 30 m
    override = hass.states.get(eid(hass, "number", "alarm_radius_override", entry))
    assert override.attributes["unit_of_measurement"] == "ft"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": override.entity_id, "value": 200}, blocking=True
    )
    assert entry.runtime_data.engine.session.radius_override == pytest.approx(60.96, abs=0.01)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_corrupt_store_raises_repair(hass: HomeAssistant, clock: FakeClock, hass_storage) -> None:
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=c.DOMAIN,
        title="Boat",
        data={c.CONF_BOAT_NAME: "Boat", c.CONF_TRACKER: TRACKER},
        options=dict(c.DEFAULTS),
    )
    hass_storage[f"{c.DOMAIN}.session.{entry.entry_id}"] = {
        "version": 99,
        "minor_version": 1,
        "key": "x",
        "data": {"mode": "anchored"},
    }
    from homeassistant.setup import async_setup_component

    await async_setup_component(hass, "http", {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(c.DOMAIN, f"corrupt_store_{entry.entry_id}")
    assert hass.states.get(eid(hass, "binary_sensor", "watch_fault", entry)).state == "on"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_rolling_track_fills_while_idle_and_starts_empty(hass: HomeAssistant, clock: FakeClock) -> None:
    from custom_components.anchor_alarm.diagnostics import async_get_config_entry_diagnostics

    entry = await setup_boat(hass)
    runtime = entry.runtime_data
    assert runtime.snapshot.mode == c.MODE_IDLE
    for i in range(1, 7):
        await move(hass, clock, 90, 5 * i, dt=10)
    track = runtime.track
    assert len(track) >= 6
    assert track.points[0].flags.startswith("b")
    assert not any("b" in p.flags for p in list(track.points)[1:])
    assert len(runtime.samples.samples) == 0  # the stored track still holds armed sessions only
    now_ts = dt_util.utcnow().timestamp()
    window = runtime.track_window(now_ts - 3600, now_ts)
    assert window.coverage["bins"] == len(track)
    assert window.coverage["sources"] == {"stored": 0, "memory": len(track)}
    assert window.coverage["gap_reason"] == "restart"
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["rolling_track"]["points"] == len(track)
    assert diag["rolling_track"]["span_s"] == pytest.approx(track.newest_ts - track.oldest_ts)
    assert_no_position(diag["rolling_track"], (LAT, LON))

    hass.states.async_remove(TRACKER)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(entry.runtime_data.track) == 0
    await move(hass, clock, 90, 40, dt=10)
    assert [p.flags for p in entry.runtime_data.track.points] == ["b"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_diagnostics_redacts(hass: HomeAssistant, clock: FakeClock) -> None:
    from custom_components.anchor_alarm.diagnostics import async_get_config_entry_diagnostics

    hass.states.async_set("sensor.seabird_depth", "5")  # no unit: read as metres, flagged
    entry = await setup_boat(
        hass, options={c.CONF_DEPTH: "sensor.seabird_depth", c.CONF_NOTIFY_TARGETS: ["alice_phone"]}
    )
    await anchor(hass, clock, entry)
    await hass.async_block_till_done()
    fault = hass.states.get(eid(hass, "binary_sensor", "watch_fault", entry))
    assert fault.state == "off"
    assert fault.attributes["unitless_inputs"] == {"depth": "sensor.seabird_depth"}
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["session"]["anchor_lat"] == "**REDACTED**"
    assert diag["snapshot"]["mode"] == c.MODE_ANCHORED
    assert diag["entry"]["options"][c.CONF_DEPTH] == "**REDACTED**"
    assert diag["unitless_inputs"] == ["depth"]
    assert diag["notifications"]["last_error"] == "service_missing"
    variation = diag["magnetic_variation"]
    assert variation["source"] == "wmm"
    assert isinstance(variation["variation_deg"], float)
    assert variation["computed_near"] == {"lat_deg": round(LAT), "lon_deg": round(LON)}
    assert variation["computed_for_time"]
    assert any(item["mode"] == c.MODE_ANCHORED for item in diag["recent_decisions"])
    assert all(
        not {"bow_lat", "bow_lon", "anchor_lat", "anchor_lon", "session_id", "sector_axis"}.intersection(item)
        for item in diag["recent_decisions"]
    )
    assert "seabird" not in str(diag) and "alice" not in str(diag)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_heartbeat_time_changes_apply_without_reload(
    hass: HomeAssistant, clock: FakeClock, freezer
) -> None:
    entry = await setup_boat(hass)
    runtime = entry.runtime_data
    fired: list[str] = []

    async def record(now: datetime) -> None:
        fired.append(dt_util.as_local(now).strftime("%H:%M"))

    runtime._async_heartbeat = record

    async def set_time(value: str) -> None:
        hass.config_entries.async_update_entry(entry, options={**entry.options, c.CONF_HEARTBEAT: value})
        await hass.async_block_till_done()
        assert entry.runtime_data is runtime  # applied live, not by a reload

    async def at(hour: int, minute: int) -> None:
        """Move to the next hour:minute, firing every scheduled time on the way in order."""
        now = dt_util.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        freezer.move_to(target)
        async_fire_time_changed(hass, target)
        await hass.async_block_till_done()

    await set_time("08:00")
    await at(8, 0)
    assert fired == ["08:00"]
    await set_time("09:30")
    await at(9, 30)
    assert fired == ["08:00", "09:30"]
    await at(8, 0)  # the old 08:00 schedule is gone
    assert fired == ["08:00", "09:30"]
    await set_time("")
    await at(9, 30)
    assert fired == ["08:00", "09:30"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_notify_fault_does_not_expose_payload(
    hass: HomeAssistant, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    from custom_components.anchor_alarm.diagnostics import async_get_config_entry_diagnostics

    async def fail(_call):
        raise RuntimeError("private_device token=secret-token coords=37.123456,-5.234567")

    hass.services.async_register("notify", "private_device", fail)
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["private_device"]})
    caplog.set_level(logging.DEBUG, logger="custom_components.anchor_alarm")
    await entry.runtime_data.notifier.async_send("private-message", event="test")
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    integration_logs = [
        r.getMessage() for r in caplog.records if r.name.startswith("custom_components.anchor_alarm")
    ]
    assert any("outcome=service_failed" in line for line in integration_logs)
    assert diagnostics["notifications"]["last_error"] == "service_failed"
    for private in ("private_device", "secret-token", "37.123456", "-5.234567", "private-message"):
        assert private not in str(diagnostics)
        assert all(private not in line for line in integration_logs)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_decision_history_retains_transitions_and_bounds_routine_evaluations(
    hass: HomeAssistant, clock: FakeClock
) -> None:
    from custom_components.anchor_alarm.runtime import DECISION_HISTORY_SIZE, DECISION_TRACE_INTERVAL

    entry = await setup_boat(hass)
    runtime = entry.runtime_data
    runtime.evaluate()
    assert [item["event"] for item in runtime.recent_decisions()] == ["startup"]
    await anchor(hass, clock, entry)
    history = runtime.recent_decisions()
    assert any(item["event"] == "transition" and item["mode"] == c.MODE_ANCHORED for item in history)
    assert any(item["suppressed_evaluations"] >= 1 for item in history)

    for _ in range(DECISION_HISTORY_SIZE + 2):
        clock.tick(DECISION_TRACE_INTERVAL)
        runtime.evaluate()
    history = runtime.recent_decisions()
    assert len(history) == DECISION_HISTORY_SIZE
    assert [item["time"] for item in history] == sorted({item["time"] for item in history})
    assert all(item["event"] != "startup" for item in history)
    assert history[-1]["gps_status"] == "stale"
    await move(hass, clock, 270, 20)
    latest = runtime.recent_decisions()[-1]
    assert latest["event"] == "transition"
    assert "gps_status" in latest["changes"]
    assert latest["gps_status"] != "stale"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_optional_inputs_and_units(hass: HomeAssistant, clock: FakeClock) -> None:
    hass.states.async_set("sensor.depth", "16.4", {"unit_of_measurement": "ft"})
    entry = await setup_boat(hass, options={c.CONF_DEPTH: "sensor.depth"})
    rode = eid(hass, "sensor", "suggested_rode", entry)
    state = hass.states.get(rode)
    assert float(state.state) == pytest.approx((5.0 + 1) * 5, abs=0.2)
    assert state.attributes["depth_source"] == "live"
    assert state.attributes["target_scope"] == 5.0
    hass.config_entries.async_update_entry(entry, options={**entry.options, c.CONF_TARGET_SCOPE: 7})
    await hass.async_block_till_done()
    assert float(hass.states.get(rode).state) == pytest.approx((5.0 + 1) * 7, abs=0.2)
    await anchor(hass, clock, entry)
    assert hass.states.get(rode).state not in ("unknown", "unavailable")  # still reported while anchored
    hass.states.async_set("sensor.depth", "10", {"unit_of_measurement": "furlong"})
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, "binary_sensor", "watch_fault", entry)).state == "on"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_depth_only_entities_removed_without_depth(hass: HomeAssistant, clock: FakeClock) -> None:
    hass.states.async_set("sensor.depth", "5", {"unit_of_measurement": "m"})
    entry = await setup_boat(hass, options={c.CONF_DEPTH: "sensor.depth"})
    rode = eid(hass, "sensor", "suggested_rode", entry)
    hass.config_entries.async_update_entry(entry, options={**entry.options, c.CONF_DEPTH: None})
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(rode) is None
    assert hass.states.get(rode) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def _marina_on_tracker(hass: HomeAssistant, tracker: str):
    entry = await setup_boat(hass, data={c.CONF_TRACKER: tracker})
    await hass.services.async_call(
        c.DOMAIN, "marina_mode", {"entity_id": eid(hass, "sensor", "alarm_level", entry)}, blocking=True
    )
    return entry


async def _report(hass: HomeAssistant, clock: FakeClock, tracker: str, attrs: dict, seconds: float) -> None:
    clock.tick(seconds)
    hass.states.async_set(tracker, "not_home", attrs)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_replayed_receiver_time_is_not_a_fresh_fix(
    hass: HomeAssistant, clock: FakeClock, victron_tracker
) -> None:
    tracker, attrs = victron_tracker
    attrs = {**attrs, "utc_time": 36_000_000}
    hass.states.async_set(tracker, "not_home", attrs)
    entry = await _marina_on_tracker(hass, tracker)
    rt = entry.runtime_data
    for step in range(1, 4):  # advancing clock on a stationary boat: fresh
        await _report(hass, clock, tracker, {**attrs, "utc_time": 36_000_000 + step * 20_000}, 20)
        assert rt.snapshot.gps_status == "ok" and rt.snapshot.gps_age == 0
    assert rt.recent_decisions()[-1]["gps_freshness"] == "receiver_clock"
    replay = {**attrs, "utc_time": 36_060_000}
    for seconds, expected in ((15, c.LEVEL_OK), (15, c.LEVEL_WARNING), (30, c.LEVEL_CRITICAL)):
        await _report(hass, clock, tracker, replay, seconds)  # reported, but the same fix
        assert rt.snapshot.level == expected
    assert rt.receiver_clock.last_verdict == "repeated"
    await _report(hass, clock, tracker, {**attrs, "utc_time": 36_200_000}, 1)
    assert rt.snapshot.gps_status == "ok"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_receiver_time_midnight_rollover_and_disappearing(
    hass: HomeAssistant, clock: FakeClock, victron_tracker
) -> None:
    tracker, attrs = victron_tracker
    hass.states.async_set(tracker, "not_home", {**attrs, "utc_time": 86_390_000})
    entry = await _marina_on_tracker(hass, tracker)
    rt = entry.runtime_data
    await _report(hass, clock, tracker, {**attrs, "utc_time": 5_000}, 15)  # crossed UTC midnight
    assert rt.snapshot.gps_age == 0
    await _report(hass, clock, tracker, {**attrs, "utc_time": 1_000}, 15)  # other backwards jump
    assert rt.snapshot.gps_age == 15
    await _report(hass, clock, tracker, attrs, 15)  # attribute vanished while the fix stays
    assert rt.snapshot.gps_age == 30 and rt.snapshot.gps_stale
    hass.states.async_set(tracker, "unavailable")  # fix lost: the source is decided again
    await hass.async_block_till_done()
    await _report(hass, clock, tracker, attrs, 1)
    assert rt.snapshot.gps_status == "ok"
    assert rt.recent_decisions()[-1]["gps_freshness"] == "report_time"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_null_receiver_time_uses_report_time(hass: HomeAssistant, clock: FakeClock) -> None:
    """Core's Victron tracker reports utc_time null until its library is updated."""
    attrs = {"latitude": LAT, "longitude": LON, "gps_accuracy": 0, "source_type": "gps", "utc_time": None}
    hass.states.async_set(TRACKER, "not_home", attrs)
    entry = await _marina_on_tracker(hass, TRACKER)
    rt = entry.runtime_data
    for _ in range(4):
        await _report(hass, clock, TRACKER, attrs, 25)
        assert rt.snapshot.gps_status == "ok"
    assert rt.receiver_clock.source == "report_time"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_receiver_time_after_restart_is_one_sample(
    hass: HomeAssistant, clock: FakeClock, victron_tracker
) -> None:
    tracker, attrs = victron_tracker
    attrs = {**attrs, "utc_time": 1_000}
    hass.states.async_set(tracker, "not_home", attrs)
    entry = await _marina_on_tracker(hass, tracker)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    rt = entry.runtime_data
    assert rt.receiver_clock.last_verdict == "first"
    for _ in range(2):  # the same receiver time keeps arriving: no proof of a new fix
        await _report(hass, clock, tracker, attrs, 20)
    assert rt.snapshot.gps_stale
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_missing_receiver_time_falls_back_to_report_time(
    hass: HomeAssistant, clock: FakeClock, victron_tracker, freezer
) -> None:
    """A tracker that stops publishing its receiver time must not end in a false GPS-lost alarm."""
    tracker, attrs = victron_tracker
    hass.states.async_set(tracker, "not_home", {**attrs, "utc_time": 1_000})
    entry = await _marina_on_tracker(hass, tracker)
    rt = entry.runtime_data
    levels = []
    for _ in range(11):  # reports keep coming, without utc_time
        await _report(hass, clock, tracker, attrs, 5)
        levels.append(rt.snapshot.level)
    assert rt.receiver_clock.source == "receiver_clock" and rt.snapshot.gps_age == 55
    clock.tick(5)  # no report: the tick switches before the GPS-lost threshold
    freezer.tick(1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    levels.append(rt.snapshot.level)
    assert c.LEVEL_CRITICAL not in levels
    assert rt.receiver_clock.source == "report_time" and rt.snapshot.gps_status == "ok"
    assert rt.recent_decisions()[-1]["receiver_clock_verdict"] == "fell_back_to_report_time"
    assert "gps_freshness" in rt.recent_decisions()[-1]["changes"]
    for _ in range(3):  # report time is fresh from now on
        await _report(hass, clock, tracker, attrs, 25)
        assert rt.snapshot.gps_status == "ok"
    await _report(hass, clock, tracker, {**attrs, "utc_time": 2_000}, 1)  # the clock returns
    assert rt.receiver_clock.source == "receiver_clock"
    diag = rt.receiver_clock
    assert (diag.fallbacks, diag.returns) == (1, 1)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def approach_and_fall_back(hass: HomeAssistant, clock: FakeClock) -> float:
    """Idle track: motor east at ~2 kn onto the origin, stop, fall back 25 m west. Returns the stop time."""
    await move(hass, clock, 270, 185, dt=60)
    for k in range(1, 19):
        await move(hass, clock, 270, max(185 - 10.3 * k, 0), dt=10)
    stop_ts = dt_util.utcnow().timestamp()
    for _ in range(3):
        await move(hass, clock, 270, 0, dt=10)
    for k in range(1, 25):
        await move(hass, clock, 270, 25 * k / 24, dt=10)
    for _ in range(6):
        await move(hass, clock, 270, 25, dt=10)
    return stop_ts


async def track_window(client, entry) -> dict:
    await client.send_json_auto_id({"type": f"{c.DOMAIN}/track_window", "entry_id": entry.entry_id})
    return await client.receive_json()


async def test_fix_drop_from_track_window(hass: HomeAssistant, clock: FakeClock, hass_ws_client) -> None:
    entry = await setup_boat(hass)
    runtime = entry.runtime_data
    client = await hass_ws_client(hass)
    msg = await track_window(client, entry)
    assert not msg["success"] and msg["error"]["code"] == "invalid_mode"

    stop_ts = await approach_and_fall_back(hass, clock)
    target = {"entity_id": eid(hass, "sensor", "alarm_level", entry)}
    await hass.services.async_call(c.DOMAIN, "drop_anchor", target, blocking=True)
    drop_ts = dt_util.utcnow().timestamp()
    client = await hass_ws_client(hass)  # time jumps above would time a long-open socket out
    msg = await track_window(client, entry)
    assert msg["success"]
    result = msg["result"]
    assert result["current_drop_ts"] == pytest.approx(drop_ts)
    assert result["current"] == {
        "lat": runtime.engine.session.drop_lat,
        "lon": runtime.engine.session.drop_lon,
    }
    assert len(result["points"]) > 40
    assert all(len(p) == 4 for p in result["points"])
    assert result["coverage"]["gap_reason"] == "restart"
    assert result["coverage"]["window_to_ts"] == pytest.approx(drop_ts)
    suggested = result["suggested"]
    assert suggested is not None and abs(suggested["ts"] - stop_ts) <= 20

    response = await hass.services.async_call(
        c.DOMAIN,
        "fix_drop",
        {**target, "time": datetime.fromtimestamp(suggested["ts"], dt_util.UTC)},
        blocking=True,
        return_response=True,
    )
    assert response["method"] == "track"
    assert response["recomputed"] is False
    assert response["shift_m"] >= 20
    session = runtime.engine.session
    assert session.drop_method == "track"
    assert datetime.fromisoformat(session.drop_utc).timestamp() == pytest.approx(suggested["ts"])

    # Set 25 m downwind; then shift the anchor one minute earlier: rode recomputed from the set point.
    await hass.services.async_call(c.DOMAIN, "anchor_set", target, blocking=True)
    assert session.mode == c.MODE_ANCHORED
    rode = session.rode
    response = await hass.services.async_call(
        c.DOMAIN, "fix_drop", {**target, "minutes_earlier": 1}, blocking=True, return_response=True
    )
    assert response["recomputed"] is True
    assert response["shift_m"] > 0
    assert session.rode != rode
    trace = [d for d in runtime.recent_decisions() if d["event"] == "crew_action"]
    assert [d["action"] for d in trace] == ["fix_drop", "fix_drop"]
    assert trace[-1]["minutes_earlier"] == pytest.approx(1)
    assert not any(key in d for d in trace for key in ("lat", "lon", "latitude", "longitude"))
    assert_no_position(trace, (LAT, LON))
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_fix_drop_validation(hass: HomeAssistant, clock: FakeClock) -> None:
    entry = await setup_boat(hass)
    target = {"entity_id": eid(hass, "sensor", "alarm_level", entry)}
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(c.DOMAIN, "fix_drop", {**target, "minutes_earlier": 1}, blocking=True)
    assert err.value.translation_key == "invalid_mode"
    for _ in range(3):
        await move(hass, clock, 90, 0, dt=10)
    await hass.services.async_call(c.DOMAIN, "drop_anchor", target, blocking=True)
    for data in ({}, {"minutes_earlier": 1, "time": dt_util.utcnow()}):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(c.DOMAIN, "fix_drop", {**target, **data}, blocking=True)
        assert err.value.translation_key == "fix_drop_time_required"
    for data in ({"minutes_earlier": 30}, {"time": dt_util.utcnow() + timedelta(minutes=1)}):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(c.DOMAIN, "fix_drop", {**target, **data}, blocking=True)
        assert err.value.translation_key == "no_track_at_time"
    response = await hass.services.async_call(
        c.DOMAIN, "fix_drop", {**target, "minutes_earlier": 0.25}, blocking=True, return_response=True
    )
    assert response == {"shift_m": 0.0, "method": "track", "recomputed": False}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_track_window_stops_at_last_lift(hass: HomeAssistant, clock: FakeClock, hass_ws_client) -> None:
    entry = await setup_boat(hass)
    runtime = entry.runtime_data
    target = {"entity_id": eid(hass, "sensor", "alarm_level", entry)}
    for k in range(6):
        await move(hass, clock, 90, 2 * k, dt=10)
    await hass.services.async_call(c.DOMAIN, "drop_anchor", target, blocking=True)
    await move(hass, clock, 90, 12, dt=10)
    await hass.services.async_call(c.DOMAIN, "lift", {**target, "confirm": True}, blocking=True)
    lift_ts = runtime.last_lift_ts
    assert lift_ts == pytest.approx(dt_util.utcnow().timestamp())
    for k in range(6):
        await move(hass, clock, 0, 2 * k, dt=10)
    await hass.services.async_call(c.DOMAIN, "drop_anchor", target, blocking=True)
    client = await hass_ws_client(hass)
    result = (await track_window(client, entry))["result"]
    assert result["coverage"]["lift_limited"] is True
    assert result["coverage"]["window_from_ts"] == pytest.approx(lift_ts)
    assert result["points"] and all(p[0] >= lift_ts for p in result["points"])
    assert result["suggested"] is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_track_window_requires_read_access(
    hass: HomeAssistant, clock: FakeClock, hass_ws_client, hass_admin_user
) -> None:
    entry = await setup_boat(hass)
    await hass.services.async_call(
        c.DOMAIN, "drop_anchor", {"entity_id": eid(hass, "sensor", "alarm_level", entry)}, blocking=True
    )
    hass_admin_user.groups = []
    hass_admin_user.mock_policy({})
    client = await hass_ws_client(hass)
    msg = await track_window(client, entry)
    assert not msg["success"] and msg["error"]["code"] == "unauthorized"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_drag_trend_sensor_notification_restart_and_reset(
    hass: HomeAssistant, clock: FakeClock
) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["phone"]})
    await anchor(hass, clock, entry)
    sensor = eid(hass, "binary_sensor", "drag_trend", entry)
    assert hass.states.get(sensor).state == "off"
    for i in range(110):  # 0.02 m/s straight out, well inside the circle
        await move(hass, clock, 270, 10 + 0.2 * i, dt=10)
    state = hass.states.get(sensor)
    assert state.state == "on"
    assert state.attributes["slope_cm_per_min"] == pytest.approx(120, abs=15)
    assert state.attributes["rise_m"] >= c.DRAG_TREND_MIN_RISE_M
    assert state.attributes["window_min"] == pytest.approx(12, abs=0.5)
    snap = entry.runtime_data.snapshot
    assert c.REASON_DRAG_TREND in snap.reasons and snap.level != c.LEVEL_CRITICAL
    assert sum("DRAG?" in call.data["message"] for call in calls) == 1
    trace = entry.runtime_data.recent_decisions()[-1]
    assert trace["drag_trend"] is True and trace["drag_rise_m"] >= 12
    # A restart rebuilds the window from the stored track.
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await move(hass, clock, 270, 32, dt=10)
    assert hass.states.get(sensor).state == "on"
    assert sum("DRAG?" in call.data["message"] for call in calls) == 1
    # Moving the anchor point starts the trend afresh (also on fix_drop).
    lat, lon = destination(LAT, LON, 270, 5)
    await hass.services.async_call(
        c.DOMAIN,
        "set_anchor",
        {"entity_id": eid(hass, "sensor", "alarm_level", entry), "latitude": lat, "longitude": lon},
        blocking=True,
    )
    await move(hass, clock, 270, 32, dt=10)
    assert hass.states.get(sensor).state == "off"
    assert hass.states.get(sensor).attributes["rise_m"] is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_centre_drift_baseline_warning_overlay_and_reset(
    hass: HomeAssistant, clock: FakeClock, hass_ws_client
) -> None:
    import math

    calls = async_mock_service(hass, "notify", "phone")
    entry = await setup_boat(hass, options={c.CONF_NOTIFY_TARGETS: ["phone"]})
    await anchor(hass, clock, entry)
    sensor = eid(hass, "binary_sensor", "centre_drift", entry)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(sensor).attributes["status"] == c.DRIFT_NO_BASELINE
    for i in range(100):  # a +-35 deg swing on 24 m, ticking once a minute
        t = 10 * i
        await move(hass, clock, 270 + 35 * math.sin(2 * math.pi * t / 300), 24, dt=10)
        if i % 6 == 5:
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
    runtime = entry.runtime_data
    session = runtime.engine.session
    assert session.drift_base_lat is not None and session.drift_base_utc
    state = hass.states.get(sensor)
    assert state.state == "off" and state.attributes["status"] == c.DRIFT_OK
    assert state.attributes["drift_m"] < 3
    baseline = runtime.engine.drift.baseline
    from custom_components.anchor_alarm.diagnostics import async_get_config_entry_diagnostics

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["session"]["drift_base_lat"] == "**REDACTED**"
    assert_no_position(diag, baseline)

    # The baseline survives a restart.
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    runtime = entry.runtime_data
    assert runtime.engine.drift.baseline == pytest.approx(baseline)

    # Force a raised warning: one notification, the overlay on the map, no coordinates in the trace.
    drift = runtime.engine.drift
    drift.active, drift.drift_m, drift.drift_bearing = True, 12.0, 10.0
    drift.centre = destination(*baseline, 10, 12)
    runtime._last_drift_ts = dt_util.utcnow().timestamp()  # skip the next real fit
    for _ in range(2):
        clock.tick(1)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    state = hass.states.get(sensor)
    assert state.state == "on" and state.attributes["drift_m"] == pytest.approx(12)
    assert state.attributes["drift_bearing"] == pytest.approx(10)
    assert sum("DRIFT?" in call.data["message"] for call in calls) == 1
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{c.DOMAIN}/map_positions", "entry_id": entry.entry_id})
    overlay = (await client.receive_json())["result"]["drift"]
    assert overlay["baseline"]["latitude"] == pytest.approx(baseline[0])
    assert overlay["centre"]["latitude"] == pytest.approx(drift.centre[0])
    trace = runtime.recent_decisions()
    assert any(d.get("drift_status") == c.DRIFT_WARNING for d in trace)
    assert_no_position(trace, baseline)

    # Moving the anchor point starts the baseline again (fix_drop does the same, see test_engine).
    await hass.services.async_call(
        c.DOMAIN,
        "set_anchor",
        {"entity_id": eid(hass, "sensor", "alarm_level", entry), "bearing": 90, "distance_m": 20},
        blocking=True,
    )
    await move(hass, clock, 270, 24)
    assert runtime.engine.session.drift_base_lat is None
    state = hass.states.get(sensor)
    assert state.state == "off" and state.attributes["status"] == c.DRIFT_NO_BASELINE
    await client.send_json_auto_id({"type": f"{c.DOMAIN}/map_positions", "entry_id": entry.entry_id})
    assert (await client.receive_json())["result"]["drift"] is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def estimate_ws(client, entry) -> dict:
    await client.send_json_auto_id({"type": f"{c.DOMAIN}/estimate_anchor", "entry_id": entry.entry_id})
    return await client.receive_json()


async def test_estimate_anchor_and_apply(hass: HomeAssistant, clock: FakeClock, hass_ws_client) -> None:
    import math

    entry = await setup_boat(hass)
    runtime = entry.runtime_data
    target = {"entity_id": eid(hass, "sensor", "alarm_level", entry)}
    client = await hass_ws_client(hass)
    # Not before the anchor is set.
    await hass.services.async_call(c.DOMAIN, "drop_anchor", target, blocking=True)
    msg = await estimate_ws(client, entry)
    assert not msg["success"] and msg["error"]["code"] == "invalid_mode"
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            c.DOMAIN, "estimate_anchor", target, blocking=True, return_response=True
        )
    assert err.value.translation_key == "invalid_mode"
    await move(hass, clock, 270, 30)
    await hass.services.async_call(c.DOMAIN, "anchor_set", target, blocking=True)
    # The crew put the alarm centre 20 m east of where the anchor really is.
    wrong = destination(LAT, LON, 90, 20)
    await hass.services.async_call(
        c.DOMAIN, "set_anchor", {**target, "latitude": wrong[0], "longitude": wrong[1]}, blocking=True
    )
    msg = await estimate_ws(client, entry)
    assert msg["success"] and msg["result"]["status"] == "not_enough_data"
    assert msg["result"]["reasons"] == ["no_track", "no_wind_sensor"] and "proposal_id" not in msg["result"]
    for i in range(100):  # a +-35 deg swing on 24 m about the real anchor
        await move(hass, clock, 270 + 35 * math.sin(2 * math.pi * 10 * i / 300), 24, dt=10)
    client = await hass_ws_client(hass)
    result = (await estimate_ws(client, entry))["result"]
    assert result["status"] == "ok" and result["method"] == "swing_fit"
    assert result["distance_m"] == pytest.approx(20, abs=2)
    assert result["bearing"] == pytest.approx(270, abs=5)
    assert result["radius_m"] == pytest.approx(24, abs=2)
    assert result["expires_in"] == 300 and result["proposal_id"]
    assert result["current"]["lat"] == pytest.approx(wrong[0])
    stale = result["proposal_id"]
    response = await hass.services.async_call(
        c.DOMAIN, "estimate_anchor", target, blocking=True, return_response=True
    )
    assert response["status"] == "ok" and response["proposal_id"] != stale
    # A proposal is refused once the alarm centre moved by other means.
    await hass.services.async_call(
        c.DOMAIN, "set_anchor", {**target, "latitude": wrong[0], "longitude": wrong[1] + 1e-6}, blocking=True
    )
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            c.DOMAIN,
            "apply_anchor_estimate",
            {**target, "proposal_id": response["proposal_id"]},
            blocking=True,
        )
    assert err.value.translation_key == "session_changed"
    # ... and after 5 minutes.
    response = await hass.services.async_call(
        c.DOMAIN, "estimate_anchor", target, blocking=True, return_response=True
    )
    clock.tick(301)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            c.DOMAIN,
            "apply_anchor_estimate",
            {**target, "proposal_id": response["proposal_id"]},
            blocking=True,
        )
    assert err.value.translation_key == "proposal_expired"
    for i in range(6):
        await move(hass, clock, 270 + 35 * math.sin(2 * math.pi * 10 * i / 300), 24, dt=10)
    # Apply moves the centre only, like set_anchor, and forgets the trends.
    response = await hass.services.async_call(
        c.DOMAIN, "estimate_anchor", target, blocking=True, return_response=True
    )
    session = runtime.engine.session
    rode, radius = session.rode, runtime.snapshot.radius
    applied = await hass.services.async_call(
        c.DOMAIN,
        "apply_anchor_estimate",
        {**target, "proposal_id": response["proposal_id"]},
        blocking=True,
        return_response=True,
    )
    assert applied == {"shift_m": pytest.approx(20, abs=2), "method": "swing_fit"}
    assert (session.anchor_lat, session.anchor_lon) == (response["latitude"], response["longitude"])
    assert session.center_overridden and session.rode == rode and runtime.snapshot.radius == radius
    assert session.drift_base_lat is None and not runtime.engine.drag_trend.active
    with pytest.raises(ServiceValidationError) as err:  # single use
        await hass.services.async_call(
            c.DOMAIN,
            "apply_anchor_estimate",
            {**target, "proposal_id": response["proposal_id"]},
            blocking=True,
        )
    assert err.value.translation_key == "proposal_expired"
    trace = runtime.recent_decisions()
    action = next(d for d in reversed(trace) if d.get("action") == "apply_anchor_estimate")
    assert action["shift_m"] == pytest.approx(20, abs=2) and action["method"] == "swing_fit"
    from custom_components.anchor_alarm.diagnostics import async_get_config_entry_diagnostics

    diag = await async_get_config_entry_diagnostics(hass, entry)
    proposed = (response["latitude"], response["longitude"])
    assert_no_position(trace, proposed, wrong)
    assert_no_position(diag, proposed, wrong)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_estimate_drag_guard_and_access(
    hass: HomeAssistant, clock: FakeClock, hass_ws_client, hass_admin_user
) -> None:
    import math

    entry = await setup_boat(hass)
    runtime = entry.runtime_data
    target = {"entity_id": eid(hass, "sensor", "alarm_level", entry)}
    await anchor(hass, clock, entry)
    for i in range(100):
        await move(hass, clock, 270 + 35 * math.sin(2 * math.pi * 10 * i / 300), 24, dt=10)
    response = await hass.services.async_call(
        c.DOMAIN, "estimate_anchor", target, blocking=True, return_response=True
    )
    assert response["status"] == "ok"
    # DRIFT? raises while the proposal is open: Apply is refused on the server.
    drift = runtime.engine.drift
    drift.active, drift.drift_m, drift.drift_bearing = True, 12.0, 10.0
    drift.centre = destination(LAT, LON, 10, 12)
    runtime._last_drift_ts = dt_util.utcnow().timestamp()
    runtime.evaluate()
    assert runtime.snapshot.drift_status == c.DRIFT_WARNING
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            c.DOMAIN,
            "apply_anchor_estimate",
            {**target, "proposal_id": response["proposal_id"]},
            blocking=True,
        )
    assert err.value.translation_key == "drag_suspected"
    client = await hass_ws_client(hass)
    result = (await estimate_ws(client, entry))["result"]
    assert result["status"] == "drag_suspected" and result["reasons"] == ["centre_drift"]
    assert "latitude" not in result and "proposal_id" not in result
    # The WS command needs read access to the boat, like the map.
    hass_admin_user.groups = []
    hass_admin_user.mock_policy({})
    client = await hass_ws_client(hass)
    msg = await estimate_ws(client, entry)
    assert not msg["success"] and msg["error"]["code"] == "unauthorized"
    assert await hass.config_entries.async_unload(entry.entry_id)
