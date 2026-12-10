"""Privilege Club login.

The most reliable flow is a person logging in once in the visible browser
window; the persistent profile then keeps the session. When QR_USERNAME /
QR_PASSWORD are available the form is filled automatically (and refilled when
the session expires during a long index run). One-time codes and captchas are
typed in the browser window; qrsearch only watches for the login to finish.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from typing import Any

from .browser import Browser
from .config import Config

log = logging.getLogger(__name__)

CONSENT = (
    "#onetrust-accept-btn-handler",
    "button#accept-recommended-btn-handler",
    "button:has-text('Accept all cookies')",
    "button:has-text('Accept All Cookies')",
    "button:has-text('Accept all')",
    "button:has-text('Accept All')",
)
USER_FIELDS = (
    "input[autocomplete='username']",
    "input[type='email']",
    "input[name*='member' i]:not([type='hidden'])",
    "input[id*='member' i]:not([type='hidden'])",
    "input[name*='user' i]:not([type='hidden'])",
    "input[id*='user' i]:not([type='hidden'])",
    "input[name*='email' i]:not([type='hidden'])",
    "input[id*='email' i]:not([type='hidden'])",
    "input[name*='login' i]:not([type='hidden']):not([type='password'])",
)
PASS_FIELDS = ("input[type='password']",)
OTP_FIELDS = (
    "input[autocomplete='one-time-code']",
    "input[name*='otp' i]",
    "input[id*='otp' i]",
    "input[name*='verification' i]",
    "input[id*='verification' i]",
    "input[inputmode='numeric'][maxlength='1']",
)
SUBMIT = (
    "button[type='submit']",
    "input[type='submit']",
    "button:has-text('Log in')",
    "button:has-text('Login')",
    "button:has-text('Sign in')",
    "button:has-text('Continue')",
    "button:has-text('Verify')",
    "button:has-text('Submit')",
)
OPEN_LOGIN = ("button:has-text('Log in')", "a:has-text('Log in')", "button:has-text('Login')", "a:has-text('Login')")


class Blocked(RuntimeError):
    """The site served a bot-protection / access-denied page."""


async def first_visible(page: Any, selectors: tuple[str, ...]) -> Any | None:
    for sel in selectors:
        try:
            loc = page.locator(sel)
            n = await loc.count()
            for i in range(min(n, 6)):
                el = loc.nth(i)
                if await el.is_visible():
                    return el
        except Exception:
            continue
    return None


async def accept_consent(page: Any) -> None:
    el = await first_visible(page, CONSENT)
    if el is not None:
        try:
            await el.click(timeout=3000)
        except Exception:
            pass


async def page_text(page: Any, limit: int = 3000) -> str:
    try:
        title = await page.title()
    except Exception:
        title = ""
    try:
        body = await page.evaluate(f"() => document.body ? document.body.innerText.slice(0, {limit}) : ''")
    except Exception:
        body = ""
    return f"{title}\n{body}"


async def page_blocked(page: Any, cfg: Config) -> bool:
    text = (await page_text(page)).lower()
    return any(m.lower() in text for m in cfg.site.blocked_markers)


def on_login_page(page: Any, cfg: Config) -> bool:
    url = (page.url or "").lower()
    return any(m.lower() in url for m in cfg.site.login_markers)


async def login_state(page: Any, cfg: Config) -> str:
    """One of: in, form, otp, blocked, unknown."""
    if await page_blocked(page, cfg):
        return "blocked"
    # The login page may also offer "log in with a one-time code": a password field or the
    # login URL means the login form, whatever other fields the page shows.
    if await first_visible(page, PASS_FIELDS) or on_login_page(page, cfg):
        return "form"
    if await first_visible(page, OTP_FIELDS):
        return "otp"
    for text in cfg.site.logged_in_texts:
        try:
            loc = page.get_by_text(text, exact=False)
            if await loc.count() and await loc.first.is_visible():
                return "in"
        except Exception:
            pass
    url = (page.url or "").lower()
    if "postlogin" in url or "dashboard" in url:
        return "in"
    return "unknown"


async def check_session(browser: Browser, cfg: Config) -> bool | None:
    """True if logged in, False if not, None if it can't tell."""
    page = browser.page
    try:
        await page.goto(cfg.url("member_check_url"), wait_until="domcontentloaded")
    except Exception as exc:
        log.warning("Could not open the member page: %s", str(exc).splitlines()[0])
        return None
    await asyncio.sleep(3)
    await accept_consent(page)
    state = await login_state(page, cfg)
    if state == "blocked":
        raise Blocked(BLOCKED_MESSAGE)
    if state == "in":
        return True
    if state in ("form", "otp"):
        return False
    return None


