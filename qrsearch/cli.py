"""Command line interface: ``qrsearch <command>``. Run ``qrsearch --help`` for the list."""

from __future__ import annotations

import argparse
import asyncio
import calendar as calmod
import csv
import json
import logging
import os
import re
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__, airports, auth
from .config import CABINS, EXAMPLE_CONFIG, Config, credentials, load_config
from .db import DB, parse_iso, utcnow
from .routes import parse_route

log = logging.getLogger("qrsearch")

SECRET_HEADER = re.compile(r"auth|cookie|token|session|csrf|secret|key|signature", re.I)


# ============================================================================ helpers


def open_db(cfg: Config) -> DB:
    return DB(cfg.db_path)


def fmt_day(ds: str) -> str:
    return date.fromisoformat(ds).strftime("%a %d %b %Y")


def fmt_avios(n: int | None, approx: bool = False) -> str:
    if not n:
        return "-"
    return f"{'~' if approx else ''}{int(n):,}"


def fmt_money(amount: float | None, currency: str | None) -> str:
    if amount is None:
        return "-"
    return f"{amount:,.0f} {currency or ''}".strip()


def fmt_time(value: str | None) -> str:
    if not value or "T" not in value:
        return "-"
    return value.split("T", 1)[1][:5]


def fmt_times(dep: str | None, arr: str | None) -> str:
    if not dep:
        return "-"
    out = f"{fmt_time(dep)}-{fmt_time(arr)}"
    try:
        days = (date.fromisoformat((arr or "")[:10]) - date.fromisoformat(dep[:10])).days
        if days > 0:
            out += f"+{days}"
    except ValueError:
        pass
    return out


def fmt_duration(minutes: int | None) -> str:
    if minutes is None:
        return "-"
    return f"{minutes // 60}h{minutes % 60:02d}"


def fmt_age(ts: str | None) -> str:
    dt = parse_iso(ts)
    if dt is None:
        return "-"
    secs = max((utcnow() - dt).total_seconds(), 0)
    if secs < 3600:
        return f"{int(secs // 60)}m ago"
    if secs < 86400 * 2:
        return f"{int(secs // 3600)}h ago"
    return f"{int(secs // 86400)}d ago"


def table(headers: list[str], rows: list[list[Any]], right: set[int] | None = None) -> str:
    right = right or set()
    cells = [[str(c) for c in r] for r in rows]
    widths = [max([len(h)] + [len(r[i]) for r in cells]) for i, h in enumerate(headers)]

    def line(vals: list[str]) -> str:
        return "  ".join(v.rjust(w) if i in right else v.ljust(w) for i, (v, w) in enumerate(zip(vals, widths))).rstrip()

    out = [line(headers), line(["-" * w for w in widths])]
    out.extend(line(r) for r in cells)
    return "\n".join(out)


def parse_codes(cfg: Config, values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    return cfg.expand([v for value in values for v in value.split(",") if v.strip()])


def parse_dates(text: str) -> list[date]:
    """2027-03-01, 2027-03-01..2027-03-07, or +30 (days from today)."""
    text = text.strip()
    if text.startswith("+") and text[1:].isdigit():
        return [date.today() + timedelta(days=int(text[1:]))]
    if ".." in text:
        a, b = (date.fromisoformat(x.strip()) for x in text.split("..", 1))
        if b < a:
            raise ValueError("date range ends before it starts")
        return [a + timedelta(days=i) for i in range((b - a).days + 1)]
    return [date.fromisoformat(text)]


def parse_since(text: str) -> datetime:
    m = re.fullmatch(r"(\d+)\s*([mhdw])", text.strip().lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n)}
        return utcnow() - delta[unit]
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.astimezone()


async def start_session(cfg: Config, browser: Any, *, interactive: bool = True) -> bool:
    ok = await auth.ensure_session(browser, cfg, credentials(cfg), interactive=interactive)
    if not ok:
        print("Not logged in to Privilege Club. Run `qrsearch login` first.", file=sys.stderr)
    return ok


