import json
from datetime import date
from pathlib import Path

import pytest

from qrsearch.classify import Classifier
from qrsearch.config import ClassifyConfig
from qrsearch.parsers import count_segments, parse_calendar, parse_offers
from qrsearch.parsers.offers import GenericOfferParser, dedupe_offers

FIX = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIX / name).read_text())


def classified(offers):
    return Classifier(ClassifyConfig()).classify(offers)


def summary(offers):
    return sorted((o.flights, o.cabin, o.avios, o.tier) for o in offers)


def test_amadeus_shape():
    offers = classified(parse_offers(load("offers_amadeus.json")))
    assert summary(offers) == [
        ("QR702 QR832", "economy", 54000, "saver"),
        ("QR702 QR832", "mixed", 80000, "saver"),
        ("QR704 QR830", "business", 90000, "saver"),
        ("QR704 QR830", "business", 180000, "flexi"),
        ("QR704 QR830", "economy", 45000, "saver"),
    ]
    biz = next(o for o in offers if o.avios == 90000)
    assert biz.seats == 2  # min of per-segment quotas
    assert biz.taxes == 286.50 and biz.currency == "USD"  # minor units scaled by decimalPlaces
    assert biz.origin == "JFK" and biz.destination == "BKK" and biz.date == "2027-03-15"
    assert biz.via == "DOH" and biz.stops == 1
    assert biz.segments[0].departure == "2027-03-15T21:05:00-04:00"
    assert biz.duration_min == 22 * 60 + 10  # 01:05Z departure -> 23:15Z arrival
    assert "Business Off-Peak" in biz.fare_label
    mixed = next(o for o in offers if o.cabin == "mixed")
    assert mixed.mixed_cabin and mixed.segment_cabins == ["business", "economy"]


def test_generic_parser_handles_reference_style_payloads():
    # The structural parser must cope with the Amadeus layout without the dedicated code path.
    offers = classified(dedupe_offers(GenericOfferParser(load("offers_amadeus.json")).parse()))
    assert summary(offers) == [
        ("QR702 QR832", "economy", 54000, "saver"),
        ("QR702 QR832", "mixed", 80000, "saver"),
        ("QR704 QR830", "business", 90000, "saver"),
        ("QR704 QR830", "business", 180000, "flexi"),
        ("QR704 QR830", "economy", 45000, "saver"),
    ]
    biz = next(o for o in offers if o.avios == 90000)
    assert biz.seats == 2


def test_nested_bff_shape():
    offers = classified(parse_offers(load("offers_nested.json")))
    assert summary(offers) == [
        ("QR702 QR832", "business", 108000, "saver"),  # PEAK is still saver pricing
        ("QR704 QR830", "business", 180000, "flexi"),
        ("QR704 QR830", "economy", 45000, "saver"),
        ("QR704 QR830", "economy", 90000, "flexi"),
    ]
    peak = next(o for o in offers if o.avios == 108000)
    assert peak.seats == 1 and peak.taxes == 286.5 and peak.currency == "USD"
    assert peak.fare_label == "PEAK"
    eco = next(o for o in offers if o.avios == 45000)
    assert eco.seats == 9
    assert eco.segments[0].aircraft == "77W"
    assert eco.segments[0].duration_min == 12 * 60 + 55
    # The member's Avios balance must never be mistaken for a price.
    assert all(o.avios != 250000 for o in offers)


def test_flat_shape_and_price_pairs():
    offers = classified(parse_offers(load("offers_flat.json")))
    assert summary(offers) == [
        ("QR702", "business", 70000, "saver"),
        ("QR702", "business", 140000, "flexi"),
        ("QR704", "business", 70000, "saver"),
        ("QR704", "business", 140000, "flexi"),
    ]
    by_src = {(o.flights, o.avios): o.tier_source for o in offers}
    assert by_src[("QR702", 70000)] == "label"
    assert by_src[("QR704", 70000)] == "pair"  # unlabelled, inferred from the 2x price pair
    r1 = next(o for o in offers if o.flights == "QR702" and o.avios == 70000)
    assert r1.seats == 2 and r1.taxes == 150.2 and r1.segments[0].aircraft == "388"


def test_price_baseline_classification():
    offers = parse_offers({"offers": [{"segments": [{"flightNumber": "QR701", "origin": "JFK", "destination": "DOH",
                                                       "departureDateTime": "2027-04-01T09:00"}],
                                        "cabin": "business", "avios": 84000}]})
    Classifier(ClassifyConfig()).classify(offers, baseline=lambda o, d, c: 70000)
    assert offers[0].tier == "saver" and offers[0].tier_source == "price"  # 1.2x = peak saver
    offers[0].tier = "unknown"
    Classifier(ClassifyConfig()).classify(offers, baseline=lambda o, d, c: 42000)
    assert offers[0].tier == "flexi"  # 2x


def test_label_order_prefers_first_tier_mention():
    c = Classifier(ClassifyConfig())
    assert c.label_tier("Business / Off-Peak") == "saver"
    assert c.label_tier("flexi / Business Saver") == "flexi"
    assert c.label_tier("Economy Q2") == "flexi"
    assert c.label_tier("Business Peak (BUSPEAK)") == "saver"
    assert c.label_tier("Business") is None


def test_no_offers_and_segment_detection():
    assert parse_offers({"errors": [{"code": "NO_FLIGHTS"}]}) == []
    assert count_segments(load("offers_nested.json")) >= 4
    assert count_segments({"foo": 1}) == 0


@pytest.mark.parametrize("name,expected", [
    ("list", [("2027-03-01", "", 45000, True), ("2027-03-02", "", None, False), ("2027-03-03", "", 90000, True)]),
    ("keyed", [("2027-03-01", "business", 90000, True), ("2027-03-01", "economy", 45000, True),
               ("2027-03-02", "economy", 90000, True), ("2027-03-03", "", None, False)]),
    ("amadeus", [("2027-03-01", "", 45000, True), ("2027-03-02", "", 54000, True), ("2027-03-04", "", None, False)]),
])
def test_calendar_shapes(name, expected):
    days = parse_calendar(load("calendars.json")[name], today=date(2027, 1, 1))
    assert [(d.date, d.cabin, d.avios, d.available) for d in days] == expected


def test_calendar_ignores_dates_outside_window():
    days = parse_calendar({"days": [{"date": "2019-01-01", "avios": 1000}, {"date": "2027-01-05", "avios": 9000}]},
                          today=date(2027, 1, 1))
    assert [d.date for d in days] == ["2027-01-05"]
