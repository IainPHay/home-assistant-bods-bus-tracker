"""Synthetic end-to-end tests for the pure BODS/GTFS engine."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
import zipfile
from zoneinfo import ZoneInfo

import pytest

from custom_components.bods_bus_tracker.api import (
    LiveVehicle,
    _calling_trip_ids_for_stop,
    ServiceSpec,
    StopTime,
    Trip,
    active_services_for_date,
    build_gtfs_index,
    calculate_candidates,
    candidate_dict,
    discover_stop_services,
    estimate_delay_and_progress,
    fuzzy_match_trip,
    hms_to_seconds,
    is_probable_stop_code,
    live_signature,
    make_service_key,
    make_snapshot,
    parse_iso_datetime,
    parse_service_key,
    parse_siri,
    project_to_segment,
    search_stops,
    seconds_to_hms,
    service_datetime,
    static_signature,
    validate_gtfs,
)
from custom_components.bods_bus_tracker.stop_view import apply_stop_view

TZ = ZoneInfo("Europe/London")
DAY = date(2026, 9, 11)


def _write_gtfs(path: Path) -> Path:
    """Build a small but structurally real regional GTFS archive."""
    files = {
        "agency.txt": """agency_id,agency_name,agency_noc
A1,Arriva Northumbria,ANUM
A2,Other Operator,OTHER
""",
        "routes.txt": """route_id,agency_id,route_short_name
R14,A1,X14
R18,A1,X18
RO,A2,O1
""",
        "trips.txt": """route_id,service_id,trip_id,trip_headsign,vehicle_journey_code
R14,WK,T14,Newcastle,1401
R18,WK,T18,Newcastle,1801
R14,ADD,TADD,Added Journey,1402
R14,WK,TBAD,Bad Journey,1403
RO,WK,TO,Other,1
""",
        "stops.txt": """stop_id,stop_code,stop_name,stop_lat,stop_lon
A,a-code,Origin,55.000,-1.000
B,b-code,The Fairway,55.050,-1.000
C,c-code,Destination,55.100,-1.000
BAD,bad-code,Bad Coords,not-a-lat,-1.200
""",
        "stop_times.txt": """trip_id,arrival_time,departure_time,stop_id,stop_sequence
T14,10:00:00,10:00:00,A,1
T14,10:10:00,10:10:00,B,2
T14,10:20:00,10:20:00,C,3
T18,11:00:00,11:00:00,A,1
T18,11:10:00,11:10:00,B,2
T18,11:20:00,11:20:00,C,3
TADD,12:00:00,12:00:00,A,1
TADD,12:10:00,12:10:00,B,2
TADD,12:20:00,12:20:00,C,3
TBAD,13:00:00,13:00:00,A,1
TBAD,not-a-time,13:10:00,B,2
TBAD,13:20:00,13:20:00,C,3
TO,10:00:00,10:00:00,A,1
TO,10:10:00,10:10:00,B,2
""",
        "calendar.txt": """service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date
WK,1,1,1,1,1,0,0,20260101,20261231
ADD,0,0,0,0,0,0,0,20260101,20261231
""",
        "calendar_dates.txt": """service_id,date,exception_type
ADD,20260911,1
WK,20260912,2
""",
    }
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return path


@pytest.fixture
def gtfs(tmp_path: Path) -> Path:
    return _write_gtfs(tmp_path / "region.zip")


def test_service_key_and_time_helpers() -> None:
    """Service IDs and GTFS time conversion are deterministic."""
    assert make_service_key("ANUM", "X14") == "ANUM|X14"
    assert parse_service_key(" ANUM | X14 ") == ServiceSpec("ANUM", "X14")
    with pytest.raises(ValueError):
        parse_service_key("broken")

    assert hms_to_seconds("25:01:02") == 90062
    with pytest.raises(ValueError):
        hms_to_seconds("10:30")
    assert seconds_to_hms(90062) == "01:01:02"
    assert service_datetime(DAY, 36000).hour == 10

    assert is_probable_stop_code("3100Z199842") is True
    assert is_probable_stop_code("The Fairway") is False


def test_validate_and_search_gtfs(gtfs: Path, tmp_path: Path) -> None:
    """GTFS validation and stop search cover exact, name and distance searches."""
    validate_gtfs(gtfs)
    validate_gtfs(gtfs, "B")
    with pytest.raises(ValueError):
        validate_gtfs(gtfs, "MISSING")

    invalid = tmp_path / "not.zip"
    invalid.write_text("nope", encoding="utf-8")
    with pytest.raises(ValueError):
        validate_gtfs(invalid)

    exact = search_stops(gtfs, "b-code", home_lat=55.0, home_lon=-1.0)
    assert exact[0].stop_id == "B"
    assert exact[0].distance_km is not None

    by_name = search_stops(gtfs, "Fairway")
    assert by_name[0].stop_name == "The Fairway"

    assert search_stops(gtfs, "") == ()
    assert all(result.stop_id != "BAD" for result in search_stops(gtfs, "Bad"))


def test_calling_trip_ids_for_stop_prefilters_raw_gtfs_lines() -> None:
    """Fast stop filtering preserves exact CSV column matching."""
    payload = b"""trip_id,arrival_time,departure_time,stop_id,stop_sequence
