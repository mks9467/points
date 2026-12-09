"""Turn flight-offer API responses into AwardOffer records.

Two strategies are tried in order:

* :func:`parse_amadeus` understands the Amadeus Digital API "air-bounds"
  shape (``data.airBoundGroups`` + ``dictionaries.flight``) that airline
  websites built on Amadeus DAPI (Qatar's ``/dapi/`` services) return.
* :class:`GenericOfferParser` handles anything else. It locates flight
  segments (objects with airports, times and flight numbers) and Avios
  amounts anywhere in the JSON, then pairs every price with the itinerary
  that structurally owns it, and picks up cabin, fare label, seats and taxes
  from around the price.

Raw responses are kept in the database, so ``qrsearch reparse`` can rebuild
the index if these heuristics are improved later.
"""

from __future__ import annotations

import copy
import re
from collections import OrderedDict, defaultdict
from typing import Any

from ..models import AwardOffer, Segment
from .util import (
    AVIOS_CURRENCIES,
    AVIOS_WORD,
    CABIN_KEYS,
    LABEL_KEYS,
    REF_KEYS,
    SEATS_KEYS,
    SOLD_OUT_KEYS,
    as_int,
    as_number,
    cabin_from_text,
    currency_decimals,
    direct_avios,
    get_ci,
    normalize_cabin,
    scale_amount,
    segment_from_dict,
    walk,
)

TIER_WORD = re.compile(r"off[-_ ]?peak|privilege[-_ ]?deal|peak|saver|flexi|classic|standard|\bq[12]\b", re.I)
CONTEXT_BLOCK = re.compile(r"cash|slider|member|account|balance|profile|user|loyalty|earn|accru|wallet|customer|upgrade", re.I)
TAX_KEY = re.compile(r"tax|fee|surcharge|remainingnonconverted|carriercharge|cashamount|cashprice", re.I)
_SPECIFIC_LABEL_KEYS = tuple(k for k in LABEL_KEYS if k not in ("name", "title", "label"))
_MARKER_KEYS = {k.lower() for k in CABIN_KEYS + _SPECIFIC_LABEL_KEYS + SEATS_KEYS} | {
    "bookingclass", "rbd", "farebasis", "fareid", "offerid", "fareoptionid", "productid", "priceid",
}
_REF_KEYS_LOWER = {k.lower() for k in REF_KEYS}
_BAD_STATUS = {"soldout", "sold_out", "unavailable", "notavailable", "not_available", "waitlist", "closed"}


def parse_offers(payload: Any, *, date: str | None = None, cabin: str | None = None) -> list[AwardOffer]:
    offers: list[AwardOffer] = []
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, dict) and isinstance(data.get("airBoundGroups"), list):
        offers = parse_amadeus(payload, default_date=date, default_cabin=cabin)
    if not offers:
        offers = GenericOfferParser(payload, default_date=date, default_cabin=cabin).parse()
    return dedupe_offers(offers)


def count_segments(payload: Any) -> int:
    """How many flight-segment-like objects a payload contains (for "unparsed" detection)."""
    return sum(1 for _p, node in walk(payload) if isinstance(node, dict) and segment_from_dict(node))


def make_offer(
    segments: list[Segment],
    avios: int,
    *,
    taxes: float | None = None,
    currency: str | None = None,
    label: str | None = None,
    seats: int | None = None,
    offer_cabin: str | None = None,
    default_date: str | None = None,
    default_cabin: str | None = None,
) -> AwardOffer:
    seg_cabins = [s.cabin for s in segments]
    known = [c for c in seg_cabins if c]
    mixed = len(set(known)) > 1
    if mixed:
        cabin = "mixed"
    elif known and len(known) == len(seg_cabins):
        cabin = known[0]
    else:
        cabin = known[0] if known else (offer_cabin or cabin_from_text(label) or default_cabin or "unknown")
    if seats is None:
        seg_seats = [s.seats for s in segments if s.seats is not None]
        seats = min(seg_seats) if seg_seats else None
    first_dep = segments[0].departure or ""
    return AwardOffer(
        origin=segments[0].origin,
        destination=segments[-1].destination,
        date=first_dep[:10] if len(first_dep) >= 10 else (default_date or ""),
        cabin=cabin,
        segments=segments,
        avios=avios,
        taxes=taxes,
        currency=currency,
        seats=seats,
        fare_label=label,
        mixed_cabin=mixed,
        segment_cabins=seg_cabins,
    )


