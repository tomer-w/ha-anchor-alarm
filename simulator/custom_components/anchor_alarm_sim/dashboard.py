"""Serve the simulator dashboard strategy."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
STATIC_URL = f"/{DOMAIN}_static"
FRONTEND_DIR = Path(__file__).parent / "frontend"


def frontend_digest() -> str:
    """Short hash of the served frontend files (names and contents)."""
    digest = hashlib.sha256()
    for path in sorted(p for p in FRONTEND_DIR.rglob("*") if p.is_file()):
        digest.update(path.relative_to(FRONTEND_DIR).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


async def async_register_frontend(hass: HomeAssistant) -> None:
    """Register static assets; never fail setup on presentation errors."""
    key = f"{DOMAIN}_frontend"
    if hass.data.get(key):
        return
    try:
        if hass.http is not None:
            await hass.http.async_register_static_paths(
                [StaticPathConfig(STATIC_URL, str(FRONTEND_DIR), cache_headers=True)]
            )
        if "frontend" in hass.config.components:
            from homeassistant.components.frontend import add_extra_js_url

            # The manifest version plus a hash of the files busts the long-lived cache, also for
            # frontend changes between releases; nested modules inherit ?v=.
            version = (await async_get_integration(hass, DOMAIN)).version
            digest = await hass.async_add_executor_job(frontend_digest)
            add_extra_js_url(hass, f"{STATIC_URL}/anchor-alarm-sim.js?v={version}-{digest}")
    except Exception:
        _LOGGER.warning("Simulator dashboard assets could not be registered", exc_info=True)
        return
    hass.data[key] = True
