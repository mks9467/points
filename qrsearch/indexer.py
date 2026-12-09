"""The indexing loop: plan, pace, search, store, notify, repeat."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from . import auth, notify
from .browser import Browser
from .client import QatarClient, SearchResult
from .config import Config, GroupConfig, credentials
from .db import DB
from .planner import Job, build_plan, selected_groups
from .ratelimit import DailyCapReached, Pacer
from .routes import od_pairs
from .stitch import best_per_day, stitch

log = logging.getLogger(__name__)

IDLE_RECHECK_S = 900
BLOCK_COOLDOWN_S = 3 * 3600
MAX_JOB_FAILURES = 2  # per run; a job that failed this often waits for the next run


@dataclass
class RunStats:
    searches: int = 0
    statuses: Counter = field(default_factory=Counter)
    with_saver: int = 0
    events: Counter = field(default_factory=Counter)
    notified: int = 0
    stopped: str = ""
    problem: bool = False  # stopped because something needs attention (login, blocking, errors)


def describe_result(job: Job, r: SearchResult) -> str:
    when = job.date.strftime("%a %d %b %Y")
    if job.kind == "calendar":
        if r.status == "ok":
            avail = sum(1 for d in r.days if d.available)
            return f"calendar  {job.route}  from {when}: {len(r.days)} days, {avail} with award seats"
        if r.status == "empty":
            return f"calendar  {job.route}  from {when}: nothing returned"
        return f"calendar  {job.route}  from {when}: {r.status} - {r.error}"
    head = f"{job.route}  {when}  {job.cabin}"
    if r.status in ("ok", "empty"):
        savers = [o for o in r.savers(job.cabin) if o.avios]
        if savers:
            best = min(savers, key=lambda o: o.avios or 0)
            seats = max((o.seats for o in savers if o.seats), default=None)
            extra = f" · {seats} seat{'s' if seats != 1 else ''}" if seats else ""
            return f"{head}  SAVER {best.avios:,} Avios{extra} · {best.flights}"
        others = [o.avios for o in r.offers if o.cabin == job.cabin and o.avios]
        if others:
            return f"{head}  no saver ({len(others)} other fares from {min(others):,})"
        return f"{head}  no award seats"
    return f"{head}  {r.status}: {r.error}"


class Indexer:
    def __init__(self, cfg: Config, db: DB, *, groups: list[str] | None = None, max_searches: int | None = None,
                 hours: float | None = None, forever: bool = False, interactive: bool = True,
                 out: Callable[[str], None] = print):
        self.cfg = cfg
        self.db = db
        self.group_names = groups
        self.groups: dict[str, GroupConfig] = {g.name: g for g in selected_groups(cfg, groups)}
        self.max_searches = max_searches
        self.hours = hours
        self.forever = forever
        self.interactive = interactive
        self.out = out
        self.failures: Counter = Counter()
        self.stats = RunStats()

    # ------------------------------------------------------------------ planning
    def plan(self) -> list[Job]:
        keep: list[Job] = []
        retry: list[Job] = []
        for job in build_plan(self.cfg, self.db, groups=self.group_names):
            n = self.failures.get(job.key, 0)
            if n >= MAX_JOB_FAILURES:
                continue
            (retry if n else keep).append(job)
        return keep + retry

    # ------------------------------------------------------------------ run
    async def run(self) -> RunStats:
        self.db.close_running()
        creds = credentials(self.cfg)
        try:
            async with Browser(self.cfg) as browser:
                await self._loop(browser, creds)
        except auth.Blocked as exc:
            self.stats.stopped, self.stats.problem = str(exc), True
        return self.stats

    async def _loop(self, browser: Browser, creds: tuple[str, str] | None) -> None:
        cfg, out, stats = self.cfg, self.out, self.stats
        if not await auth.ensure_session(browser, cfg, creds, interactive=self.interactive):
            stats.stopped, stats.problem = "not logged in - run `qrsearch login` first", True
            return
        client = QatarClient(browser, cfg, self.db)
        pacer = Pacer(cfg.rate, self.db, log=out)
        started = time.monotonic()
        queue: list[Job] = []
        since_plan = 0
        blocks = 0
        auth_streak = 0
        while True:
            if self.max_searches is not None and stats.searches >= self.max_searches:
                stats.stopped = f"ran {self.max_searches} searches (--max-searches)"
                return
            if self.hours is not None and time.monotonic() - started >= self.hours * 3600:
                stats.stopped = f"ran for {self.hours:g} h (--hours)"
                return
            if not queue or since_plan >= cfg.index.replan_every:
                queue = self.plan()
                since_plan = 0
                if not queue:
                    if not self.forever:
                        stats.stopped = "the index is up to date"
                        return
                    out(f"Index is up to date; checking again in {IDLE_RECHECK_S // 60} min")
                    await asyncio.sleep(IDLE_RECHECK_S)
                    continue
                if stats.searches == 0:
                    out(f"{len(queue):,} searches due. Ctrl-C stops safely at any time; the next run resumes.")
            job = queue.pop(0)
            try:
                await pacer.wait_turn(forever=self.forever)
            except DailyCapReached as exc:
                stats.stopped = str(exc)
                return
            result = await self._search(client, job)
            since_plan += 1
            self._record(job, result, len(queue))

            if result.status == "auth":
                pacer.done(None)
                auth_streak += 1
                if auth_streak > 2:
                    stats.stopped = ("searches keep coming back logged out even right after logging in; "
                                     "run `qrsearch login`, then check one `qrsearch search`")
                    stats.problem = True
                    return
                out("The Privilege Club session ended; logging in again...")
                if not await auth.login(browser, cfg, creds, interactive=self.interactive):
                    stats.stopped, stats.problem = "logged out and could not log back in - run `qrsearch login`", True
                    return
                queue.insert(0, job)
                continue
            if result.status == "blocked":
                pacer.done(False)
                blocks += 1
                if not self.forever or blocks >= 3:
                    stats.stopped = ("Qatar's site is refusing requests (access denied). Wait a few hours before "
                                     "indexing again, and consider slower [rate_limit] settings.")
                    stats.problem = True
                    return
                out(f"Access denied by the site; cooling down for {BLOCK_COOLDOWN_S // 3600} h")
                await asyncio.sleep(BLOCK_COOLDOWN_S)
                if not await auth.ensure_session(browser, cfg, creds, interactive=self.interactive):
                    stats.stopped, stats.problem = "not logged in after the cool-down - run `qrsearch login`", True
                    return
                queue = []
                continue
            blocks = auth_streak = 0
            backoff = pacer.done(result.ok)
            if result.events:
                if any(kind == "opened" for kind, _cabin in result.events):
                    n = self._connection_openings(job, result)
                    if n:
                        stats.events["connection"] += n
                stats.notified += await self._notify()
            if pacer.too_many_errors:
                stats.stopped = (f"{pacer.consecutive_errors} searches in a row failed (last: {result.error}). "
                                 "See `qrsearch status`; README 'When the site changes'.")
                stats.problem = True
                return
            if backoff:
                out(f"    backing off {backoff:.0f}s")
                await asyncio.sleep(backoff)

    async def _search(self, client: QatarClient, job: Job) -> SearchResult:
        try:
            if job.kind == "calendar":
                return await client.search_calendar(job.origin, job.destination, job.date, job.cabin, group=job.group)
            return await client.search_offers(job.origin, job.destination, job.date, job.cabin, group=job.group,
                                              purpose=job.reason)
        except Exception as exc:
            text = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            if "has been closed" in text or "Browser closed" in text:
                raise SystemExit("The browser window was closed; indexing stopped.") from exc
            log.debug("search failed", exc_info=True)
            self.db.close_running()
            return SearchResult(job.kind, job.origin, job.destination, job.date.isoformat(), job.cabin,
                                status="error", error=text[:300])

    def _record(self, job: Job, r: SearchResult, remaining: int) -> None:
        stats = self.stats
        stats.searches += 1
        stats.statuses[r.status] += 1
        if r.savers(job.cabin):
            stats.with_saver += 1
        for kind, _cabin in r.events:
            stats.events[kind] += 1
        if not r.ok and r.status != "auth":
            self.failures[job.key] += 1
        method = f"[{r.method}]" if r.method else ""
        tag = "" if job.reason in ("new", "calendar") else f" ({job.reason})"
        self.out(f"{stats.searches:>6}  {time.strftime('%H:%M:%S')}  {describe_result(job, r)}{tag}  {method}"
                 f"  · {remaining:,} due")
        for kind, cabin in r.events:
            if kind in ("opened", "closed"):
                self.out(f"          saver {cabin} {kind.upper()} on {job.route} {job.date:%d %b %Y}")

    def _connection_openings(self, job: Job, r: SearchResult) -> int:
        """When a leg opens, record the connections it completes as 'connection' events."""
        g = self.groups.get(job.group)
        if g is None or g.mode != "legs" or job.kind != "offers":
            return 0
        pairs = set(od_pairs(self.cfg, g))
        ds = job.date.isoformat()
        n = 0
        for kind, cabin in r.events:
            if kind != "opened":
                continue
            if job.destination == g.hub:
                dests = sorted({d for o, d in pairs if o == job.origin})
                conns = stitch(self.db, self.cfg, origins=[job.origin], destinations=dests, hub=g.hub, cabin=cabin,
                               start=ds, end=ds, best_only=True)
            elif job.origin == g.hub:
                origins = sorted({o for o, d in pairs if d == job.destination})
                start = (job.date - timedelta(days=2)).isoformat()
                conns = best_per_day([c for c in stitch(self.db, self.cfg, origins=origins,
                                                        destinations=[job.destination], hub=g.hub, cabin=cabin,
                                                        start=start, end=ds)
                                      if c.leg2["date"] == ds])
            else:
                continue
            for c in conns:
                if (c.origin, c.destination) in pairs and c.status != "split":
                    self.db.add_event("connection", c.origin, c.destination, c.date, cabin, c.avios, c.seats,
                                      c.flights)
                    n += 1
        return n

    async def _notify(self) -> int:
        if not self.cfg.notify.webhook_url:
            return 0
        hubs = {g.hub for g in self.cfg.groups}
        try:
            return await asyncio.to_thread(notify.notify_pending, self.cfg, self.db, hubs)
        except Exception as exc:  # never let notifications stop indexing
            log.warning("Notification error: %s", exc)
            return 0


def summarize(stats: RunStats) -> list[str]:
    lines = [f"Searches this run: {stats.searches:,}"
             + (f" ({', '.join(f'{k} {v}' for k, v in stats.statuses.most_common())})" if stats.statuses else "")]
    if stats.searches:
        lines.append(f"With saver space: {stats.with_saver:,}")
    ev: Any = stats.events
    if ev:
        lines.append("Changes: " + ", ".join(f"{k} {v}" for k, v in ev.most_common()))
    if stats.notified:
        lines.append(f"Notifications sent: {stats.notified}")
    if stats.stopped:
        lines.append(f"Stopped: {stats.stopped}")
    return lines
