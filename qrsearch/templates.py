"""Learn the booking site's own API requests and replay them for other routes and dates.

Qatar's booking pages call JSON APIs (``/dapi/public/bff/web/flight-search/...``)
whose exact request format is not documented and changes over time. Rather
than hard-coding it, qrsearch watches one real request made by the site, finds
the values it knows it searched for (origin, destination, dates) inside the
URL and body, and records where they are. Replaying the request for another
route or date then only swaps those values, so the request is otherwise
byte-for-byte what the site itself sends. Correlation ids are regenerated.
"""

from __future__ import annotations

import calendar
import copy
import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

DROP_HEADERS = {
    "cookie", "host", "content-length", "user-agent", "origin", "referer", "accept-encoding", "connection",
    "priority", "dnt", "upgrade-insecure-requests", "te", "pragma", "cache-control", "keep-alive",
    "proxy-connection", "expect",
}
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
YM_RE = re.compile(r"^(\d{4})-(\d{2})$")
MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
DATE_PATTERNS: dict[str, re.Pattern[str]] = {
    "iso": re.compile(r"^(\d{4}-\d{2}-\d{2})(.*)$", re.S),
    "dmy_mon": re.compile(r"^(\d{1,2}-[A-Za-z]{3}-\d{4})(.*)$", re.S),
    "dmy_slash": re.compile(r"^(\d{2}/\d{2}/\d{4})(.*)$", re.S),
    "mdy_slash": re.compile(r"^(\d{2}/\d{2}/\d{4})(.*)$", re.S),
    "compact": re.compile(r"^(\d{8})()$"),
}
DATE_KINDS = {"date", "month_start", "month_end", "ym", "month", "year"}


