"""A real (headed by default) browser with a persistent profile, plus network capture.

The persistent profile keeps the Privilege Club session between runs, so you
log in (and answer any one-time code) once. Every JSON response the booking
pages fetch is recorded, which is how qrsearch reads results without scraping
the rendered page.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .config import Config

log = logging.getLogger(__name__)

# Chrome refuses a profile that another browser process holds.
PROFILE_IN_USE = re.compile(r"ProcessSingleton|SingletonLock|profile (?:appears to be |is )?(?:already )?in use", re.I)


def _quiet_driver_exit(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    # When the browser goes away (Ctrl-C, window closed), Playwright leaves this behind; it is not news.
    exc = context.get("exception")
    if exc is not None and "Connection closed while reading from the driver" in str(exc):
        return
    loop.default_exception_handler(context)


def _first_line(exc: BaseException) -> str:
    lines = str(exc).strip().splitlines()
    return (lines[0] if lines else type(exc).__name__)[:300]


@dataclass
class Exchange:
    url: str
    method: str
    status: int
    request_headers: dict[str, str]
    request_body: str | None
    response_text: str | None
    content_type: str
    kind: str  # offers | calendar | other
    at: float

    def json(self) -> Any | None:
        if not self.response_text:
            return None
        try:
            return json.loads(self.response_text)
        except ValueError:
            return None


class Recorder:
    def __init__(self, cfg: Config):
        site = cfg.site
        self.capture_re = re.compile(site.capture_pattern, re.I) if site.capture_pattern else None
        self.offers_re = re.compile(site.offers_pattern, re.I)
        self.calendar_re = re.compile(site.calendar_pattern, re.I)
        self.exchanges: list[Exchange] = []
        self._tasks: set[asyncio.Future] = set()
        self.pending = 0
        self.last_activity = time.monotonic()
        self.paused = False

    def classify(self, url: str) -> str:
        path = urlsplit(url).path
        if self.offers_re.search(path):
            return "offers"
        if self.calendar_re.search(path):
            return "calendar"
        return "other"

    def _tracked(self, request: Any) -> bool:
        return bool(self.capture_re and request.resource_type in ("xhr", "fetch") and self.capture_re.search(request.url))

    def attach(self, context: Any) -> None:
        context.on("request", self._on_request)
        context.on("requestfinished", self._on_done)
        context.on("requestfailed", self._on_done)
        context.on("response", self._on_response)

    def _on_request(self, request: Any) -> None:
        if self._tracked(request):
            self.pending += 1
            self.last_activity = time.monotonic()

    def _on_done(self, request: Any) -> None:
        if self._tracked(request):
            self.pending = max(0, self.pending - 1)
            self.last_activity = time.monotonic()

    def _on_response(self, response: Any) -> None:
        if self.paused:
            return
        request = response.request
        if request.resource_type not in ("xhr", "fetch"):
            return
        ctype = (response.headers or {}).get("content-type", "")
        if not (self._tracked(request) or "json" in ctype):
            return
        task = asyncio.ensure_future(self._read(response, ctype))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _read(self, response: Any, ctype: str) -> None:
        request = response.request
        try:
            text = await response.text()
        except Exception:  # body may be gone after navigation
            text = None
        try:
            headers = await request.all_headers()
        except Exception:
            headers = dict(request.headers)
        try:
            body = request.post_data
        except Exception:
            body = None
        self.exchanges.append(Exchange(
            url=request.url, method=request.method, status=response.status, request_headers=headers,
            request_body=body, response_text=text, content_type=ctype, kind=self.classify(request.url),
            at=time.monotonic(),
        ))
        self.last_activity = time.monotonic()

    def mark(self) -> int:
        return len(self.exchanges)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def wait_for(self, mark: int, kinds: set[str], *, timeout: float, settle: float,
                       accept: Any = None, fallback_after: float = 20.0) -> list[Exchange]:
        """Wait until a response of one of ``kinds`` arrived and the API went quiet.

        ``accept`` is a fallback for when the site renamed its endpoints: after
        ``fallback_after`` seconds of quiet, any recorded response it accepts ends the wait.
        """
        start = time.monotonic()
        while True:
            await asyncio.sleep(0.25)
            now = time.monotonic()
            got = any(e.kind in kinds for e in self.exchanges[mark:])
            quiet = self.pending == 0 and not self._tasks and now - self.last_activity >= settle
            if got and quiet:
                break
            if now - start >= timeout:
                break
            if (not got and accept is not None and now - start >= fallback_after and quiet
                    and now - self.last_activity >= 5 and any(accept(e) for e in self.exchanges[mark:])):
                break
        await self.drain()
        return self.exchanges[mark:]

    def trim(self, keep: int = 200) -> None:
        if len(self.exchanges) > keep * 2:
            del self.exchanges[: len(self.exchanges) - keep]


class Browser:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.recorder = Recorder(cfg)
        self._pw: Any = None
        self.context: Any = None
        self.page: Any = None

    async def start(self) -> Browser:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:  # pragma: no cover
            raise SystemExit("Playwright is not installed: pip install playwright") from exc
        b = self.cfg.browser
        profile = self.cfg.profile_path
        profile.mkdir(parents=True, exist_ok=True)
        asyncio.get_running_loop().set_exception_handler(_quiet_driver_exit)
        self._pw = await async_playwright().start()
        kwargs: dict[str, Any] = dict(
            user_data_dir=str(profile),
            headless=b.headless,
            locale=b.locale,
            viewport={"width": 1366, "height": 900},
        )
        if b.slow_mo_ms:
            kwargs["slow_mo"] = b.slow_mo_ms
        if b.executable_path:
            kwargs["executable_path"] = b.executable_path
        elif b.channel:
            kwargs["channel"] = b.channel
        try:
            self.context = await self._pw.chromium.launch_persistent_context(**kwargs)
        except Exception as exc:
            if "channel" not in kwargs or PROFILE_IN_USE.search(str(exc)):
                await self._pw.stop()
                raise SystemExit(self._launch_help(exc)) from exc
            log.warning("Could not start browser channel %r (%s); trying Playwright's Chromium instead.",
                        b.channel, _first_line(exc))
            kwargs.pop("channel")
            try:
                self.context = await self._pw.chromium.launch_persistent_context(**kwargs)
            except Exception as exc2:
                await self._pw.stop()
                raise SystemExit(self._launch_help(exc2, tried_channel=b.channel)) from exc2
        self.recorder.attach(self.context)
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        self.page.set_default_timeout(self.cfg.search.page_timeout_s * 1000)
        return self

    def _launch_help(self, exc: BaseException, tried_channel: str = "") -> str:
        b = self.cfg.browser
        if PROFILE_IN_USE.search(str(exc)):
            return (f"The browser profile {self.cfg.profile_path} is already in use. Is another qrsearch command "
                    "still running? Stop it (or close that browser window) and try again.")
        detail = _first_line(exc)
        if b.executable_path:
            return f"Could not start the browser at {b.executable_path} ([browser] executable_path): {detail}"
        if tried_channel:
            return (f"Could not start Google Chrome ([browser] channel = {tried_channel!r}) or Playwright's "
                    f"Chromium. Install Google Chrome, or run `playwright install chromium`.\n({detail})")
        return ("Could not start Playwright's Chromium. Run `playwright install chromium`, or install Google "
                f"Chrome and set [browser] channel = \"chrome\" in config.toml.\n({detail})")

    async def close(self) -> None:
        # Ctrl-C also reaches Chrome and Playwright's driver, so either may already be gone.
        try:
            if self.context is not None:
                await self.context.close()
        except Exception as exc:
            log.debug("Closing the browser: %s", _first_line(exc))
        try:
            if self._pw is not None:
                await self._pw.stop()
        except Exception as exc:
            log.debug("Stopping Playwright: %s", _first_line(exc))
        self.context = self.page = self._pw = None

    async def __aenter__(self) -> Browser:
        return await self.start()

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()