def dedupe_offers(offers: list[AwardOffer]) -> list[AwardOffer]:
    """Drop duplicates, preferring records that know their cabin and seats."""
    best: OrderedDict[tuple, AwardOffer] = OrderedDict()
    for o in offers:
        key = (o.itinerary_key(), o.avios, (o.fare_label or "").lower())
        cur = best.get(key)
        if cur is None:
            best[key] = o
            continue
        score = lambda x: (x.cabin not in ("unknown",), x.seats is not None, x.taxes is not None)  # noqa: E731
        if score(o) > score(cur):
            best[key] = o
    # Same itinerary/price/label but genuinely different cabins stay separate.
    out: OrderedDict[tuple, AwardOffer] = OrderedDict()
    for o in best.values():
        out.setdefault((o.itinerary_key(), o.avios, (o.fare_label or "").lower(), o.cabin), o)
    return list(out.values())


def _sold_out(d: Any) -> bool:
    if not isinstance(d, dict):
        return False
    for k in SOLD_OUT_KEYS:
        if get_ci(d, (k,)) is True:
            return True
    if get_ci(d, ("available", "isAvailable", "bookable", "isBookable")) is False:
        return True
    status = get_ci(d, ("status", "availabilityStatus"))
    if isinstance(status, dict):
        status = get_ci(status, ("value", "code"))
    if isinstance(status, str) and re.sub(r"[^a-z_]", "", status.lower()) in _BAD_STATUS:
        return True
    return False


# --------------------------------------------------------------------------- Amadeus DAPI


def _family_name(families: Any, code: Any) -> str | None:
    if not code:
        return None
    fam = families.get(code) if isinstance(families, dict) else None
    name = get_ci(fam, ("commercialFareFamily", "name", "label", "description")) if isinstance(fam, dict) else None
    if isinstance(name, str) and name.strip() and name.strip().upper() != str(code).upper():
        return f"{name.strip()} ({code})"
    return str(code)


def _amadeus_prices(prices: dict, decimals: dict[str, int]) -> tuple[int | None, float | None, str | None]:
    mc = prices.get("milesConversion") or {}
    conv = mc.get("convertedMiles") or {}
    avios = as_int(conv.get("base")) or as_int(conv.get("total"))
    totals = prices.get("totalPrices") or []
    tp = totals[0] if totals and isinstance(totals[0], dict) else {}
    if not avios and str(tp.get("currencyCode", "")).upper() in AVIOS_CURRENCIES:
        avios = as_int(tp.get("base")) or as_int(tp.get("total"))
    taxes = currency = None
    rem = mc.get("remainingNonConverted") or {}
    if isinstance(rem, dict) and rem.get("currencyCode") and str(rem["currencyCode"]).upper() not in AVIOS_CURRENCIES:
        currency = rem["currencyCode"]
        taxes = scale_amount(rem.get("total", rem.get("totalTaxes")), currency, decimals)
    elif tp.get("currencyCode") and str(tp["currencyCode"]).upper() not in AVIOS_CURRENCIES:
        currency = tp["currencyCode"]
        taxes = scale_amount(tp.get("totalTaxes", tp.get("total")), currency, decimals)
    return avios, taxes, currency


def parse_amadeus(payload: dict, *, default_date: str | None = None,
                  default_cabin: str | None = None) -> list[AwardOffer]:
    dictionaries = payload.get("dictionaries") or {}
    flights = dictionaries.get("flight") or {}
    families = dictionaries.get("fareFamilyWithServices") or dictionaries.get("fareFamily") or {}
    decimals = currency_decimals(dictionaries)
    out: list[AwardOffer] = []
    for group in payload["data"].get("airBoundGroups") or []:
        if not isinstance(group, dict):
            continue
        details = group.get("boundDetails") or {}
        refs = [s.get("flightId") for s in details.get("segments") or [] if isinstance(s, dict)]
        base: list[Segment] = []
        for ref in refs:
            seg = segment_from_dict(flights.get(ref))
            if seg is None:
                base = []
                break
            base.append(seg)
        if not base:
            continue
        for bound in group.get("airBounds") or []:
            if not isinstance(bound, dict) or _sold_out(bound):
                continue
            avios, taxes, currency = _amadeus_prices(bound.get("prices") or {}, decimals)
            if not avios:
                continue
            per_flight = {a.get("flightId"): a for a in bound.get("availabilityDetails") or [] if isinstance(a, dict)}
            segments = []
            for ref, seg in zip(refs, base):
                s = copy.copy(seg)
                a = per_flight.get(ref) or {}
                s.cabin = normalize_cabin(a.get("cabin")) or s.cabin
                if isinstance(a.get("bookingClass"), str):
                    s.booking_class = a["bookingClass"]
                quota = as_int(a.get("quota") if a.get("quota") is not None else a.get("seatsAvailable"))
                if quota is not None:
                    s.seats = quota
                segments.append(s)
            label = _family_name(families, bound.get("fareFamilyCode"))
            out.append(make_offer(segments, avios, taxes=taxes, currency=currency, label=label,
                                  default_date=default_date, default_cabin=default_cabin))
    return out


