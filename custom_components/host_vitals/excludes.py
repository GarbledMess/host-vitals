"""Stop recording the originals of aggregated sensors, via a packages file.

Home Assistant reads the recorder's include/exclude filter from YAML once, at
startup; there is no API to change it at runtime. So Host Vitals writes its
own package file, ``packages/host_vitals_recorder.yaml``:

    recorder:
      exclude:
        entities:
          - sensor.plug_voltage

With ``homeassistant: packages: !include_dir_named packages`` in
configuration.yaml, Home Assistant merges this into the main ``recorder:``
block: the entity list is appended to any existing exclude list and every
other recorder setting is left alone. It takes effect after a restart.

Host Vitals never touches configuration.yaml, and never overwrites a file it
didn't write (it checks for its own header line first).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.hass_dict import HassKey

from .aggregate import CONF_SOURCE, SUBENTRY_AGGREGATE
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CONF_EXCLUDE_SOURCE = "exclude_source"

PACKAGES_DIR = "packages"
FILE_NAME = "host_vitals_recorder.yaml"
HEADER = "# Written by Host Vitals."
_ISSUE_RESTART = "recorder_restart"

# Set once this run has changed the file, so the restart reminder stays up.
_CHANGED: HassKey[bool] = HassKey(f"{DOMAIN}_excludes_changed")


class ExcludeFileError(HomeAssistantError):
    """The packages file can't be written safely."""


def file_path(hass: HomeAssistant) -> Path:
    return Path(hass.config.path(PACKAGES_DIR, FILE_NAME))


def wanted(hass: HomeAssistant) -> list[str]:
    """Sources whose aggregate has "stop recording the original" ticked."""
    return sorted(
        {
            sub.data[CONF_SOURCE]
            for entry in hass.config_entries.async_entries(DOMAIN)
            for sub in entry.subentries.values()
            if sub.subentry_type == SUBENTRY_AGGREGATE and sub.data.get(CONF_EXCLUDE_SOURCE)
        }
    )


def render(entities: list[str]) -> str:
    lines = [
        HEADER,
        "# Lists the sensors whose aggregate has \"Stop recording the original\" ticked.",
        "# Change them in Settings > Devices & services > Host Vitals. Edits here are",
        "# overwritten. Needs `homeassistant: packages: !include_dir_named packages`.",
        "recorder:",
        "  exclude:",
        "    entities:",
        *[f"      - {e}" for e in entities],
        "",
    ]
    return "\n".join(lines)


def _sync_file(path: Path, entities: list[str]) -> bool:
    """Make the file match ``entities``. Returns True if it changed.

    Runs in the executor. Removes the file when the list is empty, so nothing
    of ours is left behind once no aggregate needs it.
    """
    existing: str | None = None
    if path.exists():
        existing = path.read_text(encoding="utf-8")
        if not existing.startswith(HEADER):
            raise ExcludeFileError(
                f"{path} exists but wasn't written by Host Vitals; leaving it alone"
            )
    if not entities:
        if existing is None:
            return False
        path.unlink()
        return True
    if not path.parent.is_dir():
        raise ExcludeFileError(
            f"No {path.parent} folder. Host Vitals only writes into an existing "
            "packages folder (homeassistant: packages: !include_dir_named packages)"
        )
    content = render(entities)
    if content == existing:
        return False
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
    return True


@dataclass
class ExcludeStatus:
    wanted: list[str]
    still_recorded: list[str]  # wanted but the running recorder still records them
    changed_this_run: bool
    error: str | None = None

    @property
    def restart_needed(self) -> bool:
        return bool(self.still_recorded) or self.changed_this_run


def _recorded(hass: HomeAssistant, entity_id: str) -> bool:
    if "recorder" not in hass.config.components:
        return False
    from homeassistant.components.recorder import is_entity_recorded  # noqa: PLC0415

    return is_entity_recorded(hass, entity_id)


async def async_sync(hass: HomeAssistant) -> ExcludeStatus:
    """Write the file if needed, then raise or clear the restart reminder."""
    entities = wanted(hass)
    error = None
    try:
        if await hass.async_add_executor_job(_sync_file, file_path(hass), entities):
            hass.data[_CHANGED] = True
            _LOGGER.info("Wrote %s with %d entities", file_path(hass), len(entities))
    except (ExcludeFileError, OSError) as err:
        error = str(err)
        _LOGGER.error("Can't update the recorder excludes file: %s", err)
    status = ExcludeStatus(
        wanted=entities,
        still_recorded=[e for e in entities if _recorded(hass, e)],
        changed_this_run=hass.data.get(_CHANGED, False),
        error=error,
    )
    if status.restart_needed or error:
        ir.async_create_issue(
            hass,
            DOMAIN,
            _ISSUE_RESTART,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR if error else ir.IssueSeverity.WARNING,
            translation_key="recorder_excludes_error" if error else "recorder_restart",
            translation_placeholders={
                "path": f"{PACKAGES_DIR}/{FILE_NAME}",
                "error": error or "",
                "entities": ", ".join(status.still_recorded) or "none",
            },
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, _ISSUE_RESTART)
    return status


async def async_remove_file(hass: HomeAssistant) -> None:
    """Delete our file (only if it is ours), e.g. when Host Vitals is removed."""
    try:
        if await hass.async_add_executor_job(_sync_file, file_path(hass), []):
            _LOGGER.info("Removed %s; restart to record those entities again", file_path(hass))
    except (ExcludeFileError, OSError) as err:
        _LOGGER.warning("Left %s in place: %s", file_path(hass), err)
