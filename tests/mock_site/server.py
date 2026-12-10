"""A small stand-in for Qatar's site, for end-to-end tests.

It mimics the parts qrsearch relies on: a login form with a session cookie,
a member page, the booking deep link whose JavaScript calls a JSON
flight-offers API (Amadeus "airBoundGroups" shape) and an award-calendar API,
plus an award-calendar page. Availability follows fixed rules so tests can
predict it:

* no award seats at all on dates whose ordinal is divisible by 7;
* saver space on a flight when its departure date's ordinal is not divisible by 3;
* a connection is saver only when both flights are.
"""

from __future__ import annotations

import json
import secrets
import threading
from datetime import date, datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

USERNAME = "member@example.com"
PASSWORD = "correct horse"

# (origin, destination): [(flight, dep, dep_offset, days_later, arr, arr_offset, duration_s)]
SCHEDULE = {
    ("JFK", "DOH"): [("QR704", "21:05", "-05:00", 1, "17:00", "+03:00", 42900),
                     ("QR702", "10:40", "-05:00", 1, "06:40", "+03:00", 43200)],
    ("BOS", "DOH"): [("QR744", "21:30", "-05:00", 1, "17:05", "+03:00", 42300)],
    ("DOH", "BKK"): [("QR830", "19:35", "+03:00", 1, "06:15", "+07:00", 24000),
                     ("QR832", "08:10", "+03:00", 0, "18:50", "+07:00", 24000)],
    ("DOH", "SIN"): [("QR944", "02:10", "+03:00", 0, "15:00", "+08:00", 28200)],
}
PRICES = {  # business, economy saver prices (flexi is twice that)
    ("JFK", "DOH"): (70000, 35000), ("BOS", "DOH"): (70000, 35000),
    ("DOH", "BKK"): (40000, 20000), ("DOH", "SIN"): (43000, 21500),
    ("JFK", "BKK"): (90000, 45000), ("BOS", "BKK"): (90000, 45000),
    ("JFK", "SIN"): (95000, 47500), ("BOS", "SIN"): (95000, 47500),
}


def no_seats(day: date) -> bool:
    return day.toordinal() % 7 == 0


def saver_open(day: date) -> bool:
    return day.toordinal() % 3 != 0


def _segments_for(origin: str, dest: str, day: date) -> list[dict]:
    out = []
    for fl, dep, dep_off, later, arr, arr_off, dur in SCHEDULE.get((origin, dest), []):
        arr_day = day + timedelta(days=later)
        out.append({
            "id": f"SEG-{fl}-{origin}{dest}-{day.isoformat()}-{dep.replace(':', '')}",
            "flight": fl, "origin": origin, "destination": dest, "day": day,
            "departure": f"{day.isoformat()}T{dep}:00.000{dep_off}",
            "arrival": f"{arr_day.isoformat()}T{arr}:00.000{arr_off}",
            "arr_local": datetime.fromisoformat(f"{arr_day.isoformat()}T{arr}:00"),
            "duration": dur,
        })
    return out


def itineraries(origin: str, dest: str, day: date) -> list[list[dict]]:
    if (origin, dest) in SCHEDULE:
        return [[s] for s in _segments_for(origin, dest, day)]
    out = []
    if (origin, "DOH") in SCHEDULE and ("DOH", dest) in SCHEDULE:
        for a in _segments_for(origin, "DOH", day):
            for offset in (0, 1):
                for b in _segments_for("DOH", dest, a["arr_local"].date() + timedelta(days=offset)):
                    dep_b = datetime.fromisoformat(b["departure"][:19])
                    layover = (dep_b - a["arr_local"]).total_seconds() / 60
                    if 60 <= layover <= 1440:
                        out.append([a, b])
    return out


