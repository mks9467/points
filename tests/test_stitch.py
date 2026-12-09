from datetime import timedelta

from qrsearch.db import DB
from qrsearch.queries import find, route_days
from qrsearch.stitch import stitch

from .helpers import day, doh_bkk, jfk_doh, make_cfg, store, through


def build(tmp_path, d, *, leg2_days=(1, 2)):
    cfg = make_cfg(tmp_path, start=20, days=3)
    db = DB(cfg.db_path)
    store(cfg, db, "JFK", "DOH", d, jfk_doh(d))
    for k in leg2_days:
        store(cfg, db, "DOH", "BKK", d + timedelta(days=k), doh_bkk(d + timedelta(days=k)))
    return cfg, db


def test_connections_respect_the_connection_window(tmp_path):
    d = day(20)
    cfg, db = build(tmp_path, d)
    conns = stitch(db, cfg, origins=["JFK"], destinations=["BKK"], hub="DOH", cabin="business")
    pairs = {(c.flights, c.layover_min) for c in conns}
    # QR702 lands 06:40, QR704 17:00 (Doha time); QR832 leaves 08:10, QR830 19:35.
    assert ("QR702 QR832", 90) in pairs
    assert ("QR702 QR830", 775) in pairs
    assert ("QR704 QR830", 155) in pairs
    assert ("QR704 QR832", 910) in pairs  # next morning, still within 24 h
    assert all(60 <= c.layover_min <= 1440 for c in conns)
    assert all(c.status == "likely" and c.avios == 110000 and c.seats == 2 for c in conns)
    cfg.index.min_connection_minutes = 120
    flights = {c.flights for c in stitch(db, cfg, origins=["JFK"], destinations=["BKK"], hub="DOH", cabin="business")}
    assert "QR702 QR832" not in flights


def test_end_to_end_search_confirms_or_splits(tmp_path):
    d = day(20)
    cfg, db = build(tmp_path, d)
    store(cfg, db, "JFK", "BKK", d, [through(d, ("QR704", "QR830"), 90000)])
    conns = {c.flights: c for c in stitch(db, cfg, origins=["JFK"], destinations=["BKK"], hub="DOH",
                                          cabin="business")}
    assert conns["QR704 QR830"].status == "confirmed" and conns["QR704 QR830"].avios == 90000
    assert conns["QR702 QR832"].status == "split"  # searched end to end, not offered as one saver award
    # An end-to-end result that predates the legs no longer settles it.
    db.conn.execute("UPDATE snapshots SET checked_at='2020-01-01T00:00:00+00:00' WHERE origin='JFK' AND destination='BKK'")
    conns = {c.flights: c for c in stitch(db, cfg, origins=["JFK"], destinations=["BKK"], hub="DOH",
                                          cabin="business")}
    assert conns["QR702 QR832"].status == "likely"


def test_best_only_keeps_one_per_day(tmp_path):
    d = day(20)
    cfg, db = build(tmp_path, d)
    best = stitch(db, cfg, origins=["JFK"], destinations=["BKK"], hub="DOH", cabin="business", best_only=True)
    assert len(best) == 1 and best[0].options == 4
    assert best[0].layover_min == 90  # equal price: shortest connection wins


def test_find_merges_confirmed_and_likely(tmp_path):
    d = day(20)
    cfg, db = build(tmp_path, d)
    d2 = d + timedelta(days=1)
    store(cfg, db, "JFK", "DOH", d2, jfk_doh(d2))
    store(cfg, db, "DOH", "BKK", d2 + timedelta(days=2), doh_bkk(d2 + timedelta(days=2)))
    store(cfg, db, "JFK", "BKK", d, [through(d, ("QR704", "QR830"), 90000)])
    rows = find(cfg, db, origins=["JFK"], destinations=["BKK"], cabin="business")
    by_date = {r.date: r for r in rows}
    assert by_date[d.isoformat()].status == "confirmed" and by_date[d.isoformat()].avios == 90000
    assert not by_date[d.isoformat()].avios_is_sum
    assert by_date[d2.isoformat()].status == "likely" and by_date[d2.isoformat()].avios_is_sum
    assert by_date[d2.isoformat()].via == "DOH"
    assert find(cfg, db, origins=["JFK"], destinations=["BKK"], cabin="business", include_likely=False)[0].date \
        == d.isoformat()
    every = find(cfg, db, origins=["JFK"], destinations=["BKK"], cabin="business", all_options=True,
                 include_split=True)
    assert {r.status for r in every} == {"confirmed", "likely", "split"}
    assert find(cfg, db, origins=["JFK"], destinations=["BKK"], cabin="business", max_avios=80000) == []
    assert find(cfg, db, origins=["JFK"], destinations=["BKK"], cabin="business", min_seats=3) == []


def test_route_days(tmp_path):
    d = day(20)
    cfg, db = build(tmp_path, d, leg2_days=(1,))
    store(cfg, db, "JFK", "DOH", d + timedelta(days=2), jfk_doh(d + timedelta(days=2), saver=False))
    store(cfg, db, "DOH", "BKK", d + timedelta(days=2), doh_bkk(d + timedelta(days=2)))
    days = {x.date: x for x in route_days(cfg, db, "JFK", "BKK", "business", d, d + timedelta(days=3))}
    assert days[d.isoformat()].status == "likely" and days[d.isoformat()].avios == 110000
    assert days[(d + timedelta(days=2)).isoformat()].status == "none"
    assert days[(d + timedelta(days=3)).isoformat()].status == "unknown"
