import http.client
import io
import json
import urllib.error

import pytest

import wiki
from polite import FetchRecord, HostBlockedError
from wiki import (UNRECOGNISED_COST, WikiError, classify_source, fetch_wikitext, index_rows,
                  normalize, parse_rows)

FIVE = """{|class="darktable"
|+ Apprentice alchemy recipes
|-
! Item !! Skill !! Type !! New? !! Source
|-
| [[Elixir of Minor Defense#Forever]] || 1 || Elixir || Old || Automatic
|-
| [[Lesser Arcane Elixir (Forever)]] || 120 || Elixir || {{text|uncommon|NEW}} || {{cost|mfvr=45}}
|-
| [[Elixir of Greater Spirit]] || 165 || Elixir || {{text|uncommon|NEW}} || {{text|friendly|Friendly}}; {{cost|mfvr=120}}
|-
| [[Flask of Natural Accuracy]] || 300 || Flask || {{text|uncommon|NEW}} || ?
|-
| [[Elixir of Minor Spirit]] || 15 || Elixir || Old || Drop; [[Rath'mael]]
|-
| [[Elixir A]] || 20 || Elixir || Old || Special trainer
|-
| [[Elixir B]] || 25 || Elixir || Old || Crafted
|}
"""
FOUR = """{|
! Item !! Skill !! New? !! Source
|-
| [[Winter Veil Egg Nog#Classic]] || 35 || Old || Vendor
|-
| [[Odd Dish]] || 40 || Old || {{cost|mfvr=30}}
|}
"""
ORE = """{|
! Ore !! colspan=4 class=unsortable | Skills !! Stone !! Other
|-
| [[Copper Vein]] || 1 || 2 || 3 || 4 || x || y
|}
"""


def test_five_column_rows():
    rows = parse_rows(FIVE)
    assert [r.kind for r in rows] == [
        "STARTER", "VENDOR", "VENDOR", "UNKNOWN", "DROP", "SPECIAL_TRAINER", "CRAFTED"]
    r = rows[0]
    assert (r.key, r.skill) == ("elixir of minor defense", 1)
    assert rows[1].key == "lesser arcane elixir" and rows[1].currency == 45
    assert rows[1].display == "lesser arcane elixir"
    assert rows[2].currency == 120 and rows[2].rep_level == "Friendly"
    assert rows[0].line_no == 6


def test_four_column_and_cost_only():
    rows = parse_rows(FOUR)
    assert rows[0].key == "winter veil egg nog" and rows[0].kind == "VENDOR"
    assert rows[1].kind == "VENDOR" and rows[1].currency == 30


def test_ore_table_skipped():
    assert parse_rows(ORE) == []


def test_classify_other_and_trainer():
    assert classify_source("Trainer")[0] == "TRAINER"
    assert classify_source("")[0] == "UNKNOWN"
    assert classify_source("Somewhere else")[0] == "OTHER"


@pytest.mark.parametrize("cell,amount", [
    ("{{cost|mfvr=180}}", 180),
    ("Vendor {{cost| mfvr = 45 }}", 45),
    ("{{cost|mfvr=30|g=1}}", 30),
])
def test_cost_reads_the_whole_amount(cell, amount):
    kind, currency, _rep = classify_source(cell)
    assert (kind, currency) == ("VENDOR", amount)


@pytest.mark.parametrize("cell", [
    "{{cost|mfvr=1,200}}",          # a thousands separator: not 1
    "Vendor {{cost|mfvr=1.5}}",
    "{{cost|mfvr=12k}}",
    "{{cost|mfvr=}}",
])
def test_cost_not_a_plain_number_is_unrecognised(cell):
    # WHY: reading the leading digits would ship a wrong price; the cell goes to review.
    kind, currency, _rep = classify_source(cell)
    assert (kind, currency) == (UNRECOGNISED_COST, None)


def test_normalize():
    assert normalize("[[Kaldorei Spider Kabob]]") == "kaldorei spider kabob"
    assert normalize("Gnomish ’Ham’  Radio") == "gnomish 'ham' radio"
    assert normalize("[[Target|Shown (Item)]]") == "target"


def test_index_rows_by_key_and_display():
    rows = parse_rows("{|\n! Item !! Skill !! Source\n|-\n| [[A|B]] || 1 || Vendor\n|}\n")
    idx = index_rows(rows)
    assert idx["a"] == idx["b"] == [rows[0]]


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_fetch_cached_no_network(tmp_path):
    (tmp_path / "Forever_alchemy_recipes.wikitext").write_text("cached", encoding="utf-8")

    def boom(*a, **k):
        raise AssertionError("network")
    assert fetch_wikitext("Forever alchemy recipes", tmp_path, opener=boom) == "cached"


def test_fetch_offline_missing(tmp_path):
    with pytest.raises(WikiError, match="Forever x"):
        fetch_wikitext("Forever x", tmp_path, offline=True)


def test_fetch_api_error(tmp_path):
    op = lambda req, **k: FakeResp(json.dumps({"error": {"code": "missingtitle"}}).encode())
    with pytest.raises(WikiError, match="missingtitle"):
        fetch_wikitext("Nope", tmp_path, opener=op, sleep=lambda s: None)