def offers_table(offers: list[Any], cabin: str | None = None) -> str:
    from .models import CABIN_RANK

    rows = sorted(offers, key=lambda o: (-CABIN_RANK.get(o.cabin, -1) if cabin is None else o.cabin != cabin,
                                         o.avios or 0))
    return table(
        ["Cabin", "Tier", "Avios", "Taxes", "Seats", "Flights", "Via", "Times", "Duration", "Fare"],
        [[o.cabin, o.tier.upper() if o.tier == "saver" else o.tier, fmt_avios(o.avios), fmt_money(o.taxes, o.currency),
          o.seats if o.seats is not None else "-", o.flights, o.via or "nonstop", fmt_times(o.departure, o.arrival),
          fmt_duration(o.duration_min), (o.fare_label or "")[:40]] for o in rows],
        right={2, 3, 4},
    )


# ============================================================================ commands


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.config or "config.toml")
    if target.exists() and not args.force:
        print(f"{target} already exists (use --force to overwrite it).")
    else:
        shutil.copyfile(EXAMPLE_CONFIG, target)
        print(f"Wrote {target}")
    env = target.resolve().parent / ".env"
    if not env.exists():
        env.write_text("# Optional: lets qrsearch log in (and back in) by itself. Keep this file private.\n"
                       "QR_USERNAME=\nQR_PASSWORD=\n", encoding="utf-8")
        try:
            os.chmod(env, 0o600)
        except OSError:
            pass
        print(f"Wrote {env} (optional: your Privilege Club login for automatic re-login)")
    print("\nNext steps:\n"
          "  qrsearch login                     # log in once in the browser window\n"
          "  qrsearch search JFK-DOH +45        # sanity check one search\n"
          "  qrsearch learn calendar            # optional: lets the index skip empty dates\n"
          "  qrsearch plan                      # see what indexing will do and how long it takes\n"
          "  qrsearch index                     # build the index (stop with Ctrl-C, resume any time)\n"
          "  qrsearch find --to BKK             # query it; qrsearch report for an HTML overview")
    return 0


def cmd_login(cfg: Config, args: argparse.Namespace) -> int:
    from .browser import Browser

    async def run() -> int:
        async with Browser(cfg) as browser:
            state = await auth.check_session(browser, cfg)
            if args.check:
                print({True: "Logged in.", False: "Not logged in.",
                       None: "Could not tell from the member page (try `qrsearch search`)."}[state])
                return 0 if state else 1
            if state is True:
                print("Already logged in; the session is saved in the browser profile.")
                return 0
            ok = await auth.login(browser, cfg, credentials(cfg), interactive=True)
            print("Logged in; the session is saved in the browser profile." if ok else "Login did not complete.")
            return 0 if ok else 1

    return asyncio.run(run())


def cmd_learn(cfg: Config, args: argparse.Namespace) -> int:
    if args.what == "calendar":
        return learn_calendar(cfg, args)
    return learn_offers(cfg, args)


def learn_offers(cfg: Config, args: argparse.Namespace) -> int:
    from .browser import Browser
    from .client import QatarClient

    origin, dest = parse_route(args.route)
    day = parse_dates(args.date)[0]
    db = open_db(cfg)

    async def run() -> int:
        async with Browser(cfg) as browser:
            if not await start_session(cfg, browser):
                return 1
            client = QatarClient(browser, cfg, db)
            print(f"Loading the booking page for {origin}-{dest} {fmt_day(day.isoformat())} ...")
            r = await client.search_offers(origin, dest, day, args.cabin, mode="ui", force_learn=True, purpose="learn")
            print(f"Booking page: {r.status}" + (f" ({r.error})" if r.error else "") + f", {len(r.offers)} fares")
            for note in client.learn_notes:
                print(f"  {note}")
            tpl = client.template("offers")
            if tpl is None:
                print("No reusable API request learned. Searches will load the booking page each time\n"
                      "(slower, but works). `qrsearch capture` shows what the page fetched.")
                return 0 if r.ok else 1
            r2 = await client.search_offers(origin, dest, day, args.cabin, mode="api", purpose="learn")
            same = "same as" if len(r2.offers) == len(r.offers) else "differs from"
            print(f"Replayed through the API: {r2.status}, {len(r2.offers)} fares ({same} the booking page).")
            return 0 if r2.ok else 1

    return asyncio.run(run())


