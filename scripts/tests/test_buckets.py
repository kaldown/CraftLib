import argparse
import dataclasses
import re
import subprocess
import sys
from pathlib import Path

import pytest

from buckets import (BUCKETS, RegistryError, UnknownBucketError, UnknownProfessionError,
                     _validate_registry, add_bucket_argument, bucket_for_folder, get_bucket)

REPO = Path(__file__).resolve().parents[2]


def test_registry_keys_and_order():
    assert list(BUCKETS) == ["vanilla", "tbc", "wotlk", "sod", "forever"]


def test_registry_values():
    v, t, w, s = (get_bucket(k) for k in ("vanilla", "tbc", "wotlk", "sod"))
    assert [(b.profile, b.folder) for b in (v, t, w, s)] == [
        ("VANILLA", "Vanilla"), ("TBC", "TBC"), ("WOTLK", "WotLK"), ("SOD", "SoD")]
    assert [(b.product, b.build) for b in (v, t, w, s)] == [
        ("wow_classic_era", "1.15.8.67156"), ("wow_anniversary", "2.5.5.65895"),
        ("wow_classic", "3.4.5.63697"), ("wow_classic_era", "1.15.8.67156")]
    assert len(v.professions) == 9 and len(t.professions) == 10 and len(w.professions) == 11
    assert s.professions == v.professions and "Mining" in s.professions
    assert "Jewelcrafting" in t.professions and "Inscription" in w.professions
    assert v.milestones == (75, 150, 225, 300) == s.milestones
    assert t.milestones == (75, 150, 225, 300, 375)
    assert w.milestones[-1] == 450
    assert [b.fixed_expansion for b in (v, t, w, s)] == [None, None, None, "SOD"]
    assert [(b.enrich, b.wowhead_subdomain) for b in (v, t, w, s)] == [
        ("wowhead-listview", "classic"), ("wowhead-per-spell", "tbc"),
        ("wowhead-listview", "wotlk"), ("wowhead-listview", "classic")]
    assert [b.exclude_seasonal for b in (v, t, w, s)] == [True, False, False, False]
    assert [b.vendor_scope for b in (v, t, w, s)] == ["SOD", "DEFAULT", "DEFAULT", "SOD"]
    assert [b.reconcile_parent for b in (v, t, w, s)] == [None, None, None, "tbc"]
    assert [b.keep_trainer_file for b in (v, t, w, s)] == [None, None, None, "sod_keep_trainer.json"]
    assert [b.verify_trainers for b in (v, t, w, s)] == [False, False, False, True]
    assert [b.audit_hard for b in (v, t, w, s)] == [False, False, False, True]
    assert [b.removed_recipes for b in (v, t, w, s)] == [
        "removed_recipes.json", "removed_recipes.json", "removed_recipes.json", None]
    assert [b.canary_floor_reagents for b in (v, t, w, s)] == [0.95] * 4
    assert [b.canary_floor_teaching for b in (v, t, w, s)] == [0.03, 0.50, 0.45, 0.03]
    assert len(v.column_overrides) == 0


def test_get_bucket_unknown_raises_listing_known():
    with pytest.raises(UnknownBucketError, match="vanilla, tbc, wotlk, sod, forever"):
        get_bucket("nope")


def test_bucket_for_folder():
    assert bucket_for_folder("SoD").key == "sod"
    with pytest.raises(UnknownBucketError):
        bucket_for_folder("Cata")


def test_profession_spellings():
    for x in ("FirstAid", "firstaid", "First Aid", "firstAid"):
        assert get_bucket("tbc").profession(x).folder == "FirstAid"
    with pytest.raises(UnknownProfessionError, match="vanilla"):
        get_bucket("vanilla").profession("Jewelcrafting")


def test_add_bucket_argument_rejects_unknown_and_missing():
    p = argparse.ArgumentParser()
    add_bucket_argument(p)
    assert p.parse_args(["--bucket", "sod"]).bucket == "sod"
    for argv in (["--bucket", "nope"], []):
        with pytest.raises(SystemExit):
            p.parse_args(argv)


@pytest.mark.parametrize("change", [
    {"enrich": "wiki"},  # tbc has no wiki_pages
    {"review_policy": "maybe"},
    {"item_effect_join": "other"},
    {"cross_orange_buckets": ("nope",)},
    {"cross_orange_buckets": ("tbc",)},                 # itself
    {"cross_orange_buckets": "vanilla"},                # a str, not a tuple of names
    {"cross_source_bucket": "nope"},
    {"cross_source_bucket": "tbc"},                     # itself
    {"held_back": ("Jewelcrafting", "Fishing")},
    {"coverage_floor": 0.9},
    {"coverage_max_gap": 10},
    {"coverage_floor": 0.9, "coverage_max_gap": 10, "held_back": ("Inscription",)},
    {"coverage_floor": 1.5, "coverage_max_gap": 10},
    {"coverage_floor": 0.0, "coverage_max_gap": 10},
    {"professions": ("Fishing",)},
    {"reconcile_parent": "tbc"},
    {"milestones": (75, 75)},
    {"canary_floor_teaching": 0.0},
])
def test_registry_validation_rejects_bad_entries(change):
    bad = dataclasses.replace(get_bucket("tbc"), **change)
    with pytest.raises(RegistryError):
        _validate_registry({"tbc": bad})


def test_cli_keys():
    r = subprocess.run([sys.executable, "scripts/buckets.py", "keys"], cwd=REPO,
                       capture_output=True, text=True)
    assert r.stdout == "vanilla tbc wotlk sod forever\n"


