import base64
import json
import re
from datetime import timedelta

import pytest

from qrsearch import airports
from qrsearch.cli import parse_dates, parse_since
from qrsearch.config import EXAMPLE_CONFIG, load_config
from qrsearch.db import DB, utcnow
from qrsearch.report import collect, render_html

from .helpers import TODAY, day, doh_bkk, jfk_doh, make_cfg, store, through


def test_report_data_and_html(tmp_path):
    cfg = make_cfg(tmp_path, start=20, days=3)
    db = DB(cfg.db_path)
    d = day(20)
    store(cfg, db, "JFK", "DOH", d, jfk_doh(d))
    store(cfg, db, "DOH", "BKK", d + timedelta(days=1), doh_bkk(d + timedelta(days=1)))
    d2 = d + timedelta(days=1)
    store(cfg, db, "JFK", "DOH", d2, jfk_doh(d2))
    store(cfg, db, "DOH", "BKK", d2 + timedelta(days=1), doh_bkk(d2 + timedelta(days=1)))
    store(cfg, db, "JFK", "BKK", d, [through(d)])
    data = collect(cfg, db)
    codes = [a[0] for a in data["airports"]]
    recs = {(codes[r[0]], codes[r[1]], r[2], r[4], r[5]) for r in data["records"]}
    assert recs == {("JFK", "BKK", 20, 0, 90000), ("JFK", "BKK", 21, 1, 110000)}
    bits = base64.b64decode(data["searched"][f"{codes.index('JFK')},{codes.index('BKK')},0"])
    searched = {i for i in range(data["days"]) if bits[i // 8] & (1 << (i % 8))}
    assert searched == {20, 21}  # end to end on day 20; both legs on day 21 (and the legs only)

    html = render_html(data)
    payload = re.search(r'<script id="qr-data" type="application/json">(.*?)</script>', html, re.S).group(1)
    assert json.loads(payload)["records"] == data["records"]
    assert "</script" not in payload


def test_report_escapes_script_terminators(tmp_path):
    html = render_html({"x": "</script><script>alert(1)</script>"})
    assert "<\\/script><script>alert(1)<\\/script>" in html


def test_example_config_loads():
    cfg = load_config(EXAMPLE_CONFIG)
    g = cfg.group("na-asia")
    assert g.mode == "legs" and g.verify and g.cabins == ["business"]
    assert len(cfg.expand(g.origins)) == 14 and "BKK" in cfg.expand(g.destinations)


def test_config_errors(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('[search]\nmood = "x"\n')
    with pytest.raises(ValueError, match="mood"):
        load_config(p)
    p.write_text('[[groups]]\nname = "a"\norigins = ["JFK"]\ndestinations = ["ATLANTIS"]\n')
    with pytest.raises(ValueError, match="ATLANTIS"):
        load_config(p)
    p.write_text('[[groups]]\nname = "a"\norigins = ["JFK"]\ndestinations = ["BKK"]\ncabins = ["suite"]\n')
    with pytest.raises(ValueError, match="cabin"):
        load_config(p)


def test_no_config_means_the_default_group(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QRSEARCH_CONFIG", raising=False)
    cfg = load_config()
    assert [g.name for g in cfg.groups] == ["na-asia"] and cfg.path is None


def test_regions():
    asia = airports.expand("ASIA")
    assert {"BKK", "NRT", "HND", "DEL", "MLE", "ALA"} <= set(asia) and "DOH" not in asia
    assert airports.expand("SOUTHEAST_ASIA,-MNL, HKG") == [c for c in airports.expand("SOUTHEAST_ASIA") if c != "MNL"] \
        + ["HKG"]
    assert airports.expand(["FAV"], {"FAV": ["NA", "-JFK"]})[0] == "ATL" and "JFK" not in airports.expand(
        ["FAV"], {"FAV": ["NA", "-JFK"]})
    with pytest.raises(ValueError):
        airports.expand("NOWHERE_LAND")


def test_cli_date_helpers():
    assert parse_dates("2027-03-01..2027-03-03")[-1].isoformat() == "2027-03-03"
    assert len(parse_dates("2027-03-01..2027-03-03")) == 3
    assert parse_dates("+5") == [TODAY + timedelta(days=5)]
    with pytest.raises(ValueError):
        parse_dates("2027-03-03..2027-03-01")
    assert abs((utcnow() - parse_since("6h")).total_seconds() - 6 * 3600) < 5