def test_fetch_success_writes_cache_and_sleeps(tmp_path):
    seen, slept = [], []

    def op(req, **k):
        seen.append(req)
        return FakeResp(json.dumps({"parse": {"wikitext": {"*": "hello"}}}).encode())
    out = fetch_wikitext("Forever x y", tmp_path / "c", opener=op, sleep=slept.append)
    assert out == "hello"
    assert (tmp_path / "c" / "Forever_x_y.wikitext").read_text(encoding="utf-8") == "hello"
    assert slept == [3.0]
    assert seen[0].get_header("User-agent") == "data-pipeline/1.0"
    assert "action=parse" in seen[0].full_url and "redirects=1" in seen[0].full_url


def test_short_row_is_kept_as_unknown():
    wt = ("{|\n! Item !! Skill !! Type !! Source\n|-\n"
          "| [[Enchant Cloak - Stealth]] || 300 ||  || Old\n"
          "|-\n| [[Short One]] || 5\n|}\n")
    rows = parse_rows(wt)
    assert [r.key for r in rows] == ["enchant cloak - stealth", "short one"]
    assert rows[1].kind == "UNKNOWN" and rows[1].skill == 5


def test_row_without_item_cell_raises():
    with pytest.raises(WikiError, match="no Item"):
        parse_rows("{|\n! Item !! Skill !! Source\n|-\n|\n|}\n")


@pytest.mark.parametrize("body", [b"not json", b'{"parse": {}}'])
def test_fetch_bad_payload_is_wiki_error(tmp_path, body):
    with pytest.raises(WikiError, match="Page T"):
        fetch_wikitext("Page T", tmp_path, opener=lambda r, **k: FakeResp(body),
                       sleep=lambda s: None)


OK_BODY = json.dumps({"parse": {"wikitext": {"*": "hello"}}}).encode()


def replies(*outcomes):
    """An opener giving each outcome in turn (bytes answered, exceptions raised)."""
    left, asked = list(outcomes), []

    def op(req, **k):
        asked.append(req.full_url)
        outcome = left.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return FakeResp(outcome)
    op.asked = asked
    return op


def http_error(code, body=b"", **headers):
    return urllib.error.HTTPError("https://x", code, "no", headers, io.BytesIO(body))


@pytest.mark.parametrize("error", [http_error(403), http_error(429), http_error(502),
                                   urllib.error.URLError("boom"), TimeoutError(), b""])
def test_fetch_error_cools_down_and_asks_again(tmp_path, error):
    slept, op = [], replies(error, OK_BODY)
    assert fetch_wikitext("Page T", tmp_path, opener=op, sleep=slept.append) == "hello"
    assert slept == [60, 3.0] and len(op.asked) == 2


def test_an_error_page_that_breaks_off_is_still_an_error_answer(tmp_path):
    error = http_error(503)
    error.read = lambda *a: (_ for _ in ()).throw(http.client.IncompleteRead(b"half"))
    slept, op = [], replies(error, OK_BODY)
    assert fetch_wikitext("Page T", tmp_path, opener=op, sleep=slept.append) == "hello"
    assert slept == [60, 3.0]


def test_fetch_gives_up_after_the_last_round(tmp_path):
    slept, op = [], replies(*(urllib.error.URLError("boom") for _ in range(4)))
    with pytest.raises(WikiError, match="Page T.*no answer"):
        fetch_wikitext("Page T", tmp_path, opener=op, sleep=slept.append)
    assert slept == [60, 120, 300, 3.0]


def test_fetch_blocked_host_is_not_waited_for(tmp_path):
    slept, op = [], replies(http_error(403, b"Approval required for warcraft.wiki.gg"))
    with pytest.raises(HostBlockedError, match="Approval required"):
        fetch_wikitext("Page T", tmp_path, opener=op, sleep=slept.append)
    assert slept == []


def record(tmp_path):
    return FetchRecord(tmp_path / "r.json", now=lambda: "2026-11-22T10:00:00Z")


def test_fetch_asks_again_for_a_new_build_and_only_once(tmp_path):
    op = replies(OK_BODY, OK_BODY.replace(b"hello", b"newer"))
    for build, text in (("1", "hello"), ("1", "hello"), ("2", "newer"), ("2", "newer")):
        assert fetch_wikitext("Page T", tmp_path, opener=op, sleep=lambda s: None,
                              build=build, record=record(tmp_path)) == text
    assert len(op.asked) == 2
    entry = json.loads((tmp_path / "r.json").read_text())["pages"]["wiki:Page T"]
    assert entry["build"] == "2" and entry["failed"] == 0


def test_fetch_keeps_the_older_copy_when_the_wiki_fails(tmp_path, capsys):
    fetch_wikitext("Page T", tmp_path, opener=replies(OK_BODY), sleep=lambda s: None,
                   build="1", record=record(tmp_path))
    op = replies(*(http_error(503) for _ in range(4)))
    assert fetch_wikitext("Page T", tmp_path, opener=op, sleep=lambda s: None,
                          build="2", record=record(tmp_path)) == "hello"
    assert "older copy" in capsys.readouterr().err
    entry = json.loads((tmp_path / "r.json").read_text())["pages"]["wiki:Page T"]
    assert (entry["build"], entry["failed"], entry["lastError"]) == ("1", 1, "HTTP 503")