def test_forever_entry_values():
    f = get_bucket("forever")
    assert (f.key, f.profile, f.folder, f.product) == (
        "forever", "FOREVER", "Forever", "wowf")
    # Not the number: the pin moves with every game build and lives in the registry only.
    assert re.fullmatch(r"1\.60\.\d+\.\d+", f.build)
    assert f.professions == get_bucket("vanilla").professions
    assert f.milestones == (75, 150, 225, 300)
    assert (f.fixed_expansion, f.enrich, f.wowhead_subdomain) == ("FOREVER", "wiki", "forever")
    assert not f.exclude_seasonal and f.vendor_scope == "FOREVER"
    assert f.reconcile_parent is None and f.keep_trainer_file is None
    assert not f.verify_trainers and not f.audit_hard and f.removed_recipes is None
    assert (f.canary_floor_reagents, f.canary_floor_teaching) == (0.95, 0.60)
    assert dict(f.column_overrides) == {
        "ItemEffect": ("ID", "SpellID", "CoolDownMSec", "CategoryCoolDownMSec"),
        "ItemSparse": ("ID", "Display_lang", "BuyPrice", "SellPrice", "MinFactionID",
                       "MinReputation", "VendorStackCount", "RequiredSkillRank",
                       "RequiredSkill", "RequiredAbility"),
        "SkillLineAbility": ("SkillLine", "Spell", "TrivialSkillLineRankLow",
                             "TrivialSkillLineRankHigh", "AcquireMethod",
                             "MinSkillLineRank", "TradeSkillCategoryID")}
    assert (f.item_effect_join, f.has_tools) == ("xitem", True)
    # MANUAL: a hand-aligned value, listed in REVIEW.md like the others.
    assert f.difficulty_certainties == ("INGAME", "DB2", "GUIDE", "CROSS", "WIKI", "MANUAL")
    assert f.source_certainties == ("INGAME", "DB2", "GUIDE", "WIKI", "CROSS", "MANUAL")
    assert all(b.source_certainties == () for k, b in BUCKETS.items() if k != "forever")
    assert f.acquire_method and f.gap_skill_up_only
    assert f.specialization_facts == "Forever/specialization_facts.json"
    assert f.leftover_categories == ("SEASON OF DISCOVERY",)
    assert len(f.wowhead_guides) == 13
    assert all(g.startswith("guide/") for g in f.wowhead_guides)
    assert (f.review_policy, f.allow_unknown_source, f.strict_difficulty) == ("exclude", True, True)
    assert not f.milestones_verified
    # Floor 0.75 (first set at 0.90), the gap check unchanged.
    assert (f.coverage_floor, f.coverage_max_gap) == (0.75, 10)
    assert f.cross_orange_buckets == ("vanilla", "sod")
    # Engineering and Mining were held back until 2026-11-22; both pass the gate now.
    assert f.held_back == ()
    assert f.cross_source_bucket == "sod"           # SoD's verified trainer sources
    assert f.allow_currency_cost and f.reject_zero_cost
    assert f.vendor_explicit_scope and f.shipped
    assert dict(f.wiki_pages) == {
        "FirstAid": "Forever first aid recipes",
        "Blacksmithing": "Forever blacksmithing plans",
        "Leatherworking": "Forever leatherworking patterns",
        "Alchemy": "Forever alchemy recipes",
        "Cooking": "Forever cooking recipes",
        "Mining": "Forever mining techniques",
        "Tailoring": "Forever tailoring patterns",
        "Engineering": "Forever engineering schematics",
        "Enchanting": "Forever enchanting formulas"}
    assert f.profession("first aid").skill_line == 129


def test_existing_buckets_keep_defaults():
    for k in ("vanilla", "tbc", "wotlk", "sod"):
        b = get_bucket(k)
        assert b.item_effect_join == "parent" and b.review_policy == "raise"
        assert not b.allow_unknown_source and b.shipped
        assert not b.has_tools and b.held_back == () and not b.wiki_pages
        assert b.cross_orange_buckets == () and b.cross_source_bucket is None
        assert not b.allow_currency_cost and not b.reject_zero_cost
        assert not b.acquire_method and not b.gap_skill_up_only
        assert b.leftover_categories == () and b.wowhead_guides == ()
        assert "SkillLineAbility" not in b.column_overrides


@pytest.mark.parametrize("field, value, match", [
    ("leftover_categories", "SEASON OF DISCOVERY", "leftover_categories must be a tuple"),
    ("leftover_categories", ("A", "A"), "lists an entry twice"),
    ("wowhead_guides", ("https://www.wowhead.com/forever/guide/x",), "must be a path"),
    ("wowhead_guides", ("/guide/x",), "must be a path"),
    ("wowhead_guides", ("guide/x", ""), "tuple of non-empty strings"),
])
def test_registry_rejects_malformed_evidence_fields(field, value, match):
    bad = dataclasses.replace(get_bucket("forever"), **{field: value})
    with pytest.raises(RegistryError, match=match):
        _validate_registry({"forever": bad, "vanilla": get_bucket("vanilla"),
                            "sod": get_bucket("sod")})


def test_registry_rejects_wiki_pages_for_professions_outside_the_bucket():
    # A page for a profession the bucket does not have is never fetched: a typo or a stale entry.
    forever = get_bucket("forever")
    bad = dataclasses.replace(forever, wiki_pages={**forever.wiki_pages,
                                                   "Jewelcrafting": "Forever jewelcrafting"})
    with pytest.raises(RegistryError, match="Jewelcrafting"):
        _validate_registry({"forever": bad, "vanilla": get_bucket("vanilla")})
