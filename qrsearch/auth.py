"""Privilege Club login.

The most reliable flow is a person logging in once in the visible browser
window; the persistent profile then keeps the session. When QR_USERNAME /
QR_PASSWORD are available the form is filled automatically (and refilled when
the session expires during a long index run). One-time codes can be typed in
the terminal or straight into the browser.
"""

from __future__ import annotations

import asyncio
import logging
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
    if await first_visible(page, OTP_FIELDS):
        return "otp"
    if await first_visible(page, PASS_FIELDS):
        return "form"
    if on_login_page(page, cfg):
        return "form"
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
        raise Blocked("Qatar's site returned an access-denied page; slow down and try again later.")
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


async def _fill_otp(page: Any, code: str) -> None:
    boxes = page.locator("input[inputmode='numeric'][maxlength='1']")
    try:
        n = await boxes.count()
    except Exception:
        n = 0
    if n >= len(code) > 1:
        for i, ch in enumerate(code):
            await boxes.nth(i).fill(ch)
    else:
        el = await first_visible(page, OTP_FIELDS)
        if el is None:
            log.warning("Could not find the one-time code field; type it in the browser window.")
            return
        await el.fill(code)
    submit = await first_visible(page, SUBMIT)
    if submit is not None:
        await submit.click()


async def login(browser: Browser, cfg: Config, creds: tuple[str, str] | None, *, interactive: bool = True,
                timeout_s: float = 300) -> bool:
    page = browser.page
    await page.goto(cfg.url("login_url"), wait_until="domcontentloaded")
    await asyncio.sleep(2)
    await accept_consent(page)
    state = await login_state(page, cfg)
    if state == "blocked":
        raise Blocked("Qatar's site returned an access-denied page; slow down and try again later.")
    if state == "in":
        return True
    if creds:
        await _fill_credentials(page, *creds)
    elif not interactive:
        return False
    if interactive:
        print("Finish logging in to Privilege Club in the browser window (password, one-time code, captcha).\n"
              "qrsearch continues by itself as soon as you are logged in...", flush=True)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    otp_asked = False
    while loop.time() < deadline:
        await asyncio.sleep(2)
        state = await login_state(page, cfg)
        if state == "in":
            return True
        if state == "blocked":
            raise Blocked("Qatar's site returned an access-denied page; slow down and try again later.")
        if state == "otp":
            if not interactive:
                log.warning("Login needs a one-time code; run `qrsearch login` to finish it.")
                return False
            if not otp_asked:
                otp_asked = True
                code = (await asyncio.to_thread(
                    input, "One-time code from Qatar (or just press Enter and type it in the browser): ")).strip()
                if code:
                    await _fill_otp(page, code)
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
