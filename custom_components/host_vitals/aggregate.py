"""Aggregate sensors: follow a chatty sensor and write one value per window.

The source keeps updating as often as it likes. Each aggregate sensor listens
to every source update, but changes its own state only once per window, so the
recorder writes one row per window instead of one per source update.

The average is time-weighted: each source value counts for as long as it was
the current value, the same way Home Assistant's long-term statistics compute
their mean. Min and max include the value carried in from the previous window,
because that value was still the reading when the window started.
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
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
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

STAT_AVG = "avg"
STAT_MIN = "min"
STAT_MAX = "max"
STATS = (STAT_AVG, STAT_MIN, STAT_MAX)
STAT_LABELS = {STAT_AVG: "average", STAT_MIN: "min", STAT_MAX: "max"}

# Whole minutes that divide an hour, so windows line up with the clock
# (a 5 min window closes at :00, :05, :10 ...).
WINDOWS = (1, 5, 10, 15, 30, 60)
DEFAULT_WINDOW = 5

# Source state classes that make no sense to average: counters only go up.
COUNTER_STATE_CLASSES = ("total", "total_increasing")


def parse(state: str | None) -> float | None:
    """A finite number, or None for unknown/unavailable/text."""
    if state is None or state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    try:
        value = float(state)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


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

    Each listener is called once per window with the closed window's stats.
    """

    hass: HomeAssistant
    source: str
    window: int
    listeners: list[Callable[[dict[str, float | None]], None]] = field(default_factory=list)
    info: SourceInfo = field(init=False)
    current: Window = field(init=False)
    _unsubs: list[CALLBACK_TYPE] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        self.info = SourceInfo(name=self.source)
        now = dt_util.utcnow()
        self.current = Window(start=now)
        if (state := self.hass.states.get(self.source)) is not None:
            self.info.update(state)
            self.current.update(now, parse(state.state))
            # Started part-way through a window: count from now, not from the
            # source's last change (which may be hours before we existed).
            self.current.samples = 0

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
        self.current.update(new.last_updated, parse(new.state))

    @callback
    def _on_tick(self, now: datetime) -> None:
        end = now.replace(microsecond=0)
        stats = self.current.close(end)
        self.current = self.current.next(end)
        for listener in self.listeners:
            listener(stats)
