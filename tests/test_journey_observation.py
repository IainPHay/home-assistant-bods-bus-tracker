"""Synthetic tests for private boarding observations and single-pass extraction."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.bods_bus_tracker.api import (
    LiveVehicle, StopTime, Trip, calculate_candidates, service_datetime,
)
from custom_components.bods_bus_tracker.stop_view import make_stop_snapshot
from custom_components.bods_bus_tracker.journey_observation import (
    MatchedBusObservation, ObservationCollector, ObservationMemory,
    ObservationStatus, advance_observation,
)

DAY = date(2026, 9, 11)
NOW = datetime(2026, 9, 11, 10, 9, tzinfo=ZoneInfo("Europe/London"))


def trip() -> Trip:
    """Create an entirely synthetic three-stop journey."""
    return Trip(
        "T", "X14", "ANUM", "Operator", "S", "Destination", "J",
        [
            StopTime("A", 1, 36000, 36000, 55.0, -1.0, "Origin"),
            StopTime("B", 2, 36600, 36600, 55.05, -1.0, "Board"),
            StopTime("C", 3, 37200, 37200, 55.1, -1.0, "End"),
        ],
    )


def vehicle() -> LiveVehicle:
    """Create a uniquely matchable synthetic vehicle."""
    return LiveVehicle(
        "X14", "ANUM", "V", "J", "A", "C",
        service_datetime(DAY, 36000), service_datetime(DAY, 37200),
        NOW, 55.05, -1.0, "", "", "",
    )


def observation() -> MatchedBusObservation:
    """Return an observation at the boarding stop."""
    return MatchedBusObservation(
        DAY, "T", "V", "B", 1, 2, "exact", NOW, 1.0, 0.0, 0.0,
    )


def test_single_pass_keeps_public_candidates_and_captures_after_stop() -> None:
    """Observation extraction leaves the ETA path intact, including its filter."""
    vehicles = [vehicle()]
    baseline = calculate_candidates([trip()], vehicles, NOW, "B", 120)
    collector = ObservationCollector("B")
    assert calculate_candidates(
        [trip()], vehicles, NOW, "B", 120, observations=collector,
    ) == baseline
    found = collector.get("T")
    assert found is not None
    assert found.identity == (DAY, "T", "V", "B", 1, 2)
    assert found.match_kind == "exact"
    assert found.distance_to_stop_m == pytest.approx(0)
    after = replace(vehicle(), lat=55.07)
    collector = ObservationCollector("B")
    candidates, stats = calculate_candidates(
        [trip()], [after], NOW, "B", 120, observations=collector,
    )
    assert not candidates
    assert stats["matched_exact"] == 1
    assert collector.get("T") is not None


def test_fuzzy_and_ambiguous_observations() -> None:
    """Preserve fuzzy matching and reject duplicate or incomplete identities."""
    fuzzy = replace(vehicle(), origin_dt=vehicle().origin_dt + timedelta(seconds=1))
    collector = ObservationCollector("B")
    calculate_candidates([trip()], [fuzzy], NOW, "B", 120, observations=collector)
    found = collector.get("T")
    assert found is not None and found.match_kind == "fuzzy"
    collector = ObservationCollector("B")
    calculate_candidates(
        [trip()], [vehicle(), replace(vehicle(), vehicle="V2")],
        NOW, "B", 120, observations=collector,
    )
    assert collector.get("T") is None
    collector = ObservationCollector("B")
    collector.record(trip(), replace(vehicle(), vehicle=""), DAY, "exact", 1, 0)
    assert collector.get("T") is None
    repeated = trip()
    repeated.stops.append(repeated.stops[1])
    collector = ObservationCollector("B")
    collector.record(repeated, vehicle(), DAY, "exact", 1, 0)
    assert collector.get("T") is None
    assert collector.get("missing") is None
    with pytest.raises(ValueError):
        calculate_candidates([trip()], [], NOW, "A", 120, observations=collector)


def test_distinct_fixes_required_for_departure() -> None:
    """Only a fresh, continuous outbound fix can establish bus departure."""
    first = advance_observation(ObservationMemory(), observation(), NOW)
    assert first.matched_vehicle_at_stop and first.new_fix
    duplicate = advance_observation(first.memory, observation(), NOW)
    assert duplicate.status is ObservationStatus.DUPLICATE
    assert not duplicate.new_fix and not duplicate.matched_vehicle_departed
    later = replace(
        observation(), recorded_at=NOW + timedelta(seconds=30),
        progress=1.2, distance_to_stop_m=160,
    )
    departed = advance_observation(first.memory, later, later.recorded_at)
    assert departed.matched_vehicle_departed
    later = replace(later, recorded_at=NOW + timedelta(seconds=60), progress=1.3)
    assert advance_observation(departed.memory, later, later.recorded_at).matched_vehicle_departed
    between = replace(observation(), distance_to_stop_m=95)
    assert not advance_observation(ObservationMemory(), between, NOW).matched_vehicle_at_stop


def test_missing_stale_invalid_and_off_route_clear_evidence() -> None:
    """Missing or bad data is unknown, never a departure."""
    memory = advance_observation(ObservationMemory(), observation(), NOW).memory
    cases = [
        (None, NOW, ObservationStatus.MISSING),
        (observation(), NOW + timedelta(seconds=121), ObservationStatus.STALE),
        (observation(), NOW - timedelta(seconds=1), ObservationStatus.STALE),
        (replace(observation(), vehicle_id=""), NOW, ObservationStatus.INVALID),
        (replace(observation(), progress=float("nan")), NOW, ObservationStatus.INVALID),
        (replace(observation(), recorded_at=NOW.replace(tzinfo=None)), NOW, ObservationStatus.INVALID),
        (replace(observation(), distance_to_route_m=151), NOW, ObservationStatus.OFF_ROUTE),
    ]
    for current, now, status in cases:
        result = advance_observation(memory, current, now)
        assert result.status is status
        assert result.memory == ObservationMemory()
        assert not result.new_fix and not result.matched_vehicle_departed


def test_identity_gaps_regression_and_order() -> None:
    """Do not carry an at-stop anchor across identities or uncertain gaps."""
    memory = advance_observation(ObservationMemory(), observation(), NOW).memory
    later = replace(
        observation(), recorded_at=NOW + timedelta(seconds=30),
        progress=1.3, distance_to_stop_m=160,
    )
    for changed in (
        replace(later, vehicle_id="V2"),
        replace(later, trip_id="T2"),
        replace(later, service_date=DAY + timedelta(days=1)),
        replace(later, stop_index=2),
        replace(later, stop_sequence=3),
        replace(later, stop_id="C"),
        replace(later, recorded_at=NOW + timedelta(seconds=151)),
    ):
        result = advance_observation(memory, changed, changed.recorded_at)
        assert not result.matched_vehicle_departed
    older = replace(observation(), recorded_at=NOW - timedelta(seconds=10))
    assert advance_observation(memory, older, NOW).status is ObservationStatus.OUT_OF_ORDER
    regression = replace(later, progress=0.5)
    assert advance_observation(memory, regression, later.recorded_at).status is ObservationStatus.REGRESSION

def test_snapshot_is_unchanged_and_collector_is_cleared_each_pass() -> None:
    """Private output never enters the public snapshot or survives a new pass."""
    args = ([trip()], {}, [vehicle()], NOW, "B", "Board", [], {}, [], 120, "both")
    baseline = make_stop_snapshot(*args)
    collector = ObservationCollector("B")
    assert make_stop_snapshot(*args, observations=collector) == baseline
    assert collector.get("T") is not None
    calculate_candidates([trip()], [], NOW, "B", 120, observations=collector)
    assert collector.get("T") is None
