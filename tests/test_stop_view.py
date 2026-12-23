"""Regression tests for arrivals/departures/terminus post-processing."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.bods_bus_tracker.api import (
    LiveVehicle,
    ServiceSpec,
    StopTime,
    Trip,
    calculate_candidates,
    make_snapshot,
)
from custom_components.bods_bus_tracker.stop_view import (
    apply_stop_view,
    make_stop_snapshot,
)

TZ = ZoneInfo("Europe/London")


def _snapshot(stop_id: str, name: str) -> dict:
    return {
        "stop": {"atco": stop_id, "name": name},
        "next_bus": {},
        "services": {},
        "departures": [],
    }


def _intermediate_trip() -> Trip:
    return Trip(
        trip_id="through-1",
        route="T1",
        operator_noc="TEST",
        operator_name="Test Operator",
        service_id="svc",
        headsign="Destination",
        vehicle_journey_code="1",
        stops=[
            StopTime("A", 1, 36000, 36000, 55.000, -1.000, "Origin"),
            StopTime("M", 2, 36600, 36600, 55.050, -1.000, "Middle Stop"),
            StopTime("B", 3, 37200, 37200, 55.100, -1.000, "Destination"),
        ],
    )


def _inbound_trip() -> Trip:
    return Trip(
        trip_id="inbound-1",
        route="T1",
        operator_noc="TEST",
        operator_name="Test Operator",
        service_id="svc",
        headsign="Terminus",
        vehicle_journey_code="10",
        stops=[
            StopTime("A", 1, 41400, 41400, 55.000, -1.000, "Origin Town"),
            StopTime("P", 2, 42900, 42900, 55.080, -1.080, "Previous Stop"),
            StopTime("T", 3, 43200, 43200, 55.100, -1.100, "Terminus"),
        ],
    )


def _outbound_trip() -> Trip:
    return Trip(
        trip_id="outbound-1",
        route="T1",
        operator_noc="TEST",
        operator_name="Test Operator",
        service_id="svc",
        headsign="Outbound Town",
        vehicle_journey_code="20",
        stops=[
            StopTime("T", 1, 43800, 43800, 55.100, -1.100, "Terminus"),
            StopTime("B", 2, 45600, 45600, 55.200, -1.200, "Outbound Town"),
        ],
    )


def _vehicle_for(
    trip: Trip,
    vehicle: str,
    recorded: datetime,
    lat: float,
    lon: float,
) -> LiveVehicle:
    service_date = recorded.date()
    midnight = datetime.combine(service_date, datetime.min.time(), tzinfo=TZ)
    return LiveVehicle(
        route=trip.route,
        operator_noc=trip.operator_noc,
        vehicle=vehicle,
        dated_ref=trip.trip_id,
        origin_ref=trip.origin.stop_id,
        destination_ref=trip.destination.stop_id,
        origin_dt=midnight + timedelta(seconds=trip.origin.departure_s),
        destination_dt=midnight + timedelta(seconds=trip.destination.arrival_s),
        recorded_dt=recorded,
        lat=lat,
        lon=lon,
        block_ref="",
        ticket_service=trip.route,
        journey_code=trip.vehicle_journey_code,
    )


def test_intermediate_departures_preserves_existing_boarding_view() -> None:
    now = datetime(2026, 8, 26, 10, 5, tzinfo=TZ)
    trip = _intermediate_trip()
    result = apply_stop_view(
        _snapshot("M", "Middle Stop"),
        [trip],
        [],
        now,
        "M",
        [ServiceSpec("TEST", "T1")],
        "departures",
        180,
    )

    assert result["stop"]["profile"] == "intermediate"
    assert result["next_bus"]["trip_id"] == "through-1"
    assert result["next_bus"]["stop_role"] == "intermediate"
    assert result["next_bus"]["event_type"] == "call"
    assert len(result["departures"]) == 1
    assert len(result["arrivals"]) == 1


def test_terminus_both_separates_arrival_from_proven_outbound_at_stand() -> None:
    now = datetime(2026, 8, 26, 11, 59, 10, tzinfo=TZ)
    inbound = _inbound_trip()
    outbound = _outbound_trip()
    incoming_vehicle = _vehicle_for(
        inbound,
        "IN100",
        datetime(2026, 8, 26, 11, 59, tzinfo=TZ),
        55.100,
        -1.100,
    )
    outbound_vehicle = _vehicle_for(
        outbound,
        "OUT200",
        datetime(2026, 8, 26, 11, 59, tzinfo=TZ),
        55.100,
        -1.100,
    )

    result = apply_stop_view(
        _snapshot("T", "Terminus"),
        [inbound, outbound],
        [incoming_vehicle, outbound_vehicle],
        now,
        "T",
        [ServiceSpec("TEST", "T1")],
        "both",
        180,
    )

    assert result["stop"]["profile"] == "terminus"
    assert result["stop"]["combined_supported"] is True

    # In BOTH mode passenger-facing Next bus remains a boardable departure.
    assert result["next_bus"]["trip_id"] == "outbound-1"
    assert result["next_departure"]["trip_id"] == "outbound-1"
    assert result["next_arrival"]["trip_id"] == "inbound-1"
    assert result["next_arrival"]["origin"] == "Origin Town"
    assert result["next_arrival"]["previous_stop"] == "Previous Stop"

    assert result["departures"][0]["event_type"] == "departure"
    assert result["departures"][0]["previous_stop"] is None
    assert result["arrivals"][0]["event_type"] == "arrival"
    assert result["arrivals"][0]["previous_stop"] == "Previous Stop"

    at_stand = result["terminus"]["at_stand_departures"]
    arrived = result["terminus"]["arrived_vehicles"]
    assert [row["vehicle"] for row in at_stand] == ["OUT200"]
    assert [row["vehicle"] for row in arrived] == ["IN100"]
    assert arrived[0]["previous_stop"] == "Previous Stop"

    # Crucially, the incoming vehicle is not inferred to form the outbound journey.
    assert at_stand[0]["vehicle"] != arrived[0]["vehicle"]
    assert "never assumed" in result["terminus"]["linking_policy"]


def test_arrivals_mode_selects_incoming_journey() -> None:
    now = datetime(2026, 8, 26, 11, 59, 10, tzinfo=TZ)
    inbound = _inbound_trip()
    outbound = _outbound_trip()
    result = apply_stop_view(
        _snapshot("T", "Terminus"),
        [inbound, outbound],
        [],
        now,
        "T",
        [ServiceSpec("TEST", "T1")],
        "arrivals",
        180,
    )

    assert result["next_bus"]["trip_id"] == "inbound-1"
    assert result["next_bus"]["stop_role"] == "destination"
    assert result["next_bus"]["previous_stop"] == "Previous Stop"
    assert result["next_departure"]["trip_id"] == "outbound-1"


@pytest.mark.parametrize("stop_view", ["departures", "arrivals", "both"])
@pytest.mark.parametrize("scenario", ["live", "timetable", "empty", "many_arrivals"])
def test_stop_snapshot_reuses_complete_candidates(stop_view: str, scenario: str) -> None:
    """One ETA calculation produces the same public snapshot as the old two-pass path."""
    now = datetime(2026, 8, 26, 11, 59, 10, tzinfo=TZ)
    inbound = _inbound_trip()
    outbound = _outbound_trip()
    trips = [inbound, outbound]
    vehicles = []
    if scenario == "live":
        vehicles = [
            _vehicle_for(inbound, "IN100", now, 55.100, -1.100),
            _vehicle_for(outbound, "OUT200", now, 55.100, -1.100),
        ]
    elif scenario == "empty":
        trips = []
    elif scenario == "many_arrivals":
        # The boardable departure is beyond the initial 12-row snapshot window.
        trips = [
            replace(inbound, trip_id=f"inbound-{i}") for i in range(13)
        ] + [outbound]
    services = [ServiceSpec("TEST", "T1")]
    args = (trips, {"test": True}, vehicles, now, "T", "Terminus", services, {}, [], 180)
    spy = MagicMock(wraps=calculate_candidates)
    with (
        patch("custom_components.bods_bus_tracker.api.calculate_candidates", spy),
        patch("custom_components.bods_bus_tracker.stop_view.calculate_candidates", spy),
    ):
        legacy = apply_stop_view(
            make_snapshot(*args), trips, vehicles, now, "T", services, stop_view, 180
        )
        assert spy.call_count == 2
        spy.reset_mock()
        result = make_stop_snapshot(*args, stop_view)
        assert spy.call_count == 1

    assert result == legacy
    if scenario == "many_arrivals":
        assert len(result["arrivals"]) == 12
        assert result["next_departure"]["trip_id"] == "outbound-1"
