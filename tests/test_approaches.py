"""Approach table kept in DATA_DIR/approaches.json and edited on the page."""
import json

import pytest

from pretrip import approaches as AP

CFG = {"BOS": [{"name": "ILS RWY 4R", "runway": "4R", "type": "CAT I", "da_ft": 200, "rvr_ft": 1800},
               {"name": "ILS RWY 4R (CAT II/III)", "runway": "4R", "type": "CAT II/III"}]}


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return tmp_path


def form(**kw):
    f = {"airport": "DEN", "name": "ILS RWY 16R", "runway": "16R", "type": "CAT I",
         "da_ft": "200", "rvr_ft": "1800"}
    f.update(kw)
    return f


def test_first_run_imports_config(data_dir):
    t = AP.table(CFG)
    assert [a["name"] for a in t["BOS"]] == ["ILS RWY 4R", "ILS RWY 4R (CAT II/III)"]
    assert t["BOS"][0]["da_ft"] == 200 and "airport" not in t["BOS"][0]
    stored = json.loads((data_dir / "approaches.json").read_text())
    assert len(stored["approaches"]) == 2


def test_empty_config_and_no_file():
    assert AP.table({}) == {}
    assert AP.table(None) == {}


def test_page_edit_wins_over_config():
    AP.table(CFG)
    row = next(a for a in AP.entries(CFG) if a["name"] == "ILS RWY 4R")
    AP.save(form(airport="BOS", name="ILS RWY 4R", runway="4R", da_ft="250"), CFG,
            row["id"], AP.key("BOS", "ILS RWY 4R"))
    t = AP.table(CFG)
    assert [a["da_ft"] for a in t["BOS"] if a["name"] == "ILS RWY 4R"] == [250]


def test_delete_sticks_even_though_config_lists_it():
    rows = AP.entries(CFG)
    r = rows[0]
    AP.delete(r["id"], AP.key(r["airport"], r["name"]), CFG)
    assert len(AP.table(CFG)["BOS"]) == 1


def test_new_config_entry_is_picked_up_later():
    AP.table(CFG)
    more = dict(CFG, YYZ=[{"name": "ILS RWY 6L", "runway": "6L", "type": "CAT I",
                           "da_ft": 200, "rvr_ft": 1800, "faf_ft": 3000}])
    assert AP.table(more)["YYZ"][0]["faf_ft"] == 3000


def test_add_and_validate():
    e = AP.save(form(airport="kden", runway="RWY 16R", vis_sm="", mda_ft=""))
    assert e == {"airport": "DEN", "name": "ILS RWY 16R", "runway": "16R", "type": "CAT I",
                 "da_ft": 200, "rvr_ft": 1800}
    with pytest.raises(ValueError, match="already has"):
        AP.save(form(name="ils  rwy 16r"))
    for bad, msg in [({"airport": "ZZZ"}, "Unknown airport"), ({"airport": "BO"}, "3-letter"),
                     ({"name": ""}, "Name"), ({"runway": "40"}, "Runway"),
                     ({"type": "CAT IV"}, "Type"), ({"da_ft": "abc"}, "whole number"),
                     ({"rvr_ft": "-5"}, "between"), ({"rvr_ft": ""}, "CAT I needs"),
                     ({"vis_sm": "x"}, "number")]:
        with pytest.raises(ValueError, match=msg):
            AP.validate(form(**bad))
    assert AP.validate(form(type="CAT II/III", da_ft="", rvr_ft=""))["type"] == "CAT II/III"
    assert AP.validate(form(type="other", da_ft="", rvr_ft="", mda_ft="900"))["mda_ft"] == 900
    assert AP.validate(form(rvr_ft="", vis_sm="0.5"))["vis_sm"] == 0.5


def test_stale_edit_or_delete_is_refused():
    AP.save(form())
    with pytest.raises(ValueError, match="changed"):
        AP.save(form(da_ft="250"), None, 0, AP.key("DEN", "something else"))
    with pytest.raises(ValueError, match="changed"):
        AP.delete(5, AP.key("DEN", "ILS RWY 16R"))
    assert len(AP.entries()) == 1


def test_write_is_atomic(data_dir, monkeypatch):
    AP.save(form())
    before = (data_dir / "approaches.json").read_text()
    monkeypatch.setattr(AP.json, "dump", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        AP.save(form(name="ILS RWY 34L", runway="34L"))
    assert (data_dir / "approaches.json").read_text() == before
    assert [p.name for p in data_dir.iterdir()] == ["approaches.json"]


def test_broken_file_falls_back_to_config(data_dir):
    (data_dir / "approaches.json").write_text("{not json")
    assert AP.table(CFG)["BOS"][0]["name"] == "ILS RWY 4R"
