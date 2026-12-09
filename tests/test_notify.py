import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from qrsearch import notify
from qrsearch.config import Config
from qrsearch.db import DB

EV = {"kind": "opened", "origin": "JFK", "destination": "BKK", "date": "2027-03-15", "cabin": "business",
      "avios": 90000, "seats": 2, "flights": "QR704 QR830"}


def cfg_for(url="http://127.0.0.1:9/hook", kind="ntfy", **notify_kw) -> Config:
    cfg = Config(root=__import__("pathlib").Path("."))
    cfg.notify.webhook_url, cfg.notify.kind = url, kind
    for k, v in notify_kw.items():
        setattr(cfg.notify, k, v)
    return cfg


def test_filters():
    cfg = cfg_for(cabins=["business"], min_seats=2, destinations=["SOUTHEAST_ASIA"])
    hubs = {"DOH"}
    assert notify.wanted(cfg, EV, hubs)
    assert not notify.wanted(cfg, {**EV, "cabin": "economy"}, hubs)
    assert not notify.wanted(cfg, {**EV, "seats": 1}, hubs)
    assert notify.wanted(cfg, {**EV, "seats": None}, hubs)  # unknown seat count is not filtered out
    assert not notify.wanted(cfg, {**EV, "destination": "DEL"}, hubs)
    # A single leg to or from the hub is only reported when the filters name the hub.
    assert not notify.wanted(cfg, {**EV, "origin": "DOH"}, hubs)
    assert not notify.wanted(cfg_for(), {**EV, "destination": "DOH"}, hubs)
    assert notify.wanted(cfg_for(destinations=["DOH"]), {**EV, "destination": "DOH"}, hubs)
    assert notify.wanted(cfg, {**EV, "kind": "connection"}, hubs)


def test_message_formats():
    lines = [notify.event_text(EV)]
    assert lines[0] == "JFK→BKK Mon 15 Mar 2027 business saver space · 90,000 Avios · 2 seats · QR704 QR830"
    req = notify.build_request(cfg_for(kind="ntfy"), lines, [EV])
    assert req.data.decode() == lines[0] and req.get_header("Title")
    assert json.loads(notify.build_request(cfg_for(kind="discord"), lines, [EV]).data)["content"].endswith(lines[0])
    assert json.loads(notify.build_request(cfg_for(kind="slack"), lines, [EV]).data)["text"].endswith(lines[0])
    assert json.loads(notify.build_request(cfg_for(kind="json"), lines, [EV]).data)["events"] == [EV]


def serve(status=200):
    got: list[bytes] = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            got.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/hook", got


def test_pending_events_are_sent_once():
    srv, url, got = serve()
    try:
        db = DB(":memory:")
        db.add_event("opened", "JFK", "BKK", "2027-03-15", "business", 90000, 2, "QR704 QR830")
        db.add_event("connection", "BOS", "SIN", "2027-03-16", "business", 113000, 2, "QR744 QR944")
        db.add_event("first_seen", "JFK", "BKK", "2027-03-17", "business", 90000, 2, "QR704 QR830")
        db.add_event("opened", "JFK", "DOH", "2027-03-15", "business", 70000, 2, "QR704")  # a leg: filtered
        cfg = cfg_for(url)
        assert notify.notify_pending(cfg, db, {"DOH"}) == 2
        assert len(got) == 1 and b"JFK" in got[0] and b"BOS" in got[0]
        assert notify.notify_pending(cfg, db, {"DOH"}) == 0
        assert db.unnotified_events(notify.NOTIFY_KINDS) == []
    finally:
        srv.shutdown()


def test_failed_delivery_is_retried_later():
    srv, url, _got = serve(status=500)
    try:
        db = DB(":memory:")
        db.add_event("opened", "JFK", "BKK", "2027-03-15", "business", 90000, 2, "QR704 QR830")
        assert notify.notify_pending(cfg_for(url), db, {"DOH"}) == 0
        assert len(db.unnotified_events(notify.NOTIFY_KINDS)) == 1
    finally:
        srv.shutdown()