T1,10:00:00,10:00:00,3100Z199842,1
T2,10:05:00,10:05:00,OTHER,2
3100Z199842_TRIP,10:10:00,10:10:00,OTHER,3
T3,10:15:00,10:15:00,"3100Z199842",4
UNKNOWN,10:20:00,10:20:00,3100Z199842,5
"""

    matches = _calling_trip_ids_for_stop(
        BytesIO(payload),
        "3100Z199842",
        {"T1", "T2", "T3"},
    )

    assert matches == {"T1", "T3"}

    missing_columns = BytesIO(b"trip_id,arrival_time\nT1,10:00:00\n")
    assert _calling_trip_ids_for_stop(
        missing_columns,
        "3100Z199842",
        {"T1"},
    ) == set()


def test_discover_services_and_calendars(gtfs: Path) -> None:
    """Stop discovery joins agency/route/trip/stop data and honours calendars."""
    discovery = discover_stop_services(gtfs, "B")
    assert discovery.stop_name == "The Fairway"
    assert {(item.operator_noc, item.route) for item in discovery.services} == {
        ("ANUM", "X14"),
        ("ANUM", "X18"),
        ("OTHER", "O1"),
    }
    x14 = next(item for item in discovery.services if item.route == "X14")
    assert "Newcastle" in x14.headsigns

    with pytest.raises(LookupError):
        discover_stop_services(gtfs, "MISSING")

    with zipfile.ZipFile(gtfs) as zf:
        active = active_services_for_date(zf, DAY)
        assert {"WK", "ADD"} <= active

        saturday = active_services_for_date(zf, date(2026, 9, 12))
        assert "WK" not in saturday


def test_build_gtfs_index(gtfs: Path) -> None:
    """Day-specific index keeps selected active trips and skips malformed times."""
    trips, info = build_gtfs_index(
        gtfs,
        DAY,
        "B",
        [ServiceSpec("ANUM", "X14"), ServiceSpec("ANUM", "X18")],
    )

    assert {trip.trip_id for trip in trips} == {"T14", "T18", "TADD"}
    assert info["target_trip_count"] == 3
    assert info["skipped_bad_time_trips"] == 1

    t14 = next(trip for trip in trips if trip.trip_id == "T14")
    assert t14.origin.name == "Origin"
    assert t14.destination.name == "Destination"
    assert t14.target("B").stop_sequence == 2


def _siri(*activities: str) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Siri xmlns="http://www.siri.org.uk/siri">
  <ServiceDelivery>
    <VehicleMonitoringDelivery>
      <ResponseTimestamp>2026-09-11T10:05:00+01:00</ResponseTimestamp>
      {"".join(activities)}
    </VehicleMonitoringDelivery>
  </ServiceDelivery>
</Siri>
""".encode()


