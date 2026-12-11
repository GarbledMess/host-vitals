"""Aggregate sensors: follow a chatty entity and write one value per window.

The source keeps updating as often as it likes. Each aggregate sensor listens
to every source update, but changes its own state only once per window, so the
recorder writes one row per window instead of one per source update.

Numeric sources get average, min and max. The average is time-weighted: each
source value counts for as long as it was the current value, the same way
Home Assistant's long-term statistics compute their mean. Min and max include
the value carried in from the previous window, because that value was still
the reading when the window started.

Every other source (text and enum sensors, on/off entities, covers, climate,
people ...) gets most common, last, changes and time in state. "Most common"
is time-weighted too: the state that was current for the longest part of the
window, so a one-second blip never wins.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
import math
from typing import Any

from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_FRIENDLY_NAME,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers.event import async_track_state_change_event, async_track_utc_time_change
from homeassistant.util import dt as dt_util

SUBENTRY_AGGREGATE = "aggregate"

CONF_SOURCE = "source"
CONF_STATS = "stats"
CONF_WINDOW = "window"
# Copied from the source when the aggregate is set up, so the aggregates have
# the right unit from the first state, even if the source loads after us.
CONF_UNIT = "unit"
CONF_DEVICE_CLASS = "device_class"
CONF_NAME = "name"
CONF_PRECISION = "precision"
# "number" or "state". Aggregates from before 0.8.0 have none: numeric.
CONF_KIND = "kind"
# The state that "time in state" times, e.g. "on".
CONF_TARGET = "target"

KIND_NUMBER = "number"
KIND_STATE = "state"

STAT_AVG = "avg"
STAT_MIN = "min"
STAT_MAX = "max"
STATS = (STAT_AVG, STAT_MIN, STAT_MAX)

STAT_MODE = "mode"
STAT_LAST = "last"
STAT_CHANGES = "changes"
STAT_TIME_IN = "time_in"
STATE_STATS = (STAT_MODE, STAT_LAST, STAT_CHANGES, STAT_TIME_IN)

ALL_STATS = STATS + STATE_STATS
STATS_FOR = {KIND_NUMBER: STATS, KIND_STATE: STATE_STATS}
DEFAULT_STAT = {KIND_NUMBER: STAT_AVG, KIND_STATE: STAT_MODE}
# Sensor values that hold a number (the rest hold a state as text).
NUMERIC_STATS = (*STATS, STAT_CHANGES, STAT_TIME_IN)

STAT_LABELS = {
    STAT_AVG: "average",
    STAT_MIN: "min",
    STAT_MAX: "max",
    STAT_MODE: "most common",
    STAT_LAST: "last",
    STAT_CHANGES: "changes",
    STAT_TIME_IN: "time in state",
}


def stat_label(stat: str, target: str | None = None) -> str:
    """The value's name, e.g. "average" or "time on"."""
    if stat == STAT_TIME_IN and target:
        return f"time {target}" if target in ("on", "off") else f"time in {target}"
    return STAT_LABELS[stat]

# Whole minutes that divide an hour, so windows line up with the clock
# (a 5 min window closes at :00, :05, :10 ...).
WINDOWS = (1, 5, 10, 15, 30, 60)
DEFAULT_WINDOW = 5

# Source state classes that make no sense to average: counters only go up.
COUNTER_STATE_CLASSES = ("total", "total_increasing")

# Domains whose state can be a number. Everything else is a state.
NUMERIC_DOMAINS = ("sensor", "number", "input_number")

# Known states for "time in state", for domains that don't list theirs in an
# attribute (enum sensors, selects and climate do).
DOMAIN_STATES: dict[str, tuple[str, ...]] = {
    "alarm_control_panel": (
        "disarmed", "armed_home", "armed_away", "armed_night", "armed_vacation",
        "armed_custom_bypass", "pending", "arming", "disarming", "triggered",
    ),
    "binary_sensor": ("on", "off"),
    "cover": ("open", "closed", "opening", "closing"),
    "device_tracker": ("home", "not_home"),
    "fan": ("on", "off"),
    "humidifier": ("on", "off"),
    "input_boolean": ("on", "off"),
    "lawn_mower": ("mowing", "docked", "paused", "returning", "error"),
    "light": ("on", "off"),
    "lock": ("locked", "unlocked", "locking", "unlocking", "jammed", "open", "opening"),
    "media_player": ("playing", "paused", "idle", "on", "off", "standby", "buffering"),
    "person": ("home", "not_home"),
    "remote": ("on", "off"),
    "siren": ("on", "off"),
    "switch": ("on", "off"),
    "vacuum": ("cleaning", "docked", "idle", "paused", "returning", "error"),
    "valve": ("open", "closed", "opening", "closing"),
    "water_heater": ("off", "eco", "electric", "gas", "heat_pump", "high_demand", "performance"),
}