def learn_calendar(cfg: Config, args: argparse.Namespace) -> int:
    from .browser import Browser
    from .client import QatarClient
    from .parsers import parse_calendar
    from .templates import learn_template

    origin, dest = parse_route(args.route)
    db = open_db(cfg)

    async def run() -> int:
        async with Browser(cfg) as browser:
            if not await start_session(cfg, browser):
                return 1
            rec = browser.recorder
            mark = rec.mark()
            await browser.page.goto(cfg.url("award_calendar_url"), wait_until="domcontentloaded")
            await auth.accept_consent(browser.page)
            print(f"In the browser window, use the award calendar to search one-way {origin} to {dest}\n"
                  f"(any month). qrsearch is watching for the calendar request "
                  f"(up to {args.timeout // 60} minutes)...")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + args.timeout
            seen = 0
            while loop.time() < deadline:
                await asyncio.sleep(1)
                new = rec.exchanges[mark + seen:]
                seen += len(new)
                for e in new:
                    payload = e.json()
                    if e.status >= 400 or payload is None:
                        continue
                    days = parse_calendar(payload)
                    if len(days) < 5:
                        continue
                    ds = sorted(date.fromisoformat(d.date) for d in days)
                    months: dict[tuple[int, int], int] = {}
                    for d in ds:
                        months[(d.year, d.month)] = months.get((d.year, d.month), 0) + 1
                    y, m = max(months, key=lambda k: months[k])
                    anchor = date(y, m, 1)
                    tpl = learn_template("calendar", e.url, e.method, e.request_headers, e.request_body, origin=origin,
                                         destination=dest, anchor=anchor, anchor_kind="month", source="manual")
                    path = urlsplit(e.url).path
                    if not tpl.usable:
                        print(f"  saw {e.method} {path} with {len(days)} days, but: {'; '.join(tpl.warnings)}")
                        continue
                    tpl.span_days = (ds[-1] - ds[0]).days + 1
                    db.put_template("calendar", tpl.to_dict())
                    print(f"Learned the award-calendar request: {tpl.describe()}\n"
                          f"  ({len(days)} days from {ds[0]} to {ds[-1]} in the response)")
                    client = QatarClient(browser, cfg, db)
                    r = await client.search_calendar(origin, dest, anchor, "business")
                    print(f"Replay check: {r.status}, {len(r.days)} days" + (f" ({r.error})" if r.error else ""))
                    return 0 if r.ok else 1
            print("No award-calendar request was recognised. Make sure you searched the route given here;\n"
                  "`qrsearch capture` and README 'When the site changes' explain how to dig further.")
            return 1

    return asyncio.run(run())


def cmd_search(cfg: Config, args: argparse.Namespace) -> int:
    from .browser import Browser
    from .client import QatarClient
    from .ratelimit import DailyCapReached, Pacer

    origin, dest = parse_route(args.route)
    days = parse_dates(args.date)
    db = open_db(cfg)
    as_json: list[dict] = []

    async def run() -> int:
        async with Browser(cfg) as browser:
            if not await start_session(cfg, browser):
                return 1
            client = QatarClient(browser, cfg, db)
            pacer = Pacer(cfg.rate, db, log=lambda m: print(m, file=sys.stderr))
            code = 0
            for day in days:
                try:
                    await pacer.wait_turn()
                except DailyCapReached as exc:
                    print(exc, file=sys.stderr)
                    return 1
                r = await client.search_offers(origin, dest, day, args.cabin, mode=args.mode, purpose="manual")
                if r.status == "auth" and await auth.login(browser, cfg, credentials(cfg), interactive=True):
                    r = await client.search_offers(origin, dest, day, args.cabin, mode=args.mode, purpose="manual")
                pacer.done(r.ok)
                if args.json:
                    as_json.append({"origin": origin, "destination": dest, "date": day.isoformat(),
                                    "status": r.status, "error": r.error, "method": r.method,
                                    "offers": [{**o.__dict__, "segments": [s.__dict__ for s in o.segments],
                                                "flights": o.flights} for o in r.offers]})
                    continue
                savers = r.savers(args.cabin)
                head = f"\n{origin}-{dest} {fmt_day(day.isoformat())} ({r.method or '-'}): {r.status}"
                if r.error:
                    head += f" - {r.error}"
                print(head)
                if r.offers:
                    print(offers_table(r.offers, args.cabin))
                    print(f"{len(savers)} saver {args.cabin} option(s)." if savers else f"No saver {args.cabin} space.")
                if not r.ok:
                    code = 1
            if args.json:
                print(json.dumps(as_json, indent=2, default=str))
            return code

    return asyncio.run(run())


