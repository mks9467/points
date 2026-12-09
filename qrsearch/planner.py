"""Decide which searches are due, in priority order.

Coverage-driven: every (route, date, cabin) has a refresh target (daily for
the next few weeks, weekly further out by default). The plan holds whatever
is missing or overdue, so an interrupted run simply resumes and a finished
index keeps itself fresh.

Order:

1. award-calendar sweeps, when a calendar request has been learned: one
   request covers weeks of dates and lets the planner skip dates that have no
   award seats at all;
2. offer searches, most overdue first. A never-searched date counts as
   ``R_NEW`` times overdue, so the first pass sweeps dates in order while
   dates that are already indexed still get refreshed when they fall far
   behind. For the same date, legs come before the end-to-end checks that
   depend on them.

When the rate limits cannot keep up with the refresh targets (likely for big
groups; ``qrsearch plan`` shows the numbers), "most overdue first" spreads the
shortfall evenly: near-term dates are still refreshed more often than far ones.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .config import Config, GroupConfig
from .db import DB, parse_iso, utcnow
from .routes import date_window, daterange, od_pairs, routes_for_group
from .stitch import stitch
from .templates import RequestTemplate

R_NEW = 4.0  # how overdue a never-searched date counts as
PRUNE_RATIO = 1.9  # calendar price above this multiple of the saver baseline: no saver that day


@dataclass
class Job:
    kind: str  # offers | calendar
    origin: str
    destination: str
    date: date
    cabin: str
    group: str
    reason: str  # new | refresh | verify | recheck | calendar
    overdue: float = 0.0
    sort_key: tuple = field(default=(), compare=False, repr=False)

    @property
    def key(self) -> tuple:
        return (self.kind, self.origin, self.destination, self.date, self.cabin)

    @property
    def route(self) -> str:
        return f"{self.origin}-{self.destination}"


def selected_groups(cfg: Config, names: list[str] | None) -> list[GroupConfig]:
    if names:
        return [cfg.group(n) for n in names]
    return [g for g in cfg.groups if g.enabled]


def calendar_template(db: DB, cfg: Config) -> RequestTemplate | None:
    if not cfg.index.use_calendar:
        return None
    data = db.get_template("calendar")
    if not data or data.get("fail_count", 0) >= 3:
        return None
    tpl = RequestTemplate.from_dict(data)
    return tpl if tpl.usable else None


def ttl_hours(cfg: Config, day: date, today: date) -> float:
    idx = cfg.index
    return idx.near_term_ttl_hours if (day - today).days <= idx.near_term_days else idx.offers_ttl_hours


def _next_month(day: date) -> date:
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)


class _Plan:
    def __init__(self, cfg: Config, db: DB, today: date, now: datetime):
        self.cfg, self.db, self.today, self.now = cfg, db, today, now
        self.snaps = db.snapshot_times()
        self.cal_tpl = calendar_template(db, cfg)
        self.cal_cov = db.calendar_coverage_times() if self.cal_tpl else {}
        self.cal_days = db.calendar_day_map() if self.cal_tpl else {}
        self.savers_open = db.saver_open_set() if self.cal_tpl else set()
        self.baselines: dict[tuple[str, str, str], int | None] = {}
        self.jobs: dict[tuple, Job] = {}

    def age_hours(self, ts: str | None) -> float:
        dt = parse_iso(ts)
        return float("inf") if dt is None else (self.now - dt).total_seconds() / 3600

    def order(self, day: date, kind_rank: int, index: int) -> tuple[int, int, int]:
        if self.cfg.index.order == "date":
            return (day.toordinal(), kind_rank, index)
        return (kind_rank, index, day.toordinal())

    def add(self, job: Job) -> None:
        cur = self.jobs.get(job.key)
        if cur is None or job.sort_key < cur.sort_key:
            self.jobs[job.key] = job

    def calendar_fresh(self, o: str, d: str, ds: str) -> tuple[str, bool] | None:
        cov = self.cal_cov.get((o, d, ds))
        if cov and cov[1] and self.age_hours(cov[0]) < self.cfg.index.calendar_ttl_hours:
            return cov
        return None

    def calendar_says_no(self, o: str, d: str, ds: str, cabin: str) -> bool:
        """A fresh calendar shows no award seats that day, or none cheap enough to be saver."""
        if self.calendar_fresh(o, d, ds) is None:
            return False
        info = self.cal_days.get((o, d, ds))
        if not info or not any(avail for _avios, avail in info.values()):
            return True
        if cabin in info and not info[cabin][1]:
            return True
        if (o, d, cabin) not in self.baselines:
            self.baselines[(o, d, cabin)] = self.db.saver_baseline(o, d, cabin)
        base = self.baselines[(o, d, cabin)]
        if not base:
            return False
        limit = base * PRUNE_RATIO
        if cabin in info and info[cabin][0] and info[cabin][0] > limit:
            return True
        # Prices for "" (all cabins) or other cabins are a lower bound for this cabin's price.
        lows = [avios for avios, avail in info.values() if avail and avios]
        return bool(lows) and min(lows) > limit

    # ------------------------------------------------------------------ jobs
    def calendar_jobs(self, g: GroupConfig, ri: int, o: str, d: str, start: date, end: date) -> None:
        tpl = self.cal_tpl
        assert tpl is not None
        span = tpl.span_days or 7
        monthly = tpl.anchor_kind == "month"
        day = start
        while day <= end:
            cov = self.cal_cov.get((o, d, day.isoformat()))
            if cov is None or self.age_hours(cov[0]) >= self.cfg.index.calendar_ttl_hours:
                self.add(Job("calendar", o, d, day, g.cabins[0], g.name, "calendar",
                             sort_key=(0, -g.priority, 0.0, *self.order(day, 0, ri))))
                day = _next_month(day) if monthly else day + timedelta(days=span)
            else:
                day += timedelta(days=1)

    def offer_jobs(self, g: GroupConfig, ri: int, o: str, d: str, start: date, end: date) -> None:
        for cabin in g.cabins:
            for day in daterange(start, end):
                ds = day.isoformat()
                ts = self.snaps.get((o, d, ds, cabin))
                no_seats = self.cal_tpl is not None and self.calendar_says_no(o, d, ds, cabin)
                if ts is None:
                    if no_seats:
                        continue
                    reason, overdue = "new", R_NEW
                elif no_seats:
                    # Only worth a search if we still show saver space the calendar says is gone.
                    cov = self.cal_cov[(o, d, ds)]
                    if (o, d, ds, cabin) not in self.savers_open or cov[0] <= ts:
                        continue
                    reason, overdue = "recheck", R_NEW + 1
                else:
                    ttl = ttl_hours(self.cfg, day, self.today)
                    age = self.age_hours(ts)
                    if age < ttl:
                        continue
                    reason, overdue = "refresh", age / ttl
                self.add(Job("offers", o, d, day, cabin, g.name, reason, overdue,
                             sort_key=(1, -g.priority, -overdue, *self.order(day, 0, ri))))

    def verify_jobs(self, g: GroupConfig, start: date, end: date) -> list[Job]:
        pairs = od_pairs(self.cfg, g)
        index = {p: i for i, p in enumerate(pairs)}
        origins = sorted({p[0] for p in pairs})
        dests = sorted({p[1] for p in pairs})
        out: list[Job] = []
        for cabin in g.cabins:
            for c in stitch(self.db, self.cfg, origins=origins, destinations=dests, hub=g.hub, cabin=cabin,
                            start=start.isoformat(), end=end.isoformat(), verify=True, best_only=True):
                pi = index.get((c.origin, c.destination))
                if pi is None:
                    continue
                day = date.fromisoformat(c.date)
                if c.status == "likely":
                    overdue = R_NEW  # never searched end to end, or only before the legs changed
                else:
                    ttl = ttl_hours(self.cfg, day, self.today)
                    age = self.age_hours(self.snaps.get((c.origin, c.destination, c.date, cabin)))
                    if age < ttl:
                        continue
                    overdue = age / ttl
                out.append(Job("offers", c.origin, c.destination, day, cabin, g.name, "verify", overdue,
                               sort_key=(1, -g.priority, -overdue, *self.order(day, 1, pi))))
        return out


def build_plan(cfg: Config, db: DB, *, groups: list[str] | None = None, today: date | None = None,
               now: datetime | None = None, verify_budget: int | None = None) -> list[Job]:
    """Every search that is due, best first.

    ``verify_budget`` caps end-to-end confirmations (default: what is left of
    ``index.verify_per_day`` over the last 24 hours).
    """
    now = now or utcnow()
    today = today or date.today()
    plan = _Plan(cfg, db, today, now)
    verify: list[Job] = []
    for g in selected_groups(cfg, groups):
        start, end = date_window(cfg, g, today)
        if start > end:
            continue
        for ri, route in enumerate(routes_for_group(cfg, g)):
            # Second legs leave the hub up to a day after the first legs of the last date arrive.
            r_end = end + timedelta(days=1) if g.mode == "legs" and route.origin == g.hub else end
            if plan.cal_tpl is not None:
                plan.calendar_jobs(g, ri, route.origin, route.destination, start, r_end)
            plan.offer_jobs(g, ri, route.origin, route.destination, start, r_end)
        if g.mode == "legs" and g.verify:
            verify.extend(plan.verify_jobs(g, start, end))
    if verify:
        if verify_budget is None:
            verify_budget = cfg.index.verify_per_day - db.count_purpose_since("verify", now - timedelta(days=1))
        verify.sort(key=lambda j: j.sort_key)
        for job in verify[:max(verify_budget, 0)]:
            plan.add(job)
    return sorted(plan.jobs.values(), key=lambda j: j.sort_key)


# ---------------------------------------------------------------------------- budget


@dataclass
class GroupBudget:
    name: str
    pairs: int  # origin-destination pairs the group answers for
    routes: int  # routes actually searched (legs, or the pairs themselves)
    days: int
    cabins: int
    daily_load: float  # searches a day needed to meet the refresh targets

    @property
    def route_dates(self) -> int:
        return self.routes * self.days * self.cabins


def group_budget(cfg: Config, g: GroupConfig, today: date | None = None, *,
                 with_calendar: bool = False) -> GroupBudget:
    today = today or date.today()
    start, end = date_window(cfg, g, today)
    days = max((end - start).days + 1, 0)
    routes = len(routes_for_group(cfg, g))
    per_route = sum(24.0 / ttl_hours(cfg, d, today) for d in daterange(start, end))
    load = routes * len(g.cabins) * per_route
    if with_calendar:
        load += routes * (days / 30.0) * 24.0 / cfg.index.calendar_ttl_hours
    return GroupBudget(g.name, len(od_pairs(cfg, g)), routes, days, len(g.cabins), load)


def seconds_per_search(cfg: Config, search_s: float = 5.0) -> float:
    r = cfg.rate
    per = r.min_delay_s + r.jitter_s / 2 + search_s
    if r.long_pause_every:
        per += r.long_pause_s / r.long_pause_every
    return per


def daily_capacity(cfg: Config) -> float:
    per_hour = min(3600.0 / seconds_per_search(cfg), float(cfg.rate.max_per_hour))
    return min(per_hour * 24, float(cfg.rate.max_per_day))


def plan_summary(jobs: list[Job]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for j in jobs:
        g = out.setdefault(j.group, {})
        g[j.reason] = g.get(j.reason, 0) + 1
    return out
