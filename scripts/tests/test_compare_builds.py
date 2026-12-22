"""compare_builds: what a new client build changed, per profession, from its own tables."""
import csv

import pytest

import compare_builds as cb


def write(folder, table, rows):
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{table}.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def build(folder, recipes, items):
    """recipes: spell -> (name, output, yield, {item: count}, yellow, gray, acquire)."""
    write(folder, "SpellName", [{"ID": s, "Name_lang": r[0]} for s, r in recipes.items()])
    write(folder, "ItemSparse", [{"ID": i, "Display_lang": n} for i, n in items.items()])
    write(folder, "SpellEffect", [{"SpellID": s, "Effect": "24" if r[1] else "53",
                                   "EffectItemType": r[1] or "0", "EffectBasePointsF": r[2]}
                                  for s, r in recipes.items()])
    write(folder, "SpellReagents", [
        {"SpellID": s, **{f"Reagent_{i}": (list(r[3]) + [0] * 8)[i] for i in range(8)},
         **{f"ReagentCount_{i}": (list(r[3].values()) + [0] * 8)[i] for i in range(8)}}
        for s, r in recipes.items()])
    write(folder, "SkillLineAbility", [
        {"SkillLine": "165", "Spell": s, "TrivialSkillLineRankLow": r[4],
         "TrivialSkillLineRankHigh": r[5], "AcquireMethod": r[6], "MinSkillLineRank": 1}
        for s, r in recipes.items()])


@pytest.fixture
def builds(tmp_path):
    items = {"10": "Boots", "1": "Leather", "2": "Water"}
    old = {"100": ("Boots", "10", 1, {"1": 8, "2": 2}, 40, 70, 0),
           "200": ("Old Belt", None, 0, {"1": 1}, 40, 70, 0)}
    new = {"100": ("Boots", "10", 1, {"1": 3, "2": 2}, 40, 70, 0),
           "300": ("Hoofwarmers", "11", 1, {"1": 4}, 75, 105, 0)}
    build(tmp_path / "1", old, items)
    build(tmp_path / "2", new, {**items, "11": "Hoofwarmers"})
    return cb.load_build(tmp_path / "1"), cb.load_build(tmp_path / "2")


def test_changes_of_one_profession(builds):
    a, b = (x.recipes("165") for x in builds)
    diff = cb.compare(a, b)
    assert (diff.added, diff.removed) == (["300"], ["200"])
    assert diff.changed == {"100": ["1 8 -> 3"]}


def test_report_names_items_and_counts(builds):
    text = cb.render("Leatherworking", "165", *builds, "1", "2")
    assert "# Leatherworking: build 1 to 2" in text
    assert "Recipes in the tables: 2 -> 2" in text
    assert "- 300 Hoofwarmers (yellow 75, gray 105): 4 Leather" in text
    assert "- 200 Old Belt" in text
    assert "- 100 Boots: Leather 8 -> 3" in text


def test_a_changed_threshold_is_reported(builds):
    a, b = (x.recipes("165") for x in builds)
    b["100"] = b["100"]._replace(gray=80, reagents=a["100"].reagents)
    assert cb.compare(a, b).changed == {"100": ["gray 70 -> 80"]}


def test_no_change_says_so(builds):
    text = cb.render("Leatherworking", "165", builds[0], builds[0], "1", "1")
    assert text.count("none") == 3


def test_a_yield_of_zero_in_the_tables_is_one_item(tmp_path):
    for n, amount in (("1", 0), ("2", 1)):
        build(tmp_path / n, {"100": ("Boots", "10", amount, {"1": 1}, 40, 70, 0)}, {"1": "Leather"})
    a, b = (cb.load_build(tmp_path / n).recipes("165") for n in "12")
    assert a["100"].makes == 1 and cb.compare(a, b).changed == {}
