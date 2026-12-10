"""End to end against the mock Qatar site, in a real (headless) Chromium."""

from __future__ import annotations

import asyncio
import io
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

pytest.importorskip("playwright")

from qrsearch import auth, cli  # noqa: E402
from qrsearch.browser import Browser  # noqa: E402
from qrsearch.client import QatarClient  # noqa: E402
from qrsearch.config import credentials, load_config  # noqa: E402
from qrsearch.db import DB  # noqa: E402
from qrsearch.indexer import Indexer  # noqa: E402
from qrsearch.queries import find  # noqa: E402
from qrsearch.report import write_report  # noqa: E402

from .mock_site.server import PASSWORD, USERNAME, MockQatar, itineraries, no_seats, saver_open  # noqa: E402

CHROMIUM = os.environ.get("QRSEARCH_TEST_BROWSER", "/opt/pw-browsers/chromium")
pytestmark = pytest.mark.skipif(not Path(CHROMIUM).exists(),
                                reason="set QRSEARCH_TEST_BROWSER to a Chromium binary to run browser tests")

TODAY = date.today()


def first_day(pred, after: int = 20) -> date:
    d = TODAY + timedelta(days=after)
    while not pred(d):
        d += timedelta(days=1)
    return d


def bookable(d: date) -> bool:
    return not no_seats(d) and saver_open(d)


@pytest.fixture(scope="module")
def mock():
    m = MockQatar().start()
    yield m
    m.stop()


def write_config(tmp: Path, base_url: str, start: date, end: date, extra: str = "") -> Path:
    month = (TODAY + timedelta(days=40)).strftime("%Y-%m")
    path = tmp / "config.toml"
    path.write_text(f"""
data_dir = "data"
[browser]
channel = ""
executable_path = "{CHROMIUM}"
headless = true
[site]
base_url = "{base_url}"
award_calendar_url = "{{base}}/en-us/Privilege-Club/postLogin/dashboardqrpcuser/award-flight-finder.html?auto=JFK-BKK-{month}"
[search]
settle_s = 0.3
page_timeout_s = 12
api_timeout_s = 10
[rate_limit]
min_delay_s = 0
jitter_s = 0
max_per_hour = 100000
max_per_day = 100000
long_pause_every = 0
long_pause_s = 0
error_backoff_s = 0
max_backoff_s = 0
{extra}
[[groups]]
name = "t"
origins = ["JFK"]
destinations = ["BKK"]
mode = "legs"
verify = true
start = "{start.isoformat()}"
end = "{end.isoformat()}"
""", encoding="utf-8")
    return path


@pytest.fixture
def setup(tmp_path, mock, monkeypatch):
    monkeypatch.setenv("QR_USERNAME", USERNAME)
    monkeypatch.setenv("QR_PASSWORD", PASSWORD)
    mock.sessions.clear()
    mock.blocked = False
    monkeypatch.setattr(mock, "after_login", mock.after_login)

    def make(start: date | None = None, days: int = 7, extra: str = ""):
        start = start or TODAY + timedelta(days=20)
        path = write_config(tmp_path, mock.base_url, start, start + timedelta(days=days - 1), extra)
        cfg = load_config(path)
        return cfg, path, DB(cfg.db_path)

    return make


