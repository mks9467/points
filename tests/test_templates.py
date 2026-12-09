import json
from datetime import date

from qrsearch.templates import RequestTemplate, learn_template, render

OFFERS_BODY = {
    "itineraries": [{"originLocationCode": "JFK", "destinationLocationCode": "BKK",
                     "departureDateTime": "2027-03-15T00:00:00.000", "isRequestedBound": True}],
    "cabins": ["business"],
    "travelers": [{"passengerTypeCode": "ADT"}],
    "searchPreferences": {"showMilesPrice": True},
    "correlationId": "5f1d0a52-9a2c-4a77-8f1b-1c3e7e0e2b51",
    "flexDays": 3,
}
HEADERS = {
    "content-type": "application/json",
    "accept": "application/json",
    "x-app-version": "4.2.1",
    "x-request-id": "1D9A8C4E-1C55-4B9F-A0F8-6C3E7A2B1D22",
    "cookie": "secret=1",
    "user-agent": "Mozilla/5.0",
    "sec-ch-ua": '"Chromium"',
}


def test_learn_and_replay_json_post():
    tpl = learn_template("offers", "https://www.qatarairways.com/dapi/public/bff/web/flight-search/flight-offers",
                         "POST", HEADERS, json.dumps(OFFERS_BODY), origin="JFK", destination="BKK",
                         anchor=date(2027, 3, 15))
    assert tpl.usable and not tpl.warnings
    assert "cookie" not in tpl.headers and "user-agent" not in tpl.headers and "sec-ch-ua" not in tpl.headers
    assert tpl.headers["x-app-version"] == "4.2.1"

    url, method, headers, body = render(tpl, "LAX", "SIN", date(2027, 6, 2))
    sent = json.loads(body)
    bound = sent["itineraries"][0]
    assert method == "POST" and url.endswith("/flight-offers")
    assert bound["originLocationCode"] == "LAX" and bound["destinationLocationCode"] == "SIN"
    assert bound["departureDateTime"] == "2027-06-02T00:00:00.000"  # time suffix preserved
    assert sent["flexDays"] == 3 and sent["cabins"] == ["business"]
    assert sent["correlationId"] != OFFERS_BODY["correlationId"]  # fresh correlation ids
    assert headers["x-request-id"] != HEADERS["x-request-id"] and headers["x-request-id"].isupper()

    # Round trip through the database representation.
    again = RequestTemplate.from_dict(json.loads(json.dumps(tpl.to_dict())))
    assert render(again, "JFK", "BKK", date(2027, 3, 15))[3].count("JFK") == 1


def test_month_calendar_template_with_query_and_path():
    url = ("https://www.qatarairways.com/dapi/public/bff/web/flight-search/award-fare-calendars/JFK/BKK"
           "?from=2027-03-01&to=2027-03-31&month=2027-03&cabin=B")
    tpl = learn_template("calendar", url, "GET", {"accept": "application/json"}, None, origin="JFK",
                         destination="BKK", anchor=date(2027, 3, 1), anchor_kind="month")
    assert tpl.usable
    new_url, *_ = render(tpl, "SEA", "HND", date(2027, 2, 17))  # any day in February
    assert "/award-fare-calendars/SEA/HND?" in new_url
    assert "from=2027-02-01" in new_url and "to=2027-02-28" in new_url and "month=2027-02" in new_url
    assert "cabin=B" in new_url


def test_form_body_and_other_date_formats():
    body = "fromStation=JFK&toStation=DOH&departing=15-Mar-2027&returning=&ts=20270315"
    tpl = learn_template("offers", "https://example.test/search", "POST", {}, body, origin="JFK",
                         destination="DOH", anchor=date(2027, 3, 15))
    assert tpl.usable and tpl.body_format == "form"
    _url, _m, _h, new = render(tpl, "BOS", "DOH", date(2027, 4, 2))
    assert new == "fromStation=BOS&toStation=DOH&departing=02-Apr-2027&returning=&ts=20270402"


def test_unusable_when_route_not_found():
    tpl = learn_template("offers", "https://example.test/x", "POST", {}, json.dumps({"o": "NYC", "d": "BKK"}),
                         origin="JFK", destination="BKK", anchor=date(2027, 3, 15))
    assert not tpl.usable and tpl.warnings
