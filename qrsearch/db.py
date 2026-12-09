"""SQLite storage for searches, raw responses, offers, calendars and change events.

Model:

* ``searches``      one row per request sent to Qatar (offers or calendar).
* ``raw_responses`` gzip'd API responses (kept for ``qrsearch reparse``).
* ``offers``        parsed award offers, tied to the search that found them.
* ``snapshots``     which search is the current truth for (origin, destination,
                    date, cabin); queries always read through it.
* ``calendar_*``    lowest-price calendar days and which dates were covered.
* ``saver_state`` / ``events``  saver availability per route/date/cabin and
                    when it opened or closed.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import AwardOffer, CalendarDay

SCHEMA = """
CREATE TABLE IF NOT EXISTS searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    date TEXT NOT NULL,
    cabin TEXT,
    method TEXT,
    group_name TEXT,
    purpose TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    error TEXT,
    n_offers INTEGER NOT NULL DEFAULT 0,
    n_days INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_searches_route ON searches(kind, origin, destination, date);
CREATE INDEX IF NOT EXISTS ix_searches_started ON searches(started_at);

CREATE TABLE IF NOT EXISTS raw_responses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    search_id INTEGER NOT NULL,
    kind TEXT,
    url TEXT,
    method TEXT,
    status INTEGER,
    request_body BLOB,
    response_body BLOB,
    captured_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_raw_search ON raw_responses(search_id);

CREATE TABLE IF NOT EXISTS offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    search_id INTEGER NOT NULL,
    origin TEXT, destination TEXT, date TEXT,
    cabin TEXT, mixed_cabin INTEGER, segment_cabins TEXT,
    fare_label TEXT, tier TEXT, tier_source TEXT,
    avios INTEGER, taxes REAL, currency TEXT, seats INTEGER,
    stops INTEGER, departure TEXT, arrival TEXT, duration_min INTEGER,
    flights TEXT, via TEXT, segments_json TEXT
);
CREATE INDEX IF NOT EXISTS ix_offers_search ON offers(search_id);
CREATE INDEX IF NOT EXISTS ix_offers_route ON offers(origin, destination, date, cabin, tier);

CREATE TABLE IF NOT EXISTS snapshots (
    origin TEXT NOT NULL, destination TEXT NOT NULL, date TEXT NOT NULL, cabin TEXT NOT NULL,
    search_id INTEGER NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (origin, destination, date, cabin)
);
CREATE INDEX IF NOT EXISTS ix_snapshots_search ON snapshots(search_id);

CREATE TABLE IF NOT EXISTS calendar_days (
    origin TEXT NOT NULL, destination TEXT NOT NULL, date TEXT NOT NULL, cabin TEXT NOT NULL,
    avios INTEGER, available INTEGER, taxes REAL, currency TEXT, label TEXT,
    search_id INTEGER, checked_at TEXT,
    PRIMARY KEY (origin, destination, date, cabin)
);

CREATE TABLE IF NOT EXISTS calendar_coverage (
    origin TEXT NOT NULL, destination TEXT NOT NULL, date TEXT NOT NULL,
    checked_at TEXT NOT NULL, search_id INTEGER,
    has_data INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (origin, destination, date)
);

