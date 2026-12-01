"""Host Vitals: lightweight system performance sensors read straight from /proc."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from . import excludes, services
from .const import DOMAIN
from .coordinator import HostVitalsCoordinator

PLATFORMS = [Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type HostVitalsConfigEntry = ConfigEntry[HostVitalsCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    services.async_register(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HostVitalsConfigEntry) -> bool:
    _remove_report_buttons(hass, entry)
    coordinator = HostVitalsCoordinator(hass, entry)
    await coordinator.async_prime()
    entry.async_on_unload(coordinator.async_stop_probe)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(coordinator.async_clear_repairs)
    entry.async_on_unload(async_at_started(hass, coordinator.async_hass_started))
    entry.async_create_background_task(
        hass, coordinator.async_seed_trends(), "host_vitals seed trends"
    )
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    # Keep packages/host_vitals_recorder.yaml in step with the aggregates.
    await excludes.async_sync(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HostVitalsConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload(hass: HomeAssistant, entry: HostVitalsConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: HostVitalsConfigEntry) -> None:
    """Host Vitals removed: take our packages file with it."""
    await excludes.async_remove_file(hass)


def _remove_report_buttons(hass: HomeAssistant, entry: HostVitalsConfigEntry) -> None:
    """0.7.0 moved the reports into Configure; drop the old report buttons."""
    registry = er.async_get(hass)
    for key in ("recorder_report", "storage_report"):
        if entity_id := registry.async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_{key}"):
            registry.async_remove(entity_id)