def parse(state: str | None) -> float | None:
    """A finite number, or None for unknown/unavailable/text."""
    if state is None or state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    try:
        value = float(state)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def parse_state(state: str | None) -> str | None:
    """The state as text, or None for unknown/unavailable."""
    if state is None or state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    return state


def source_kind(state: State) -> str | None:
    """KIND_NUMBER, KIND_STATE, or None when it can't be told right now.

    A sensor counts as numeric when its state is a number, or, while it is
    unknown/unavailable, when it has a unit or state class. Enum sensors and
    every other domain are states.
    """
    if state.domain not in NUMERIC_DOMAINS:
        return KIND_STATE
    if state.attributes.get(ATTR_DEVICE_CLASS) == "enum":
        return KIND_STATE
    if parse(state.state) is not None:
        return KIND_NUMBER
    if parse_state(state.state) is not None:
        return KIND_STATE
    if state.attributes.get("state_class") or state.attributes.get(ATTR_UNIT_OF_MEASUREMENT):
        return KIND_NUMBER
    return None


def known_states(state: State) -> list[str]:
    """States the source can have, for the "time in state" picker."""
    found: list[str] = []
    for attr in ("options", "hvac_modes"):
        value = state.attributes.get(attr)
        if isinstance(value, (list, tuple)):
            found.extend(str(v) for v in value)
    if not found:
        found.extend(DOMAIN_STATES.get(state.domain, ()))
    if (current := parse_state(state.state)) is not None and current not in found:
        found.append(current)
    return found


def default_target(state: State) -> str | None:
    """"on" where the source has it, else its current state."""
    options = known_states(state)
    for preferred in ("on", "home", "open", "playing"):
        if preferred in options:
            return preferred
    return parse_state(state.state) or (options[0] if options else None)


def decimals(state: str) -> int:
    """How many decimals the source writes, e.g. "230.4" -> 1."""
    if "e" in state.lower() or "." not in state:
        return 0
    return len(state.split(".", 1)[1])


@dataclass
class Window:
    """Running min, max and time-weighted mean for one window."""

    start: datetime
    value: float | None = None  # current source value (None = no number)
    since: datetime | None = None  # when ``value`` became current
    weighted: float = 0.0  # sum of value * seconds
    seconds: float = 0.0  # seconds covered by a number
    low: float | None = None
    high: float | None = None
    samples: int = 0  # numeric source updates inside the window

    def __post_init__(self) -> None:
        if self.since is None:
            self.since = self.start

    def _accumulate(self, until: datetime) -> None:
        """Count the current value up to ``until``.

        A value counts towards min and max only if it was the reading for
        some time inside the window, so a value carried in from the previous
        window that is replaced right at the start doesn't show up.
        """
        if self.value is not None and self.since is not None and until > self.since:
            secs = (until - self.since).total_seconds()
            self.weighted += self.value * secs
            self.seconds += secs
            self._include(self.value)

    def update(self, at: datetime, value: float | None) -> None:
        at = max(at, self.start)
        self._accumulate(at)
        self.value, self.since = value, at
        if value is not None:
            self.samples += 1

    def _include(self, value: float) -> None:
        self.low = value if self.low is None else min(self.low, value)
        self.high = value if self.high is None else max(self.high, value)

    def close(self, end: datetime) -> dict[str, float | None]:
        """Finish at ``end``; return the stats (None where there was no number)."""
        self._accumulate(end)
        if self.seconds > 0:
            avg: float | None = self.weighted / self.seconds
        else:
            # Only a number that arrived exactly at the end, or nothing at all.
            avg = self.value
            if self.value is not None:
                self._include(self.value)
        return {STAT_AVG: avg, STAT_MIN: self.low, STAT_MAX: self.high}

    def next(self, end: datetime) -> Window:
        """The following window, starting with the value carried over."""
        return Window(start=end, value=self.value, since=end)


