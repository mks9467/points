"""Normalised records produced by the parsers."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime

CABIN_RANK = {"economy": 0, "premium": 1, "business": 2, "first": 3}


@dataclass
class Segment:
    origin: str
    destination: str
    departure: str | None = None  # local ISO datetime as the site reports it
    arrival: str | None = None
    carrier: str | None = None
    flight_number: str | None = None
    operating_carrier: str | None = None
    aircraft: str | None = None
    duration_min: int | None = None
    cabin: str | None = None
    booking_class: str | None = None
    seats: int | None = None

    @property
    def flight(self) -> str:
        num = (self.flight_number or "").replace(" ", "").upper()
        carrier = (self.carrier or "").upper()
        if len(num) > 2 and num[:2].isalnum() and not num[:2].isdigit() and num[2:].isdigit():
            carrier, num = num[:2], num[2:]  # already prefixed, e.g. "QR701"
        if num.isdigit():
            num = num.lstrip("0") or "0"
        return f"{carrier}{num}" or "?"

    def key(self) -> str:
        return f"{self.flight}@{self.origin}{(self.departure or '')[:16]}"


@dataclass
class AwardOffer:
    origin: str
    destination: str
    date: str  # YYYY-MM-DD, local departure date of the first segment
    cabin: str  # economy | premium | business | first | mixed | unknown
    segments: list[Segment]
    avios: int | None
    taxes: float | None = None
    currency: str | None = None
    seats: int | None = None
    fare_label: str | None = None
    tier: str = "unknown"  # saver | flexi | unknown
    tier_source: str | None = None  # label | pair | price
    mixed_cabin: bool = False
    segment_cabins: list[str | None] = field(default_factory=list)

    def itinerary_key(self) -> str:
        return "|".join(s.key() for s in self.segments)

    @property
    def stops(self) -> int:
        return max(len(self.segments) - 1, 0)

    @property
    def flights(self) -> str:
        return " ".join(s.flight for s in self.segments)

    @property
    def via(self) -> str:
        return "-".join(s.destination for s in self.segments[:-1])

    @property
    def departure(self) -> str | None:
        return self.segments[0].departure if self.segments else None

    @property
    def arrival(self) -> str | None:
        return self.segments[-1].arrival if self.segments else None

    @property
    def duration_min(self) -> int | None:
        dep, arr = parse_dt(self.departure), parse_dt(self.arrival)
        if dep and arr and dep.tzinfo and arr.tzinfo:
            return int((arr - dep).total_seconds() // 60)
        total = 0
        for s in self.segments:
            if s.duration_min is None:
                return None
            total += s.duration_min
        if not self.segments:
            return None
        # Add layovers when both ends of each connection are in the same local time.
        for a, b in zip(self.segments, self.segments[1:]):
            t1, t2 = parse_dt(a.arrival), parse_dt(b.departure)
            if t1 is None or t2 is None:
                return None
            total += int((t2.replace(tzinfo=None) - t1.replace(tzinfo=None)).total_seconds() // 60)
        return total

    def segments_json(self) -> str:
        return json.dumps([asdict(s) for s in self.segments], separators=(",", ":"))


@dataclass
class CalendarDay:
    date: str
    cabin: str  # "" when the calendar reports the lowest price across all cabins
    avios: int | None
    available: bool
    taxes: float | None = None
    currency: str | None = None
    label: str | None = None


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    if "." in text:
        # Drop fractional seconds: 2027-03-01T09:00:00.000-05:00 -> 2027-03-01T09:00:00-05:00
        head, _, tail = text.partition(".")
        digits = len(tail) - len(tail.lstrip("0123456789"))
        text = head + tail[digits:]
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def segments_from_json(text: str | None) -> list[Segment]:
    if not text:
        return []
    return [Segment(**s) for s in json.loads(text)]
