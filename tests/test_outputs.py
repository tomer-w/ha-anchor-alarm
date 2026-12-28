"""Alarm outputs: sirens, horns, lights or helpers switched by the alarm level."""

from __future__ import annotations

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service

from custom_components.anchor_alarm import const as c

from .conftest import FakeClock, setup_boat
from .test_init import _go_critical, anchor, eid, move, press

SIREN = "switch.siren"
LIGHT = "light.deck"
HORN = "siren.horn"
HELPER = "input_boolean.alarm"


def fake_outputs(hass: HomeAssistant, states: dict[str, str], fail: set[str] | None = None) -> list:
    """Register turn_on/turn_off for every output domain; they record the call and switch the state."""
    calls: list[tuple[str, str]] = []
    failing = fail or set()

    def make(service: str):
        async def handler(call: ServiceCall) -> None:
            entity_id = call.data["entity_id"]
            calls.append((service, entity_id))
            if entity_id in failing:
                raise HomeAssistantError("relay offline")
            hass.states.async_set(entity_id, "on" if service == "turn_on" else "off")

        return handler

    for domain in c.OUTPUT_DOMAINS:
        for service in ("turn_on", "turn_off"):
            hass.services.async_register(domain, service, make(service))
    for entity_id, state in states.items():
        hass.states.async_set(entity_id, state)
    return calls


async def settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


def calls_of(calls: list, service: str) -> set[str]:
    return {entity_id for name, entity_id in calls if name == service}


async def stale(hass: HomeAssistant, clock: FakeClock, seconds: float) -> None:
    clock.tick(seconds)
    async_fire_time_changed(hass)
    await settle(hass)


