"""Use a frozen, timezone-aware clock to test the real blueprint's time checks."""
from datetime import timedelta

import pytest

from harness import BlueprintRun


@pytest.mark.parametrize("age,valid", [(0, True), (60, True), (61, False), (-1, False), (None, False)])
def test_measurement_clock(age, valid):
    run = BlueprintRun(inputs={"maximum_age_seconds": 60})
    run.reports["sensor.pv"] = run.now - timedelta(seconds=age) if age is not None else None
    assert bool(run.run()) is valid


@pytest.mark.parametrize("value,valid", [
    ("2026-01-01T12:59:00+01:00", True), ("2026-01-01T11:58:59Z", False),
    ("2026-01-01T12:00:01Z", False), ("unavailable", False), ("not a date", False),
])
def test_source_clock(value, valid):
    run = BlueprintRun(inputs={"maximum_age_seconds": 60, "source_timestamp_entities": ["sensor.clock"]},
                       states={"sensor.clock": value})
    assert bool(run.run()) is valid


def test_sunset_zeros_even_with_missing_time():
    run = BlueprintRun(trigger="sunset", daylight=False, connected="off",
                       inputs={"maximum_age_seconds": 60}, reports={"sensor.grid": None})
    assert run.run() == [{"pgrid": 0, "ppv": 0, "pakku": 0}]
