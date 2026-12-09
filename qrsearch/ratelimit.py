"""Pacing: minimum spacing with jitter, hourly/daily caps, breaks, error backoff."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta

from .config import RateConfig
from .db import DB, utcnow


class DailyCapReached(RuntimeError):
    pass


class Pacer:
    def __init__(self, cfg: RateConfig, db: DB, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], float] = time.monotonic, log: Callable[[str], None] = print):
        self.cfg = cfg
        self.db = db
        self._sleep = sleep
        self._clock = clock
        self.log = log
        self.last: float | None = None
        self.count = 0
        self.consecutive_errors = 0
        self._paused_at = 0

    async def wait_turn(self, *, forever: bool = False) -> None:
        cfg = self.cfg
        while True:
            now = utcnow()
            day = self.db.search_times_since(now - timedelta(days=1))
            if len(day) >= cfg.max_per_day:
                resume = day[len(day) - cfg.max_per_day] + timedelta(days=1)
                if not forever:
                    raise DailyCapReached(
                        f"Daily limit of {cfg.max_per_day} searches reached; resumes after "
                        f"{resume.astimezone().strftime('%a %H:%M')} (rate_limit.max_per_day).")
                wait = max((resume - now).total_seconds(), 60)
                self.log(f"Daily limit reached; sleeping {wait / 3600:.1f} h")
                await self._sleep(wait)
                continue
            hour = [t for t in day if t >= now - timedelta(hours=1)]
            if len(hour) >= cfg.max_per_hour:
                resume = hour[len(hour) - cfg.max_per_hour] + timedelta(hours=1)
                wait = max((resume - now).total_seconds(), 5)
                self.log(f"Hourly limit reached; pausing {wait / 60:.0f} min")
                await self._sleep(wait)
                continue
            break
        if self.last is not None:
            target = cfg.min_delay_s + random.uniform(0, cfg.jitter_s)
            elapsed = self._clock() - self.last
            if elapsed < target:
                await self._sleep(target - elapsed)
        if (self.count and cfg.long_pause_every and self.count % cfg.long_pause_every == 0
                and self._paused_at != self.count):
            self._paused_at = self.count
            pause = cfg.long_pause_s * random.uniform(0.75, 1.25)
            self.log(f"Taking a {pause:.0f}s break")
            await self._sleep(pause)

    def done(self, ok: bool | None) -> float:
        """Record a finished search; returns the backoff to wait before the next one.

        ``ok=None`` records the request for spacing only (e.g. it hit a logged-out session).
        """
        self.last = self._clock()
        self.count += 1
        if ok is None:
            return 0.0
        if ok:
            self.consecutive_errors = 0
            return 0.0
        self.consecutive_errors += 1
        return min(self.cfg.error_backoff_s * 2 ** (self.consecutive_errors - 1), self.cfg.max_backoff_s)

    @property
    def too_many_errors(self) -> bool:
        return self.consecutive_errors >= self.cfg.max_consecutive_errors
