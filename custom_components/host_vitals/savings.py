"""How many recorder rows an aggregate writes, compared with its source.

Used by the Add aggregate and Change aggregate screens so people can see
what a setting will save before they pick it. The source's figure comes from
the last recorder report (kept in memory until Home Assistant restarts).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .aggregate import ALL_STATS, STAT_LABELS

MINUTES_PER_DAY = 24 * 60


def aggregate_rows_per_day(stats: list[str], window: int) -> int:
    """Most rows a day the aggregate's sensors can write.

    Each value sensor writes once per window. It's a ceiling: Home Assistant
    writes no new row when a sensor's state doesn't change.
    """
    return len(stats) * MINUTES_PER_DAY // window


@dataclass
class ReportFigure:
    """What the last recorder report says one entity writes."""

    hours: int
    rows_per_day: int  # 0 when the report counted none


def report_figure(report: dict[str, Any] | None, entity_id: str) -> ReportFigure | None:
    """The source's rows a day from the last report, or None without a report."""
    if not report:
        return None
    rates = report.get("rates")
    if rates is None:
        # A report from before rates were kept: only the top entities.
        rates = {t["entity_id"]: t["rows_per_day"] for t in report.get("top", [])}
    return ReportFigure(hours=int(report.get("hours", 24)), rows_per_day=int(rates.get(entity_id, 0)))


def _what(stats: list[str], window: int) -> str:
    names = [STAT_LABELS[s] for s in ALL_STATS if s in stats]
    if len(names) > 1:
        chosen = ", ".join(names[:-1]) + " and " + names[-1]
        return f"{chosen}, one of each per {window} min"
    return f"one {names[0]} per {window} min"


def savings_text(
    source: str,
    stats: list[str],
    window: int,
    exclude: bool,
    figure: ReportFigure | None,
    current: tuple[list[str], int] | None = None,
) -> str:
    """Markdown for the comparison shown in the aggregate flow.

    ``current`` is the aggregate's present stats and window, when changing one.
    """
    new = aggregate_rows_per_day(stats, window)
    lines: list[str] = []
    if current is not None and (sorted(current[0]), current[1]) != (sorted(stats), window):
        old = aggregate_rows_per_day(*current)
        lines.append(f"Now the aggregate writes at most **{old:,} rows a day**.")
    lines.append(
        f"With these settings it writes at most **{new:,} rows a day** ({_what(stats, window)})."
    )

    if figure is None:
        lines.append(
            "Run the recorder report (Host Vitals → Configure) to compare this with "
            f"what `{source}` writes now."
        )
        return " ".join(lines)

    before = figure.rows_per_day
    report = f"The last recorder report ({figure.hours} h)"
    if before == 0:
        lines.insert(0, f"{report} counted no rows for `{source}`.")
        if not exclude:
            lines.append("The original keeps being recorded, so this only adds rows.")
        return " ".join(lines)

    lines.insert(0, f"{report} counted about **{before:,} rows a day** for `{source}`.")
    saved = before - new
    pct = round(100 * saved / before)
    if exclude and saved > 0:
        lines.append(
            f"The original stops being recorded, so this saves about "
            f"**{saved:,} rows a day ({pct} %)**."
        )
    elif exclude:
        lines.append(
            f"That's no saving: about {-saved:,} more rows a day than the original. "
            "Pick a longer window or fewer values."
        )
    elif saved > 0:
        lines.append(
            f"The original keeps being recorded, so this adds up to {new:,} rows a day "
            f"rather than saving any. Ticking *Stop recording the original* would save "
            f"about {saved:,} a day ({pct} %)."
        )
    else:
        lines.append(
            f"The original keeps being recorded, so this adds up to {new:,} rows a day."
        )
    return " ".join(lines)


def candidate_line(entity_id: str, rows_per_day: int, stats: list[str], window: int) -> str:
    """One line of the Add aggregate suggestions, with the default settings."""
    new = aggregate_rows_per_day(stats, window)
    return (
        f"- `{entity_id}`: {rows_per_day:,} rows/day, "
        f"about {new:,} with {_what(stats, window)}"
    )