def _activity(
    *,
    route: str = "X14",
    operator: str = "ANUM",
    vehicle: str = "100",
    lat: str = "55.050",
    lon: str = "-1.000",
    origin: str = "2026-09-11T10:00:00+01:00",
    destination: str = "2026-09-11T10:20:00+01:00",
    recorded: str = "2026-09-11T10:05:00+01:00",
) -> str:
    return f"""
<VehicleActivity>
  <RecordedAtTime>{recorded}</RecordedAtTime>
  <MonitoredVehicleJourney>
    <LineRef>{route}</LineRef>
    <OperatorRef>{operator}</OperatorRef>
    <VehicleRef>{vehicle}</VehicleRef>
    <VehicleLocation><Latitude>{lat}</Latitude><Longitude>{lon}</Longitude></VehicleLocation>
    <OriginRef>A</OriginRef>
    <DestinationRef>C</DestinationRef>
    <OriginAimedDepartureTime>{origin}</OriginAimedDepartureTime>
    <DestinationAimedArrivalTime>{destination}</DestinationAimedArrivalTime>
    <FramedVehicleJourneyRef><DatedVehicleJourneyRef>T14</DatedVehicleJourneyRef></FramedVehicleJourneyRef>
    <BlockRef>block-1</BlockRef>
  </MonitoredVehicleJourney>
  <Extensions>
    <VehicleJourney>
      <Operational><TicketMachine>
        <TicketMachineServiceCode>X14</TicketMachineServiceCode>
        <JourneyCode>1401</JourneyCode>
      </TicketMachine></Operational>
    </VehicleJourney>
  </Extensions>
</VehicleActivity>
"""


def test_parse_siri_valid_and_warning_paths() -> None:
    """SIRI parser accepts selected valid vehicles and ignores malformed records."""
    xml = _siri(
        "<VehicleActivity><RecordedAtTime>2026-09-11T10:00:00+01:00</RecordedAtTime></VehicleActivity>",
        _activity(route="NOT_SELECTED", vehicle="skip"),
        _activity(vehicle="nogps", lat="", lon=""),
        _activity(vehicle="baddate", origin="not-a-date"),
        _activity(vehicle="badgps", lat="not-a-number"),
        _activity(vehicle="good"),
    )

    vehicles, response_dt, warnings = parse_siri(
        xml,
        [ServiceSpec("ANUM", "X14")],
    )

    assert response_dt == datetime(2026, 9, 11, 10, 5, tzinfo=TZ)
    assert [vehicle.vehicle for vehicle in vehicles] == ["good"]
    assert vehicles[0].ticket_service == "X14"
    assert vehicles[0].journey_code == "1401"
    assert any("missing GPS" in warning for warning in warnings)
    assert any("OriginAimedDepartureTime" in warning for warning in warnings)
    assert any("invalid GPS" in warning for warning in warnings)

    assert parse_iso_datetime("") is None
    assert parse_iso_datetime("bad") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-01-15T10:00:00", "2026-01-15T10:00:00+00:00"),
        ("2026-07-15T10:00:00", "2026-07-15T10:00:00+01:00"),
        ("2026-07-15T10:00:00Z", "2026-07-15T11:00:00+01:00"),
        ("2026-07-15T10:00:00-04:00", "2026-07-15T15:00:00+01:00"),
        ("2026-10-25T01:30:00+01:00", "2026-10-25T01:30:00+01:00"),
        ("2026-10-25T01:30:00+00:00", "2026-10-25T01:30:00+00:00"),
    ],
)
def test_siri_timestamp_uses_uk_service_timezone(value: str, expected: str) -> None:
    parsed = parse_iso_datetime(value)
    assert parsed is not None
    assert parsed.isoformat() == expected


@pytest.mark.parametrize("value", ["2026-03-29T01:30:00", "2026-10-25T01:30:00"])
def test_offset_free_siri_timestamp_at_clock_change_is_rejected(value: str) -> None:
    """Do not invent an instant for a missing or repeated UK wall-clock time."""
    assert parse_iso_datetime(value) is None


def _trip(trip_id: str = "T14", offset: int = 0) -> Trip:
    return Trip(
        trip_id=trip_id,
        route="X14",
        operator_noc="ANUM",
        operator_name="Arriva Northumbria",
        service_id="WK",
        headsign="Newcastle",
        vehicle_journey_code="1401",
        stops=[
            StopTime("A", 1, 36000 + offset, 36000 + offset, 55.0, -1.0, "Origin"),
            StopTime("B", 2, 36600 + offset, 36600 + offset, 55.05, -1.0, "The Fairway"),
            StopTime("C", 3, 37200 + offset, 37200 + offset, 55.10, -1.0, "Destination"),
        ],
    )


