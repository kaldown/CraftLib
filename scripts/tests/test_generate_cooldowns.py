"""generate_cooldowns.py: which recipes and materials count as long cooldowns."""
import csv
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import db2
import generate_cooldowns as gc
from buckets import BUCKETS, get_bucket

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / "vendor" / "db2-parser" / "artifacts"
REVIEWED = ROOT / "Data" / "Sources" / "cooldown_items.json"
SHIPPED = [b for b in BUCKETS.values() if b.shipped]


def _cd(spell, recovery=0, category=0):
    return {"SpellID": str(spell), "RecoveryTime": str(recovery),
            "CategoryRecoveryTime": str(category)}


def _effect(spell, cooldown=-1, category=-1):
    return {"SpellID": str(spell), "CoolDownMSec": str(cooldown),
            "CategoryCoolDownMSec": str(category)}


def _entry(**kw):
    return {"name": "Fixture", "reason": "test", **kw}


def test_larger_of_the_two_recovery_times_wins():
    recipes, _ = gc.compute_cooldowns(
        {1, 2}, [_cd(1, 7200000, 3600000), _cd(2, 3600000, 7200000)], [], {})
    assert recipes == {1: 7200, 2: 7200}


def test_long_starts_at_one_hour():
    recipes, _ = gc.compute_cooldowns(
        {1, 2, 3}, [_cd(1, 600000), _cd(2, 3600000), _cd(3, 3599999)], [], {})
    assert recipes == {2: 3600}


def test_a_cell_that_is_no_number_is_bad_input():
    with pytest.raises(gc.CooldownError, match="not a number"):
        gc.compute_cooldowns({1}, [_cd(1, "soon")], [], {})


def test_spell_that_is_not_shipped_is_left_out():
    recipes, _ = gc.compute_cooldowns({1}, [_cd(1, 3600000), _cd(9, 3600000)], [], {})
    assert recipes == {1: 3600}


def test_item_takes_the_larger_of_spell_and_item_effect():
    reviewed = {"100": _entry(spell=1), "101": _entry(spell=2), "102": _entry(spell=3)}
    recipes, items = gc.compute_cooldowns(
        set(),
        [_cd(1, 7200000), _cd(2, 3600000)],
        [_effect(1, 3600000), _effect(2, -1, 7200000), _effect(3, 10800000), _effect(3)],
        reviewed)
    # The maker need not be a shipped recipe (the Salt Shaker's spell is not one).
    assert recipes == {}
    assert items == {100: {"seconds": 7200}, 101: {"seconds": 7200}, 102: {"seconds": 10800}}


def test_item_without_a_long_cooldown_is_left_out():
    _, items = gc.compute_cooldowns(
        set(), [_cd(1, 600000)], [_effect(1)], {"100": _entry(spell=1), "101": _entry(spell=2)})
    assert items == {}


def test_via_takes_the_other_items_seconds_and_goes_with_it():
    # Listed before the item it needs: the order in the file must not matter.
    reviewed = {"100": _entry(via=101), "101": _entry(spell=1)}
    _, items = gc.compute_cooldowns(set(), [_cd(1, 7200000)], [], reviewed)
    assert items == {100: {"seconds": 7200, "via": 101}, 101: {"seconds": 7200}}
    _, items = gc.compute_cooldowns(set(), [], [], reviewed)
    assert items == {}


def test_via_with_a_count_waits_once_for_each():
    reviewed = {"100": _entry(via=101, count=3), "101": _entry(spell=1)}
    _, items = gc.compute_cooldowns(set(), [_cd(1, 7200000)], [], reviewed)
    assert items[100] == {"seconds": 21600, "via": 101}