def test_login_search_learn_and_replay(setup, mock):
    cfg, _path, db = setup()
    day = first_day(lambda d: bookable(d) and bookable(d + timedelta(days=1)))
    no_saver = first_day(lambda d: not no_seats(d) and not saver_open(d))
    empty1 = first_day(no_seats)
    empty2 = first_day(no_seats, after=(empty1 - TODAY).days + 1)

    async def run():
        async with Browser(cfg) as browser:
            assert await auth.check_session(browser, cfg) is False
            assert await auth.ensure_session(browser, cfg, credentials(cfg), interactive=False)
            client = QatarClient(browser, cfg, db)

            r1 = await client.search_offers("JFK", "DOH", day, "business")
            assert (r1.method, r1.status) == ("ui", "ok"), r1.error
            savers = r1.savers("business")
            assert sorted(o.flights for o in savers) == ["QR702", "QR704"]
            assert all(o.avios == 70000 and o.seats == 2 for o in savers)
            assert sorted(o.avios for o in r1.offers if o.cabin == "business" and o.tier == "flexi") == [140000] * 2
            assert client.template("offers") is not None, client.learn_notes
            assert client.template("calendar") is not None, client.learn_notes

            r2 = await client.search_offers("JFK", "DOH", no_saver, "business")
            assert (r2.method, r2.status) == ("api", "ok"), r2.error
            assert not r2.savers("business") and r2.offers

            # "No flights" from a replay is only believed once the booking page said the same.
            r3 = await client.search_offers("JFK", "DOH", empty1, "business")
            assert (r3.method, r3.status) == ("ui", "empty"), r3.error
            r4 = await client.search_offers("JFK", "DOH", empty2, "business")
            assert (r4.method, r4.status) == ("api", "empty"), r4.error

            r5 = await client.search_offers("JFK", "BKK", day, "business")
            assert r5.status == "ok" and r5.method == "api"
            through = {o.flights: o.avios for o in r5.savers("business")}
            assert through.get("QR704 QR830") == 90000 and through.get("QR702 QR832") == 90000

            cal = await client.search_calendar("JFK", "DOH", day, "business")
            assert cal.status == "ok" and len(cal.days) == 7

            r6 = await client.capture("JFK", "DOH", day, "business")
            assert any(e.kind == "offers" for e in r6.exchanges)

    asyncio.run(run())
    assert db.snapshot_exists("JFK", "DOH", day.isoformat(), "business")
    assert db.snapshot_exists("JFK", "DOH", day.isoformat(), "economy")  # other cabins in the same answer
    assert not db.snapshot_exists("JFK", "DOH", empty1.isoformat(), "economy")
    assert db.snapshot_exists("JFK", "DOH", empty1.isoformat(), "business")


def expected_connection_days(start: date, end: date) -> set[str]:
    last_leg = end + timedelta(days=1)
    out = set()
    d = start
    while d <= end:
        for itin in itineraries("JFK", "BKK", d):
            if all(s["day"] <= last_leg and bookable(s["day"]) for s in itin):
                out.add(d.isoformat())
        d += timedelta(days=1)
    return out


def test_index_end_to_end(setup, mock, tmp_path, capsys):
    cfg, path, db = setup(days=7)
    lines: list[str] = []
    stats = asyncio.run(Indexer(cfg, db, interactive=False, out=lines.append).run())
    assert not stats.problem, (stats.stopped, lines[-5:])
    assert stats.stopped == "the index is up to date"
    assert stats.statuses["error"] == 0, lines

    g = cfg.groups[0]
    start, end = date.fromisoformat(g.start), date.fromisoformat(g.end)
    expected = expected_connection_days(start, end)
    assert expected, "the mock's rules should leave some saver days in the window"
    results = find(cfg, db, origins=["JFK"], destinations=["BKK"], cabin="business", start=g.start, end=g.end)
    assert {r.date for r in results} == expected
    assert all(r.status == "confirmed" and r.avios == 90000 for r in results), results
    purposes = dict(db.q("SELECT purpose, COUNT(*) FROM searches GROUP BY purpose"))
    assert purposes.get("verify") == len(expected)
    assert purposes.get("calendar", 0) >= 2

    # The command line front ends work on a real index.
    for argv in (["find", "JFK-BKK"], ["find", "--to", "BKK", "--format", "json"], ["calendar", "JFK-BKK"],
                 ["status"], ["plan"], ["changes", "--since", "7d"], ["reparse"]):
        assert cli.main(["--config", str(path), *argv]) == 0, argv
    out = capsys.readouterr().out
    assert "confirmed" in out and "JFK-BKK" in out
    assert {r.date for r in find(cfg, db, origins=["JFK"], destinations=["BKK"], cabin="business",
                                 start=g.start, end=g.end)} == expected  # reparse kept everything

    report = write_report(cfg, db, tmp_path / "report.html")
    check_report(report, len(expected))


def check_report(path: Path, n_rows: int) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROMIUM)
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(path.as_uri())
        page.wait_for_selector("#table tbody tr")
        assert not errors, errors
        assert page.locator("#table tbody tr").count() == n_rows
        assert page.eval_on_selector("#grid", "c => c.width > 0 && c.height > 0")
        page.hover("#grid", position={"x": 5, "y": 30})
        page.select_option("#f-status", "confirmed")
        page.select_option("#theme", "dark")
        assert not errors, errors
        browser.close()