def cmd_capture(cfg: Config, args: argparse.Namespace) -> int:
    from .browser import Browser
    from .client import QatarClient
    from .parsers import count_segments, parse_calendar, parse_offers

    origin, dest = parse_route(args.route)
    day = parse_dates(args.date)[0]
    folder = cfg.data_dir / "captures" / f"{datetime.now():%Y%m%d-%H%M%S}-{origin}-{dest}-{day}"

    async def run() -> int:
        async with Browser(cfg) as browser:
            if not await start_session(cfg, browser):
                return 1
            client = QatarClient(browser, cfg, open_db(cfg))
            r = await client.capture(origin, dest, day, args.cabin)
            folder.mkdir(parents=True, exist_ok=True)
            rows = []
            for i, e in enumerate(r.exchanges, 1):
                payload = e.json()
                headers = {k: ("<redacted>" if SECRET_HEADER.search(k) else v) for k, v in e.request_headers.items()}
                record = {"url": e.url, "method": e.method, "status": e.status, "kind": e.kind,
                          "request_headers": headers, "request_body": e.request_body,
                          "response": payload if payload is not None else (e.response_text or "")[:20000]}
                name = f"{i:02d}-{e.kind}-{e.status}.json"
                (folder / name).write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
                n_off = len(parse_offers(payload)) if payload is not None else 0
                n_seg = count_segments(payload) if payload is not None else 0
                n_cal = len(parse_calendar(payload)) if payload is not None else 0
                rows.append([name, e.method, urlsplit(e.url).path[:70], len(e.response_text or ""), n_seg, n_off,
                             n_cal])
            print(f"Status: {r.status}" + (f" - {r.error}" if r.error else ""))
            if rows:
                print(table(["File", "Method", "Path", "Bytes", "Segments", "Fares", "CalDays"], rows,
                            right={3, 4, 5, 6}))
            print(f"\nSaved to {folder}\nThese files can contain your name, member number and Avios balance;"
                  " check before sharing them.")
            return 0

    return asyncio.run(run())


def cmd_plan(cfg: Config, args: argparse.Namespace) -> int:
    from .planner import build_plan, calendar_template, daily_capacity, group_budget, plan_summary, selected_groups

    db = open_db(cfg)
    jobs = build_plan(cfg, db, groups=args.group)
    summary = plan_summary(jobs)
    capacity = daily_capacity(cfg)
    with_calendar = calendar_template(db, cfg) is not None
    total_load = 0.0
    for g in selected_groups(cfg, args.group):
        b = group_budget(cfg, g, with_calendar=with_calendar)
        total_load += b.daily_load
        how = f"legs via {g.hub}" + (" + end-to-end checks" if g.verify else "") if g.mode == "legs" else "end to end"
        print(f"Group {g.name}: {b.pairs:,} origin-destination pairs, {how}; {', '.join(g.cabins)}")
        print(f"  {b.routes:,} routes x {b.days} days = {b.route_dates:,} route-dates;"
              f" refresh targets need ~{b.daily_load:,.0f} searches/day")
        due = summary.get(g.name, {})
        if due:
            print("  due now: " + ", ".join(f"{v:,} {k}" for k, v in sorted(due.items())))
        else:
            print("  due now: nothing (up to date)")
    print(f"\n{len(jobs):,} searches due. At your [rate_limit] settings qrsearch runs ~{capacity:,.0f} a day, "
          f"so this takes ~{len(jobs) / max(capacity, 1):.1f} days.")
    if total_load > capacity * 1.05:
        print(f"Keeping everything at its refresh target needs ~{total_load:,.0f} a day; the most overdue dates go\n"
              f"first, so each date is re-checked roughly every {total_load / capacity:.1f}x its target interval.")
    if jobs and args.show:
        print()
        rows = [[j.kind, j.reason, j.route, fmt_day(j.date.isoformat()), j.cabin, j.group] for j in jobs[:args.show]]
        print(table(["Kind", "Why", "Route", "Date", "Cabin", "Group"], rows))
    return 0


