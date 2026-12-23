"""Private, transient observations from the existing trusted BODS matching pass.

These are research inputs, never public snapshot fields. No traveller coordinates
or raw vehicle coordinates are retained. Bus progress alone cannot prove boarding.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
import math
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .api import LiveVehicle, Trip

MatchKind = Literal["exact", "fuzzy"]


@dataclass(frozen=True, slots=True)
class MatchedBusObservation:
    """One uniquely matched fix for one stop occurrence on one service day."""

    service_date: date
    trip_id: str
    vehicle_id: str
    stop_id: str
    stop_index: int
    stop_sequence: int
    match_kind: MatchKind
    recorded_at: datetime
    progress: float
    distance_to_stop_m: float
    distance_to_route_m: float

    @property
    def identity(self) -> tuple[date, str, str, str, int, int]:
        """Return the private identity used for continuity checks."""
        return (
            self.service_date, self.trip_id, self.vehicle_id, self.stop_id,
            self.stop_index, self.stop_sequence,
        )


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance without retaining coordinates."""
    a = (
        math.sin(math.radians(lat2 - lat1) / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
        * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 12_742_000 * math.asin(math.sqrt(min(1.0, max(0.0, a))))


class ObservationCollector:
    """Optional private output of one matching pass, scoped to one target stop."""

    def __init__(self, target_stop: str) -> None:
        self.target_stop = target_stop
        self._by_trip: dict[str, MatchedBusObservation | None] = {}

    def clear(self) -> None:
        """Discard observations before a new matching pass."""
        self._by_trip.clear()

    def record(
        self, trip: Trip, vehicle: LiveVehicle, service_date: date,
        kind: MatchKind, progress: float, distance_to_route_m: float,
    ) -> None:
        """Record an existing match, rejecting ambiguous stop or vehicle identity."""
        stops = [(i, stop) for i, stop in enumerate(trip.stops)
                 if stop.stop_id == self.target_stop]
        if len(stops) != 1 or not vehicle.vehicle or trip.trip_id in self._by_trip:
            self._by_trip[trip.trip_id] = None
            return
        index, stop = stops[0]
        self._by_trip[trip.trip_id] = MatchedBusObservation(
            service_date, trip.trip_id, vehicle.vehicle, stop.stop_id, index,
            stop.stop_sequence, kind, vehicle.recorded_dt, progress,
            _distance_m(vehicle.lat, vehicle.lon, stop.lat, stop.lon),
            distance_to_route_m,
        )

    def get(self, trip_id: str) -> MatchedBusObservation | None:
        """Return a unique observation, or unknown for missing/ambiguous matches."""
        return self._by_trip.get(trip_id)


class ObservationStatus(StrEnum):
    """Private observation quality, independent of boarding confidence."""

    INVALID = "invalid"
    MISSING = "missing"
    STALE = "stale"
    DUPLICATE = "duplicate"
    OUT_OF_ORDER = "out_of_order"
    OFF_ROUTE = "off_route"
    REGRESSION = "regression"
    OBSERVED = "observed"


@dataclass(frozen=True, slots=True)
class ObservationPolicy:
    """Provisional research thresholds, requiring field validation."""

    max_age_seconds: float = 120
    max_gap_seconds: float = 150
    enter_metres: float = 75
    exit_metres: float = 120
    max_lateral_metres: float = 150
    progress_tolerance: float = 0.05


@dataclass(frozen=True, slots=True)
class ObservationMemory:
    """Bounded private continuity state for a pinned journey and stop."""

    last: MatchedBusObservation | None = None
    at_stop_progress: float | None = None
    departed: bool = False


@dataclass(frozen=True, slots=True)
class ObservationResult:
    """Bus-only evidence. This cannot establish traveller route agreement."""

    memory: ObservationMemory
    status: ObservationStatus
    matched_vehicle_at_stop: bool = False
    matched_vehicle_departed: bool = False
    new_fix: bool = False


def advance_observation(
    memory: ObservationMemory, current: MatchedBusObservation | None,
    now: datetime, policy: ObservationPolicy | None = None,
) -> ObservationResult:
    """Derive conservative bus-only evidence from distinct fresh matched fixes."""
    limits = policy or ObservationPolicy()
    empty = ObservationMemory()
    if current is None:
        return ObservationResult(empty, ObservationStatus.MISSING)
    if (
        not current.trip_id or not current.vehicle_id or not current.stop_id
        or now.utcoffset() is None or current.recorded_at.utcoffset() is None
        or not all(math.isfinite(value) and value >= 0 for value in (
            current.progress, current.distance_to_stop_m, current.distance_to_route_m,
        ))
    ):
        return ObservationResult(empty, ObservationStatus.INVALID)
    age = (now - current.recorded_at).total_seconds()
    if age < 0 or age > limits.max_age_seconds:
        return ObservationResult(empty, ObservationStatus.STALE)
    if current.distance_to_route_m > limits.max_lateral_metres:
        return ObservationResult(empty, ObservationStatus.OFF_ROUTE)
    last = memory.last
    if last is not None and last.identity == current.identity:
        gap = (current.recorded_at - last.recorded_at).total_seconds()
        if gap == 0:
            return ObservationResult(memory, ObservationStatus.DUPLICATE)
        if gap < 0:
            return ObservationResult(memory, ObservationStatus.OUT_OF_ORDER)
        if gap > limits.max_gap_seconds:
            memory = empty
        elif current.progress < last.progress - limits.progress_tolerance:
            return ObservationResult(empty, ObservationStatus.REGRESSION)
    else:
        memory = empty

    at_stop = current.distance_to_stop_m <= limits.enter_metres
    anchor = memory.at_stop_progress
    if at_stop:
        anchor = current.progress
        departed = False
    else:
        departed = (
            anchor is not None and current.distance_to_stop_m >= limits.exit_metres
            and current.progress > anchor + limits.progress_tolerance
        ) or memory.departed
    next_memory = ObservationMemory(current, anchor, departed)
    return ObservationResult(
        next_memory, ObservationStatus.OBSERVED, at_stop, departed, True,
    )
