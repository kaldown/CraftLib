"""import_leads: what other addons' data says, kept as leads and never as a source."""
import json

import pytest

import import_leads as il
from pipeline_io import load_json

TABLES_A = """
local _, X = ...
X.Data = X.Data or {}
X.Data.Tailoring = { skillLine = 197, recipes = {
  [1] = { name = "Basic", t = {1, 2, 3, 4}, basic = true, r = {{10, 2}}, out = {20, 1} },
  [2] = { name = "Taught", fee = 50, train = 15, tr = {7, 8}, r = {{10, 2}, {11, 1}}, out = {21, 3} },
  [3] = { name = "Sold", scroll = 30, scrollPrice = 400, train = 20, r = {{10, 1}}, out = {22, 1} },
  [4] = { name = "Favored", scroll = 31, favor = 90, r = {{10, 1}} },
  [5] = { name = "Standing", scroll = 32, rep = {59, 6}, r = {{10, 1}} },
  [6] = { name = "Found", scroll = 33, r = {{10, 1}} },
  [7] = { name = "Nowhere", scroll = 34, r = {{10, 1}} },
} }
"""
SOURCES_A = """
X.Data.ItemSources = { [30] = { v = {5} }, [33] = { w = 562, wl = {9, 60} }, [35] = { q = {38} } }
"""
TABLES_B = """
local ns = select(2, ...)
local R = ns.RECIPE_INFO
R = { }
ns.RECIPE_INFO["Tailoring"] = {}
ns.RECIPE_INFO["Tailoring"]["Taught"] = { i = 2, s = 15, t = "trainer", o = 21, n = 3, r = "10:2,11:1" }
ns.RECIPE_INFO["Tailoring"]["Sold"] = { i = 3, s = 20, t = "item", p = 30, r = "10:1" }
ns.RECIPE_INFO["Tailoring"]["Basic"] = { i = 1, t = "start", r = "10:2" }
ns.RECIPE_INFO["Tailoring"]["Nowhere"] = { i = 7, t = "unknown", r = "10:1" }
"""
SEEN_B = """
ns.GUIDE_SEEN = { players = 3, trainer = {}, tcost = {}, vendor = {} }
local S = ns.GUIDE_SEEN
S.trainer[2] = 15
S.tcost[2] = 45
S.vendor[30] = 2
"""


def _addon(folder, name, files):
    folder.mkdir()
    (folder / f"{name}.toc").write_text(
        f"## Interface: 16001\n## Title: |cff00ff00{name}|r\n## Version: 1.2\n", encoding="utf-8")
    for file, text in files.items():
        (folder / file).write_text(text, encoding="utf-8")
    return folder


@pytest.fixture
def leads(tmp_path):
    a = _addon(tmp_path / "a", "First", {"T.lua": TABLES_A, "S.lua": SOURCES_A,
                                         "Code.lua": "function broken( return"})
    b = _addon(tmp_path / "b", "Second", {"R.lua": TABLES_B, "Seen.lua": SEEN_B})
    src = tmp_path / "sources" / "Forever"
    src.mkdir(parents=True)
    ours = {"1": {"type": "STARTER", "certainty": "DB2"},
            "2": {"type": "DROP", "certainty": "WIKI", "itemId": 9},
            "3": {"type": "UNKNOWN", "certainty": "WIKI", "itemId": 30},
            "6": {"type": "UNRESOLVED", "certainty": "REVIEW", "reviewReason": "no wiki row"},
            "7": {"type": "UNRESOLVED", "certainty": "REVIEW",
                  "reviewReason": "not in game: DB2 category"}}
    (src / "Tailoring.json").write_text(json.dumps(
        {"recipes": {k: {"name": k, "source": v} for k, v in ours.items()}}), encoding="utf-8")
    before = (src / "Tailoring.json").read_text()
    out = tmp_path / "leads"
    rc = il.main(["--bucket", "forever", "--input", str(a), "--input", str(b),
                  "--sources-dir", str(tmp_path / "sources"), "--out", str(out)])
    assert rc == 0
    assert (src / "Tailoring.json").read_text() == before     # a lead changes no source
    return load_json(out / "Tailoring.json"), (out / "REPORT.md").read_text()


def test_every_lead_names_the_addon_and_its_version(leads):
    doc, _ = leads
    assert {lead["from"] for found in doc["leads"].values() for lead in found} == {
        "First 1.2", "Second 1.2"}


def test_first_format(leads):
    by = {s: next(x for x in v if x["from"] == "First 1.2") for s, v in leads[0]["leads"].items()}
    assert by["1"]["source"] == "STARTER"
    assert by["2"] == {"from": "First 1.2", "source": "TRAINER", "skill": 15, "fee": 50,
                       "trainers": [7, 8], "makes": 3, "reagents": {"10": 2, "11": 1}}
    assert (by["3"]["source"], by["3"]["item"], by["3"]["price"], by["3"]["vendors"]) == (
        "VENDOR", 30, 400, [5])
    assert (by["4"]["source"], by["4"]["favor"]) == ("VENDOR", 90)
    assert (by["5"]["source"], by["5"]["faction"]) == ("REPUTATION", [59, 6])
    assert by["6"]["source"] == "DROP"
    assert "source" not in by["7"]


def test_second_format(leads):
    by = {s: next((x for x in v if x["from"] == "Second 1.2"), None)
          for s, v in leads[0]["leads"].items()}
    assert by["2"] == {"from": "Second 1.2", "source": "TRAINER", "skill": 15, "fee": 45,
                       "makes": 3, "reagents": {"10": 2, "11": 1}, "seen": True}
    assert (by["3"]["source"], by["3"]["item"], by["3"]["seen"]) == ("VENDOR", 30, True)
    assert by["1"]["source"] == "STARTER"
    assert "source" not in by["7"]


def test_report_sorts_leads_by_what_our_own_source_says(leads):
    text = leads[1]
    # 1 agrees with ours, 2 differs, 3 and 6 are open, 7 is not in game, 4 and 5 not in ours.
    assert "| Tailoring | 7 | 1 | 1 | 1 | 1 |" in text
    assert "- 3 3: VENDOR (First 1.2), VENDOR (Second 1.2)" in text
    assert "- 6 6: DROP (First 1.2)" in text


def test_nothing_recognised_is_an_error(tmp_path, capsys):
    a = _addon(tmp_path / "x", "Empty", {"A.lua": "local x = 1"})
    assert il.main(["--bucket", "forever", "--input", str(a), "--out", str(tmp_path / "o"),
                    "--sources-dir", str(tmp_path)]) == 2
    assert "no recipe table" in capsys.readouterr().err


def test_a_vendor_that_asks_for_standing_is_still_the_same_source():
    ours = {"type": "REPUTATION", "certainty": "WIKI"}
    assert il.standing([{"source": "REPUTATION"}, {"source": "VENDOR"}], ours) == "agrees"
    assert il.standing([{"source": "VENDOR"}], {"type": "DROP"}) == "differs"
