"""Alarm outputs: switch sirens, horns, lights or helpers on while the alarm is active."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
import logging
from typing import TYPE_CHECKING

from homeassistant.const import SERVICE_TURN_OFF, SERVICE_TURN_ON, STATE_OFF, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from . import const as c
from .models import Snapshot

if TYPE_CHECKING:
    from .runtime import BoatRuntime

_LOGGER = logging.getLogger(__name__)

# Entities that exist only while alarm outputs are configured.
OUTPUT_ENTITIES = ((Platform.BINARY_SENSOR, "alarm_outputs_active"), (Platform.BUTTON, "acknowledge_alarm"))
FAULT_MISSING = "missing"
FAULT_FAILED = "failed"
FAULT_TIMEOUT = "timeout"


class AlarmOutputs:
    """Drive the configured output entities from the alarm level.

    An episode starts when the level reaches the configured threshold and ends when it drops
    below it (Lift ends it too: the level goes off). The outputs are switched on at the start of an
    episode and off when it ends or is acknowledged, only on these edges, so a manual change in
    between is respected. Only entities that were off before are recorded as owned and switched off
    again. The owned list and the acknowledged level live in the Session, so a restart restores them.
    """

    def __init__(self, hass: HomeAssistant, runtime: BoatRuntime) -> None:
        """Initialize."""
        self.hass = hass
        self.runtime = runtime
        self.owned: list[str] = []
        # Highest level acknowledged in the current episode; None when not acknowledged.
        self.acked: str | None = None
        self.in_episode = False
        # Applied on/off state; None until the first evaluation after Home Assistant has started.
        self.active: bool | None = None
        self.faults: dict[str, str] = {}
        self._call_faults: dict[str, str] = {}
        self._entities: list[str] = []
        self._ready = False
        self._lock = asyncio.Lock()
        self._pulsing: set[str] = set()
        self._pulse_cancel: Callable[[], None] | None = None
        self._unsub_states: Callable[[], None] | None = None
        self._entities_present = False
        self.platform_adders: list[Callable[[], None]] = []

    # ------------------------------------------------------------------ config
    @property
    def entities(self) -> list[str]:
        """Configured output entity ids."""
        return list(self.runtime.entry.options.get(c.CONF_ALARM_OUTPUTS) or [])

    @property
    def configured(self) -> bool:
        """True when at least one output entity is configured."""
        return bool(self.entities)

    @property
    def threshold(self) -> str:
        """Level that starts an episode: critical, or warning (warning and critical)."""
        level = self.runtime.entry.options.get(c.CONF_ALARM_OUTPUTS_LEVEL)
        return c.LEVEL_WARNING if level == c.LEVEL_WARNING else c.LEVEL_CRITICAL

    @property
    def can_acknowledge(self) -> bool:
        """True while the outputs are on for an episode that has not been acknowledged."""
        return self.active is True

    @property
    def _issue_id(self) -> str:
        return f"alarm_output_missing_{self.runtime.entry.entry_id}"

    # ------------------------------------------------------------------ lifecycle
    @callback
    def setup(self) -> None:
        """Restore from the Session and watch the configured entities."""
        session = self.runtime.engine.session
        self.owned = [e for e in session.outputs_owned if isinstance(e, str)]
        self.acked = session.outputs_acked_episode if session.outputs_acked_episode in c.LEVEL_RANK else None
        self.in_episode = bool(self.owned or self.acked)
        self._entities = self.entities
        self._entities_present = self.configured
        self._subscribe()
        if self.hass.is_running:
            self.check()

    @callback
    def start(self) -> None:
        """Home Assistant has started: check the entities and restore the outputs."""
        self._ready = True
        self.check()
        self.update(self.runtime.snapshot)

    @callback
    def unload(self) -> None:
        """Stop watching; the outputs are left as they are and restored after a restart."""
        if self._unsub_states is not None:
            self._unsub_states()
            self._unsub_states = None
        if self._pulse_cancel is not None:
            self._pulse_cancel()
            self._pulse_cancel = None
        self._ready = False
        ir.async_delete_issue(self.hass, c.DOMAIN, self._issue_id)

    @callback
    def _subscribe(self) -> None:
        if self._unsub_states is not None:
            self._unsub_states()
            self._unsub_states = None
        if self._entities:
            self._unsub_states = async_track_state_change_event(
                self.hass, self._entities, self._state_changed
            )

    @callback
    def _state_changed(self, _event: Event) -> None:
        self.check()

    @callback
    def apply_options(self) -> None:
        """Apply a changed entity list live; the threshold applies on the next update."""
        new = self.entities
        removed = [e for e in self.owned if e not in new]
        if removed:
            self.owned = [e for e in self.owned if e in new]
            self._call(SERVICE_TURN_OFF, removed)
        added = [e for e in new if e not in self._entities]
        self._entities = new
        self._call_faults = {e: f for e, f in self._call_faults.items() if e in new}
        self._subscribe()
        self.check()
        if self.active and added:
            self._turn_on(added)
        if not new:
            self.active = False if self._ready else None
            self.in_episode = False
            self.acked = None
        self._sync_entities()
        self.sync_session()

    @callback
    def _sync_entities(self) -> None:
        """Create or remove the outputs entities when outputs are configured or cleared."""
        configured = self.configured
        if configured == self._entities_present:
            return
        self._entities_present = configured
        if configured:
            for add in self.platform_adders:
                add()
            return
        ent_reg = er.async_get(self.hass)
        for platform, key in OUTPUT_ENTITIES:
            unique_id = f"{self.runtime.entry.entry_id}:{key}"
            if entity_id := ent_reg.async_get_entity_id(platform, c.DOMAIN, unique_id):
                ent_reg.async_remove(entity_id)

    # ------------------------------------------------------------------ evaluation
    def _in_episode(self, snap: Snapshot) -> bool:
        level = snap.level
        if level == c.LEVEL_WARNING and set(snap.reasons) <= {c.REASON_POSITION_PENDING}:
            # An unconfirmed excursion alone doesn't start an episode (it isn't announced either).
            return self.in_episode and self.threshold == c.LEVEL_WARNING
        return c.LEVEL_RANK.get(level, 0) >= c.LEVEL_RANK[self.threshold]

    @callback
    def update(self, snap: Snapshot) -> None:
        """Follow the alarm level; switch the outputs on the edges only."""
        if not self._entities:
            self.in_episode = False
            self.acked = None
            self.sync_session()
            return
        in_episode = self._in_episode(snap)
        if not in_episode:
            self.acked = None
        elif self.acked is not None and c.LEVEL_RANK.get(snap.level, 0) > c.LEVEL_RANK[self.acked]:
            self.acked = None  # escalated past the acknowledged level: on again
        self.in_episode = in_episode
        desired = in_episode and self.acked is None
        if self._ready and desired != self.active:
            _LOGGER.debug(
                "Alarm outputs %s: level=%s threshold=%s",
                "on" if desired else "off",
                snap.level,
                self.threshold,
            )
            self.active = desired
            if desired:
                self._turn_on(self._entities)
            else:
                self._turn_off_owned()
        self.sync_session()

    @callback
    def acknowledge(self, level: str) -> None:
        """Switch the outputs off for this episode; the alarm itself is unchanged."""
        self.acked = level if level in c.LEVEL_RANK else c.LEVEL_CRITICAL
        self.update(self.runtime.snapshot)

    @callback
    def sync_session(self) -> None:
        """Copy the outputs state into the current Session and save it when it changed."""
        session = self.runtime.engine.session
        if session.outputs_owned == self.owned and session.outputs_acked_episode == self.acked:
            return
        session.outputs_owned = list(self.owned)
        session.outputs_acked_episode = self.acked
        self.runtime.save_session_soon()

    # ------------------------------------------------------------------ switching
    @callback
    def _turn_on(self, entity_ids: list[str]) -> None:
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            was_off = entity_id in self._pulsing or (state is not None and state.state == STATE_OFF)
            if was_off and entity_id not in self.owned:
                self.owned.append(entity_id)
        self._call(SERVICE_TURN_ON, entity_ids)

    @callback
    def _turn_off_owned(self) -> None:
        owned, self.owned = self.owned, []
        if owned:
            self._call(SERVICE_TURN_OFF, owned)

    @callback
    def _call(self, service: str, entity_ids: list[str]) -> None:
        if not entity_ids:
            return
        self.runtime.entry.async_create_background_task(
            self.hass, self._async_call(service, list(entity_ids)), f"{c.DOMAIN}_outputs_{service}"
        )

    async def _async_call(self, service: str, entity_ids: list[str]) -> None:
        async with self._lock:
            results = await asyncio.gather(*(self._async_call_one(service, e) for e in entity_ids))
        changed = False
        for entity_id, fault in zip(entity_ids, results, strict=True):
            if fault == FAULT_MISSING:
                changed = True  # the state check reports it
            elif fault is None and entity_id in self._call_faults:
                del self._call_faults[entity_id]
                changed = True
            elif fault is not None and entity_id in self._entities:
                changed |= self._call_faults.get(entity_id) != fault
                self._call_faults[entity_id] = fault
        if changed:
            self.check()

    async def _async_call_one(self, service: str, entity_id: str) -> str | None:
        domain = entity_id.split(".", 1)[0]
        if self.hass.states.get(entity_id) is None:
            return FAULT_MISSING
        try:
            async with asyncio.timeout(c.OUTPUT_CALL_TIMEOUT_S):
                await self.hass.services.async_call(domain, service, {"entity_id": entity_id}, blocking=True)
        except TimeoutError:
            _LOGGER.warning("Alarm output %s timed out (%s)", service, entity_id)
            return FAULT_TIMEOUT
        except Exception as err:  # an output must never break the watch
            _LOGGER.warning("Alarm output %s failed (%s): %s", service, entity_id, type(err).__name__)
            return FAULT_FAILED
        return None

    # ------------------------------------------------------------------ test pulse
    @callback
    def pulse(self) -> bool:
        """Switch the outputs that are off on for a few seconds; True when any was pulsed."""
        ids = [
            e
            for e in self._entities
            if e not in self._pulsing
            and (state := self.hass.states.get(e)) is not None
            and state.state == STATE_OFF
        ]
        self.check()
        if not ids:
            return False
        _LOGGER.debug("Alarm outputs test pulse: count=%d", len(ids))
        self._pulsing.update(ids)
        self._call(SERVICE_TURN_ON, ids)

        @callback
        def _end(_now: datetime) -> None:
            self._pulse_cancel = None
            off = [e for e in ids if e not in self.owned]
            self._pulsing.difference_update(ids)
            self._call(SERVICE_TURN_OFF, off)

        if self._pulse_cancel is not None:
            self._pulse_cancel()
        self._pulse_cancel = async_call_later(self.hass, c.OUTPUT_PULSE_S, _end)
        return True

    # ------------------------------------------------------------------ faults
    @callback
    def check(self) -> None:
        """Refresh output faults and the repair issue."""
        faults = {e: FAULT_MISSING for e in self._entities if self.hass.states.get(e) is None}
        for entity_id, fault in self._call_faults.items():
            if entity_id in self._entities:
                faults.setdefault(entity_id, fault)
        if faults == self.faults:
            return
        self.faults = faults
        _LOGGER.debug("Alarm output faults: %s", sorted(faults.values()))
        if faults:
            ir.async_create_issue(
                self.hass,
                c.DOMAIN,
                self._issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="alarm_output_missing",
                translation_placeholders={
                    "boat": self.runtime.boat_name,
                    "entities": ", ".join(sorted(faults)),
                },
            )
        else:
            ir.async_delete_issue(self.hass, c.DOMAIN, self._issue_id)
        self.runtime.notify_state_changed()