def _vehicle(
    *,
    origin_shift: int = 0,
    recorded: datetime | None = None,
) -> LiveVehicle:
    return LiveVehicle(
        route="X14",
        operator_noc="ANUM",
        vehicle="100",
        dated_ref="T14",
        origin_ref="A",
        destination_ref="C",
        origin_dt=datetime(2026, 9, 11, 10, 0, tzinfo=TZ)
        + timedelta(seconds=origin_shift),
        destination_dt=datetime(2026, 9, 11, 10, 20, tzinfo=TZ)
        + timedelta(seconds=origin_shift),
        recorded_dt=recorded or datetime(2026, 9, 11, 10, 5, tzinfo=TZ),
        lat=55.025,
        lon=-1.0,
        block_ref="block",
        ticket_service="X14",
        journey_code="1401",
    )


def _overlapping_calendar_gtfs(
    gtfs: Path, *, variant: str | None = None, same_calendar: bool = False
) -> Path:
    """Add parallel active-calendar copies of the same physical departure."""
    with zipfile.ZipFile(gtfs) as zf:
        files = {name: zf.read(name).decode() for name in zf.namelist()}
    files["calendar.txt"] += "WK2,1,1,1,1,1,0,0,20260101,20261231\n"
    for trip_id, service_id in (("T14-copy1", "ADD"), ("T14-copy2", "WK2")):
        files["trips.txt"] += f"R14,{service_id},{trip_id},Newcastle,1401\n"
        files["stop_times.txt"] += (
            f"{trip_id},10:00:00,10:00:00,A,1\n"
            f"{trip_id},10:10:00,10:10:00,B,2\n"
            f"{trip_id},10:20:00,10:20:00,C,3\n"
        )
    if variant == "different_time":
        files["stop_times.txt"] = files["stop_times.txt"].replace(
            "T14-copy2,10:10:00,10:10:00,B,2",
            "T14-copy2,10:12:00,10:12:00,B,2",
        )
    elif variant == "different_stop":
        files["stops.txt"] += "D,d-code,Alternative,55.060,-1.000\n"
        files["stop_times.txt"] = files["stop_times.txt"].replace(
            "T14-copy2,10:10:00,10:10:00,B,2",
            "T14-copy2,10:10:00,10:10:00,D,2",
        )
    if same_calendar:
        files["trips.txt"] += "R14,WK,T14-second,Newcastle,1402\n"
        files["stop_times.txt"] += (
            "T14-second,10:00:00,10:00:00,A,1\n"
            "T14-second,10:10:00,10:10:00,B,2\n"
            "T14-second,10:20:00,10:20:00,C,3\n"
        )
    with zipfile.ZipFile(gtfs, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return gtfs


@pytest.mark.parametrize("origin_shift, match_kind", [(0, "matched_exact"), (60, "matched_fuzzy")])
def test_overlapping_calendars_restore_unique_live_match(
    gtfs: Path, origin_shift: int, match_kind: str
) -> None:
    """Issue #13: one timetable row and live match per calendar-duplicated journey."""
    services = [ServiceSpec("ANUM", "X14")]
    trips, info = build_gtfs_index(_overlapping_calendar_gtfs(gtfs), DAY, "B", services)
    assert len(trips) == info["target_trip_count"] == 2  # Includes the noon trip.
    assert info["duplicate_calendar_trips_removed"] == 2
    now = datetime(2026, 9, 11, 10, 5, tzinfo=TZ)
    vehicles = [_vehicle(origin_shift=origin_shift)]
    candidates, stats = calculate_candidates(trips, vehicles, now, "B", 180)
    assert stats[match_kind] == 1
    assert stats["ambiguous"] == 0
    assert len(candidates) == 2
    assert candidates[0].realtime is True
    assert candidates[1].realtime is False
    rows = apply_stop_view({}, trips, vehicles, now, "B", services, "both", 180)
    assert len(rows["departures"]) == len(rows["arrivals"]) == 2
    assert rows["departures"][0]["realtime"] is True
    assert rows["arrivals"][0]["realtime"] is True
    scheduled, _ = calculate_candidates(trips, [], now, "B", 180)
    assert len(scheduled) == 2
    assert all(not candidate.realtime for candidate in scheduled)


@pytest.mark.parametrize("variant", ["different_time", "different_stop"])
def test_same_signature_with_different_stop_timetable_remains_ambiguous(
    gtfs: Path, variant: str
) -> None:
    """Endpoint signatures alone cannot distinguish legitimate route variants."""
    trips, _ = build_gtfs_index(
        _overlapping_calendar_gtfs(gtfs, variant=variant), DAY, "B", [ServiceSpec("ANUM", "X14")]
    )
    assert len(trips) == 3
    now = datetime(2026, 9, 11, 10, 5, tzinfo=TZ)
    candidates, stats = calculate_candidates(trips, [_vehicle()], now, "B", 180)
    assert stats["ambiguous"] == 1
    assert all(not candidate.realtime for candidate in candidates)


def test_overlapping_calendars_preserve_same_calendar_multiplicity(gtfs: Path) -> None:
    """Do not collapse independent simultaneous trips within a single calendar."""
    trips, _ = build_gtfs_index(
        _overlapping_calendar_gtfs(gtfs, same_calendar=True), DAY, "B", [ServiceSpec("ANUM", "X14")]
    )
    assert {trip.trip_id for trip in trips} == {"T14", "T14-second", "TADD"}
    now = datetime(2026, 9, 11, 10, 5, tzinfo=TZ)
    _, stats = calculate_candidates(trips, [_vehicle()], now, "B", 180)
    assert stats["ambiguous"] == 1


def test_matching_geometry_and_signatures() -> None:
    """Geometric progress and exact/fuzzy signatures behave predictably."""
    trip = _trip()
    vehicle = _vehicle()

    assert static_signature(trip) == live_signature(vehicle)

    distance, fraction = project_to_segment(
        55.025,
        -1.0,
        trip.stops[0],
        trip.stops[1],
    )
    assert distance < 50
    assert 0.45 < fraction < 0.55

    progress = estimate_delay_and_progress(vehicle, trip, DAY)
    assert progress is not None

    one_stop = Trip(
        trip_id="one",
        route="X14",
        operator_noc="ANUM",
        operator_name="Arriva",
        service_id="WK",
        headsign="",
        vehicle_journey_code="",
        stops=[StopTime("A", 1, 36000, 36000, 55.0, -1.0, "Only")],
    )
    assert estimate_delay_and_progress(vehicle, one_stop, DAY) is None


def test_fuzzy_matching_outcomes() -> None:
    """Fuzzy matching distinguishes match, no-match and ambiguity."""
    trip = _trip()
    fuzzy_vehicle = _vehicle(origin_shift=60)

    matched, kind = fuzzy_match_trip(fuzzy_vehicle, [trip], DAY)
    assert matched is trip
    assert kind == "fuzzy"

    unmatched, kind = fuzzy_match_trip(
        replace(fuzzy_vehicle, route="X99"),
        [trip],
        DAY,
    )
    assert unmatched is None
    assert kind == "unmatched"

    duplicate = _trip("T14-duplicate")
    ambiguous, kind = fuzzy_match_trip(fuzzy_vehicle, [trip, duplicate], DAY)
    assert ambiguous is None
    assert kind == "ambiguous"


def test_snapshot_health_and_empty_candidate() -> None:
    """Snapshot health reports live API quality while timetable remains available."""
    now = datetime(2026, 9, 11, 9, 55, tzinfo=TZ)
    services = [ServiceSpec("ANUM", "X14"), ServiceSpec("ANUM", "X18")]
    trips = [_trip()]

    empty = candidate_dict(None, now, services[0])
    assert empty["available"] is False
    assert empty["route"] == "X14"

    ok = make_snapshot(
        trips,
        {},
        [],
        now,
        "B",
        "The Fairway",
        services,
        {},
        [],
        180,
    )
    assert ok["health"] == "ok"
    assert ok["next_bus"]["available"] is True
    assert ok["stop"] == {
        "atco": "B",
        "name": "The Fairway",
        "latitude": 55.05,
        "longitude": -1.0,
    }

    no_gtfs_stop = make_snapshot(
        [],
        {},
        [],
        now,
        "B",
        "The Fairway",
        services,
        {},
        [],
        180,
    )
    assert no_gtfs_stop["stop"] == {"atco": "B", "name": "The Fairway"}

    degraded = make_snapshot(
        trips,
        {},
        [],
        now,
        "B",
        "The Fairway",
        services,
        {"ANUM|X18": "timeout"},
        ["warning"],
        180,
    )
    assert degraded["health"] == "degraded"

    scheduled_only = make_snapshot(
        trips,
        {},
        [],
        now,
        "B",
        "The Fairway",
        services,
        {"ANUM|X14": "timeout", "ANUM|X18": "timeout"},
        [],
        180,
    )
    assert scheduled_only["health"] == "scheduled_only"