async def test_outputs_follow_the_critical_episode_on_the_edges_only(
    hass: HomeAssistant, clock: FakeClock
) -> None:
    entry = await setup_boat(hass, options={c.CONF_ALARM_OUTPUTS: [SIREN, LIGHT, HORN, HELPER]})
    calls = fake_outputs(hass, {SIREN: "off", LIGHT: "off", HORN: "on", HELPER: "off"})
    await settle(hass)
    rt = entry.runtime_data
    active = eid(hass, "binary_sensor", "alarm_outputs_active", entry)
    ack = eid(hass, "button", "acknowledge_alarm", entry)
    assert hass.states.get(active).state == "off"
    assert hass.states.get(ack).state == "unavailable"
    await _go_critical(hass, clock, entry)
    await settle(hass)
    assert calls_of(calls, "turn_on") == {SIREN, LIGHT, HORN, HELPER}  # all four domains
    assert rt.engine.session.outputs_owned == [SIREN, LIGHT, HELPER]  # the horn was on already
    assert hass.states.get(active).state == "on"
    assert hass.states.get(ack).state != "unavailable"

    # A manual change during the episode is respected: not switched on again.
    hass.states.async_set(SIREN, "off")
    calls.clear()
    for _ in range(3):
        await move(hass, clock, 270, 52)
    await settle(hass)
    assert not calls
    assert hass.states.get(SIREN).state == "off"

    # Back inside: critical becomes warning, below the threshold, so the owned outputs go off.
    for _ in range(6):
        await move(hass, clock, 270, 20)
    await settle(hass)
    assert rt.snapshot.level == c.LEVEL_WARNING
    assert calls_of(calls, "turn_off") == {SIREN, LIGHT, HELPER}
    assert calls_of(calls, "turn_on") == set()
    assert hass.states.get(HORN).state == "on"  # not owned: left alone
    assert rt.engine.session.outputs_owned == []
    assert hass.states.get(active).state == "off"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_acknowledge_turns_outputs_off_but_keeps_the_alarm(
    hass: HomeAssistant, clock: FakeClock
) -> None:
    notify = async_mock_service(hass, "notify", "phone")
    entry = await setup_boat(hass, options={c.CONF_ALARM_OUTPUTS: [SIREN], c.CONF_NOTIFY_TARGETS: ["phone"]})
    calls = fake_outputs(hass, {SIREN: "off"})
    await settle(hass)
    rt = entry.runtime_data
    level = eid(hass, "sensor", "alarm_level", entry)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(c.DOMAIN, "acknowledge_alarm", {"entity_id": level}, blocking=True)
    assert err.value.translation_key == "nothing_to_acknowledge"
    await _go_critical(hass, clock, entry)
    await settle(hass)
    assert hass.states.get(SIREN).state == "on"
    sent = len(notify)
    await press(hass, eid(hass, "button", "acknowledge_alarm", entry))
    await settle(hass)
    assert hass.states.get(SIREN).state == "off"
    assert calls[-1] == ("turn_off", SIREN)
    assert hass.states.get(level).state == c.LEVEL_CRITICAL
    assert rt.engine.session.outputs_acked_episode == c.LEVEL_CRITICAL
    assert len(notify) == sent  # no notification of its own
    assert any(d.get("action") == "acknowledge_alarm" for d in rt.recent_decisions())
    assert hass.states.get(eid(hass, "button", "acknowledge_alarm", entry)).state == "unavailable"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(c.DOMAIN, "acknowledge_alarm", {"entity_id": level}, blocking=True)
    # Still critical: acknowledged for this episode, so nothing is switched on again.
    calls.clear()
    for _ in range(3):
        await move(hass, clock, 270, 52)
    await settle(hass)
    assert not calls
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_warning_threshold_rearms_on_escalation(hass: HomeAssistant, clock: FakeClock) -> None:
    entry = await setup_boat(
        hass, options={c.CONF_ALARM_OUTPUTS: [SIREN], c.CONF_ALARM_OUTPUTS_LEVEL: c.LEVEL_WARNING}
    )
    calls = fake_outputs(hass, {SIREN: "off"})
    await settle(hass)
    rt = entry.runtime_data
    level = eid(hass, "sensor", "alarm_level", entry)
    await anchor(hass, clock, entry)
    await stale(hass, clock, 30)  # GPS stale: warning
    assert hass.states.get(level).state == c.LEVEL_WARNING
    assert calls == [("turn_on", SIREN)]
    await hass.services.async_call(c.DOMAIN, "acknowledge_alarm", {"entity_id": level}, blocking=True)
    await settle(hass)
    assert calls[-1] == ("turn_off", SIREN)
    assert rt.engine.session.outputs_acked_episode == c.LEVEL_WARNING
    await stale(hass, clock, 30)  # escalates to critical: on again
    assert hass.states.get(level).state == c.LEVEL_CRITICAL
    assert calls[-1] == ("turn_on", SIREN)
    assert rt.engine.session.outputs_acked_episode is None
    await move(hass, clock, 270, 20)  # fix back: all clear
    await settle(hass)
    assert hass.states.get(level).state == c.LEVEL_OK
    assert calls[-1] == ("turn_off", SIREN)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_snooze_leaves_outputs_on_and_lift_turns_them_off(
    hass: HomeAssistant, clock: FakeClock
) -> None:
    entry = await setup_boat(hass, options={c.CONF_ALARM_OUTPUTS: [SIREN]})
    calls = fake_outputs(hass, {SIREN: "off"})
    await settle(hass)
    level = eid(hass, "sensor", "alarm_level", entry)
    await _go_critical(hass, clock, entry)
    await settle(hass)
    await press(hass, eid(hass, "button", "snooze_alarm", entry))
    await settle(hass)
    assert calls == [("turn_on", SIREN)]
    assert hass.states.get(eid(hass, "binary_sensor", "alarm_outputs_active", entry)).state == "on"
    await hass.services.async_call(c.DOMAIN, "lift", {"entity_id": level, "confirm": True}, blocking=True)
    await settle(hass)
    assert calls[-1] == ("turn_off", SIREN)
    assert entry.runtime_data.engine.session.outputs_owned == []
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_restart_restores_the_outputs(hass: HomeAssistant, clock: FakeClock) -> None:
    entry = await setup_boat(hass, options={c.CONF_ALARM_OUTPUTS: [SIREN]})
    calls = fake_outputs(hass, {SIREN: "off"})
    await settle(hass)
    await _go_critical(hass, clock, entry)
    await settle(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await settle(hass)
    assert calls == [("turn_on", SIREN)]  # unloading leaves them as they are
    hass.states.async_set(SIREN, "off")  # the relay came back off after the restart
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert entry.runtime_data.snapshot.level == c.LEVEL_CRITICAL
    assert calls[-1] == ("turn_on", SIREN)  # the episode is still active: on again
    assert entry.runtime_data.engine.session.outputs_owned == [SIREN]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_restart_after_the_episode_turns_owned_outputs_off(
    hass: HomeAssistant, clock: FakeClock
) -> None:
    entry = await setup_boat(hass, options={c.CONF_ALARM_OUTPUTS: [SIREN, LIGHT]})
    calls = fake_outputs(hass, {SIREN: "on", LIGHT: "on"})
    await settle(hass)
    outputs = entry.runtime_data.outputs
    outputs.owned = [SIREN]  # owned when Home Assistant stopped; the watch is no longer critical
    outputs.sync_session()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert calls == [("turn_off", SIREN)]
    assert hass.states.get(LIGHT).state == "on"
    assert entry.runtime_data.engine.session.outputs_owned == []
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_test_notification_pulses_outputs_that_are_off(
    hass: HomeAssistant, clock: FakeClock, freezer
) -> None:
    from datetime import timedelta

    async_mock_service(hass, "notify", "phone")
    entry = await setup_boat(
        hass, options={c.CONF_ALARM_OUTPUTS: [SIREN, LIGHT], c.CONF_NOTIFY_TARGETS: ["phone"]}
    )
    calls = fake_outputs(hass, {SIREN: "off", LIGHT: "on"})
    await settle(hass)
    level = eid(hass, "sensor", "alarm_level", entry)
    await hass.services.async_call(c.DOMAIN, "test_notification", {"entity_id": level}, blocking=True)
    await settle(hass)
    assert calls == [("turn_on", SIREN)]
    freezer.tick(timedelta(seconds=c.OUTPUT_PULSE_S))
    async_fire_time_changed(hass)
    await settle(hass)
    assert calls == [("turn_on", SIREN), ("turn_off", SIREN)]
    assert hass.states.get(LIGHT).state == "on"
    assert entry.runtime_data.engine.session.outputs_owned == []
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_missing_or_failing_output_sets_fault_and_repair(hass: HomeAssistant, clock: FakeClock) -> None:
    notify = async_mock_service(hass, "notify", "phone")
    ghost = "switch.ghost"
    entry = await setup_boat(
        hass, options={c.CONF_ALARM_OUTPUTS: [SIREN, LIGHT, ghost], c.CONF_NOTIFY_TARGETS: ["phone"]}
    )
    calls = fake_outputs(hass, {SIREN: "off", LIGHT: "off"}, fail={LIGHT})
    await settle(hass)
    fault = eid(hass, "binary_sensor", "watch_fault", entry)
    issue_id = f"alarm_output_missing_{entry.entry_id}"
    state = hass.states.get(fault)
    assert state.state == "on" and state.attributes["output_faults"] == {ghost: "missing"}
    issue = ir.async_get(hass).async_get_issue(c.DOMAIN, issue_id)
    assert issue and issue.translation_key == "alarm_output_missing"
    assert issue.translation_placeholders == {"boat": "Test boat", "entities": ghost}

    await _go_critical(hass, clock, entry)  # evaluation and notifications carry on
    await settle(hass)
    assert any("CRITICAL" in call.data["message"] for call in notify)
    assert calls_of(calls, "turn_on") == {SIREN, LIGHT}
    assert hass.states.get(SIREN).state == "on"
    state = hass.states.get(fault)
    assert state.attributes["output_faults"] == {ghost: "missing", LIGHT: "failed"}
    assert ir.async_get(hass).async_get_issue(c.DOMAIN, issue_id).translation_placeholders["entities"] == (
        f"{LIGHT}, {ghost}"
    )

    # Fixed in the options: the failing light and the missing switch are removed live.
    hass.config_entries.async_update_entry(entry, options={**entry.options, c.CONF_ALARM_OUTPUTS: [SIREN]})
    await settle(hass)
    assert hass.states.get(fault).state == "off"
    assert ir.async_get(hass).async_get_issue(c.DOMAIN, issue_id) is None
    assert ("turn_off", LIGHT) in calls  # owned (it was off), so switched off when removed
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_missing_output_appearing_clears_the_fault(hass: HomeAssistant, clock: FakeClock) -> None:
    entry = await setup_boat(hass, options={c.CONF_ALARM_OUTPUTS: [SIREN]})
    fake_outputs(hass, {})
    await settle(hass)
    fault = eid(hass, "binary_sensor", "watch_fault", entry)
    assert hass.states.get(fault).state == "on"
    hass.states.async_set(SIREN, "off")
    await settle(hass)
    assert hass.states.get(fault).state == "off"
    assert ir.async_get(hass).async_get_issue(c.DOMAIN, f"alarm_output_missing_{entry.entry_id}") is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_outputs_entities_follow_the_option_live(hass: HomeAssistant, clock: FakeClock) -> None:
    entry = await setup_boat(hass)
    calls = fake_outputs(hass, {SIREN: "off"})
    await settle(hass)
    rt = entry.runtime_data
    reg = er.async_get(hass)

    def entity(platform: str, key: str) -> str | None:
        return reg.async_get_entity_id(platform, c.DOMAIN, f"{entry.entry_id}:{key}")

    assert entity("binary_sensor", "alarm_outputs_active") is None
    assert entity("button", "acknowledge_alarm") is None
    await _go_critical(hass, clock, entry)
    hass.config_entries.async_update_entry(entry, options={**entry.options, c.CONF_ALARM_OUTPUTS: [SIREN]})
    await settle(hass)
    assert entry.runtime_data is rt  # applied live, no reload
    assert calls == [("turn_on", SIREN)]  # already critical: on at once
    assert hass.states.get(entity("binary_sensor", "alarm_outputs_active")).state == "on"
    assert hass.states.get(entity("button", "acknowledge_alarm")).state != "unavailable"
    hass.config_entries.async_update_entry(entry, options={**entry.options, c.CONF_ALARM_OUTPUTS: []})
    await settle(hass)
    assert entry.runtime_data is rt
    assert calls[-1] == ("turn_off", SIREN)
    assert entity("binary_sensor", "alarm_outputs_active") is None
    assert entity("button", "acknowledge_alarm") is None
    assert hass.states.get("binary_sensor.test_boat_alarm_outputs_active") is None
    assert await hass.config_entries.async_unload(entry.entry_id)
