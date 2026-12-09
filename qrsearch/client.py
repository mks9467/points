"""Award searches on Qatar's booking site.

Two ways to run a search, both inside the same logged-in browser page:

* **ui**  - load the booking deep link (``/app/booking/flight-selection?...
  allowRedemption=Y...``) and read the JSON the page fetches. Always works
  while the deep link does; also used to (re)learn the API request.
* **api** - replay the learned API request with another route/date via
  ``fetch()`` from the page, so cookies and bot-protection state are the real
  site's. Much lighter than a page load.

``auto`` uses api when a learned request is available and falls back to ui.
Every result is stored (raw response, parsed offers, snapshot, saver state).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlsplit

from . import auth
from .browser import Browser, Exchange
from .classify import Classifier
from .config import CABINS, Config
from .db import DB, iso, parse_iso, utcnow
from .models import AwardOffer, CalendarDay
from .parsers import count_segments, parse_calendar, parse_offers
from .templates import RequestTemplate, last_day, learn_template, render

log = logging.getLogger(__name__)

FETCH_JS = """
async ({url, method, headers, body, timeoutMs}) => {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const init = {method, headers, credentials: 'include', signal: ctrl.signal};
    if (body !== null && body !== undefined && method !== 'GET' && method !== 'HEAD') init.body = body;
    const r = await fetch(url, init);
    return {status: r.status, text: await r.text(), contentType: r.headers.get('content-type') || ''};
  } catch (e) {
    return {status: 0, text: String(e), contentType: ''};
  } finally {
    clearTimeout(timer);
  }
}
"""

OK_STATUSES = ("ok", "empty")


def error_signature(payload: Any) -> str | None:
    """A short fingerprint of an error-shaped JSON response, or None."""
    if not isinstance(payload, dict):
        return None
    scopes = [payload] + ([payload["data"]] if isinstance(payload.get("data"), dict) else [])
    for scope in scopes:
        for key in ("errors", "error", "fault", "faults"):
            if scope.get(key):
                return json.dumps(scope[key], sort_keys=True, default=str)[:300]
    if payload.get("success") is False:
        return json.dumps(payload, sort_keys=True, default=str)[:300]
    return None


@dataclass
class SearchResult:
    kind: str  # offers | calendar
    origin: str
    destination: str
    date: str
    cabin: str
    method: str = ""
    status: str = "error"  # ok | empty | unparsed | auth | blocked | error | unsupported (| api_error internally)
    offers: list[AwardOffer] = field(default_factory=list)
    days: list[CalendarDay] = field(default_factory=list)
    exchanges: list[Exchange] = field(default_factory=list)
    error: str | None = None
    search_id: int | None = None
    events: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in OK_STATUSES

    def savers(self, cabin: str | None = None) -> list[AwardOffer]:
        return [o for o in self.offers if o.tier == "saver" and (cabin is None or o.cabin == cabin)]


class QatarClient:
    TEMPLATE_MAX_FAILS = 3
    TEMPLATE_REFRESH_S = 6 * 3600

    def __init__(self, browser: Browser, cfg: Config, db: DB):
        self.browser = browser
        self.cfg = cfg
        self.db = db
        self.classifier = Classifier(cfg.classify)
        self.run_api_failures = {"offers": 0, "calendar": 0}
        self.empty_signatures: set[str] = set()
        self.consent_done = False
        self.n_offers = 0
        self.learn_notes: list[str] = []

    @property
    def page(self) -> Any:
        return self.browser.page

    # ------------------------------------------------------------------ public
    async def search_offers(self, origin: str, destination: str, day: date, cabin: str, *,
                            group: str | None = None, mode: str | None = None, purpose: str | None = None,
                            force_learn: bool = False) -> SearchResult:
        mode = mode or self.cfg.search.mode
        sid = self.db.start_search("offers", origin, destination, day.isoformat(), cabin, group=group,
                                   purpose=purpose)
        self.n_offers += 1
        every = self.cfg.search.ui_every
        force_ui = mode == "auto" and every > 0 and self.n_offers % every == 0
        result: SearchResult | None = None
        tpl = self._template("offers") if mode in ("auto", "api") and not force_ui else None
        if tpl is not None:
            result = await self._api("offers", tpl, origin, destination, day, cabin)
            if result.status == "api_error" and mode == "auto":
                log.info("API replay failed (%s); loading the booking page instead", result.error)
                result = None
        if result is None:
            if mode == "api":
                result = SearchResult("offers", origin, destination, day.isoformat(), cabin, method="api",
                                      error="no usable learned API request yet; run `qrsearch learn`")
            else:
                result = await self._ui_offers(origin, destination, day, cabin, force_learn=force_learn)
        if result.status == "api_error":
            result.status = "error"
        result.search_id = sid
        self._store_offers(sid, result)
        return result

    async def search_calendar(self, origin: str, destination: str, anchor: date, cabin: str, *,
                              group: str | None = None) -> SearchResult:
        sid = self.db.start_search("calendar", origin, destination, anchor.isoformat(), cabin, group=group,
                                   purpose="calendar")
        tpl = self._template("calendar")
        if tpl is None:
            result = SearchResult("calendar", origin, destination, anchor.isoformat(), cabin, status="unsupported",
                                  error="no learned award-calendar request; run `qrsearch learn calendar`")
        else:
            result = await self._api("calendar", tpl, origin, destination, anchor, cabin)
            if result.status == "api_error":
                ex = result.exchanges[0] if result.exchanges else None
                # An error-shaped 200 for a route proves nothing either way: record, don't retry hard.
                result.status = "empty" if ex is not None and ex.status == 200 and ex.json() is not None else "error"
        result.search_id = sid
        covered, has_data = self._calendar_coverage(tpl, result, anchor)
        self._store_calendar(sid, result, covered, has_data)
        if tpl is not None and result.status == "ok" and result.days and not tpl.span_days:
            ds = sorted(date.fromisoformat(d.date) for d in result.days)
            data = self.db.get_template("calendar")
            if data:
                data["span_days"] = (ds[-1] - ds[0]).days + 1
                self.db.put_template("calendar", data)
        return result

    async def capture(self, origin: str, destination: str, day: date, cabin: str) -> SearchResult:
        """Load the booking page and return every JSON exchange (nothing is stored)."""
        result = await self._ui_offers(origin, destination, day, cabin, learn=False)
        return result

    # ------------------------------------------------------------------ templates
    def template(self, kind: str) -> RequestTemplate | None:
        """The learned request for ``kind`` if it is currently usable."""
        return self._template(kind)

    def _template(self, kind: str) -> RequestTemplate | None:
        data = self.db.get_template(kind)
        if not data:
            return None
        if data.get("fail_count", 0) >= self.TEMPLATE_MAX_FAILS or self.run_api_failures[kind] >= self.TEMPLATE_MAX_FAILS:
            return None
        tpl = RequestTemplate.from_dict(data)
        return tpl if tpl.usable else None

    def _maybe_learn(self, kind: str, ex: Exchange, origin: str, destination: str, anchor: date,
                     anchor_kind: str = "date", force: bool = False) -> None:
        existing = self.db.get_template(kind)
        if existing and existing.get("fail_count", 0) == 0 and not force:
            if existing.get("source") == "manual" or kind == "calendar":
                return
            learned = parse_iso(existing.get("learned_at"))
            if learned and (utcnow() - learned).total_seconds() < self.TEMPLATE_REFRESH_S:
                return
        tpl = learn_template(kind, ex.url, ex.method, ex.request_headers, ex.request_body, origin=origin,
                             destination=destination, anchor=anchor, anchor_kind=anchor_kind)
        if not tpl.usable:
            log.debug("Could not learn a reusable %s request: %s", kind, "; ".join(tpl.warnings))
            self.learn_notes.append(f"{kind}: {ex.method} {urlsplit(ex.url).path}: {'; '.join(tpl.warnings)}")
            return
        self.db.put_template(kind, tpl.to_dict())
        self.run_api_failures[kind] = 0
        log.info("Learned the site's %s request: %s", kind, tpl.describe())
        self.learn_notes.append(f"{kind}: learned {tpl.describe()}")

    # ------------------------------------------------------------------ api replay
    async def _ensure_site_page(self, url: str) -> None:
        target = urlsplit(url)
        current = urlsplit(self.page.url or "about:blank")
        if current.scheme in ("http", "https") and current.netloc == target.netloc:
            return
        await self.page.goto(self.cfg.site.base_url, wait_until="domcontentloaded")
        await asyncio.sleep(2)
        if not self.consent_done:
            await auth.accept_consent(self.page)
            self.consent_done = True

    async def _api(self, kind: str, tpl: RequestTemplate, origin: str, destination: str, anchor: date,
                   cabin: str) -> SearchResult:
        r = SearchResult(kind, origin, destination, anchor.isoformat(), cabin, method="api")
        try:
            await self._ensure_site_page(tpl.url)
        except Exception as exc:
            r.status, r.error = "api_error", f"could not open the site: {str(exc).splitlines()[0]}"
            return r
        url, method, headers, body = render(tpl, origin, destination, anchor)
        rec = self.browser.recorder
        rec.paused = True
        try:
            res = await self.page.evaluate(FETCH_JS, {
                "url": url, "method": method, "headers": headers, "body": body,
                "timeoutMs": int(self.cfg.search.api_timeout_s * 1000),
            })
        except Exception as exc:
            res = {"status": 0, "text": str(exc), "contentType": ""}
        finally:
            await asyncio.sleep(0.05)
            rec.paused = False
        ex = Exchange(url=url, method=method, status=int(res.get("status") or 0), request_headers=headers,
                      request_body=body, response_text=res.get("text"), content_type=res.get("contentType") or "",
                      kind=kind, at=time.monotonic())
        r.exchanges = [ex]
        if ex.status == 0:
            r.status, r.error = "api_error", f"request failed: {(ex.response_text or '')[:200]}"
        elif ex.status in (401, 440):
            r.status, r.error = "auth", f"HTTP {ex.status}"
        elif ex.status >= 400:
            r.status, r.error = "api_error", f"HTTP {ex.status}"
        else:
            payload = ex.json()
            if payload is None:
                r.status, r.error = "api_error", "response was not JSON"
            else:
                self._parse(r, [ex])
                sig = error_signature(payload)
                if r.status == "empty" and sig and sig not in self.empty_signatures:
                    r.status, r.error = "api_error", f"error response: {sig[:200]}"
        ok = r.status in ("ok", "empty", "unparsed")
        if r.status != "auth":
            self.db.template_result(kind, ok, None if ok else r.error)
            self.run_api_failures[kind] = 0 if ok else self.run_api_failures[kind] + 1
        return r

    # ------------------------------------------------------------------ booking page
    def _parses_as_offers(self, ex: Exchange) -> bool:
        payload = ex.json()
        return payload is not None and bool(parse_offers(payload))

    async def _ui_offers(self, origin: str, destination: str, day: date, cabin: str, *,
                         learn: bool = True, force_learn: bool = False) -> SearchResult:
        r = SearchResult("offers", origin, destination, day.isoformat(), cabin, method="ui")
        url = self.cfg.url("search_url", origin=origin, destination=destination, date=day.isoformat(),
                           booking_class=self.cfg.site.cabin_codes.get(cabin, "E"), adults=self.cfg.search.adults)
        rec = self.browser.recorder
        rec.trim()
        mark = rec.mark()
        resp = None
        try:
            resp = await self.page.goto(url, wait_until="domcontentloaded",
                                        timeout=self.cfg.search.page_timeout_s * 1000)
        except Exception as exc:
            if "timeout" not in str(exc).lower():
                r.status, r.error = "error", f"navigation failed: {str(exc).splitlines()[0]}"
                return r
        if resp is not None and resp.status in (401, 403, 429, 503) and await auth.page_blocked(self.page, self.cfg):
            r.status, r.error = "blocked", f"the site returned an access-denied page (HTTP {resp.status})"
            return r
        if auth.on_login_page(self.page, self.cfg):
            r.status, r.error = "auth", "not logged in (redirected to the login page)"
            return r
        if not self.consent_done:
            await auth.accept_consent(self.page)
            self.consent_done = True
        exchanges = await rec.wait_for(mark, {"offers"}, timeout=self.cfg.search.page_timeout_s,
                                       settle=self.cfg.search.settle_s, accept=self._parses_as_offers)
        r.exchanges = exchanges
        if await auth.page_blocked(self.page, self.cfg) or any(
                e.status == 403 and "access denied" in (e.response_text or "").lower() for e in exchanges):
            r.status, r.error = "blocked", "the site returned an access-denied page"
            return r
        offers_ex = [e for e in exchanges if e.kind == "offers"]
        if not offers_ex:
            for e in exchanges:
                if e.kind == "other" and self._parses_as_offers(e):
                    e.kind = "offers"  # endpoint renamed: still usable
                    offers_ex.append(e)
        if not offers_ex:
            if auth.on_login_page(self.page, self.cfg) or any(e.status in (401, 440) for e in exchanges):
                r.status, r.error = "auth", "not logged in"
            else:
                r.status, r.error = "error", ("no flight-offers response seen; the booking page may have changed "
                                              "(run `qrsearch capture` to inspect)")
            return r
        if any(e.status in (401, 440) for e in offers_ex):
            r.status, r.error = "auth", "not logged in"
            return r
        if learn:
            good = [e for e in offers_ex if e.status < 400] or offers_ex
            self._maybe_learn("offers", good[-1], origin, destination, day, force=force_learn)
            cal = [e for e in exchanges if e.kind == "calendar" and e.status < 400]
            if cal:
                self._maybe_learn("calendar", cal[-1], origin, destination, day, anchor_kind="date")
        self._parse(r, exchanges)
        if r.status == "empty":
            for e in offers_ex:
                sig = error_signature(e.json())
                if sig:
                    self.empty_signatures.add(sig)  # the site itself says "nothing": replays may say so too
        return r

    # ------------------------------------------------------------------ parsing / storage
    def _parse(self, r: SearchResult, exchanges: list[Exchange]) -> None:
        offers: list[AwardOffer] = []
        days: list[CalendarDay] = []
        segments = 0
        for e in exchanges:
            if e.kind not in ("offers", "calendar") or (e.kind == "offers" and r.kind != "offers"):
                continue
            payload = e.json()
            if payload is None:
                continue
            if e.kind == "offers":
                offers.extend(parse_offers(payload, date=r.date, cabin=r.cabin))
                segments += count_segments(payload)
            else:
                days.extend(parse_calendar(payload))
        self.classifier.classify(offers, baseline=self.db.saver_baseline)
        r.offers, r.days = offers, days
        if (r.kind == "offers" and offers) or (r.kind == "calendar" and days):
            r.status = "ok"
        elif r.kind == "offers" and segments:
            r.status = "unparsed"
            r.error = "flights found but no Avios prices recognised; see README 'When results look wrong'"
        else:
            r.status = "empty"

    def _calendar_coverage(self, tpl: RequestTemplate | None, r: SearchResult, anchor: date) -> tuple[list[str], bool]:
        if tpl is None or r.status not in OK_STATUSES:
            return [], False
        dates = {d.date for d in r.days}
        if tpl.anchor_kind == "month" and "date" not in {rule.kind for rule in tpl.rules}:
            # The request names a whole month (first/last day, YYYY-MM, month number): it covers that month.
            first = anchor.replace(day=1)
            dates |= {(first + timedelta(days=i)).isoformat() for i in range(last_day(first.year, first.month))}
        else:
            dates.add(anchor.isoformat())
            if r.days:
                lo = min(date.fromisoformat(d.date) for d in r.days)
                hi = max(date.fromisoformat(d.date) for d in r.days)
                dates |= {(lo + timedelta(days=i)).isoformat() for i in range((hi - lo).days + 1)}
        return sorted(dates), r.status == "ok"

    def _save_raw(self, sid: int, r: SearchResult) -> None:
        if self.cfg.index.keep_raw == "none" and r.status != "unparsed":
            return
        for e in r.exchanges:
            if e.kind in ("offers", "calendar"):
                self.db.save_raw(sid, e.kind, e.url, e.method, e.status, e.request_body, e.response_text)

    def _store_offers(self, sid: int, r: SearchResult) -> None:
        checked = iso(utcnow())
        idx = self.cfg.index
        with self.db.tx():
            self._save_raw(sid, r)
            if r.status in OK_STATUSES:
                self.db.save_offers(sid, r.offers)
                cabins = sorted({r.cabin} | {o.cabin for o in r.offers if o.cabin in CABINS})
                self.db.set_snapshots(r.origin, r.destination, r.date, cabins, sid, checked,
                                      keep_raw=idx.keep_raw, keep_history=idx.keep_history)
                for c in cabins:
                    savers = [o for o in r.offers if o.cabin == c and o.tier == "saver" and o.avios]
                    best = min(savers, key=lambda o: o.avios or 0) if savers else None
                    seats = [o.seats for o in savers if o.seats is not None]
                    kind = self.db.update_saver_state(
                        r.origin, r.destination, r.date, c, bool(savers), best.avios if best else None,
                        max(seats) if seats else None, best.flights if best else None, checked)
                    if kind:
                        r.events.append((kind, c))
                if r.days:
                    self.db.save_calendar(sid, r.origin, r.destination, r.days, [d.date for d in r.days], checked)
            self.db.finish_search(sid, r.status, error=r.error, n_offers=len(r.offers), n_days=len(r.days),
                                  method=r.method)

    def _store_calendar(self, sid: int, r: SearchResult, covered: list[str], has_data: bool) -> None:
        checked = iso(utcnow())
        with self.db.tx():
            self._save_raw(sid, r)
            if covered:
                self.db.save_calendar(sid, r.origin, r.destination, r.days, covered, checked, has_data=has_data)
            self.db.finish_search(sid, r.status, error=r.error, n_days=len(r.days), method=r.method)