def cmd_index(cfg: Config, args: argparse.Namespace) -> int:
    from .indexer import Indexer, summarize

    db = open_db(cfg)
    indexer = Indexer(cfg, db, groups=args.group, max_searches=args.max_searches, hours=args.hours,
                      forever=args.forever, interactive=not args.non_interactive)
    try:
        stats = asyncio.run(indexer.run())
    except KeyboardInterrupt:
        stats = indexer.stats
        stats.stopped = "interrupted (Ctrl-C); run `qrsearch index` again to resume"
    print()
    for line in summarize(stats):
        print(line)
    return 1 if stats.problem else 0


def _cabins_for(cfg: Config, args: argparse.Namespace) -> list[str | None]:
    from .planner import selected_groups

    if getattr(args, "cabin", None):
        return [args.cabin]
    cabins = sorted({c for g in selected_groups(cfg, args.group) for c in g.cabins}, key=CABINS.index)
    return list(cabins) or ["business"]


def cmd_find(cfg: Config, args: argparse.Namespace) -> int:
    from .queries import find, scope

    db = open_db(cfg)
    origins, dests = parse_codes(cfg, args.origins), parse_codes(cfg, args.destinations)
    if args.route:
        o, d = parse_route(args.route)
        origins, dests = [o], [d]
    origins, dests, hubs = scope(cfg, origins=origins, destinations=dests, groups=args.group)
    start = args.start or date.today().isoformat()
    results = []
    for cabin in _cabins_for(cfg, args):
        results += find(cfg, db, origins=origins, destinations=dests, cabin=cabin, start=start, end=args.end,
                        min_seats=args.min_seats, max_avios=args.max_avios, all_tiers=args.all_tiers,
                        include_likely=not args.confirmed_only, include_split=args.include_split,
                        all_options=args.all_options, hubs=hubs)
    results.sort(key=lambda r: (r.date, r.origin, r.destination, r.cabin, r.avios or 0))
    if args.format == "json":
        print(json.dumps([r.as_dict() for r in results], indent=2))
        return 0
    if args.format == "csv":
        w = csv.writer(sys.stdout)
        fields = list(results[0].as_dict()) if results else ["date"]
        w.writerow(fields)
        for r in results:
            w.writerow([r.as_dict()[f] for f in fields])
        return 0
    if not results:
        print("Nothing found. `qrsearch status` shows how much has been indexed so far.")
        return 0
    shown = results if not args.limit else results[:args.limit]
    rows = [[fmt_day(r.date), f"{r.origin}-{r.destination}", r.via or "nonstop", r.cabin,
             fmt_avios(r.avios, r.avios_is_sum), fmt_money(r.taxes, r.currency),
             r.seats if r.seats is not None else "-", r.flights, fmt_times(r.departure, r.arrival),
             r.status + ("" if r.tier == "saver" else f" ({r.tier})"), r.options if r.options > 1 else "",
             fmt_age(r.checked_at)] for r in shown]
    print(table(["Date", "Route", "Via", "Cabin", "Avios", "Taxes", "Seats", "Flights", "Times", "Status", "Opts",
                 "Checked"], rows, right={4, 5, 6, 10}))
    print(f"\n{len(results):,} result(s)" + (f", first {args.limit} shown (--limit 0 for all)"
                                            if args.limit and len(results) > args.limit else "") + ".")
    if any(r.avios_is_sum for r in shown):
        print("~ = the two legs' saver prices added up; the through price is usually lower.")
    print("confirmed = offered as one saver award by an end-to-end search; likely = both legs have saver space.")
    return 0


SYMBOLS = {"confirmed": "●", "likely": "◐", "split": "○", "none": "·", "unknown": " "}