async def _fill_credentials(page: Any, username: str, password: str) -> None:
    user_el = await first_visible(page, USER_FIELDS)
    pass_el = await first_visible(page, PASS_FIELDS)
    if user_el is None and pass_el is None:
        opener = await first_visible(page, OPEN_LOGIN)
        if opener is not None:
            await opener.click()
            await asyncio.sleep(2)
            user_el = await first_visible(page, USER_FIELDS)
            pass_el = await first_visible(page, PASS_FIELDS)
    if user_el is not None:
        await user_el.fill(username)
    if pass_el is None and user_el is not None:
        # Two-step forms ask for the username first.
        submit = await first_visible(page, SUBMIT)
        if submit is not None:
            await submit.click()
        else:
            await user_el.press("Enter")
        await asyncio.sleep(3)
        pass_el = await first_visible(page, PASS_FIELDS)
    if pass_el is None:
        log.warning("Could not find the password field; finish logging in in the browser window.")
        return
    await pass_el.fill(password)
    submit = await first_visible(page, SUBMIT)
    if submit is not None:
        await submit.click()
    else:
        await pass_el.press("Enter")


BLOCKED_MESSAGE = "Qatar's site returned an access-denied page; slow down and try again later."
_enter_queue: asyncio.Queue[str] | None = None


def _enter_presses() -> asyncio.Queue[str] | None:
    """Lines typed in the terminal, if it is one. A daemon thread reads them, so it never holds up exit."""
    global _enter_queue
    if _enter_queue is not None:
        return _enter_queue
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return None
    except Exception:  # replaced or closed stdin
        return None
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str] = asyncio.Queue()

    def read() -> None:
        try:
            for line in sys.stdin:
                loop.call_soon_threadsafe(queue.put_nowait, line)
        except Exception:  # stdin closed or the loop is gone
            pass

    threading.Thread(target=read, name="qrsearch-stdin", daemon=True).start()
    _enter_queue = queue
    return queue


async def _confirmed_by_person(browser: Browser, cfg: Config) -> bool:
    """The person pressed Enter: check they really are logged in, without cutting a login short."""
    state = await login_state(browser.page, cfg)
    if state == "blocked":
        raise Blocked(BLOCKED_MESSAGE)
    if state in ("form", "otp"):
        print("The Chrome window still shows the login page. Finish logging in there, then press Enter again.",
              flush=True)
        return False
    ok = await check_session(browser, cfg)  # opens the member page
    if ok is None:
        print("Couldn't confirm the login from the member page; carrying on (the first search will tell).",
              flush=True)
        return True
    if not ok:
        print("The member page still shows you as logged out. Log in in the Chrome window, then press Enter.",
              flush=True)
    return ok


async def login(browser: Browser, cfg: Config, creds: tuple[str, str] | None, *, interactive: bool = True,
                timeout_s: float | None = None) -> bool:
    page = browser.page
    await page.goto(cfg.url("login_url"), wait_until="domcontentloaded")
    await asyncio.sleep(2)
    await accept_consent(page)
    state = await login_state(page, cfg)
    if state == "blocked":
        raise Blocked(BLOCKED_MESSAGE)
    if state == "in":
        return True
    if creds:
        await _fill_credentials(page, *creds)
    elif not interactive:
        return False
    if timeout_s is None:
        timeout_s = 900 if interactive else 120
    presses = _enter_presses() if interactive else None
    if interactive:
        print("Log in to Privilege Club in the Chrome window, and type any one-time code Qatar sends you there.\n"
              "qrsearch carries on by itself once you are logged in"
              + (" (or press Enter here when you are)" if presses is not None else "")
              + f". Waiting up to {timeout_s / 60:.0f} minutes...", flush=True)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        if presses is None:
            await asyncio.sleep(2)
        else:
            try:
                await asyncio.wait_for(presses.get(), timeout=2)
            except TimeoutError:
                pass
            else:
                if await _confirmed_by_person(browser, cfg):
                    return True
                continue
        state = await login_state(page, cfg)
        if state == "in":
            return True
        if state == "blocked":
            raise Blocked(BLOCKED_MESSAGE)
    if not interactive:
        log.warning("Automatic login did not finish (Qatar may want a one-time code); run `qrsearch login`.")
    return bool(await check_session(browser, cfg))


async def ensure_session(browser: Browser, cfg: Config, creds: tuple[str, str] | None, *,
                         interactive: bool = True) -> bool:
    state = await check_session(browser, cfg)
    if state is True:
        return True
    if state is None and not creds:
        log.info("Could not confirm the login state from the member page; continuing (searches will tell).")
        return True
    return await login(browser, cfg, creds, interactive=interactive)