@pytest.mark.parametrize("reviewed", [
    {"100": _entry(spell=1, count=2)},                    # a count without 'via'
    {"100": _entry(via=101, count=0), "101": _entry(spell=1)},
    {"100": _entry()},                                    # neither
    {"100": _entry(spell=1, via=101), "101": _entry(spell=1)},  # both
    {"100": _entry(via=999)},                             # not listed
    {"100": _entry(via=101), "101": _entry(via=100)},     # no maker at the end
])
def test_bad_entry_raises_and_names_the_item(reviewed):
    with pytest.raises(gc.CooldownError, match="100"):
        gc.compute_cooldowns(set(), [], [], reviewed)


def test_reviewed_list_is_well_shaped():
    reviewed = gc.load_reviewed(REVIEWED)
    assert {k: v.get("spell") or v.get("via") for k, v in reviewed.items()} == {
        "14342": 18560, "12360": 17187, "251290": 1317279, "15409": 19566, "15407": 15409,
        "16006": 12360, "16206": 12360, "260823": 251290,
        "21845": 26751, "24271": 31373, "24272": 36686, "23571": 29688, "25867": 32765, "25868": 32766}


@pytest.mark.parametrize("bucket", SHIPPED, ids=lambda b: b.key)
def test_via_and_count_are_what_the_shipped_recipe_takes(bucket):
    """An item made from a listed one: every shipped recipe for it takes `count` of it."""
    lua = "".join(p.read_text(encoding="utf-8") for p in gc.recipe_files(bucket, gc.SHIPPED_DIR))
    for item, entry in gc.load_reviewed(REVIEWED).items():
        if "via" not in entry:
            continue
        for block in re.findall(r"^    \{\n(.*?)^    \},?$", lua, re.M | re.S):
            if re.search(rf"^ {{8}}itemId = {item},$", block, re.M):
                row = next(r for r in block.splitlines() if f"itemId = {entry['via']}," in r)
                assert f"count = {entry.get('count', 1)}" in row, (item, row)


def test_reviewed_list_gives_reasons():
    reviewed = gc.load_reviewed(REVIEWED)
    for item, entry in reviewed.items():
        assert entry["name"] and entry["reason"], item


# --- the command -------------------------------------------------------------

def _recipes_lua(folder, prof, *recipes):
    path = folder / prof / "Recipes.lua"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("local recipes = {\n" + "".join(
        f'    {{\n        id = {i},\n        name = "{n}",\n        source = {{\n'
        f"            id = 77,\n        }},\n    }},\n" for i, n in recipes) + "}\n")