def add_months(year: int, month: int, n: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + n
    return total // 12, total % 12 + 1


def month_diff(a: date, b: date) -> int:
    return (b.year - a.year) * 12 + (b.month - a.month)


def last_day(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _parse(fmt: str, text: str) -> date | None:
    try:
        if fmt == "iso":
            return date.fromisoformat(text)
        if fmt == "dmy_mon":
            day, mon, year = text.split("-")
            return date(int(year), MON.index(mon[:3].title()) + 1, int(day))
        if fmt == "dmy_slash":
            return datetime.strptime(text, "%d/%m/%Y").date()
        if fmt == "mdy_slash":
            return datetime.strptime(text, "%m/%d/%Y").date()
        if fmt == "compact":
            return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None
    return None


def _format(fmt: str, d: date, original: str = "") -> str:
    if fmt == "iso":
        return d.isoformat()
    if fmt == "dmy_mon":
        day = str(d.day) if re.match(r"^\d-", original) else f"{d.day:02d}"
        mon = MON[d.month - 1]
        mon = mon.upper() if original[3:6].isupper() or original[2:5].isupper() else mon
        return f"{day}-{mon}-{d.year}"
    if fmt == "dmy_slash":
        return d.strftime("%d/%m/%Y")
    if fmt == "mdy_slash":
        return d.strftime("%m/%d/%Y")
    if fmt == "compact":
        return d.strftime("%Y%m%d")
    raise ValueError(fmt)


@dataclass
class Rule:
    where: str  # body | query | path | header
    path: list  # JSON path (body), [index] (query/path/form), [name] (header)
    kind: str  # origin | destination | date | month_start | month_end | ym | month | year | uuid
    fmt: str = ""
    offset: int = 0  # days for "date", months for the month kinds


@dataclass
class RequestTemplate:
    kind: str  # offers | calendar
    url: str
    method: str
    headers: dict[str, str]
    body: str | None
    body_format: str  # json | form | raw | none
    rules: list[Rule]
    anchor_origin: str
    anchor_destination: str
    anchor_date: str
    anchor_kind: str = "date"  # date | month
    span_days: int | None = None
    source: str = "ui"
    warnings: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        kinds = {r.kind for r in self.rules}
        return "origin" in kinds and "destination" in kinds and bool(kinds & DATE_KINDS)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> RequestTemplate:
        fields = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        clean = {k: v for k, v in data.items() if k in fields}
        clean["rules"] = [Rule(**r) for r in clean.get("rules", [])]
        return cls(**clean)

    def describe(self) -> str:
        parts = [f"{r.where}:{'.'.join(str(p) for p in r.path)}={r.kind}{'%+d' % r.offset if r.offset else ''}"
                 for r in self.rules]
        return f"{self.method} {urlsplit(self.url).path} [{', '.join(parts)}]"


# --------------------------------------------------------------------------- learning


def _detect(value: Any, key: Any, origin: str, destination: str, anchor: date, anchor_kind: str) -> Rule | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        s = value.strip()
        if s == origin:
            return Rule("", [], "origin")
        if s == destination:
            return Rule("", [], "destination")
        if UUID_RE.match(s):
            return Rule("", [], "uuid")
        m = YM_RE.match(s)
        if m:
            months = (int(m.group(1)) - anchor.year) * 12 + int(m.group(2)) - anchor.month
            return Rule("", [], "ym", offset=months) if abs(months) <= 13 else None
        best: tuple[int, Rule] | None = None
        for fmt, rx in DATE_PATTERNS.items():
            m = rx.match(s)
            if not m:
                continue
            d = _parse(fmt, m.group(1))
            if d is None or abs((d - anchor).days) > 400:
                continue
            delta = (d - anchor).days
            if anchor_kind == "month" and d.day == 1:
                rule = Rule("", [], "month_start", fmt=fmt, offset=month_diff(anchor, d))
            elif anchor_kind == "month" and d.day == last_day(d.year, d.month):
                rule = Rule("", [], "month_end", fmt=fmt, offset=month_diff(anchor, d))
            else:
                rule = Rule("", [], "date", fmt=fmt, offset=delta)
            # Ambiguous dd/mm vs mm/dd: keep the reading closest to what was searched.
            if best is None or abs(delta) < best[0]:
                best = (abs(delta), rule)
        return best[1] if best else None
    if isinstance(value, int):
        k = str(key or "").lower()
        if k in ("month", "monthnumber", "calendarmonth", "departuremonth") and value == anchor.month:
            return Rule("", [], "month")
        if k in ("year", "calendaryear", "departureyear") and value == anchor.year:
            return Rule("", [], "year")
    return None


def _walk_scalars(obj: Any, path: tuple = ()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk_scalars(v, path + (k,))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk_scalars(v, path + (i,))
    else:
        yield path, obj


def clean_headers(headers: dict[str, str]) -> dict[str, str]:
    out = {}
    for k, v in headers.items():
        kl = k.lower()
        if kl in DROP_HEADERS or kl.startswith("sec-") or kl.startswith(":"):
            continue
        out[k] = v
    return out


def learn_template(kind: str, url: str, method: str, headers: dict[str, str], body: str | None, *, origin: str,
                   destination: str, anchor: date, anchor_kind: str = "date", source: str = "ui") -> RequestTemplate:
    rules: list[Rule] = []
    body_format = "none"
    if body:
        try:
            obj = json.loads(body)
            body_format = "json"
            for path, value in _walk_scalars(obj):
                rule = _detect(value, path[-1] if path else None, origin, destination, anchor, anchor_kind)
                if rule:
                    rule.where, rule.path = "body", list(path)
                    rules.append(rule)
        except ValueError:
            if "=" in body and "\n" not in body:
                body_format = "form"
                for i, (k, v) in enumerate(parse_qsl(body, keep_blank_values=True)):
                    rule = _detect(v, k, origin, destination, anchor, anchor_kind)
                    if rule:
                        rule.where, rule.path = "form", [i]
                        rules.append(rule)
            else:
                body_format = "raw"
    parts = urlsplit(url)
    for i, (k, v) in enumerate(parse_qsl(parts.query, keep_blank_values=True)):
        rule = _detect(v, k, origin, destination, anchor, anchor_kind)
        if rule:
            rule.where, rule.path = "query", [i]
            rules.append(rule)
    for i, seg in enumerate(parts.path.split("/")):
        rule = _detect(seg, None, origin, destination, anchor, anchor_kind)
        if rule and rule.kind != "uuid":
            rule.where, rule.path = "path", [i]
            rules.append(rule)
    kept = clean_headers(headers)
    for k, v in kept.items():
        if isinstance(v, str) and UUID_RE.match(v.strip()):
            rules.append(Rule("header", [k], "uuid"))
    tpl = RequestTemplate(
        kind=kind, url=url, method=method.upper(), headers=kept, body=body, body_format=body_format, rules=rules,
        anchor_origin=origin, anchor_destination=destination, anchor_date=anchor.isoformat(),
        anchor_kind=anchor_kind, source=source,
    )
    found = {r.kind for r in rules}
    if "origin" not in found or "destination" not in found:
        tpl.warnings.append(f"could not find {origin}/{destination} in the request (the site may use city codes)")
    if not found & DATE_KINDS:
        tpl.warnings.append("could not find the searched date in the request")
    return tpl


# --------------------------------------------------------------------------- rendering


def _set_path(obj: Any, path: list, value: Any) -> None:
    for p in path[:-1]:
        obj = obj[p]
    obj[path[-1]] = value


def _get_path(obj: Any, path: list) -> Any:
    for p in path:
        obj = obj[p]
    return obj


def _render_value(rule: Rule, original: Any, origin: str, destination: str, anchor: date) -> Any:
    k = rule.kind
    if k == "origin":
        return origin
    if k == "destination":
        return destination
    if k == "uuid":
        new = str(uuid.uuid4())
        return new.upper() if str(original).isupper() else new
    if k in ("date", "month_start", "month_end"):
        if k == "date":
            d = anchor + timedelta(days=rule.offset)
        else:
            y, m = add_months(anchor.year, anchor.month, rule.offset)
            d = date(y, m, 1) if k == "month_start" else date(y, m, last_day(y, m))
        m_ = DATE_PATTERNS[rule.fmt].match(str(original))
        head, suffix = (m_.group(1), m_.group(2)) if m_ else ("", "")
        return _format(rule.fmt, d, head) + suffix
    y, m = add_months(anchor.year, anchor.month, rule.offset)
    if k == "ym":
        return f"{y:04d}-{m:02d}"
    if k == "month":
        return m
    if k == "year":
        return y
    raise ValueError(f"unknown rule kind {k}")


def render(tpl: RequestTemplate, origin: str, destination: str, anchor: date) -> tuple[str, str, dict[str, str], str | None]:
    """Build (url, method, headers, body) for another route/date."""
    if tpl.anchor_kind == "month":
        anchor = anchor.replace(day=1)
    body = tpl.body
    if tpl.body_format == "json" and body:
        obj = json.loads(body)
        for r in tpl.rules:
            if r.where == "body":
                _set_path(obj, r.path, _render_value(r, _get_path(obj, r.path), origin, destination, anchor))
        body = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    elif tpl.body_format == "form" and body:
        pairs = parse_qsl(body, keep_blank_values=True)
        for r in tpl.rules:
            if r.where == "form":
                i = r.path[0]
                pairs[i] = (pairs[i][0], str(_render_value(r, pairs[i][1], origin, destination, anchor)))
        body = urlencode(pairs)
    parts = urlsplit(tpl.url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    segments = parts.path.split("/")
    new_query, new_path = parts.query, parts.path
    for r in tpl.rules:
        if r.where == "query":
            i = r.path[0]
            query[i] = (query[i][0], str(_render_value(r, query[i][1], origin, destination, anchor)))
            new_query = urlencode(query)
        elif r.where == "path":
            i = r.path[0]
            segments[i] = quote(str(_render_value(r, segments[i], origin, destination, anchor)), safe="-_.~:")
            new_path = "/".join(segments)
    url = urlunsplit((parts.scheme, parts.netloc, new_path, new_query, parts.fragment))
    headers = copy.deepcopy(tpl.headers)
    for r in tpl.rules:
        if r.where == "header" and r.path and r.path[0] in headers:
            headers[r.path[0]] = str(_render_value(r, headers[r.path[0]], origin, destination, anchor))
    return url, tpl.method, headers, body
