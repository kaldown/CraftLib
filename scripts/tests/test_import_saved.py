"""import_saved: a saved-variables file of the leveling addon becomes in-game captures."""
import json

import pytest

import import_saved
from buckets import get_bucket
from import_probe import ingame_facts

BUILD = "1.60.1.71542"
SAVED = '''LazyProfDB = {
["char"] = {
 ["Someone Realm"] = { ["learnedRecipes"] = { ["tailoring"] = { [3915] = true }, ["riding"] = { [1] = true } } },
 ["Other Realm"] = { ["learnedRecipes"] = { ["tailoring"] = { [2385] = true } } },
},
["global"] = {
 ["profitBooks"] = { ["tailoring"] = { ["build"] = "1.60.1.71542", ["count"] = 3, ["savedAt"] = 1797881603,
  ["recipes"] = {
   [3915] = { ["id"] = 3915, ["name"] = "Linen Cloak", ["output"] = 4343, ["qmin"] = 1, ["qmax"] = 1,
     ["reagents"] = { { ["itemId"] = 2996, ["count"] = 2 } } },
   [2385] = { ["id"] = 2385, ["name"] = "Linen Vest", ["reagents"] = {} },
   [9999] = { ["id"] = 9999, ["name"] = "Unlearned Robe", ["reagents"] = {} },
  } } },
 ["trainers"] = { ["FOREVER"] = { ["tailoring"] = { ["1385"] = { ["name"] = "Brawn", ["seen"] = 1797881603,
     ["teaches"] = { [3915] = true, [9999] = true } } } },
   ["TBC"] = { ["tailoring"] = { ["1"] = { ["name"] = "X", ["teaches"] = { [77] = true } } } } },
 ["trainerFees"] = { ["FOREVER"] = { [3915] = 45 } },
},
}
'''


@pytest.fixture
def run(tmp_path):
    saved = tmp_path / "saved.lua"
    saved.write_text(SAVED)

    def go(text=None, *extra):
        if text is not None:
            saved.write_text(text)
        return import_saved.main(["--bucket", "forever", "--input", str(saved),
                                  "--sources-dir", str(tmp_path / "S"), *extra])
    go.capture = tmp_path / "S" / "Forever" / "ingame" / "Tailoring.json"
    return go


def test_writes_one_capture_per_profession(run):
    assert run() == 0
    cap = json.loads(run.capture.read_text())
    assert cap["build"] == BUILD
    assert cap["recipesCaptured"] == "2026-12-21"
    assert cap["recipes"] == {"2385": {"name": "Linen Vest", "learned": True},
                              "3915": {"name": "Linen Cloak", "learned": True},
                              "9999": {"name": "Unlearned Robe", "learned": False}}
    assert cap["taught"] == {"3915": {"trainers": ["1385 Brawn"], "seenCost": 45},
                             "9999": {"trainers": ["1385 Brawn"]}}
    assert [p.name for p in run.capture.parent.iterdir()] == ["Tailoring.json"]
    # Whose character it was is nobody's business: the file is tracked.
    assert "Someone" not in run.capture.read_text()


def test_facts_reach_the_resolver(run):
    run()
    cap = json.loads(run.capture.read_text())
    seen = ingame_facts(cap, "3915", "Linen Cloak")
    assert (seen.present, seen.learned, seen.taught) == (True, True, True)
    listed = ingame_facts(cap, "9999", "Unlearned Robe")
    assert (listed.present, listed.learned, listed.taught) == (True, False, True)
    assert ingame_facts(cap, "1", "Gone").present is False


def test_an_older_save_adds_what_it_saw_and_keeps_the_newer_list(run):
    run()
    older = SAVED.replace(BUILD, "1.60.1.71139").replace("1797881603", "1795972460") \
        .replace("[9999] = true", "[2385] = true")
    assert run(older) == 0
    cap = json.loads(run.capture.read_text())
    assert cap["build"] == BUILD
    assert len(cap["recipes"]) == 3
    assert sorted(cap["taught"]) == ["2385", "3915", "9999"]


def test_an_older_build_of_the_same_day_does_not_replace_the_list(run):
    run()
    older = SAVED.replace(BUILD, "1.60.1.71139").replace('["count"] = 3', '["count"] = 2') \
        .replace('   [9999] = { ["id"] = 9999, ["name"] = "Unlearned Robe", ["reagents"] = {} },\n', "")
    assert run(older) == 0
    cap = json.loads(run.capture.read_text())
    assert (cap["build"], len(cap["recipes"])) == (BUILD, 3)


def test_a_save_without_a_recipe_list_still_says_what_is_learned(run):
    start = SAVED.index(' ["profitBooks"]')
    end = SAVED.index(' ["trainers"]')
    assert run(SAVED[:start] + SAVED[end:]) == 0
    cap = json.loads(run.capture.read_text())
    # No list: nothing may read as "not in game" because of it.
    assert cap["recipes"] == {} and cap["build"] is None
    assert cap["learned"] == ["2385", "3915"]
    assert ingame_facts(cap, "2385", "Linen Vest").learned is True
    assert ingame_facts(cap, "1", "Gone").present is None


def test_a_cut_list_is_refused(run, capsys):
    assert run(SAVED.replace('["count"] = 3', '["count"] = 4')) == 2
    assert "3 recipes but the client counted 4" in capsys.readouterr().err
    assert json.loads(run.capture.read_text())["recipes"] == {}


def test_not_a_saved_file(run, capsys):
    assert run("X = {") == 2
    assert run("OtherDB = { }") == 2
    assert "no recipe list, learned recipe or trainer" in capsys.readouterr().err


def test_compare_with_the_tables():
    book = {"5": {"output": 10, "qmin": 1, "qmax": 1, "reagents": [{"itemId": 1, "count": 3}]},
            "6": {"reagents": []}}
    tables = {"5": ({1: 8}, 10, 1), "7": ({}, None, 1)}
    got = import_saved.compare_tables(book, tables)
    assert got == {"same": 0, "differ": ["5"], "onlyInGame": ["6"], "onlyInTables": ["7"]}
