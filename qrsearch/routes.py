"""Turn configured groups into concrete routes to index."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .config import Config, GroupConfig


@dataclass(frozen=True)
class Route:
    origin: str
    destination: str
    kind: str  # "od" (searched end to end) or "leg" (to/from the hub)
    group: str

    @property
    def key(self) -> str:
        return f"{self.origin}-{self.destination}"


def _dedupe(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    out = []
    for p in pairs:
        if p[0] != p[1] and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def od_pairs(cfg: Config, group: GroupConfig) -> list[tuple[str, str]]:
    """Origin/destination pairs the group is about (what a traveller would book)."""
    origins = cfg.expand(group.origins)
    dests = cfg.expand(group.destinations)
    outbound = [(o, d) for o in origins for d in dests]
    inbound = [(d, o) for o in origins for d in dests]
    pairs = {"outbound": outbound, "inbound": inbound, "both": outbound + inbound}[group.directions]
    return _dedupe(pairs)


def routes_for_group(cfg: Config, group: GroupConfig) -> list[Route]:
    """Routes that actually get searched for a group."""
    if group.mode == "od":
        return [Route(o, d, "od", group.name) for o, d in od_pairs(cfg, group)]
    hub = group.hub
    pairs: list[tuple[str, str]] = []
    for o, d in od_pairs(cfg, group):
        if o == hub or d == hub:
            pairs.append((o, d))
        else:
            pairs.append((o, hub))
            pairs.append((hub, d))
    return [Route(o, d, "leg", group.name) for o, d in _dedupe(pairs)]


def date_window(cfg: Config, group: GroupConfig, today: date) -> tuple[date, date]:
    start = today
    end = today + timedelta(days=cfg.index.booking_window_days)
    if group.start:
        start = max(start, date.fromisoformat(group.start))
    if group.end:
        end = min(end, date.fromisoformat(group.end))
    return start, end


def daterange(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def parse_route(text: str) -> tuple[str, str]:
    parts = [p.strip().upper() for p in text.replace(">", "-").replace("/", "-").split("-") if p.strip()]
    if len(parts) != 2 or not all(len(p) == 3 and p.isalpha() for p in parts):
        raise ValueError(f"Route must look like JFK-BKK, got {text!r}")
    return parts[0], parts[1]
