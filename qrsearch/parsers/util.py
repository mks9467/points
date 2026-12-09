"""Small helpers shared by the JSON parsers."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from datetime import date
from typing import Any

from ..models import Segment

IATA_RE = re.compile(r"^[A-Z]{3}$")
_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?=$|[T ])")
_DMY_MON = re.compile(r"^(\d{1,2})[- ]([A-Za-z]{3})[- ](\d{4})$")
_MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}

# Words in keys / codes that mark an amount as Avios rather than cash.
AVIOS_WORD = re.compile(r"avios|miles|points|\bpts\b", re.I)
AVIOS_BLOCK = re.compile(
    r"earn|accru|qpoint|tier|balance|distance|bonus|upgrade|mileage|percent|ratio|rate|multipl|count|"
    r"threshold|slider|cash|member|account|user|available|insufficien|short|step|increment|original|"
    r"strike|crossed|before|regular|full|^min|^max|minimum|maximum",
    re.I,
)
AVIOS_CURRENCIES = {"AVIOS", "AVS", "AVI", "FFCURRENCY", "MILES", "MILE", "PTS", "POINTS", "QMILES"}
GENERIC_AMOUNT_KEYS = {
    "amount", "total", "value", "base", "price", "totalamount", "totalprice", "net", "cost", "grandtotal",
}
CURRENCY_KEYS = ("currency", "currencyCode", "unit", "type", "priceType", "paymentType", "code")

SEATS_KEYS = (
    "quota", "seats", "seatsAvailable", "availableSeats", "seatsRemaining", "remainingSeats", "numberOfSeats",
    "numberOfBookableSeats", "bookableSeats", "seatCount", "seatsLeft", "seatAvailability",
)
CABIN_KEYS = (
    "cabin", "cabinClass", "cabinType", "cabinCode", "cabinName", "cabinClassName", "bookingCabin", "travelClass",
)
LABEL_KEYS = (
    "fareFamilyName", "commercialFareFamily", "fareFamily", "fareFamilyCode", "brandName", "brand", "brandCode",
    "fareBrand", "fareType", "fareTypeName", "awardType", "awardCategory", "awardTier", "pricingType", "pricingTier",
    "priceType", "tier", "productName", "fareName", "fareLabel", "label", "name", "title",
)
REF_KEYS = (
    "flightId", "flightIds", "segmentId", "segmentIds", "segmentRef", "segmentRefs", "flightRef", "flightRefs",
    "segmentKey", "flightKey", "ref", "refs",
)
SOLD_OUT_KEYS = ("soldOut", "isSoldOut", "unavailable", "isUnavailable", "waitlist", "isWaitlist")


def is_iata(value: Any) -> bool:
    return isinstance(value, str) and bool(IATA_RE.match(value))


def to_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    m = _ISO_DATE.match(s)
    try:
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = _DMY_MON.match(s)
        if m and m.group(2).lower() in _MONTHS:
            return date(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)))
    except ValueError:
        return None
    return None


def is_datetime_string(value: Any) -> bool:
    return isinstance(value, str) and bool(_ISO_DATE.match(value.strip())) and len(value.strip()) > 10


def clean_datetime(value: Any) -> str | None:
    """Normalise "2027-03-01T09:00:00.000-05:00" to "2027-03-01T09:00:00-05:00"."""
    if not isinstance(value, str) or not _ISO_DATE.match(value.strip()):
        return None
    s = value.strip().replace(" ", "T", 1)
    s = re.sub(r"(T\d{2}:\d{2}(?::\d{2})?)\.\d+", r"\1", s)
    return s


def as_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip().replace(",", "")
        if re.fullmatch(r"-?\d+(\.\d+)?", s):
            return float(s)
    return None


def as_int(value: Any) -> int | None:
    n = as_number(value)
    return int(round(n)) if n is not None else None


def get_ci(d: Any, names: Iterable[str]) -> Any:
    """Case-insensitive lookup of the first present, non-null key."""
    if not isinstance(d, dict):
        return None
    lower = {k.lower(): k for k in d if isinstance(k, str)}
    for name in names:
        key = lower.get(name.lower())
        if key is not None and d[key] is not None and d[key] != "":
            return d[key]
    return None


def has_key_ci(d: dict, names: Iterable[str]) -> bool:
    lower = {k.lower() for k in d if isinstance(k, str)}
    return any(n.lower() in lower for n in names)


def walk(node: Any, path: tuple = ()) -> Iterator[tuple[tuple, Any]]:
    """Pre-order traversal yielding (path, node) for every JSON node."""
    stack = [(path, node)]
    while stack:
        p, n = stack.pop()
        yield p, n
        if isinstance(n, dict):
            items = list(n.items())
            for k, v in reversed(items):
                if isinstance(v, (dict, list)):
                    stack.append((p + (k,), v))
        elif isinstance(n, list):
            for i in range(len(n) - 1, -1, -1):
                if isinstance(n[i], (dict, list)):
                    stack.append((p + (i,), n[i]))


_CABIN_LETTERS = {"Y": "economy", "M": "economy", "E": "economy", "W": "premium", "J": "business",
                  "C": "business", "B": "business", "F": "first", "P": "first", "A": "first"}


def normalize_cabin(value: Any) -> str | None:
    if isinstance(value, dict):
        value = get_ci(value, ("code", "name", "value", "cabin", "label", "type"))
    if not isinstance(value, str):
        return None
    s = value.strip()
    if len(s) == 1:
        return _CABIN_LETTERS.get(s.upper())
    t = re.sub(r"[^a-z]", "", s.lower())
    if "premium" in t:
        return "premium"
    if "first" in t:
        return "first"
    if "business" in t or "qsuite" in t or t.startswith("bus") or t in ("biz", "busi"):
        return "business"
    if "economy" in t or t.startswith("eco") or t in ("coach",):
        return "economy"
    return None


def cabin_from_text(text: str | None) -> str | None:
    """Cabin mentioned in free text such as "Business Off-Peak" (no single letters)."""
    if not text:
        return None
    t = text.lower()
    for word, cabin in (("premium", "premium"), ("first", "first"), ("business", "business"),
                        ("qsuite", "business"), ("economy", "economy")):
        if word in t:
            return cabin
    return None


def _code(value: Any) -> str | None:
    if is_iata(value):
        return value
    if isinstance(value, dict):
        for k in ("locationCode", "airportCode", "iataCode", "code", "iata", "airport", "station",
                  "stationCode", "cityCode"):
            v = get_ci(value, (k,))
            if is_iata(v):
                return v
            if isinstance(v, dict):
                inner = get_ci(v, ("code", "iataCode", "locationCode"))
                if is_iata(inner):
                    return inner
    return None


_ORIGIN_KEYS = (
    "origin", "originCode", "originLocationCode", "originAirport", "originAirportCode", "departureAirport",
    "departureAirportCode", "departureStation", "departureLocationCode", "departureCode", "boardPoint",
    "boardPointCode", "from", "fromStation", "fromAirport", "originIata", "departureIata",
)
_DEST_KEYS = (
    "destination", "destinationCode", "destinationLocationCode", "destinationAirport", "destinationAirportCode",
    "arrivalAirport", "arrivalAirportCode", "arrivalStation", "arrivalLocationCode", "arrivalCode", "offPoint",
    "offPointCode", "to", "toStation", "toAirport", "destinationIata", "arrivalIata",
)
_DEP_OBJ = ("departure", "departureInfo", "departureDetails", "dep", "origin", "from")
_ARR_OBJ = ("arrival", "arrivalInfo", "arrivalDetails", "arr", "destination", "to")
_NESTED_TIME = ("dateTime", "localDateTime", "dateTimeLocal", "at", "scheduledDateTime", "scheduledTime",
                "localTime", "time", "date")
_DEP_TIME = ("departureDateTime", "departureDateTimeLocal", "localDepartureDateTime", "departureLocalDateTime",
             "departureTime", "scheduledDeparture", "std", "departureDate", "departure")
_ARR_TIME = ("arrivalDateTime", "arrivalDateTimeLocal", "localArrivalDateTime", "arrivalLocalDateTime",
             "arrivalTime", "scheduledArrival", "sta", "arrivalDate", "arrival")
_FLIGHT_NO = ("marketingFlightNumber", "flightNumber", "flightNo", "flightNum", "fltNumber", "number",
              "flightCode", "flightDesignator", "flight")
_CARRIER = ("marketingAirlineCode", "marketingCarrierCode", "marketingCarrier", "carrierCode", "airlineCode",
            "carrier", "airline", "marketingAirline")
_OP_CARRIER = ("operatingAirlineCode", "operatingCarrierCode", "operatingCarrier", "operatingAirline")
_AIRCRAFT = ("aircraftCode", "aircraft", "equipment", "aircraftType", "equipmentCode", "aircraftName")
_DURATION = ("duration", "flightDuration", "durationInMinutes", "durationMinutes", "elapsedTime", "travelTime")


def _datetime_from(d: dict, flat_keys: tuple, obj_keys: tuple) -> str | None:
    for k in flat_keys:
        v = get_ci(d, (k,))
        if is_datetime_string(v):
            return clean_datetime(v)
    for k in obj_keys:
        obj = get_ci(d, (k,))
        if isinstance(obj, dict):
            for tk in _NESTED_TIME:
                v = get_ci(obj, (tk,))
                if is_datetime_string(v):
                    return clean_datetime(v)
            # Separate date + time fields: {"date": "2027-03-01", "time": "09:05"}
            dv, tv = get_ci(obj, ("date", "localDate")), get_ci(obj, ("time", "localTime"))
            if to_date(dv) and isinstance(tv, str) and re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", tv.strip()):
                return f"{to_date(dv).isoformat()}T{tv.strip().zfill(5)}"
    return None


def _carrier_code(value: Any) -> str | None:
    if isinstance(value, dict):
        value = get_ci(value, ("code", "iataCode", "airlineCode", "carrierCode"))
    if isinstance(value, str) and re.fullmatch(r"[A-Z0-9]{2}", value.strip().upper()):
        return value.strip().upper()
    return None


def duration_minutes(value: Any) -> int | None:
    if isinstance(value, str):
        m = re.fullmatch(r"P(?:T)?(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?", value.strip().upper())
        if m and (m.group(1) or m.group(2)):
            return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
        m = re.fullmatch(r"(\d+)\s*h\s*(\d+)?\s*m?", value.strip().lower())
        if m:
            return int(m.group(1)) * 60 + int(m.group(2) or 0)
        return None
    n = as_int(value)
    if n is None or n <= 0:
        return None
    # Amadeus reports seconds; most BFFs minutes. No flight segment exceeds 24h.
    return n // 60 if n > 24 * 60 else n


def segment_from_dict(d: Any) -> Segment | None:
    """Return a Segment if ``d`` looks like a single flight segment."""
    if not isinstance(d, dict):
        return None
    origin = None
    for k in _ORIGIN_KEYS:
        origin = _code(get_ci(d, (k,)))
        if origin:
            break
    dest = None
    for k in _DEST_KEYS:
        dest = _code(get_ci(d, (k,)))
        if dest:
            break
    if origin is None or dest is None:
        dep_obj = next((get_ci(d, (k,)) for k in _DEP_OBJ if isinstance(get_ci(d, (k,)), dict)), None)
        arr_obj = next((get_ci(d, (k,)) for k in _ARR_OBJ if isinstance(get_ci(d, (k,)), dict)), None)
        origin = origin or _code(dep_obj)
        dest = dest or _code(arr_obj)
    if not origin or not dest or origin == dest:
        return None
    dep = _datetime_from(d, _DEP_TIME, _DEP_OBJ)
    arr = _datetime_from(d, _ARR_TIME, _ARR_OBJ)
    # Flight number / carrier may sit on the segment or in a nested {"flight": {...}} object.
    sources = [d] + [v for v in (get_ci(d, ("flight", "flightInfo", "marketing", "marketingInfo")),)
                     if isinstance(v, dict)]
    number = None
    carrier = None
    for src in sources:
        for k in _FLIGHT_NO:
            v = get_ci(src, (k,))
            if (isinstance(v, (int, str)) and not isinstance(v, bool)
                    and re.fullmatch(r"[A-Z0-9]{0,3}\s?\d{1,5}[A-Z]?", str(v).strip().upper())):
                number = str(v).strip().upper()
                break
        for k in _CARRIER:
            carrier = carrier or _carrier_code(get_ci(src, (k,)))
        if number:
            break
    if dep is None and number is None:
        return None
    op = None
    for k in _OP_CARRIER:
        op = _carrier_code(get_ci(d, (k,)))
        if op:
            break
    aircraft = None
    for k in _AIRCRAFT:
        v = get_ci(d, (k,))
        if isinstance(v, dict):
            v = get_ci(v, ("code", "name"))
        if isinstance(v, str) and v.strip():
            aircraft = v.strip()
            break
    dur = None
    for k in _DURATION:
        dur = duration_minutes(get_ci(d, (k,)))
        if dur:
            break
    seats = None
    for k in SEATS_KEYS:
        seats = as_int(get_ci(d, (k,)))
        if seats is not None:
            break
    return Segment(
        origin=origin,
        destination=dest,
        departure=dep,
        arrival=arr,
        carrier=carrier,
        flight_number=number,
        operating_carrier=op,
        aircraft=aircraft,
        duration_min=dur,
        cabin=normalize_cabin(get_ci(d, CABIN_KEYS)),
        booking_class=get_ci(d, ("bookingClass", "rbd", "classOfService", "fareClass")) if isinstance(
            get_ci(d, ("bookingClass", "rbd", "classOfService", "fareClass")), str) else None,
        seats=seats,
    )


def direct_avios(d: dict, container_key: Any = None) -> list[tuple[int, str]]:
    """Avios amounts stored directly in ``d`` as (amount, key) pairs.

    Matches keys such as ``avios``/``totalMiles``/``points``, generic amount keys
    under an Avios-named parent (``convertedMiles.base``) and amounts whose
    sibling currency says AVIOS/FFCURRENCY. Balances, earning, cash and
    strike-through prices are ignored.
    """
    cur = get_ci(d, CURRENCY_KEYS)
    cur_is_avios = isinstance(cur, str) and cur.strip().upper() in AVIOS_CURRENCIES
    ck = container_key if isinstance(container_key, str) else ""
    parent_is_avios = bool(ck) and bool(AVIOS_WORD.search(ck)) and not AVIOS_BLOCK.search(ck)
    out: list[tuple[int, str]] = []
    for k, v in d.items():
        if not isinstance(k, str) or isinstance(v, bool):
            continue
        n = as_int(v)
        if n is None or not 100 <= n <= 5_000_000:
            continue
        if AVIOS_WORD.search(k):
            if not AVIOS_BLOCK.search(k):
                out.append((n, k))
        elif k.lower() in GENERIC_AMOUNT_KEYS and (parent_is_avios or cur_is_avios):
            if not (ck and AVIOS_BLOCK.search(ck)):
                out.append((n, k))
    return out


def currency_decimals(payload: Any) -> dict[str, int]:
    """Find {"USD": {"decimalPlaces": 2}} style dictionaries anywhere in a payload."""
    out: dict[str, int] = {}
    for _path, node in walk(payload):
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(k, str) and len(k) == 3 and k.isupper() and isinstance(v, dict):
                    dp = get_ci(v, ("decimalPlaces", "decimals", "minorUnit"))
                    if isinstance(dp, int) and 0 <= dp <= 4:
                        out[k] = dp
    return out


def scale_amount(value: Any, currency: str | None, decimals: dict[str, int]) -> float | None:
    n = as_number(value)
    if n is None:
        return None
    if currency and currency in decimals and float(n).is_integer() and not isinstance(value, float):
        return round(n / (10 ** decimals[currency]), 2)
    return round(n, 2)