CREATE TABLE IF NOT EXISTS saver_state (
    origin TEXT NOT NULL, destination TEXT NOT NULL, date TEXT NOT NULL, cabin TEXT NOT NULL,
    available INTEGER NOT NULL, avios INTEGER, seats INTEGER, flights TEXT,
    changed_at TEXT, checked_at TEXT,
    PRIMARY KEY (origin, destination, date, cabin)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL, kind TEXT NOT NULL,
    origin TEXT, destination TEXT, date TEXT, cabin TEXT,
    avios INTEGER, seats INTEGER, flights TEXT,
    notified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_events_at ON events(at);

CREATE TABLE IF NOT EXISTS templates (
    kind TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    learned_at TEXT NOT NULL,
    ok_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);
"""

OK_STATUSES = ("ok", "empty")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _gz(text: str | None) -> bytes | None:
    return gzip.compress(text.encode("utf-8")) if text is not None else None


def ungz(blob: bytes | None) -> str | None:
    return gzip.decompress(blob).decode("utf-8") if blob is not None else None


class DB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        if str(path) != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        if self.conn.in_transaction:
            yield self.conn
            return
        self.conn.execute("BEGIN")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def q(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(params)).fetchall()

    # ------------------------------------------------------------------ searches
    def start_search(self, kind: str, origin: str, destination: str, date: str, cabin: str | None,
                     method: str | None = None, group: str | None = None, purpose: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO searches(kind, origin, destination, date, cabin, method, group_name, purpose, started_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (kind, origin, destination, date, cabin, method, group, purpose, iso(utcnow())),
        )
        return int(cur.lastrowid)

    def close_running(self) -> int:
        """Mark searches left 'running' by an interrupted process."""
        cur = self.conn.execute("UPDATE searches SET status='interrupted', finished_at=? WHERE status='running'",
                                (iso(utcnow()),))
        return cur.rowcount

    def count_purpose_since(self, purpose: str, since: datetime) -> int:
        return int(self.q("SELECT COUNT(*) FROM searches WHERE purpose=? AND started_at >= ?",
                          (purpose, iso(since)))[0][0])

    def last_search(self, status: str | None = None) -> sqlite3.Row | None:
        sql = "SELECT * FROM searches" + (" WHERE status=?" if status else "") + " ORDER BY id DESC LIMIT 1"
        rows = self.q(sql, (status,) if status else ())
        return rows[0] if rows else None

    def finish_search(self, search_id: int, status: str, *, error: str | None = None, n_offers: int = 0,
                      n_days: int = 0, method: str | None = None) -> None:
        self.conn.execute(
            "UPDATE searches SET status=?, error=?, n_offers=?, n_days=?, finished_at=?, "
            "method=COALESCE(?, method) WHERE id=?",
            (status, error, n_offers, n_days, iso(utcnow()), method, search_id),
        )

    def count_searches_since(self, since: datetime) -> int:
        return int(self.q("SELECT COUNT(*) FROM searches WHERE started_at >= ?", (iso(since),))[0][0])

    def search_times_since(self, since: datetime) -> list[datetime]:
        rows = self.q("SELECT started_at FROM searches WHERE started_at >= ? ORDER BY started_at", (iso(since),))
        return [parse_iso(r[0]) for r in rows]  # type: ignore[misc]

    def get_search(self, search_id: int) -> sqlite3.Row | None:
        rows = self.q("SELECT * FROM searches WHERE id=?", (search_id,))
        return rows[0] if rows else None

    # ------------------------------------------------------------------ raw
    def save_raw(self, search_id: int, kind: str, url: str, method: str, status: int | None,
                 request_body: str | None, response_body: str | None) -> int:
        cur = self.conn.execute(
            "INSERT INTO raw_responses(search_id, kind, url, method, status, request_body, response_body, captured_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (search_id, kind, url, method, status, _gz(request_body), _gz(response_body), iso(utcnow())),
        )
        return int(cur.lastrowid)

    def raw_for_search(self, search_id: int) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM raw_responses WHERE search_id=? ORDER BY id", (search_id,))

    def prune_raw(self, older_than_days: int = 14) -> int:
        """Delete raw responses of searches that are no longer any snapshot (failed or replaced)."""
        cutoff = iso(utcnow() - timedelta(days=older_than_days))
        cur = self.conn.execute(
            "DELETE FROM raw_responses WHERE captured_at < ? AND search_id NOT IN (SELECT search_id FROM snapshots)"
            " AND search_id NOT IN (SELECT search_id FROM calendar_coverage WHERE search_id IS NOT NULL)",
            (cutoff,),
        )
        return cur.rowcount

    # ------------------------------------------------------------------ offers / snapshots
    def save_offers(self, search_id: int, offers: list[AwardOffer]) -> None:
        rows = [
            (
                search_id, o.origin, o.destination, o.date, o.cabin, int(o.mixed_cabin), json.dumps(o.segment_cabins),
                o.fare_label, o.tier, o.tier_source, o.avios, o.taxes, o.currency, o.seats, o.stops,
                o.departure, o.arrival, o.duration_min, o.flights, o.via, o.segments_json(),
            )
            for o in offers
        ]
        self.conn.executemany(
            "INSERT INTO offers(search_id, origin, destination, date, cabin, mixed_cabin, segment_cabins, fare_label,"
            " tier, tier_source, avios, taxes, currency, seats, stops, departure, arrival, duration_min, flights, via,"
            " segments_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )

    def offers_for_search(self, search_id: int) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM offers WHERE search_id=? ORDER BY avios", (search_id,))

    def set_snapshots(self, origin: str, destination: str, date: str, cabins: Iterable[str], search_id: int,
                      checked_at: str, *, keep_raw: str = "latest", keep_history: bool = False) -> None:
        replaced: set[int] = set()
        for cabin in cabins:
            row = self.q("SELECT search_id FROM snapshots WHERE origin=? AND destination=? AND date=? AND cabin=?",
                         (origin, destination, date, cabin))
            if row and row[0][0] != search_id:
                replaced.add(int(row[0][0]))
            self.conn.execute(
                "INSERT INTO snapshots(origin, destination, date, cabin, search_id, checked_at) VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(origin, destination, date, cabin) DO UPDATE SET search_id=excluded.search_id,"
                " checked_at=excluded.checked_at",
                (origin, destination, date, cabin, search_id, checked_at),
            )
        for old in replaced:
            if self.q("SELECT 1 FROM snapshots WHERE search_id=? LIMIT 1", (old,)):
                continue
            if not keep_history:
                self.conn.execute("DELETE FROM offers WHERE search_id=?", (old,))
            if keep_raw != "all":
                self.conn.execute("DELETE FROM raw_responses WHERE search_id=?", (old,))

    def snapshot_times(self) -> dict[tuple[str, str, str, str], str]:
        return {(r[0], r[1], r[2], r[3]): r[4] for r in
                self.q("SELECT origin, destination, date, cabin, checked_at FROM snapshots")}

    def snapshot_searches(self, since: str | None = None) -> list[int]:
        sql = "SELECT DISTINCT search_id FROM snapshots"
        params: tuple = ()
        if since:
            sql += " WHERE checked_at >= ?"
            params = (since,)
        return [int(r[0]) for r in self.q(sql, params)]

    def saver_baseline(self, origin: str, destination: str, cabin: str) -> int | None:
        """Lowest confidently-saver price seen on a route/cabin (falls back to the lowest price seen)."""
        row = self.q(
            "SELECT MIN(avios) FROM offers WHERE origin=? AND destination=? AND cabin=? AND tier='saver'"
            " AND tier_source IN ('label','pair') AND avios > 0",
            (origin, destination, cabin),
        )
        if row and row[0][0]:
            return int(row[0][0])
        row = self.q(
            "SELECT MIN(m) FROM (SELECT MIN(avios) AS m FROM offers WHERE origin=? AND destination=? AND cabin=?"
            " AND avios > 0 UNION ALL SELECT MIN(avios) FROM calendar_days WHERE origin=? AND destination=?"
            " AND cabin=? AND avios > 0)",
            (origin, destination, cabin, origin, destination, cabin),
        )
        return int(row[0][0]) if row and row[0][0] else None

    def latest_offers(
        self,
        *,
        origins: Iterable[str] | None = None,
        destinations: Iterable[str] | None = None,
        cabin: str | None = None,
        start: str | None = None,
        end: str | None = None,
        tier: str | None = "saver",
        allow_mixed: bool = False,
        min_seats: int | None = None,
        max_avios: int | None = None,
        search_origin: str | None = None,
        search_destination: str | None = None,
    ) -> list[sqlite3.Row]:
        """Offers from the current snapshot of every route/date matching the filters."""
        where = ["(o.cabin = s.cabin" + (" OR (o.cabin = 'mixed' AND o.segment_cabins LIKE '%' || s.cabin || '%')"
                                         if allow_mixed else "") + ")"]
        params: list[Any] = []
        if cabin:
            where.append("s.cabin = ?")
            params.append(cabin)
        for col, values in (("o.origin", origins), ("o.destination", destinations)):
            if values is not None:
                values = list(values)
                if not values:
                    return []
                where.append(f"{col} IN ({','.join('?' * len(values))})")
                params.extend(values)
        if search_origin:
            where.append("s.origin = ?")
            params.append(search_origin)
        if search_destination:
            where.append("s.destination = ?")
            params.append(search_destination)
        if start:
            where.append("o.date >= ?")
            params.append(start)
        if end:
            where.append("o.date <= ?")
            params.append(end)
        if tier:
            where.append("o.tier = ?")
            params.append(tier)
        if min_seats:
            where.append("(o.seats IS NULL OR o.seats >= ?)")
            params.append(min_seats)
        if max_avios:
            where.append("o.avios <= ?")
            params.append(max_avios)
        sql = (
            "SELECT o.*, s.checked_at AS checked_at, s.origin AS search_origin, s.destination AS search_destination,"
            " s.date AS search_date, s.cabin AS snapshot_cabin FROM snapshots s JOIN offers o ON o.search_id = s.search_id"
            f" WHERE {' AND '.join(where)} GROUP BY o.id ORDER BY o.date, o.origin, o.destination, o.avios"
        )
        return self.q(sql, params)

    def snapshot_exists(self, origin: str, destination: str, date: str, cabin: str) -> sqlite3.Row | None:
        rows = self.q("SELECT * FROM snapshots WHERE origin=? AND destination=? AND date=? AND cabin=?",
                      (origin, destination, date, cabin))
        return rows[0] if rows else None

    def snapshot_map(self, *, origins: Iterable[str], destinations: Iterable[str], cabin: str,
                     start: str | None = None, end: str | None = None) -> dict[tuple[str, str, str], sqlite3.Row]:
        """(origin, destination, date) -> snapshot row for one cabin."""
        origins, destinations = list(origins), list(destinations)
        if not origins or not destinations:
            return {}
        sql = (f"SELECT * FROM snapshots WHERE cabin=? AND origin IN ({','.join('?' * len(origins))})"
               f" AND destination IN ({','.join('?' * len(destinations))})")
        params: list[Any] = [cabin, *origins, *destinations]
        if start:
            sql += " AND date >= ?"
            params.append(start)
        if end:
            sql += " AND date <= ?"
            params.append(end)
        return {(r["origin"], r["destination"], r["date"]): r for r in self.q(sql, params)}

    # ------------------------------------------------------------------ calendar
    def save_calendar(self, search_id: int, origin: str, destination: str, days: list[CalendarDay],
                      covered: Iterable[str], checked_at: str, has_data: bool = True) -> None:
        """Store calendar days. ``has_data=False`` marks dates as checked without letting the
        planner skip them (an empty or error calendar response proves nothing)."""
        self.conn.executemany(
            "INSERT INTO calendar_days(origin, destination, date, cabin, avios, available, taxes, currency, label,"
            " search_id, checked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(origin, destination, date, cabin)"
            " DO UPDATE SET avios=excluded.avios, available=excluded.available, taxes=excluded.taxes,"
            " currency=excluded.currency, label=excluded.label, search_id=excluded.search_id,"
            " checked_at=excluded.checked_at",
            [(origin, destination, d.date, d.cabin, d.avios, int(d.available), d.taxes, d.currency, d.label,
              search_id, checked_at) for d in days],
        )
        covered = sorted(set(covered) | {d.date for d in days})
        self.conn.executemany(
            "INSERT INTO calendar_coverage(origin, destination, date, checked_at, search_id, has_data)"
            " VALUES (?,?,?,?,?,?) ON CONFLICT(origin, destination, date) DO UPDATE SET"
            " checked_at=excluded.checked_at, search_id=excluded.search_id, has_data=excluded.has_data",
            [(origin, destination, d, checked_at, search_id, int(has_data)) for d in covered],
        )
        # Days this search covered but did not report have no award seats any more.
        self.conn.executemany(
            "DELETE FROM calendar_days WHERE origin=? AND destination=? AND date=? AND search_id<>?",
            [(origin, destination, d, search_id) for d in covered],
        )

    def calendar_coverage_times(self) -> dict[tuple[str, str, str], tuple[str, bool]]:
        return {(r[0], r[1], r[2]): (r[3], bool(r[4])) for r in
                self.q("SELECT origin, destination, date, checked_at, has_data FROM calendar_coverage")}

    def calendar_day_map(self) -> dict[tuple[str, str, str], dict[str, tuple[int | None, bool]]]:
        out: dict[tuple[str, str, str], dict[str, tuple[int | None, bool]]] = {}
        for r in self.q("SELECT origin, destination, date, cabin, avios, available FROM calendar_days"):
            out.setdefault((r[0], r[1], r[2]), {})[r[3]] = (r[4], bool(r[5]))
        return out

    def calendar_days(self, origin: str, destination: str) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM calendar_days WHERE origin=? AND destination=? ORDER BY date, cabin",
                      (origin, destination))

    # ------------------------------------------------------------------ saver state / events
    def update_saver_state(self, origin: str, destination: str, date: str, cabin: str, available: bool,
                           avios: int | None, seats: int | None, flights: str | None, checked_at: str, *,
                           record_event: bool = True) -> str | None:
        rows = self.q("SELECT available, changed_at FROM saver_state WHERE origin=? AND destination=? AND date=?"
                      " AND cabin=?", (origin, destination, date, cabin))
        kind = None
        changed_at = rows[0][1] if rows else None
        if not rows:
            kind = "first_seen" if available else None
            changed_at = checked_at
        elif bool(rows[0][0]) != available:
            kind = "opened" if available else "closed"
            changed_at = checked_at
        self.conn.execute(
            "INSERT INTO saver_state(origin, destination, date, cabin, available, avios, seats, flights, changed_at,"
            " checked_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(origin, destination, date, cabin) DO UPDATE SET"
            " available=excluded.available, avios=excluded.avios, seats=excluded.seats, flights=excluded.flights,"
            " changed_at=excluded.changed_at, checked_at=excluded.checked_at",
            (origin, destination, date, cabin, int(available), avios, seats, flights, changed_at, checked_at),
        )
        if kind and record_event:
            self.conn.execute(
                "INSERT INTO events(at, kind, origin, destination, date, cabin, avios, seats, flights)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (checked_at, kind, origin, destination, date, cabin, avios, seats, flights),
            )
        return kind

    def add_event(self, kind: str, origin: str, destination: str, date: str, cabin: str, avios: int | None,
                  seats: int | None, flights: str | None, at: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO events(at, kind, origin, destination, date, cabin, avios, seats, flights)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (at or iso(utcnow()), kind, origin, destination, date, cabin, avios, seats, flights),
        )

    def saver_open_set(self) -> set[tuple[str, str, str, str]]:
        return {(r[0], r[1], r[2], r[3]) for r in
                self.q("SELECT origin, destination, date, cabin FROM saver_state WHERE available=1")}

    def events_since(self, since: datetime,
                     kinds: Iterable[str] = ("opened", "closed", "first_seen", "connection")) -> list[sqlite3.Row]:
        kinds = list(kinds)
        return self.q(
            f"SELECT * FROM events WHERE at >= ? AND kind IN ({','.join('?' * len(kinds))}) ORDER BY at, date",
            [iso(since), *kinds],
        )

    def unnotified_events(self, kinds: Iterable[str] = ("opened",)) -> list[sqlite3.Row]:
        kinds = list(kinds)
        return self.q(f"SELECT * FROM events WHERE notified=0 AND kind IN ({','.join('?' * len(kinds))}) ORDER BY id",
                      kinds)

    def mark_notified(self, ids: Iterable[int]) -> None:
        self.conn.executemany("UPDATE events SET notified=1 WHERE id=?", [(i,) for i in ids])

    # ------------------------------------------------------------------ templates
    def get_template(self, kind: str) -> dict | None:
        rows = self.q("SELECT data, ok_count, fail_count, last_error, learned_at FROM templates WHERE kind=?", (kind,))
        if not rows:
            return None
        data = json.loads(rows[0][0])
        data.update(ok_count=rows[0][1], fail_count=rows[0][2], last_error=rows[0][3], learned_at=rows[0][4])
        return data

    def put_template(self, kind: str, data: dict) -> None:
        payload = {k: v for k, v in data.items() if k not in ("ok_count", "fail_count", "last_error", "learned_at")}
        self.conn.execute(
            "INSERT INTO templates(kind, data, learned_at) VALUES (?,?,?) ON CONFLICT(kind) DO UPDATE SET"
            " data=excluded.data, learned_at=excluded.learned_at, ok_count=0, fail_count=0, last_error=NULL",
            (kind, json.dumps(payload), iso(utcnow())),
        )

    def template_result(self, kind: str, ok: bool, error: str | None = None) -> None:
        if ok:
            self.conn.execute("UPDATE templates SET ok_count=ok_count+1, fail_count=0, last_error=NULL WHERE kind=?",
                              (kind,))
        else:
            self.conn.execute("UPDATE templates SET fail_count=fail_count+1, last_error=? WHERE kind=?", (error, kind))

    def delete_template(self, kind: str) -> None:
        self.conn.execute("DELETE FROM templates WHERE kind=?", (kind,))

    # ------------------------------------------------------------------ status
    def status_counts(self, since: datetime) -> dict[str, int]:
        return {r[0]: r[1] for r in self.q("SELECT status, COUNT(*) FROM searches WHERE started_at >= ?"
                                             " GROUP BY status", (iso(since),))}