# --------------------------------------------------------------------------- generic


class GenericOfferParser:
    """Structure-agnostic offer extraction (see module docstring)."""

    def __init__(self, payload: Any, default_date: str | None = None, default_cabin: str | None = None):
        self.payload = payload
        self.default_date = default_date
        self.default_cabin = default_cabin
        self.parent: dict[int, Any] = {}
        self.key: dict[int, Any] = {}
        self.byid: dict[int, Any] = {}
        self.nodes: list[Any] = []
        self.decimals = currency_decimals(payload)

    # -- indexing ----------------------------------------------------------
    def _index(self) -> None:
        stack: list[tuple[Any, Any, Any]] = [(self.payload, None, None)]
        while stack:
            node, parent, key = stack.pop()
            nid = id(node)
            self.parent[nid] = parent
            self.key[nid] = key
            self.byid[nid] = node
            self.nodes.append(node)
            children = list(node.items()) if isinstance(node, dict) else list(enumerate(node))
            for k, v in reversed(children):
                if isinstance(v, (dict, list)):
                    stack.append((v, node, k))

    def _ancestors(self, node: Any):
        p = self.parent.get(id(node))
        while p is not None:
            yield p
            p = self.parent.get(id(p))

    def _find_segments(self) -> None:
        cands = {id(n): s for n in self.nodes if isinstance(n, dict) for s in [segment_from_dict(n)] if s}
        containers = {id(a) for nid in cands for a in self._ancestors(self.byid[nid]) if id(a) in cands}
        self.seg: dict[int, Segment] = {nid: s for nid, s in cands.items() if nid not in containers}
        # Lookup tables such as {"SEG-1": {...}, "SEG-2": {...}} are dictionaries, not itineraries.
        by_parent: dict[int, list[int]] = defaultdict(list)
        for nid in self.seg:
            p = self.parent.get(nid)
            if isinstance(p, dict):
                by_parent[id(p)].append(nid)
        self.dict_leaf: set[int] = set()
        self.ref: dict[str, int] = {}
        for kids in by_parent.values():
            if len(kids) >= 2:
                for nid in kids:
                    self.dict_leaf.add(nid)
                    self.ref[str(self.key[nid])] = nid
        for nid in self.seg:
            node = self.byid[nid]
            for k in ("id", "flightId", "segmentId", "segmentRef", "segmentKey", "flightKey", "key", "ref",
                      "refId", "uid"):
                v = get_ci(node, (k,))
                if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v):
                    self.ref.setdefault(str(v), nid)
        # Segment leaves under each node (document order) and references to them.
        self.inline: dict[int, list[int]] = defaultdict(list)
        order = {id(n): i for i, n in enumerate(self.nodes)}
        for nid in sorted(self.seg, key=order.get):
            if nid in self.dict_leaf:
                continue
            self.inline[nid].append(nid)
            for a in self._ancestors(self.byid[nid]):
                self.inline[id(a)].append(nid)
        self.refs: dict[int, list[int]] = defaultdict(list)
        for node in self.nodes:
            if not isinstance(node, dict) or id(node) in self.seg:
                continue
            direct = []
            for k, v in node.items():
                if not isinstance(k, str) or k.lower() not in _REF_KEYS_LOWER:
                    continue
                for item in v if isinstance(v, list) else [v]:
                    if isinstance(item, (str, int)) and not isinstance(item, bool) and str(item) in self.ref:
                        direct.append(self.ref[str(item)])
            if direct:
                self.refs[id(node)].extend(direct)
                for a in self._ancestors(node):
                    self.refs[id(a)].extend(direct)

    # -- itinerary association --------------------------------------------
    def _chain(self, ids: list[int]) -> list[int] | None:
        unique: OrderedDict[str, int] = OrderedDict()
        for i in ids:
            unique.setdefault(self.seg[i].key(), i)
        ordered = list(unique.values())
        if not ordered or len(ordered) > 6:
            return None

        def ok(seq: list[int]) -> bool:
            segs = [self.seg[i] for i in seq]
            return all(a.destination == b.origin for a, b in zip(segs, segs[1:]))

        if ok(ordered):
            return ordered
        if all(self.seg[i].departure for i in ordered):
            by_time = sorted(ordered, key=lambda i: self.seg[i].departure or "")
            if ok(by_time):
                return by_time
        return None

    def _itinerary(self, node: Any) -> tuple[list[int], Any] | None:
        n = node
        while n is not None:
            nid = id(n)
            for table in (self.inline, self.refs):
                ids = table.get(nid)
                if ids:
                    chain = self._chain(ids)
                    return (chain, n) if chain else None
            n = self.parent.get(nid)
        return None

    # -- helpers -------------------------------------------------------------
    def _container_key(self, node: Any) -> Any:
        k = self.key.get(id(node))
        if isinstance(k, int):
            p = self.parent.get(id(node))
            return self.key.get(id(p)) if p is not None else None
        return k

    def _context_blocked(self, node: Any) -> bool:
        keys = []
        n: Any = node
        for _ in range(4):
            k = self.key.get(id(n))
            if isinstance(k, str):
                keys.append(k)
            n = self.parent.get(id(n))
            if n is None:
                break
        return any(CONTEXT_BLOCK.search(k) for k in keys)

    def _is_list_item(self, node: Any) -> bool:
        return isinstance(self.parent.get(id(node)), list)

    def _has_markers(self, d: dict, generic: bool = False) -> bool:
        keys = {k.lower() for k in d if isinstance(k, str)}
        if keys & _MARKER_KEYS:
            return True
        return generic and bool(keys & {"name", "label", "title"})

    def _iter_dicts(self, root: Any):
        """Dicts under ``root`` (inclusive), not descending into flight segments."""
        stack = [root]
        while stack:
            n = stack.pop()
            if isinstance(n, dict):
                if id(n) in self.seg:
                    continue
                yield n
                stack.extend(v for v in n.values() if isinstance(v, (dict, list)))
            elif isinstance(n, list):
                stack.extend(v for v in n if isinstance(v, (dict, list)))

    def _rel_keys(self, node: Any, scope: Any) -> list[str]:
        keys = []
        n = node
        while n is not None and n is not scope:
            k = self.key.get(id(n))
            if isinstance(k, str):
                keys.append(k)
            n = self.parent.get(id(n))
        return list(reversed(keys))

    # -- main ---------------------------------------------------------------
    def parse(self) -> list[AwardOffer]:
        if not isinstance(self.payload, (dict, list)):
            return []
        self._index()
        self._find_segments()
        if not self.seg:
            return []
        groups: OrderedDict[int, dict] = OrderedDict()
        for node in self.nodes:
            if not isinstance(node, dict) or id(node) in self.seg:
                continue
            amounts = direct_avios(node, self._container_key(node))
            if not amounts or self._context_blocked(node):
                continue
            itin = self._itinerary(node)
            if itin is None:
                continue
            seg_ids, anchor = itin
            path = [node]
            if node is not anchor:
                for a in self._ancestors(node):
                    path.append(a)
                    if a is anchor:
                        break
            scope = None
            for i, p in enumerate(path):
                if isinstance(p, dict) and self._has_markers(p, generic=(i == 0)):
                    scope = p
                    break
            if scope is None:
                scope = next((p for p in path if isinstance(p, dict) and self._is_list_item(p)), None) or anchor
            idx = next(i for i, p in enumerate(path) if p is scope)
            above = [p for p in path[idx + 1:] if isinstance(p, dict)]
            g = groups.setdefault(id(scope), {"scope": scope, "above": above, "segs": seg_ids, "prices": []})
            for value, key in amounts:
                g["prices"].append((value, self._rel_keys(node, scope) + [key]))
        offers: list[AwardOffer] = []
        for g in groups.values():
            offers.extend(self._offers_from_group(g))
        return offers

    def _offers_from_group(self, g: dict) -> list[AwardOffer]:
        scope, above, seg_ids = g["scope"], g["above"], g["segs"]
        if _sold_out(scope):
            return []
        buckets: OrderedDict[tuple, list[int]] = OrderedDict()
        for value, rel in g["prices"]:
            cabin_hint = next((cabin_from_text(k) for k in rel if cabin_from_text(k)), None)
            tier_hint = next((m.group(0).lower() for k in rel for m in [TIER_WORD.search(k)] if m), None)
            buckets.setdefault((cabin_hint, tier_hint), []).append(value)

        base = [copy.copy(self.seg[i]) for i in seg_ids]
        strong = self._apply_segment_details(scope, seg_ids, base)
        label = self._labels(scope, above)
        scope_cabin = self._cabin(scope, above)
        seats = self._seats(scope, above)
        taxes, currency = self._taxes(scope, above)

        out = []
        for (cabin_hint, tier_hint), values in buckets.items():
            segs = [copy.copy(s) for s in base]
            offer_cabin = cabin_hint or scope_cabin or cabin_from_text(label)
            if offer_cabin and not strong:
                for s in segs:
                    s.cabin = offer_cabin
            # A tier named in the price's own key (e.g. "flexiAvios") outranks labels found nearby,
            # so it goes first: the classifier uses the first label part that names a tier.
            lab = label
            if tier_hint:
                lab = tier_hint if not label or label.lower() == tier_hint else f"{tier_hint} / {label}"
            out.append(make_offer(segs, min(values), taxes=taxes, currency=currency, label=lab, seats=seats,
                                  offer_cabin=offer_cabin, default_date=self.default_date,
                                  default_cabin=self.default_cabin))
        return out

    def _apply_segment_details(self, scope: Any, seg_ids: list[int], segs: list[Segment]) -> bool:
        """Per-segment cabin/seat details referenced by flight id (Amadeus availabilityDetails style)."""
        position = {sid: i for i, sid in enumerate(seg_ids)}
        applied = False
        for d in self._iter_dicts(scope):
            target = None
            for k, v in d.items():
                if isinstance(k, str) and k.lower() in _REF_KEYS_LOWER and isinstance(v, (str, int)):
                    sid = self.ref.get(str(v))
                    if sid in position:
                        target = position[sid]
                        break
            if target is None:
                continue
            cabin = normalize_cabin(get_ci(d, CABIN_KEYS))
            if cabin:
                segs[target].cabin = cabin
                applied = True
            rbd = get_ci(d, ("bookingClass", "rbd", "classOfService"))
            if isinstance(rbd, str):
                segs[target].booking_class = rbd
            seats = as_int(get_ci(d, SEATS_KEYS))
            if seats is not None and 0 <= seats < 1000:
                segs[target].seats = seats
        return applied

    def _labels(self, scope: Any, above: list[dict]) -> str | None:
        labels: list[str] = []

        def add(v: Any) -> None:
            if isinstance(v, dict):
                v = get_ci(v, ("name", "label", "code"))
            if isinstance(v, str):
                s = v.strip()
                if s and len(s) <= 60 and not s.isdigit() and s not in labels:
                    labels.append(s)

        for k in LABEL_KEYS:
            add(get_ci(scope, (k,)))
        for d in self._iter_dicts(scope):
            if d is not scope:
                for k in _SPECIFIC_LABEL_KEYS:
                    add(get_ci(d, (k,)))
        for d in above:
            for k in _SPECIFIC_LABEL_KEYS:
                add(get_ci(d, (k,)))
        return " / ".join(labels[:3]) or None

    def _cabin(self, scope: Any, above: list[dict]) -> str | None:
        for d in [scope, *above]:
            c = normalize_cabin(get_ci(d, CABIN_KEYS))
            if c:
                return c
        for d in self._iter_dicts(scope):
            c = normalize_cabin(get_ci(d, CABIN_KEYS))
            if c:
                return c
        return None

    def _seats(self, scope: Any, above: list[dict]) -> int | None:
        vals = []
        for d in [*self._iter_dicts(scope), *above]:
            n = as_int(get_ci(d, SEATS_KEYS))
            if n is not None and 0 <= n < 1000:
                vals.append(n)
        return min(vals) if vals else None

    def _taxes(self, scope: Any, above: list[dict]) -> tuple[float | None, str | None]:
        cands: list[tuple[int, Any, str | None]] = []
        dicts = [(d, False) for d in self._iter_dicts(scope)] + [(d, True) for d in above]
        for d, _direct in dicts:
            cur = get_ci(d, ("currencyCode", "currency"))
            for k, v in d.items():
                if not isinstance(k, str) or not TAX_KEY.search(k) or AVIOS_WORD.search(k):
                    continue
                if isinstance(v, dict):
                    amount = get_ci(v, ("total", "amount", "value", "totalAmount", "totalTaxes"))
                    c = get_ci(v, ("currencyCode", "currency")) or cur
                else:
                    amount, c = v, cur
                if isinstance(c, dict):
                    c = get_ci(c, ("code",))
                n = as_number(amount)
                if n is None or n < 0 or (isinstance(c, str) and c.upper() in AVIOS_CURRENCIES):
                    continue
                cands.append((2 if "total" in k.lower() else 1, amount, c if isinstance(c, str) else None))
        if not cands:
            return None, None
        top = max(c[0] for c in cands)
        _score, amount, cur = next(c for c in cands if c[0] == top)
        return scale_amount(amount, cur, self.decimals), cur