def test_person_logs_in_while_login_waits(setup, mock, capsys):
    # The login page also offers "log in with a one-time code" (a visible OTP-ish field):
    # that must not be taken for a code prompt. qrsearch waits while the person logs in.
    cfg, _path, _db = setup()

    async def person(page):
        await asyncio.sleep(6)  # people take a while: qrsearch checks the page several times meanwhile
        await page.fill("input[name=username]", USERNAME)
        await page.fill("input[name=password]", PASSWORD)
        await page.click("button[type=submit]")

    async def run():
        async with Browser(cfg) as browser:
            assert await auth.login_state(browser.page, cfg) == "unknown"  # about:blank
            helper = asyncio.create_task(person(browser.page))
            ok = await auth.login(browser, cfg, None, interactive=True, timeout_s=60)
            await helper
            return ok, await auth.check_session(browser, cfg)

    assert asyncio.run(run()) == (True, True)
    out = capsys.readouterr().out
    assert "Log in to Privilege Club in the Chrome window" in out and "code from Qatar" not in out


def test_enter_confirms_a_login_the_page_cannot_show(setup, mock, monkeypatch, capsys):
    # After logging in, the site lands on a page that says nothing about the login; the person
    # presses Enter in the terminal. An Enter pressed too early must not cut the login short.
    cfg, _path, _db = setup()
    mock.after_login = "/"
    read_fd, write_fd = os.pipe()

    class Terminal(io.TextIOWrapper):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", Terminal(io.BufferedReader(io.FileIO(read_fd, "r"))))
    monkeypatch.setattr(auth, "_enter_queue", None)

    async def person(page):
        await asyncio.sleep(3)
        os.write(write_fd, b"\n")  # too early: still on the login page
        await asyncio.sleep(1)
        await page.fill("input[name=username]", USERNAME)
        await page.fill("input[name=password]", PASSWORD)
        await page.click("button[type=submit]")
        await page.wait_for_url(mock.base_url + "/")
        await asyncio.sleep(3)
        os.write(write_fd, b"\n")

    async def run():
        async with Browser(cfg) as browser:
            helper = asyncio.create_task(person(browser.page))
            ok = await auth.login(browser, cfg, None, interactive=True, timeout_s=60)
            await helper
            return ok

    try:
        assert asyncio.run(run()) is True
    finally:
        os.close(write_fd)
    out = capsys.readouterr().out
    assert "press Enter here when you are" in out
    assert out.count("still shows the login page") == 1


def test_closing_after_the_browser_is_gone(setup):
    # Ctrl-C also stops Chrome and Playwright's driver; closing afterwards must stay quiet.
    cfg, _path, _db = setup()

    async def run():
        browser = await Browser(cfg).start()
        await browser._pw.stop()
        await browser.close()

    asyncio.run(run())


def test_relogin_when_session_expires(setup, mock):
    cfg, _path, db = setup(days=3)
    lines: list[str] = []

    def out(line: str) -> None:
        lines.append(line)
        if "JFK-DOH" in line and not any("logging in again" in x for x in lines):
            mock.sessions.clear()  # the site logs us out after the first search

    stats = asyncio.run(Indexer(cfg, db, interactive=False, out=out).run())
    assert not stats.problem, (stats.stopped, lines)
    assert any("logging in again" in x for x in lines)
    assert stats.stopped == "the index is up to date"


def test_stops_when_blocked(setup, mock):
    cfg, _path, db = setup(days=3)
    lines: list[str] = []

    def out(line: str) -> None:
        lines.append(line)
        if "JFK-DOH" in line or "DOH-BKK" in line:
            mock.blocked = True

    stats = asyncio.run(Indexer(cfg, db, interactive=False, out=out).run())
    assert stats.problem
    assert "access denied" in stats.stopped.lower()
    assert stats.statuses["blocked"] == 1


def test_learn_calendar_command(setup, mock):
    cfg, path, db = setup()
    assert cli.main(["--config", str(path), "learn", "calendar", "--route", "JFK-BKK", "--timeout", "60"]) == 0
    tpl = db.get_template("calendar")
    assert tpl and tpl["source"] == "manual" and tpl["anchor_kind"] == "month"
    assert {r["kind"] for r in tpl["rules"]} >= {"origin", "destination", "month_start", "month_end"}
    assert tpl["ok_count"] == 1
