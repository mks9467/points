"""Post newly opened saver space to a webhook: ntfy, Discord, Slack or plain JSON."""

from __future__ import annotations

import json
import logging
import sqlite3
import urllib.request
from datetime import date

from .config import Config
from .db import DB

log = logging.getLogger(__name__)

NOTIFY_KINDS = ("opened", "connection")
MAX_LINES = 25


def event_text(ev: sqlite3.Row | dict) -> str:
    day = date.fromisoformat(ev["date"]).strftime("%a %d %b %Y")
    what = "connection" if ev["kind"] == "connection" else "saver space"
    parts = [f"{ev['origin']}→{ev['destination']} {day} {ev['cabin']} {what}"]
    if ev["avios"]:
        parts.append(f"{int(ev['avios']):,} Avios" + (" (sum of legs)" if ev["kind"] == "connection" else ""))
    if ev["seats"]:
        parts.append(f"{ev['seats']} seat{'s' if ev['seats'] != 1 else ''}")
    if ev["flights"]:
        parts.append(ev["flights"])
    return " · ".join(parts)


def wanted(cfg: Config, ev: sqlite3.Row | dict, hubs: set[str]) -> bool:
    n = cfg.notify
    if n.cabins and ev["cabin"] not in n.cabins:
        return False
    if n.min_seats and ev["seats"] is not None and ev["seats"] < n.min_seats:
        return False
    origins = set(cfg.expand(n.origins)) if n.origins else None
    dests = set(cfg.expand(n.destinations)) if n.destinations else None
    if ev["kind"] != "connection":
        # A single leg to/from the hub: its connections are reported separately, so the
        # leg itself only when the filters name the hub.
        if ev["origin"] in hubs and not (origins and ev["origin"] in origins):
            return False
        if ev["destination"] in hubs and not (dests and ev["destination"] in dests):
            return False
    if origins is not None and ev["origin"] not in origins:
        return False
    if dests is not None and ev["destination"] not in dests:
        return False
    return True


def build_request(cfg: Config, lines: list[str], events: list[dict]) -> urllib.request.Request:
    n = cfg.notify
    title = f"Qatar saver space: {len(lines)} new" if len(lines) > 1 else "Qatar saver space opened"
    text = "\n".join(lines)
    if n.kind == "ntfy":
        return urllib.request.Request(n.webhook_url, data=text.encode("utf-8"), method="POST", headers={
            "Title": title, "Tags": "airplane", "Content-Type": "text/plain; charset=utf-8"})
    if n.kind == "discord":
        payload: dict = {"content": f"**{title}**\n{text}"[:1990]}
    elif n.kind == "slack":
        payload = {"text": f"*{title}*\n{text}"}
    else:
        payload = {"title": title, "events": events}
    return urllib.request.Request(n.webhook_url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                  headers={"Content-Type": "application/json"})


def send(cfg: Config, lines: list[str], events: list[dict]) -> None:
    req = build_request(cfg, lines, events)
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - user-configured URL
        resp.read()


def notify_pending(cfg: Config, db: DB, hubs: set[str] | None = None) -> int:
    """Send unsent openings that match the [notify] filters. Returns how many were sent."""
    if not cfg.notify.webhook_url:
        return 0
    hubs = hubs if hubs is not None else {g.hub for g in cfg.groups}
    pending = db.unnotified_events(NOTIFY_KINDS)
    if not pending:
        return 0
    chosen = [ev for ev in pending if wanted(cfg, ev, hubs)]
    sent = 0
    for i in range(0, len(chosen), MAX_LINES):
        batch = chosen[i:i + MAX_LINES]
        try:
            send(cfg, [event_text(ev) for ev in batch], [dict(ev) for ev in batch])
        except Exception as exc:  # keep them for the next attempt
            log.warning("Notification failed (%s); will retry later", str(exc).splitlines()[0][:200])
            return sent
        db.mark_notified(ev["id"] for ev in batch)
        sent += len(batch)
    chosen_ids = {ev["id"] for ev in chosen}
    db.mark_notified(ev["id"] for ev in pending if ev["id"] not in chosen_ids)
    return sent


def send_test(cfg: Config) -> None:
    sample = {"kind": "connection", "origin": "JFK", "destination": "BKK", "date": date.today().isoformat(),
              "cabin": "business", "avios": 150000, "seats": 2, "flights": "QR704 QR830"}
    send(cfg, ["Test from qrsearch: " + event_text(sample)], [sample])
