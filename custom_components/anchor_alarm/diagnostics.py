"""Diagnostics for Smart Anchor Alarm."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import const as c, dashboard
from .runtime import AnchorConfigEntry
from .storage import SAMPLES_VERSION, SESSION_VERSION

TO_REDACT = {
    *c.INPUT_KEYS,
    "latitude",
    "longitude",
    "drop_lat",
    "drop_lon",
    "anchor_lat",
    "anchor_lon",
    "set_lat",
    "set_lon",
    "drift_base_lat",
    "drift_base_lon",
    "bow_lat",
    "bow_lon",
    "bearing_to_anchor",
    "set_bearing",
    "fixed_bearing",
    "sector_axis",
    "axis",
    "true_heading",
    "wind_dir",
    "wind_ref",
    "name",
    "tracker",
    "notify_targets",
    "alarm_outputs",
    "outputs_owned",
    "session_id",
}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: AnchorConfigEntry) -> dict[str, Any]:
    """Return redacted diagnostics."""
    runtime = entry.runtime_data
    snap = asdict(runtime.snapshot)
    engine = runtime.engine
    now = runtime.now()
    return async_redact_data(
        {
            "entry": {"data": dict(entry.data), "options": dict(entry.options)},
            "settings": asdict(engine.settings),
            "session": engine.session.as_dict(),
            "snapshot": snap,
            "recent_decisions": runtime.recent_decisions(),
            "inputs": {
                key: {"age": round(now - reading.mono, 1)} for key, reading in engine.readings.items()
            },
            "unavailable_inputs": sorted(runtime.unavailable_inputs),
            "unitless_inputs": sorted(runtime.unitless_inputs),
            "gps_freshness": {
                "source": runtime.receiver_clock.source,
                "last_verdict": runtime.receiver_clock.last_verdict,
                "stale_reports": runtime.stale_reports,
                "fallbacks_to_report_time": runtime.receiver_clock.fallbacks,
                "returns_to_receiver_clock": runtime.receiver_clock.returns,
            },
            "magnetic_variation": {
                "source": runtime.snapshot.variation_source,
                **(
                    engine.variation.diagnostics()
                    if hasattr(engine.variation, "diagnostics")
                    else {"variation_deg": None, "computed_for_time": None, "computed_near": None}
                ),
            },
            "notifications": {
                "targets": len(runtime.notifier.targets),
                "failed": len(runtime.notifier.failed),
                "missing": len(runtime.notifier.missing),
                "last_error": runtime.notifier.last_error,
            },
            "outputs": {
                "configured": len(runtime.outputs.entities),
                "threshold": runtime.outputs.threshold,
                "active": runtime.outputs.active,
                "episode_active": runtime.outputs.in_episode,
                "acknowledged": runtime.outputs.acked,
                "owned": len(runtime.outputs.owned),
                "faults": sorted(runtime.outputs.faults.values()),
            },
            "samples": {
                "count": len(runtime.samples.samples),
                "fault": runtime.samples_fault,
            },
            "rolling_track": runtime.track.diagnostics(dt_util.utcnow().timestamp()),
            "ais_enabled": runtime.ais_enabled,
            "ais": runtime.ais.diagnostics() if runtime.ais is not None else None,
            "store_fault": runtime.store_fault,
            "storage_versions": {"session": SESSION_VERSION, "samples": SAMPLES_VERSION},
            "frontend_registered": dashboard.is_registered(hass),
        },
        TO_REDACT,
    )