def offers_payload(origin: str, dest: str, day: date) -> dict:
    groups, flights = [], {}
    business, economy = PRICES.get((origin, dest), (50000, 25000))
    for itin in itineraries(origin, dest, day):
        if any(no_seats(s["day"]) for s in itin):
            continue
        saver = all(saver_open(s["day"]) for s in itin)
        for s in itin:
            flights[s["id"]] = {
                "marketingAirlineCode": "QR", "marketingFlightNumber": s["flight"][2:], "operatingAirlineCode": "QR",
                "departure": {"locationCode": s["origin"], "dateTime": s["departure"]},
                "arrival": {"locationCode": s["destination"], "dateTime": s["arrival"]},
                "aircraftCode": "359", "duration": s["duration"],
            }

        def bound(code: str, cabin: str, quota: int, miles: int, taxes: int) -> dict:
            return {
                "airBoundId": f"AB-{len(groups)}-{code}", "fareFamilyCode": code,
                "availabilityDetails": [{"flightId": s["id"], "cabin": cabin, "bookingClass": "I", "statusCode": "OK",
                                         "quota": quota} for s in itin],
                "prices": {"milesConversion": {"convertedMiles": {"base": miles, "total": miles},
                                               "remainingNonConverted": {"total": taxes, "currencyCode": "USD"}},
                           "totalPrices": [{"total": taxes, "totalTaxes": taxes, "currencyCode": "USD"}]},
            }

        bounds = []
        if saver:
            bounds.append(bound("BUSOFFPEAK", "business", 2, business, 28650))
        bounds.append(bound("BUSFLEXI", "business", 9, business * 2, 28650))
        bounds.append(bound("ECOOFFPEAK", "eco", 9, economy, 21480))
        bounds.append(bound("ECOFLEXI", "eco", 9, economy * 2, 21480))
        groups.append({
            "boundDetails": {"originLocationCode": origin, "destinationLocationCode": dest,
                             "segments": [{"flightId": s["id"]} for s in itin]},
            "airBounds": bounds,
        })
    if not groups:
        return {"errors": [{"status": 400, "code": "38194", "title": "NO FLIGHTS FOUND"}]}
    return {
        "data": {"airBoundGroups": groups},
        "dictionaries": {
            "flight": flights,
            "fareFamilyWithServices": {"BUSOFFPEAK": {"commercialFareFamily": "Business Off-Peak"},
                                       "BUSFLEXI": {"commercialFareFamily": "Business Flexi"},
                                       "ECOOFFPEAK": {"commercialFareFamily": "Economy Off-Peak"},
                                       "ECOFLEXI": {"commercialFareFamily": "Economy Flexi"}},
            "currency": {"USD": {"decimalPlaces": 2}},
        },
    }


def calendar_payload(origin: str, dest: str, start: date, end: date) -> dict:
    economy = PRICES.get((origin, dest), (50000, 25000))[1]
    days = []
    d = start
    while d <= end:
        if no_seats(d):
            days.append({"departureDate": d.isoformat(), "status": {"value": "notAvailable"}})
        else:
            days.append({"departureDate": d.isoformat(),
                         "prices": {"milesConversion": {"convertedMiles": {"base": economy}}}})
        d += timedelta(days=1)
    return {"data": days, "dictionaries": {"currency": {"USD": {"decimalPlaces": 2}}}}


PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>{title}</title></head><body>
<div id="onetrust-banner-sdk">We use cookies.
<button id="onetrust-accept-btn-handler" onclick="this.parentNode.remove()">Accept all cookies</button></div>
{body}</body></html>"""

LOGIN_BODY = """<h1>Privilege Club login</h1>
<form method="post" action="/login">
  <label>Email or membership number <input type="email" name="username" autocomplete="username"></label>
  <label>Password <input type="password" name="password"></label>
  <button type="submit">Log in</button>
</form>
<form onsubmit="return false"><p>Or log in with a one-time code</p>
  <label>Email <input type="email" id="otpLoginEmail" name="otpEmail"></label>
  <button type="button">Send code</button>
</form>"""

MEMBER_BODY = """<h1>Welcome back</h1><p>Avios balance: 123,456</p><a href="/logout">Log out</a>"""

BOOKING_BODY = """<h1>Select your flights</h1><div id="results">Loading...</div>
<script>
const p = new URLSearchParams(location.search);
const from = p.get('fromStation'), to = p.get('toStation'), date = p.get('departing');
const body = {commercialFareFamilies: ['QRAWARD'], frontRequestId: crypto.randomUUID(),
  itineraries: [{originLocationCode: from, destinationLocationCode: to, departureDateTime: date + 'T00:00:00.000',
                 isRequestedBound: true}],
  travelers: [{passengerTypeCode: 'ADT'}], searchPreferences: {showMilesPrice: true}};
fetch('/dapi/public/bff/web/flight-search/flight-offers', {method: 'POST',
  headers: {'Content-Type': 'application/json', 'x-app-correlation-id': crypto.randomUUID()},
  body: JSON.stringify(body)}).then(r => r.json()).then(j => {
    const n = (j.data && j.data.airBoundGroups || []).length;
    document.getElementById('results').textContent = n + ' itineraries';
  });
const d = Date.parse(date + 'T00:00:00Z'), iso = (t) => new Date(t).toISOString().slice(0, 10);
fetch('/dapi/public/bff/web/flight-search/award-fare-calendars?origin=' + from + '&destination=' + to +
      '&fromDate=' + iso(d - 3 * 864e5) + '&toDate=' + iso(d + 3 * 864e5));
</script>"""

FINDER_BODY = """<h1>Award flight finder</h1>
<form id="f"><input id="o"><input id="d"><input id="m" placeholder="YYYY-MM"><button>Search</button></form>
<script>
function search(o, d, m) {
  const [y, mo] = m.split('-').map(Number);
  const last = new Date(Date.UTC(y, mo, 0)).getUTCDate();
  fetch('/dapi/public/bff/web/flight-search/award-fare-calendars?origin=' + o + '&destination=' + d +
        '&fromDate=' + m + '-01&toDate=' + m + '-' + String(last).padStart(2, '0'));
}
document.getElementById('f').addEventListener('submit', (e) => {
  e.preventDefault();
  search(document.getElementById('o').value, document.getElementById('d').value, document.getElementById('m').value);
});
const auto = new URLSearchParams(location.search).get('auto');  // test hook: ORIGIN-DEST-YYYY-MM
if (auto) { const [o, d, y, m] = auto.split('-'); setTimeout(() => search(o, d, y + '-' + m), 300); }
</script>"""

BLOCKED = """<html><head><title>Access Denied</title></head><body><h1>Access Denied</h1>
<p>You don't have permission to access this server.</p></body></html>"""


