"""Re-run the parsers over stored responses (after a parser or classifier change)."""

from __future__ import annotations

from collections import Counter

from .browser import Exchange
from .client import QatarClient, SearchResult
from .config import CABINS, Config
from .db import DB, ungz


def reparse(cfg: Config, db: DB) -> Counter:
    client = QatarClient(None, cfg, db)  # type: ignore[arg-type]  # parsing only, no browser needed
    stats: Counter = Counter()
    ids = set(db.snapshot_searches())
    ids |= {int(r[0]) for r in db.q("SELECT id FROM searches WHERE status='unparsed' AND kind='offers'")}
    idx = cfg.index
    for sid in sorted(ids):
        s = db.get_search(sid)
        if s is None or s["kind"] != "offers":
            continue
        raws = db.raw_for_search(sid)
        if not raws:
            stats["skipped (no stored response)"] += 1
            continue
        exchanges = [
            Exchange(url=r["url"] or "", method=r["method"] or "GET", status=int(r["status"] or 0), request_headers={},
                     request_body=ungz(r["request_body"]), response_text=ungz(r["response_body"]),
                     content_type="application/json", kind=r["kind"] or "offers", at=0.0)
            for r in raws
        ]
        res = SearchResult("offers", s["origin"], s["destination"], s["date"], s["cabin"] or "",
                           method=s["method"] or "")
        client._parse(res, exchanges)
        before = int(db.q("SELECT COUNT(*) FROM offers WHERE search_id=?", (sid,))[0][0])
        checked = s["finished_at"] or s["started_at"]
        with db.tx():
            db.conn.execute("DELETE FROM offers WHERE search_id=?", (sid,))
            db.save_offers(sid, res.offers)
            db.conn.execute("UPDATE searches SET status=?, n_offers=?, error=? WHERE id=?",
                            (res.status, len(res.offers), res.error, sid))
            if s["status"] == "unparsed" and res.status == "ok":
                stats["now parsed"] += 1
                for c in sorted({s["cabin"]} | {o.cabin for o in res.offers if o.cabin in CABINS}):
                    cur = db.snapshot_exists(s["origin"], s["destination"], s["date"], c)
                    if cur is None or int(cur["search_id"]) < sid:
                        db.set_snapshots(s["origin"], s["destination"], s["date"], [c], sid, checked,
                                         keep_raw=idx.keep_raw, keep_history=idx.keep_history)
            for (cabin,) in db.q("SELECT cabin FROM snapshots WHERE search_id=?", (sid,)):
                savers = [o for o in res.offers if o.cabin == cabin and o.tier == "saver" and o.avios]
                best = min(savers, key=lambda o: o.avios or 0) if savers else None
                seats = [o.seats for o in savers if o.seats is not None]
                db.update_saver_state(s["origin"], s["destination"], s["date"], cabin, bool(savers),
                                      best.avios if best else None, max(seats) if seats else None,
                                      best.flights if best else None, checked, record_event=False)
        stats["searches reparsed"] += 1
        stats["offers before"] += before
        stats["offers after"] += len(res.offers)
    return stats