def cmd_calendar(cfg: Config, args: argparse.Namespace) -> int:
    from .queries import route_days, scope

    origin, dest = parse_route(args.route)
    _o, _d, hubs = scope(cfg, origins=[origin], destinations=[dest])
    hub = sorted(hubs)[0]
    db = open_db(cfg)
    start = date.fromisoformat(args.start) if args.start else date.today()
    first = start.replace(day=1)
    months = []
    for i in range(args.months):
        y, m = divmod(first.month - 1 + i, 12)
        months.append((first.year + y, m + 1))
    end = date(months[-1][0], months[-1][1], calmod.monthrange(*months[-1])[1])
    for cabin in _cabins_for(cfg, args):
        days = {d.date: d for d in route_days(cfg, db, origin, dest, cabin, start, end, hub=hub)}
        print(f"\n{origin} → {dest}  {cabin} saver")
        for y, m in months:
            print(f"\n{calmod.month_name[m]} {y}")
            print("  ".join(f"{n:<7}" for n in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")).rstrip())
            for week in calmod.Calendar().monthdatescalendar(y, m):
                cells = []
                for d in week:
                    day = days.get(d.isoformat())
                    if d.month != m or day is None:
                        cells.append(" " * 7 if d.month != m else f"{d.day:>2}     ")
                        continue
                    price = f"{round(day.avios / 1000)}k" if day.avios else ""
                    cells.append(f"{d.day:>2}{SYMBOLS[day.status]}{price:<4}")
                print("  ".join(cells).rstrip())
    print("\n● saver, confirmed end to end   ◐ both legs saver (likely)   ○ legs saver, not as one award\n"
          "· searched, no saver   blank: not searched yet.  ◐/○ prices are the two legs added up.")
    return 0


def cmd_changes(cfg: Config, args: argparse.Namespace) -> int:
    db = open_db(cfg)
    kinds = ["opened", "closed", "connection"] if args.kind == "all" else [args.kind]
    events = db.events_since(parse_since(args.since), kinds)
    if not events:
        print("No changes in that period.")
        return 0
    rows = [[fmt_age(e["at"]), e["kind"], f"{e['origin']}-{e['destination']}", fmt_day(e["date"]), e["cabin"],
             fmt_avios(e["avios"], e["kind"] == "connection"), e["seats"] or "-", e["flights"] or ""]
            for e in events[-args.limit:]]
    print(table(["When", "Change", "Route", "Date", "Cabin", "Avios", "Seats", "Flights"], rows, right={5, 6}))
    return 0


def cmd_report(cfg: Config, args: argparse.Namespace) -> int:
    from .report import write_report

    db = open_db(cfg)
    out = Path(args.out) if args.out else cfg.data_dir / "report.html"
    path = write_report(cfg, db, out, groups=args.group, cabin=args.cabin, origins=parse_codes(cfg, args.origins),
                        destinations=parse_codes(cfg, args.destinations))
    print(f"Wrote {path}")
    return 0


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    from .planner import build_plan, daily_capacity, selected_groups
    from .queries import coverage
    from .templates import RequestTemplate

    db = open_db(cfg)
    size = cfg.db_path.stat().st_size / 1e6 if cfg.db_path.exists() else 0
    print(f"qrsearch {__version__}  config: {cfg.path or '(defaults, no config.toml)'}")
    print(f"data: {cfg.data_dir}  (database {size:.1f} MB)")
    print("login: " + ("QR_USERNAME/QR_PASSWORD set: logs back in by itself" if credentials(cfg)
                       else "manual (`qrsearch login`); set QR_USERNAME/QR_PASSWORD for automatic re-login"))
    print("\nLearned requests:")
    for kind in ("offers", "calendar"):
        data = db.get_template(kind)
        if not data:
            hint = ("learned automatically on the first search" if kind == "offers"
                    else "optional; `qrsearch learn calendar` lets the index skip dates without award seats")
            print(f"  {kind:<9} not learned ({hint})")
            continue
        tpl = RequestTemplate.from_dict(data)
        state = "failing" if data.get("fail_count", 0) >= 3 else "ok"
        print(f"  {kind:<9} {tpl.describe()}\n            learned {fmt_age(data.get('learned_at'))},"
              f" {data.get('ok_count', 0)} ok, {data.get('fail_count', 0)} failed in a row ({state})"
              + (f"; last error: {data.get('last_error')}" if data.get("last_error") else ""))
    day = db.status_counts(utcnow() - timedelta(days=1))
    print("\nSearches in the last 24 h: " + (", ".join(f"{k} {v}" for k, v in sorted(day.items())) or "none"))
    last = db.last_search()
    if last:
        print(f"Last search: {fmt_age(last['started_at'])} - {last['kind']} {last['origin']}-{last['destination']}"
              f" {last['date']}: {last['status']}")
    err = db.q("SELECT * FROM searches WHERE status IN ('error','blocked','auth','unparsed') ORDER BY id DESC LIMIT 1")
    if err:
        e = err[0]
        print(f"Last problem: {fmt_age(e['started_at'])} - {e['origin']}-{e['destination']} {e['date']}:"
              f" {e['status']} {e['error'] or ''}")
    print("\nCoverage:")
    for g in selected_groups(cfg, args.group):
        c = coverage(cfg, db, g)
        pct = 100 * c.searched / c.route_dates if c.route_dates else 0
        print(f"  {g.name:<12} {c.routes} routes, {c.route_dates:,} route-dates: searched {c.searched:,} ({pct:.0f}%),"
              f" fresh {c.fresh:,}, with saver {c.with_saver:,}")
    jobs = build_plan(cfg, db, groups=args.group)
    print(f"\n{len(jobs):,} searches due (~{len(jobs) / max(daily_capacity(cfg), 1):.1f} days at your limits)."
          " `qrsearch plan` has the details.")
    return 0


def cmd_reparse(cfg: Config, args: argparse.Namespace) -> int:
    from .maintenance import reparse

    stats = reparse(cfg, open_db(cfg))
    for k, v in stats.items():
        print(f"{k}: {v:,}")
    return 0


def cmd_forget(cfg: Config, args: argparse.Namespace) -> int:
    db = open_db(cfg)
    for kind in (["offers", "calendar"] if args.what == "all" else [args.what]):
        db.delete_template(kind)
        print(f"Forgot the learned {kind} request.")
    return 0


def cmd_regions(cfg: Config, args: argparse.Namespace) -> int:
    regions = airports.all_regions(cfg.regions)
    if args.name:
        codes = cfg.expand([args.name])
        print(f"{args.name.upper()}: {len(codes)} airports")
        for c in codes:
            print(f"  {airports.describe(c)}")
        return 0
    for name, codes in regions.items():
        print(f"{name:<15} {len(codes):>3}  {' '.join(codes)}")
    print("\n`qrsearch regions NAME` lists the airports of one region; add your own in config.toml [regions].")
    return 0


def cmd_notify_test(cfg: Config, args: argparse.Namespace) -> int:
    from .notify import send_test

    if not cfg.notify.webhook_url:
        print("Set [notify] webhook_url in config.toml first.")
        return 1
    send_test(cfg)
    print("Sent a test notification.")
    return 0


# ============================================================================ parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="qrsearch", description="Index Qatar Airways Privilege Club award (Avios) "
                                "availability, with a focus on saver space.")
    p.add_argument("--config", help="config file (default: ./config.toml or $QRSEARCH_CONFIG)")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    p.add_argument("--version", action="version", version=f"qrsearch {__version__}")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")

    def add(name: str, func: Any, help_: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_, description=help_)
        sp.set_defaults(func=func)
        return sp

    def groups_arg(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--group", action="append", help="limit to this group (repeatable)")

    sp = add("init", None, "write config.toml (and a .env template) in the current folder")
    sp.add_argument("--force", action="store_true", help="overwrite an existing config.toml")

    sp = add("login", cmd_login, "log in to Privilege Club in the browser window (once; the session is kept)")
    sp.add_argument("--check", action="store_true", help="only report whether the saved session is logged in")

    sp = add("learn", cmd_learn, "learn the site's API requests (offers happens automatically; calendar is manual)")
    sp.add_argument("what", choices=["offers", "calendar"])
    sp.add_argument("--route", default="JFK-DOH", help="route to use (default JFK-DOH)")
    sp.add_argument("--date", default="+45", help="date for `learn offers` (default: 45 days from today)")
    sp.add_argument("--cabin", default="business", choices=CABINS)
    sp.add_argument("--timeout", type=int, default=600, help="seconds to wait for you in `learn calendar`")

    sp = add("search", cmd_search, "search one route now and print every award fare found")
    sp.add_argument("route", help="e.g. JFK-BKK")
    sp.add_argument("date", help="YYYY-MM-DD, a range YYYY-MM-DD..YYYY-MM-DD, or +N days from today")
    sp.add_argument("--cabin", default="business", choices=CABINS)
    sp.add_argument("--mode", choices=["auto", "ui", "api"], help="override [search] mode")
    sp.add_argument("--json", action="store_true", help="print JSON")

    sp = add("capture", cmd_capture, "load the booking page for one search and save every API response it made")
    sp.add_argument("route")
    sp.add_argument("date")
    sp.add_argument("--cabin", default="business", choices=CABINS)

    sp = add("plan", cmd_plan, "show what `index` would search next and how long it takes")
    groups_arg(sp)
    sp.add_argument("--show", type=int, default=15, help="list the first N searches (default 15)")

    sp = add("index", cmd_index, "build / refresh the availability index (resumable; Ctrl-C to stop)")
    groups_arg(sp)
    sp.add_argument("--max-searches", type=int, help="stop after N searches")
    sp.add_argument("--hours", type=float, help="stop after this many hours")
    sp.add_argument("--forever", action="store_true", help="keep the index fresh: wait out limits instead of stopping")
    sp.add_argument("--non-interactive", action="store_true",
                    help="never wait for input (log in with QR_USERNAME/QR_PASSWORD or stop)")

    sp = add("find", cmd_find, "query saver availability in the index")
    sp.add_argument("route", nargs="?", help="e.g. JFK-BKK (or use --from/--to)")
    sp.add_argument("--from", dest="origins", action="append", help="origin codes or regions, e.g. JFK,BOS or NA")
    sp.add_argument("--to", dest="destinations", action="append", help="destination codes or regions")
    groups_arg(sp)
    sp.add_argument("--cabin", choices=CABINS, help="default: the cabins your groups index")
    sp.add_argument("--start", help="first date (default today)")
    sp.add_argument("--end", help="last date")
    sp.add_argument("--min-seats", type=int)
    sp.add_argument("--max-avios", type=int)
    sp.add_argument("--all-tiers", action="store_true", help="include Flexi and unclassified fares")
    sp.add_argument("--confirmed-only", action="store_true", help="only itineraries confirmed end to end")
    sp.add_argument("--include-split", action="store_true",
                    help="also connections the end-to-end search did not offer as one saver award")
    sp.add_argument("--all-options", action="store_true", help="every flight option, not just the best per day")
    sp.add_argument("--format", choices=["table", "csv", "json"], default="table")
    sp.add_argument("--limit", type=int, default=200, help="table rows to show (0 = all)")

    sp = add("calendar", cmd_calendar, "month grids of saver availability for one route")
    sp.add_argument("route")
    sp.add_argument("--cabin", choices=CABINS)
    sp.add_argument("--start", help="first date (default today)")
    sp.add_argument("--months", type=int, default=4)
    sp.set_defaults(group=None)

    sp = add("changes", cmd_changes, "saver space that opened or closed recently")
    sp.add_argument("--since", default="24h", help="e.g. 6h, 7d or a date (default 24h)")
    sp.add_argument("--kind", choices=["opened", "closed", "connection", "all"], default="all")
    sp.add_argument("--limit", type=int, default=200)

    sp = add("report", cmd_report, "write an HTML overview of the index")
    sp.add_argument("--out", help="output file (default data/report.html)")
    groups_arg(sp)
    sp.add_argument("--cabin", choices=CABINS)
    sp.add_argument("--from", dest="origins", action="append")
    sp.add_argument("--to", dest="destinations", action="append")

    sp = add("status", cmd_status, "login, learned requests, recent searches and coverage")
    groups_arg(sp)

    add("reparse", cmd_reparse, "re-run the parsers over stored responses (after an update)")

    sp = add("forget", cmd_forget, "drop a learned request so it is learned again")
    sp.add_argument("what", choices=["offers", "calendar", "all"])

    sp = add("regions", cmd_regions, "list region presets, or the airports of one region")
    sp.add_argument("name", nargs="?")

    add("notify-test", cmd_notify_test, "send a test message to the [notify] webhook")
    return p


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="%(message)s")
    for noisy in ("asyncio", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.verbose)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "init":
        return cmd_init(args)
    try:
        cfg = load_config(args.config)
        if getattr(args, "group", None):
            for name in args.group:
                cfg.group(name)
    except (ValueError, KeyError) as exc:
        print(f"Configuration error: {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 2
    try:
        return int(args.func(cfg, args) or 0)
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
    except auth.Blocked as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        # Output piped into something like `head` that stopped reading: not an error worth a traceback.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141


if __name__ == "__main__":
    raise SystemExit(main())