class MockQatar:
    def __init__(self) -> None:
        self.sessions: set[str] = set()
        self.blocked = False
        self.after_login = "/en-us/Privilege-Club/postLogin/dashboardqrpcuser.html"  # where a login lands
        self.hits: dict[str, int] = {}
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self.server is not None
        host, port = self.server.server_address[:2]
        return f"http://127.0.0.1:{port}"

    def start(self) -> MockQatar:
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # keep test output quiet
                pass

            # ---------------------------------------------------------- helpers
            def _session(self) -> bool:
                cookie = SimpleCookie(self.headers.get("Cookie", ""))
                return "qrsession" in cookie and cookie["qrsession"].value in mock.sessions

            def _send(self, status: int, body: str, ctype: str = "text/html; charset=utf-8",
                      headers: dict | None = None) -> None:
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _json(self, status: int, payload: dict) -> None:
                self._send(status, json.dumps(payload), "application/json")

            def _redirect(self, location: str, headers: dict | None = None) -> None:
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()

            def _page(self, title: str, body: str) -> None:
                self._send(200, PAGE.format(title=title, body=body))

            # ---------------------------------------------------------- routes
            def do_GET(self) -> None:  # noqa: N802
                url = urlsplit(self.path)
                path, qs = url.path, parse_qs(url.query)
                mock.hits[path] = mock.hits.get(path, 0) + 1
                if mock.blocked:
                    return self._send(403, BLOCKED)
                if path == "/":
                    return self._page("Qatar Airways (mock)", "<h1>Mock Qatar Airways</h1>")
                if path == "/en/Privilege-Club/loginpage.html":
                    if self._session():
                        return self._redirect("/en-us/Privilege-Club/postLogin/dashboardqrpcuser.html")
                    return self._page("Login", LOGIN_BODY)
                if path == "/logout":
                    return self._redirect("/en/Privilege-Club/loginpage.html",
                                          {"Set-Cookie": "qrsession=; Path=/; Max-Age=0"})
                if not self._session():
                    if path.startswith("/dapi/"):
                        return self._json(401, {"errors": [{"status": 401, "title": "UNAUTHORIZED"}]})
                    return self._redirect("/en/Privilege-Club/loginpage.html")
                if path == "/en-us/Privilege-Club/postLogin/dashboardqrpcuser.html":
                    return self._page("My account", MEMBER_BODY)
                if path == "/en-us/Privilege-Club/postLogin/dashboardqrpcuser/award-flight-finder.html":
                    return self._page("Award flight finder", FINDER_BODY)
                if path == "/app/booking/flight-selection":
                    return self._page("Select flights", BOOKING_BODY)
                if path == "/dapi/public/bff/web/flight-search/award-fare-calendars":
                    o, d = qs["origin"][0], qs["destination"][0]
                    start, end = date.fromisoformat(qs["fromDate"][0]), date.fromisoformat(qs["toDate"][0])
                    return self._json(200, calendar_payload(o, d, start, end))
                return self._send(404, "not found", "text/plain")

            def do_POST(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                mock.hits[path] = mock.hits.get(path, 0) + 1
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                if mock.blocked:
                    return self._send(403, BLOCKED)
                if path == "/login":
                    form = parse_qs(raw)
                    if form.get("username", [""])[0] == USERNAME and form.get("password", [""])[0] == PASSWORD:
                        token = secrets.token_hex(8)
                        mock.sessions.add(token)
                        return self._redirect(mock.after_login,
                                              {"Set-Cookie": f"qrsession={token}; Path=/; HttpOnly"})
                    return self._redirect("/en/Privilege-Club/loginpage.html")
                if path == "/dapi/public/bff/web/flight-search/flight-offers":
                    if not self._session():
                        return self._json(401, {"errors": [{"status": 401, "title": "UNAUTHORIZED"}]})
                    try:
                        bound = json.loads(raw)["itineraries"][0]
                        o, d = bound["originLocationCode"], bound["destinationLocationCode"]
                        day = date.fromisoformat(bound["departureDateTime"][:10])
                    except (ValueError, KeyError, IndexError):
                        return self._json(400, {"errors": [{"status": 400, "title": "BAD REQUEST"}]})
                    return self._json(200, offers_payload(o, d, day))
                return self._send(404, "not found", "text/plain")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


if __name__ == "__main__":  # manual use: python tests/mock_site/server.py
    m = MockQatar().start()
    print(f"Mock Qatar site on {m.base_url} (login {USERNAME} / {PASSWORD}); Ctrl-C to stop")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        m.stop()
