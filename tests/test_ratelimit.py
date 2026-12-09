import asyncio
from datetime import timedelta

import pytest

from qrsearch.config import RateConfig
from qrsearch.db import DB, iso, utcnow
from qrsearch.ratelimit import DailyCapReached, Pacer


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


def add_searches(db: DB, n: int, minutes_ago: float) -> None:
    at = iso(utcnow() - timedelta(minutes=minutes_ago))
    db.conn.executemany("INSERT INTO searches(kind, origin, destination, date, status, started_at)"
                        " VALUES ('offers','JFK','DOH','2027-01-01','ok',?)", [(at,)] * n)


def pacer(db, **kw):
    clock = Clock()
    cfg = RateConfig(min_delay_s=10, jitter_s=0, long_pause_every=0, **kw)
    return Pacer(cfg, db, sleep=clock.sleep, clock=clock, log=lambda m: None), clock


def test_spacing_between_searches():
    db = DB(":memory:")
    p, clock = pacer(db)
    asyncio.run(p.wait_turn())
    assert clock.slept == []
    p.done(True)
    clock.t += 3
    asyncio.run(p.wait_turn())
    assert clock.slept == [pytest.approx(7)]


def test_hourly_cap_waits_for_the_window():
    db = DB(":memory:")
    p, clock = pacer(db, max_per_hour=5)
    add_searches(db, 5, minutes_ago=50)
    real_sleep = clock.sleep

    async def sleep(s):  # the window moves on while we wait
        db.conn.execute("DELETE FROM searches")
        await real_sleep(s)

    p._sleep = sleep
    asyncio.run(p.wait_turn())
    assert 550 <= clock.slept[0] <= 610  # ~10 minutes until the oldest leaves the hour


def test_daily_cap_stops_unless_forever():
    db = DB(":memory:")
    p, _clock = pacer(db, max_per_day=3)
    add_searches(db, 3, minutes_ago=600)
    with pytest.raises(DailyCapReached):
        asyncio.run(p.wait_turn())

    async def sleep(s):  # with --forever it sleeps until the oldest search is a day old
        db.conn.execute("DELETE FROM searches")
        await _clock.sleep(s)

    p._sleep = sleep
    asyncio.run(p.wait_turn(forever=True))
    assert 14 * 3600 - 60 <= _clock.slept[0] <= 14 * 3600 + 60


def test_backoff_grows_and_resets():
    db = DB(":memory:")
    p, _ = pacer(db, error_backoff_s=60, max_backoff_s=200, max_consecutive_errors=3)
    assert [p.done(False), p.done(False), p.done(False)] == [60, 120, 200]
    assert p.too_many_errors
    assert p.done(None) == 0 and p.consecutive_errors == 3  # neutral: neither success nor failure
    assert p.done(True) == 0 and not p.too_many_errors


def test_long_pause_once_per_interval():
    db = DB(":memory:")
    clock = Clock()
    p = Pacer(RateConfig(min_delay_s=0, jitter_s=0, long_pause_every=2, long_pause_s=100), db,
              sleep=clock.sleep, clock=clock, log=lambda m: None)
    for _ in range(2):
        asyncio.run(p.wait_turn())
        p.done(True)
    asyncio.run(p.wait_turn())
    asyncio.run(p.wait_turn())  # same count: no second break
    assert len([s for s in clock.slept if s >= 75]) == 1
