"""The rows-a-day comparison shown when adding or changing an aggregate."""

from custom_components.host_vitals.savings import (
    ReportFigure,
    aggregate_rows_per_day,
    candidate_line,
    report_figure,
    savings_text,
)

SRC = "sensor.plug_voltage"


def test_rows_per_day():
    assert aggregate_rows_per_day(["avg"], 5) == 288
    assert aggregate_rows_per_day(["avg", "min", "max"], 15) == 288
    assert aggregate_rows_per_day(["avg"], 60) == 24
    assert aggregate_rows_per_day(["min", "max"], 1) == 2880


def test_report_figure():
    assert report_figure(None, SRC) is None
    report = {"hours": 24, "top": [], "rates": {SRC: 10080}}
    assert report_figure(report, SRC) == ReportFigure(24, 10080)
    assert report_figure(report, "sensor.other") == ReportFigure(24, 0)
    # An older report without rates falls back to its top list.
    old = {"hours": 6, "top": [{"entity_id": SRC, "rows_per_day": 500}]}
    assert report_figure(old, SRC) == ReportFigure(6, 500)


def test_saving_when_excluded():
    text = savings_text(SRC, ["avg"], 5, True, ReportFigure(24, 10080))
    assert "The last recorder report (24 h) counted about **10,080 rows a day**" in text
    assert "at most **288 rows a day** (one average per 5 min)" in text
    assert "saves about **9,792 rows a day (97 %)**" in text


def test_original_kept():
    text = savings_text(SRC, ["avg", "max"], 5, False, ReportFigure(24, 10080))
    assert "(average and max, one of each per 5 min)" in text
    assert "adds up to 576 rows a day rather than saving any" in text
    assert "would save about 9,504 a day (94 %)" in text


def test_no_saving():
    text = savings_text(SRC, ["avg", "min", "max"], 1, True, ReportFigure(24, 1000))
    assert "That's no saving: about 3,320 more rows a day" in text


def test_no_report():
    text = savings_text(SRC, ["avg"], 5, True, None)
    assert "at most **288 rows a day**" in text
    assert "Run the recorder report" in text
    assert "saves" not in text


def test_not_in_report():
    text = savings_text(SRC, ["avg"], 5, False, ReportFigure(24, 0))
    assert "counted no rows" in text and "only adds rows" in text


def test_reconfigure_shows_current():
    text = savings_text(SRC, ["avg"], 15, True, ReportFigure(24, 10080), current=(["avg", "max"], 5))
    assert "Now the aggregate writes at most **576 rows a day**." in text
    assert "at most **96 rows a day**" in text
    # Unchanged settings: no "now" line.
    same = savings_text(SRC, ["avg"], 5, True, None, current=(["avg"], 5))
    assert "Now the aggregate" not in same


def test_candidate_line():
    assert candidate_line(SRC, 10080, ["avg"], 5) == (
        "- `sensor.plug_voltage`: 10,080 rows/day, about 288 with one average per 5 min"
    )