@dataclass
class StateWindow:
    """Time per state, changes and the last state for one window.

    Unknown and unavailable don't count as states: they add no time, aren't
    counted as changes, and "on -> unavailable -> on" is no change at all.
    """

    start: datetime
    target: str | None = None  # the state "time in state" times
    value: str | None = None  # current state (None = unknown/unavailable)
    since: datetime | None = None
    last_valid: str | None = None  # last real state, carried across windows
    durations: dict[str, float] = field(default_factory=dict)
    changes: int = 0

    def __post_init__(self) -> None:
        if self.since is None:
            self.since = self.start
        if self.value is not None:
            self.last_valid = self.value

    def _accumulate(self, until: datetime) -> None:
        if self.value is not None and self.since is not None and until > self.since:
            secs = (until - self.since).total_seconds()
            self.durations[self.value] = self.durations.get(self.value, 0.0) + secs

    def update(self, at: datetime, value: str | None) -> None:
        at = max(at, self.start)
        self._accumulate(at)
        if value is not None:
            if self.last_valid is not None and value != self.last_valid:
                self.changes += 1
            self.last_valid = value
        self.value, self.since = value, at

    def close(self, end: datetime) -> dict[str, Any]:
        """Finish at ``end``; None where the source never had a real state."""
        self._accumulate(end)
        durations = dict(self.durations)
        if not durations and self.value is not None:
            # Only a state that arrived exactly at the end.
            durations = {self.value: 0.0}
        if not durations and not self.changes:
            return dict.fromkeys(STATE_STATS)
        total = sum(durations.values())
        # Longest first; a tie goes to the state that is current now.
        mode = max(durations, key=lambda s: (durations[s], s == self.value))
        if self.target is None:
            time_in: float | None = None
        elif total > 0:
            time_in = 100 * durations.get(self.target, 0.0) / total
        else:
            time_in = 100.0 if self.value == self.target else 0.0
        return {
            STAT_MODE: mode,
            # The state at the end; if the source has just gone unavailable,
            # the last real state it had in this window.
            STAT_LAST: self.value if self.value is not None else self.last_valid,
            STAT_CHANGES: self.changes,
            STAT_TIME_IN: time_in,
        }

    def next(self, end: datetime) -> StateWindow:
        """The following window, starting with the state carried over."""
        return StateWindow(
            start=end, target=self.target, value=self.value, since=end, last_valid=self.last_valid
        )


@dataclass
class SourceInfo:
    """What the aggregates copy from the source's state."""

    name: str
    unit: str | None = None
    device_class: str | None = None
    precision: int = 0

    def update(self, state: State) -> None:
        self.name = state.attributes.get(ATTR_FRIENDLY_NAME) or self.name
        self.unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        self.device_class = state.attributes.get(ATTR_DEVICE_CLASS)
        if parse(state.state) is not None:
            self.precision = max(self.precision, min(decimals(state.state), 6))


@dataclass
class AggregateTracker:
    """Follows one source and closes a window every ``window`` minutes.

    Each listener is called once per window with the closed window's stats:
    numbers for a numeric source, see ``StateWindow.close`` for the rest.
    """

    hass: HomeAssistant
    source: str
    window: int
    kind: str = KIND_NUMBER
    target: str | None = None
    listeners: list[Callable[[dict[str, Any]], None]] = field(default_factory=list)
    info: SourceInfo = field(init=False)
    current: Window | StateWindow = field(init=False)
    _unsubs: list[CALLBACK_TYPE] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        self.info = SourceInfo(name=self.source)
        now = dt_util.utcnow()
        if self.kind == KIND_STATE:
            self.current = StateWindow(start=now, target=self.target)
        else:
            self.current = Window(start=now)
        if (state := self.hass.states.get(self.source)) is not None:
            self.info.update(state)
            # Started part-way through a window: count from now, not from the
            # source's last change (which may be hours before we existed).
            if isinstance(self.current, StateWindow):
                self.current.value = self.current.last_valid = self._value(state)
            else:
                self.current.update(now, self._value(state))
                self.current.samples = 0

    def _value(self, state: State) -> Any:
        if self.kind == KIND_STATE:
            return parse_state(state.state)
        return parse(state.state)

    @callback
    def async_start(self) -> None:
        self._unsubs.append(
            async_track_state_change_event(self.hass, [self.source], self._on_source)
        )
        if self.window >= 60:
            kwargs: dict[str, Any] = {"minute": 0, "second": 0}
        else:
            kwargs = {"minute": f"/{self.window}", "second": 0}
        self._unsubs.append(async_track_utc_time_change(self.hass, self._on_tick, **kwargs))

    @callback
    def async_stop(self) -> None:
        while self._unsubs:
            self._unsubs.pop()()

    @callback
    def _on_source(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if new is None:  # source removed
            self.current.update(event.time_fired, None)
            return
        self.info.update(new)
        self.current.update(new.last_updated, self._value(new))

    @callback
    def _on_tick(self, now: datetime) -> None:
        end = now.replace(microsecond=0)
        stats = self.current.close(end)
        self.current = self.current.next(end)
        for listener in self.listeners:
            listener(stats)