def _setup(tmp_path):
    build = tmp_path / "art" / "9.9.9.99999"
    build.mkdir(parents=True)
    bucket = get_bucket("sod")
    for table, rows in (("SpellCooldowns", [_cd(2, 3600000), _cd(3, 0, 5400000)]),
                        ("ItemEffect", [_effect(4, 7200000)])):
        cols = db2.required_columns(bucket, table)
        with open(build / f"{table}.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, restval="0")
            w.writeheader()
            w.writerows(rows)
    src, out, shipped = tmp_path / "src", tmp_path / "out", tmp_path / "shipped"
    src.mkdir()
    (src / "cooldown_items.json").write_text(json.dumps({"cooldownItems": {
        "50": _entry(spell=4), "51": _entry(via=50)}}))
    for prof in bucket.professions:
        _recipes_lua(shipped / "SoD", prof, (1, "Plain"))
    _recipes_lua(shipped / "SoD", "Alchemy", (2, "Shipped Transmute"))
    return build, src, out, shipped


def _main(monkeypatch, tmp_path, src, out, shipped):
    monkeypatch.setattr(gc, "SHIPPED_DIR", shipped)
    return gc.main(["--bucket", "sod", "--version", "9.9.9.99999",
                    "--data-dir", str(tmp_path / "art"), "--sources-dir", str(src),
                    "--output-dir", str(out)])


def test_main_writes_the_bucket_file(monkeypatch, tmp_path):
    _build, src, out, shipped = _setup(tmp_path)
    assert _main(monkeypatch, tmp_path, src, out, shipped) == 0
    text = (out / "SoD" / "Cooldowns.lua").read_text()
    assert 'profile = "SOD",' in text
    assert "[2] = 3600,  -- Shipped Transmute (1 h)" in text
    assert "[3]" not in text and "[77]" not in text
    assert "[50] = { seconds = 7200 },  -- Fixture (2 h)" in text
    assert "[51] = { seconds = 7200, via = 50 },  -- Fixture (2 h)" in text


def test_freshly_generated_recipes_win_over_the_shipped_ones(monkeypatch, tmp_path):
    _build, src, out, shipped = _setup(tmp_path)
    _recipes_lua(out / "SoD", "Alchemy", (3, "New Transmute"))
    assert _main(monkeypatch, tmp_path, src, out, shipped) == 0
    text = (out / "SoD" / "Cooldowns.lua").read_text()
    assert "[3] = 5400,  -- New Transmute (1.5 h)" in text and "[2]" not in text


def test_missing_table_exits_2_and_writes_nothing(monkeypatch, tmp_path, capsys):
    build, src, out, shipped = _setup(tmp_path)
    (build / "SpellCooldowns.csv").unlink()
    assert _main(monkeypatch, tmp_path, src, out, shipped) == 2
    assert "SpellCooldowns" in capsys.readouterr().err
    assert not (out / "SoD" / "Cooldowns.lua").exists()


# --- the shipped files -------------------------------------------------------

_COUNT_LUA = """
_G.CreateFrame = function() return setmetatable({}, { __index = function() return function() end end }) end
_G.C_AddOns = nil
_G.GetBuildInfo = function() return "x", "0", "d", 11508 end
local lib = {}
assert(loadfile("Core/Constants.lua"))("CraftLib", lib)
assert(loadfile("Core/Init.lua"))("CraftLib", lib)
lib.activeProfile = arg[1]
for i = 2, #arg do assert(loadfile(arg[i]))("CraftLib", lib) end
for _, prof in pairs(lib:GetProfessions()) do
    for _, recipe in ipairs(prof.recipes) do io.write(recipe.id, "\\n") end
end
"""


@pytest.mark.skipif(shutil.which("lua5.1") is None, reason="lua5.1 not installed")
@pytest.mark.parametrize("bucket", SHIPPED, ids=lambda b: b.key)
def test_recipe_ids_read_as_text_equal_what_lua_loads(tmp_path, bucket):
    script = tmp_path / "ids.lua"
    script.write_text(_COUNT_LUA)
    files = [str(p) for p in gc.recipe_files(bucket, ROOT / "Data")]
    r = subprocess.run(["lua5.1", str(script), bucket.profile, *files],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    loaded = {int(line) for line in r.stdout.split()}
    assert set(gc.shipped_recipes(bucket, ROOT / "Data")) == loaded
    if bucket.key == "forever":
        assert len(loaded) >= 1961


@pytest.mark.parametrize("bucket", SHIPPED, ids=lambda b: b.key)
def test_shipped_cooldowns_name_shipped_recipes_only(bucket):
    text = (ROOT / "Data" / bucket.folder / "Cooldowns.lua").read_text(encoding="utf-8")
    listed = re.findall(r"^\s+\[(\d+)\] = (\d+),", text, re.M)
    assert listed
    assert {int(s) for s, _ in listed} <= set(gc.shipped_recipes(bucket, ROOT / "Data"))
    assert all(int(seconds) >= 3600 for _, seconds in listed)


@pytest.mark.parametrize("bucket", SHIPPED, ids=lambda b: b.key)
def test_shipped_cooldowns_are_what_the_pinned_build_gives(tmp_path, bucket):
    if not (ARTIFACTS / bucket.build / "SpellCooldowns.csv").is_file():
        pytest.skip(f"build {bucket.build} not cached")
    assert gc.main(["--bucket", bucket.key, "--output-dir", str(tmp_path)]) == 0
    assert ((tmp_path / bucket.folder / "Cooldowns.lua").read_bytes()
            == (ROOT / "Data" / bucket.folder / "Cooldowns.lua").read_bytes())
