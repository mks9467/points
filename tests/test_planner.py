from datetime import date, timedelta

from qrsearch.db import DB, utcnow
from qrsearch.models import CalendarDay
from qrsearch.planner import R_NEW, build_plan, daily_capacity, group_budget
from qrsearch.templates import learn_template

from .helpers import TODAY, day, doh_bkk, jfk_doh, make_cfg, store, through


def keys(jobs, kind="offers", reason=None):
    return {(j.origin, j.destination, j.date) for j in jobs if j.kind == kind and (reason is None or j.reason == reason)}


def test_first_plan_sweeps_legs_date_by_date(tmp_path):
    cfg = make_cfg(tmp_path, destinations=("BKK", "SIN"), start=10, days=3)
    db = DB(cfg.db_path)
    jobs = build_plan(cfg, db)
    assert all(j.kind == "offers" and j.reason == "new" for j in jobs)
    # JFK-DOH for the 3 dates; DOH-BKK / DOH-SIN one day longer (second legs leave the hub a day later).
    assert keys(jobs) == ({("JFK", "DOH", day(10 + i)) for i in range(3)}
                          | {("DOH", d, day(10 + i)) for d in ("BKK", "SIN") for i in range(4)})
    dates = [j.date for j in jobs]
    assert dates == sorted(dates)


def test_route_order(tmp_path):
    cfg = make_cfg(tmp_path, start=10, days=3)
    cfg.index.order = "route"
    jobs = build_plan(cfg, DB(cfg.db_path))
    assert [j.route for j in jobs][:3] == ["JFK-DOH"] * 3


def test_fresh_dates_drop_out_until_they_are_due(tmp_path):
    cfg = make_cfg(tmp_path, start=40, days=3)
    db = DB(cfg.db_path)
    store(cfg, db, "JFK", "DOH", day(40), jfk_doh(day(40)))
    assert ("JFK", "DOH", day(40)) not in keys(build_plan(cfg, db))
    # A month later the weekly target is 4x overdue: it ranks ahead of never-searched dates.
    later = build_plan(cfg, db, now=utcnow() + timedelta(days=30))
    first = later[0]
    assert (first.reason, first.route, first.date) == ("refresh", "JFK-DOH", day(40))
    assert first.overdue > R_NEW


def test_near_term_dates_refresh_daily(tmp_path):
    cfg = make_cfg(tmp_path, start=3, days=1)
    db = DB(cfg.db_path)
    store(cfg, db, "JFK", "DOH", day(3), jfk_doh(day(3)))
    jobs = build_plan(cfg, db, now=utcnow() + timedelta(hours=30))
    assert ("JFK", "DOH", day(3)) in keys(jobs, reason="refresh")


def test_verify_jobs_follow_saver_legs_and_respect_the_budget(tmp_path):
    cfg = make_cfg(tmp_path, start=20, days=2)
    db = DB(cfg.db_path)
    d = day(20)
    store(cfg, db, "JFK", "DOH", d, jfk_doh(d))
    store(cfg, db, "DOH", "BKK", d + timedelta(days=1), doh_bkk(d + timedelta(days=1)))
    jobs = build_plan(cfg, db)
    assert keys(jobs, reason="verify") == {("JFK", "BKK", d)}
    verify = [j for j in jobs if j.reason == "verify"][0]
    new_same_day = [j for j in jobs if j.reason == "new" and j.date == d]
    assert all(j.sort_key < verify.sort_key for j in new_same_day)  # legs first, then the check
    assert not keys(build_plan(cfg, db, verify_budget=0), reason="verify")
    # Once confirmed end to end, nothing is due for that date.
    store(cfg, db, "JFK", "BKK", d, [through(d)], purpose="verify")
    assert not keys(build_plan(cfg, db), reason="verify")
    assert db.count_purpose_since("verify", utcnow() - timedelta(days=1)) == 1


def test_no_verify_without_saver_on_both_legs(tmp_path):
    cfg = make_cfg(tmp_path, start=20, days=1)
    db = DB(cfg.db_path)
    d = day(20)
    store(cfg, db, "JFK", "DOH", d, jfk_doh(d))
    store(cfg, db, "DOH", "BKK", d + timedelta(days=1), doh_bkk(d + timedelta(days=1), saver=False))
    assert not keys(build_plan(cfg, db), reason="verify")


def _calendar_template(db):
    tpl = learn_template("calendar", "https://example.test/dapi/cal?origin=JFK&destination=DOH"
                         "&fromDate=2027-01-07&toDate=2027-01-13", "GET", {}, None, origin="JFK",
                         destination="DOH", anchor=date(2027, 1, 10))
    assert tpl.usable
    tpl.span_days = 7
    db.put_template("calendar", tpl.to_dict())


def test_calendar_sweeps_come_first_and_prune_empty_dates(tmp_path):
    cfg = make_cfg(tmp_path, start=10, days=5)
    db = DB(cfg.db_path)
    _calendar_template(db)
    jobs = build_plan(cfg, db)
    assert jobs[0].kind == "calendar"
    assert {(j.route, j.date) for j in jobs if j.kind == "calendar"} == {("JFK-DOH", day(10)), ("DOH-BKK", day(10))}

    covered = [day(10 + i).isoformat() for i in range(5)]
    sid = db.start_search("calendar", "JFK", "DOH", covered[0], "business")
    # Award seats only on the first date: the other four need no offers search.
    db.save_calendar(sid, "JFK", "DOH", [CalendarDay(covered[0], "", 35000, True)], covered,
                     utcnow().isoformat(), has_data=True)
    jobs = build_plan(cfg, db)
    assert {d for o, dst, d in keys(jobs) if (o, dst) == ("JFK", "DOH")} == {day(10)}
    assert not [j for j in jobs if j.kind == "calendar" and j.route == "JFK-DOH"]


def test_empty_calendar_answers_prune_nothing(tmp_path):
    cfg = make_cfg(tmp_path, start=10, days=3)
    db = DB(cfg.db_path)
    _calendar_template(db)
    covered = [day(10 + i).isoformat() for i in range(3)]
    sid = db.start_search("calendar", "JFK", "DOH", covered[0], "business")
    db.save_calendar(sid, "JFK", "DOH", [], covered, utcnow().isoformat(), has_data=False)
    assert {d for o, dst, d in keys(build_plan(cfg, db)) if o == "JFK"} == {day(10 + i) for i in range(3)}


def test_recheck_when_the_calendar_contradicts_known_saver_space(tmp_path):
    cfg = make_cfg(tmp_path, start=40, days=1)
    db = DB(cfg.db_path)
    _calendar_template(db)
    d = day(40)
    store(cfg, db, "JFK", "DOH", d, jfk_doh(d))
    later = (utcnow() + timedelta(minutes=5)).isoformat()
    sid = db.start_search("calendar", "JFK", "DOH", d.isoformat(), "business")
    db.save_calendar(sid, "JFK", "DOH", [CalendarDay(d.isoformat(), "", None, False)], [d.isoformat()], later)
    assert ("JFK", "DOH", d) in keys(build_plan(cfg, db), reason="recheck")


def test_budget_numbers(tmp_path):
    cfg = make_cfg(tmp_path, destinations=("BKK", "SIN"), start=0, days=100)
    b = group_budget(cfg, cfg.groups[0], TODAY)
    assert (b.pairs, b.routes, b.days) == (2, 3, 100)
    assert b.route_dates == 300
    # 22 near-term days daily + 78 weekly, per route
    assert abs(b.daily_load - 3 * (22 + 78 / 7)) < 1e-6
    assert 0 < daily_capacity(cfg) <= cfg.rate.max_per_day
