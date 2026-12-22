#!/usr/bin/env python3
"""Resolve the source and learn skill of every recipe of one wiki-enriched profession.

The enrich step of a bucket whose registry entry says enrich="wiki" (Forever). Per recipe
it gathers the facts and lets forever_resolve decide its learn skill and source:
  * DB2, the bucket's build: yellow/gray of the profession's SkillLineAbility row, the
    created item, the chosen teaching item (db2.choose_teaching_item, so scroll copies and
    placeholders never count) and that item's RequiredSkillRank, BuyPrice and faction;
  * the profession's Warcraft Wiki table, cached in <sources>/<Folder>/.wiki_cache/;
  * <sources>/<Folder>/wiki_aliases.json (optional): spell id -> the wiki row to use;
  * <sources>/<Folder>/guide_facts.json (optional): the Wowhead guide tables' facts per
    spell and per recipe item, written by fetch_wowhead_guides.py;
  * <sources>/<Folder>/ingame/<Prof>.json (optional): the owner's in-game capture;
  * <sources>/<cross bucket folder>/<Prof>.json for every registry cross bucket: each
    cross_orange_buckets entry lends its Wowhead orange, and the cross_source_bucket its
    verified TRAINER source, only when its yellow AND gray equal this build's (the
    resolver relies on these checks).

Writes back into <sources>/<Folder>/<Prof>.json, atomically:
  resolved -> "source" and "difficulty" from the resolver;
  review   -> source {"type": "UNRESOLVED", "certainty": "REVIEW", "needsReview": true,
              "reviewReason": <reason>} (+ "itemId" of the teaching item), no "difficulty";
  MANUAL   -> a MANUAL source: the recipe is untouched (hand-verified state wins over any
              automatic value); a MANUAL difficulty alone: kept as is, only the source is
              resolved (or becomes a review, the difficulty still kept).
Resolver notes go to "forever": {"notes": [...]} and are rewritten on every run; the
generator lists them in the bucket's review files (REVIEW.md). No PENDING
source survives this step, so the assert-no-pending gate after it passes by construction.

Usage:
    python scripts/fetch_wiki_sources.py --bucket forever --profession Tailoring [--offline]

Exit codes follow pipeline.py: 0 ok; 1 usage/config (the bucket is not wiki-enriched, an
unknown profession, a missing DB2 build directory, sources extracted from another build);
2 input data (a missing or malformed sources, alias, capture or cross-bucket file, a failed
wiki fetch or --offline without a cached page, a DB2 column-contract or canary failure).
"""
import argparse
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import extract_db2_sources as extract
from buckets import ENRICH_SCRIPTS, UnknownProfessionError, add_bucket_argument, get_bucket
from db2 import CanaryError, ColumnContractError
from forever_resolve import (CrossTrainer, RecipeFacts, Resolution, assign_owners,
                             build_claims, db2_absence, drop_shared_taught,
                             earliest_learn_skill, match_wiki,
                             release_trainer_entries, resolve, trainer_ambiguities)
from import_probe import ingame_facts
import wowhead_guide
from pipeline_io import atomic_write_json, load_json
from polite import RECORD_NAME, FetchRecord, HostBlockedError
# The summary groups reviews exactly as REVIEW.md does, so the two counts agree.
from review_report import reason_group as review_group
from wiki import WikiError, fetch_wikitext, index_rows, normalize, parse_rows

REPO_ROOT = Path(__file__).resolve().parent.parent

# Summary order of orangeFrom: the orange precedence, strongest first.
_ORANGE_ORDER = ("INGAME", "AUTO", "ITEM", "GUIDE", "CROSS", "WIKI", "MANUAL")


# --- optional and cross-bucket inputs -----------------------------------------------

def load_aliases(path: Path) -> dict:
    """spell id -> {"key": str, "skill": int, ...}; {} when the file does not exist.

    Shape: {"_doc": str, "aliases": {spellId: {"key": str, "skill": int}}}; extra keys
    (a per-alias "_doc" reason) are allowed.
    """
    if not path.exists():
        return {}
    data = load_json(path)
    aliases = data.get("aliases") if isinstance(data, dict) else None
    if not isinstance(aliases, dict):
        raise ValueError(f"{path}: expected an object with an 'aliases' object")
    named: dict[tuple, str] = {}
    for sid, alias in aliases.items():
        # WHY strict: match_wiki reads both fields unchecked, and a JSON true is an int in
        # Python, so it would silently read as skill 1.
        ok = (isinstance(alias, dict) and isinstance(alias.get("key"), str)
              and alias["key"].strip() and type(alias.get("skill")) is int)
        if not ok:
            raise ValueError(f"{path}: alias for spell {sid} needs a 'key' string and a "
                             f"'skill' integer")
        # One row, one owner: two aliases naming the same row would ship it twice.
        target = (normalize(alias["key"]), alias["skill"])
        if target in named:
            raise ValueError(f"{path}: aliases of spells {named[target]} and {sid} both name "
                             f"'{target[0]}' with skill {target[1]}")
        named[target] = sid
    return aliases


def load_capture(path: Path, version: str) -> "dict | None":
    """The profession's in-game capture (import_probe.py), or None when there is none."""
    if not path.exists():
        return None
    cap = load_json(path)
    ok = (isinstance(cap, dict) and isinstance(cap.get("recipes") or {}, dict)
          and isinstance(cap.get("trainer") or {}, dict)
          and all(isinstance(e, dict) and type(e.get("skill")) is int
                  for e in (cap.get("trainer") or {}).values()))
    if not ok:
        raise ValueError(f"{path}: not an in-game capture (expected 'recipes' and 'trainer' "
                         f"objects as import_probe.py writes them)")
    build = cap.get("build")
    if build and build != version:
        # Not fatal: the owner's capture may predate a client patch, and a recipe absent
        # from it is still excluded as not in game, unless a later build added it
        # (ingame_facts); the warning says why a recipe may be "not in game" unexpectedly.
        print(f"WARNING: {path} was captured on build {build}, not {version}", file=sys.stderr)
    return cap


def cross_bucket_keys(bucket) -> "tuple[str, ...]":
    """Every bucket the enrich step reads a twin file from, each once, orange ones first."""
    keys = list(bucket.cross_orange_buckets)
    if bucket.cross_source_bucket is not None and bucket.cross_source_bucket not in keys:
        keys.append(bucket.cross_source_bucket)
    return tuple(keys)


def load_crosses(sources_dir: Path, bucket, profession) -> "dict[str, dict]":
    """cross bucket key -> load_cross of it, for every cross_bucket_keys entry."""
    return {k: load_cross(sources_dir, k, profession) for k in cross_bucket_keys(bucket)}


def load_cross(sources_dir: Path, cross_key: str, profession) -> dict:
    """spell id -> recipe of one cross bucket's twin file; {} when there is no twin."""
    cross = get_bucket(cross_key)
    if profession.folder not in cross.professions:
        return {}  # the cross bucket never had this profession: nothing to borrow
    path = Path(sources_dir) / cross.folder / f"{profession.folder}.json"
    if not path.is_file():
        # WHY fail, not skip: every CROSS orange would silently fall to the weaker wiki
        # skill, and every recipe typed by the cross bucket's trainer source would become
        # a review.
        raise FileNotFoundError(f"cross bucket '{cross.key}' sources not found: {path}")
    data = load_json(path)
    recipes = data.get("recipes") if isinstance(data, dict) else None
    if not isinstance(recipes, dict):
        raise ValueError(f"{path}: expected an object with a 'recipes' object")
    return recipes


def cross_orange(cross_recipe: "dict | None", yellow: int, gray: int) -> "int | None":
    """The cross bucket's orange for the same spell, or None when it may not be borrowed.

    Only a Wowhead-verified orange, and only when this build's yellow AND gray
    equal the cross bucket's, i.e. the recipe is unchanged. forever_resolve.resolve does
    not repeat this check; it trusts the caller.
    """
    difficulty = (cross_recipe or {}).get("difficulty") or {}
    if difficulty.get("certainty") != "WOWHEAD":
        return None
    if difficulty.get("yellow") != yellow or difficulty.get("gray") != gray:
        return None
    orange = difficulty.get("orange")
    # 0 (ADR-005 "learned at 0") and values above yellow are passed on: the resolver
    # rejects those itself, says so in a note and tries the next bucket.
    return orange if type(orange) is int else None


# Certainties that make a cross bucket's TRAINER source trustworthy. WOWHEAD and
# hand-verified MANUAL; DB2 is extract's guess and CROSS is itself borrowed, so neither
# is independent evidence.
_CROSS_TRAINER_CERTAINTIES = ("WOWHEAD", "MANUAL")


def cross_trainer(cross_recipe: "dict | None", yellow: int, gray: int) -> "str | None":
    """The certainty of the cross bucket's trainer source, or None when it may not be used.

    Only an unflagged TRAINER source with certainty WOWHEAD or MANUAL, and only when this
    build's yellow AND gray equal the cross bucket's, i.e. the recipe is unchanged. The
    difficulty's own certainty does not matter: yellow and gray come from DB2 in every
    bucket. forever_resolve.resolve trusts the caller on this.
    """
    recipe = cross_recipe or {}
    source = recipe.get("source") or {}
    if (source.get("type") != "TRAINER"
            or source.get("certainty") not in _CROSS_TRAINER_CERTAINTIES):
        return None
    if source.get("needsReview") or source.get("reviewReason"):
        # The SoD verifier keeps TRAINER and flags it when Wowhead shows no acquisition at
        # all (verify_trainer_sources.classify): 368 of the 788 SoD TRAINER/WOWHEAD records,
        # none with a training cost. That is a default, not evidence; the 420 unflagged
        # ones (each with its trainingCost) are the verified trainers.
        return None
    difficulty = recipe.get("difficulty") or {}
    if difficulty.get("gray") != gray:
        return None
    if difficulty.get("yellow") != yellow:
        # Wowhead prints yellow as 0 for a recipe learned at or above its yellow (see
        # cross_learned): the recipe is still the unchanged one when that bucket teaches
        # it at or above this build's yellow. Any other yellow means a reworked recipe.
        learned = (recipe.get("wowhead") or {}).get("learnedAt")
        if difficulty.get("yellow") != 0 or type(learned) is not int or learned < yellow:
            return None
    return source["certainty"]


def cross_learned(cross_recipe: "dict | None", yellow: int, gray: int) -> "int | None":
    """The skill the cross bucket's Wowhead record says the unchanged recipe is learned at,
    when that is above this build's yellow and below its gray; else None.

    WHY a second rule next to cross_orange: Wowhead prints orange and yellow as 0 for a
    recipe learned at or above its yellow (Smelt Tin: learned at 65, colours 0/0/65/75,
    while DB2 has yellow 50, gray 75), so cross_orange never matches it. "Unchanged" here
    means the cross gray equals this build's and the cross yellow is that 0 or this build's.
    The resolver uses such a skill only when a second source gives the same number.
    """
    recipe = cross_recipe or {}
    difficulty = recipe.get("difficulty") or {}
    if difficulty.get("certainty") != "WOWHEAD" or difficulty.get("gray") != gray:
        return None
    if difficulty.get("yellow") not in (0, yellow):
        return None
    learned = (recipe.get("wowhead") or {}).get("learnedAt")
    return learned if type(learned) is int and yellow < learned < gray else None


def cross_learn_hints(bucket, crosses: "dict[str, dict]", facts: RecipeFacts) -> "list[int]":
    """Every learn skill the cross buckets mention for the same recipe: their orange and
    their Wowhead learnedAt, whenever their gray equals this build's.

    Hints for the coverage gate only (forever_resolve.earliest_learn_skill), so the guard
    is the weak one: the same gray says it is the same recipe, not that its learn skill is
    verified for this client.
    """
    hints = []
    for key in bucket.cross_orange_buckets:
        recipe = crosses[key].get(facts.spell_id) or {}
        difficulty = recipe.get("difficulty") or {}
        if difficulty.get("gray") != facts.gray:
            continue
        hints += [v for v in (difficulty.get("orange"),
                              (recipe.get("wowhead") or {}).get("learnedAt"))
                  if type(v) is int]
    return hints


def cross_evidence(bucket, crosses: "dict[str, dict]", facts: RecipeFacts
                   ) -> "tuple[list[tuple[str, int]], CrossTrainer | None, list[tuple[str, int]]]":
    """The resolver's cross inputs for one recipe: guarded oranges in registry order, the
    cross bucket's trainer evidence, and the skills learned above yellow (cross_learned).
    Named by bucket folder, as the resolver's notes show them."""
    sid = facts.spell_id
    oranges, learned = [], []
    for key in bucket.cross_orange_buckets:
        orange = cross_orange(crosses[key].get(sid), facts.yellow, facts.gray)
        if orange is not None:
            oranges.append((get_bucket(key).folder, orange))
        skill = cross_learned(crosses[key].get(sid), facts.yellow, facts.gray)
        if skill is not None:
            learned.append((get_bucket(key).folder, skill))
    trainer = None
    if bucket.cross_source_bucket is not None:
        key = bucket.cross_source_bucket
        certainty = cross_trainer(crosses[key].get(sid), facts.yellow, facts.gray)
        if certainty is not None:
            trainer = CrossTrainer(get_bucket(key).folder, certainty)
    return oranges, trainer, learned


# --- DB2 facts ----------------------------------------------------------------------

def skill_ranks(indexes: dict, profession, spells) -> "dict[str, tuple[int, int]]":
    """spell id -> (yellow, gray) from the profession's SkillLineAbility rows, for spells."""
    out: dict[str, tuple[int, int]] = {}
    for row in indexes["skill_line_abilities"]:
        spell = row["Spell"]
        if row["SkillLine"] != str(profession.skill_line) or spell not in spells:
            continue
        try:
            ranks = (int(row["TrivialSkillLineRankLow"]), int(row["TrivialSkillLineRankHigh"]))
        except ValueError:
            raise ValueError(f"spell {spell}: {profession.name} SkillLineAbility row has no "
                             f"numeric yellow/gray") from None
        prev = out.setdefault(spell, ranks)
        if prev != ranks:
            # Measured none on 1.60.1.71037 (2 duplicate rows, equal ranks); two different
            # thresholds for one recipe cannot both be true, so neither is picked.
            raise ValueError(f"spell {spell}: {profession.name} SkillLineAbility rows disagree "
                             f"on yellow/gray: {prev} vs {ranks}")
    return out


def ability_facts(indexes: dict, bucket, profession,
                  spells) -> "dict[str, tuple[int, int, str | None]]":
    """spell id -> (AcquireMethod, MinSkillLineRank, leftover category name or None) from
    the profession's SkillLineAbility rows, for spells.

    {} for a bucket that reads neither (acquire_method, leftover_categories): its rows may
    not have the columns. The category name is the registry leftover category the row's
    TradeSkillCategoryID names, None for any other category.
    """
    if not bucket.acquire_method and not bucket.leftover_categories:
        return {}
    leftovers = indexes.get("leftover_categories") or {}
    out: dict[str, tuple[int, int, str | None]] = {}
    for row in indexes["skill_line_abilities"]:
        spell = row["Spell"]
        if row["SkillLine"] != str(profession.skill_line) or spell not in spells:
            continue
        try:
            method = int(row["AcquireMethod"]) if bucket.acquire_method else 0
            min_rank = int(row["MinSkillLineRank"]) if bucket.acquire_method else 0
        except (KeyError, ValueError):
            # Fail loud: a guessed 0 would read as "learned from a trainer or an item".
            raise ValueError(f"spell {spell}: {profession.name} SkillLineAbility row has no "
                             f"numeric AcquireMethod/MinSkillLineRank") from None
        category = (leftovers.get(row.get("TradeSkillCategoryID") or "")
                    if bucket.leftover_categories else None)
        value = (method, min_rank, category)
        prev = out.setdefault(spell, value)
        if prev != value:
            # Like skill_ranks: two rows that disagree cannot both be true.
            raise ValueError(f"spell {spell}: {profession.name} SkillLineAbility rows disagree "
                             f"on AcquireMethod/MinSkillLineRank/category: {prev} vs {value}")
    return out


def _item_int(item_id: str, row: dict, column: str) -> int:
    try:
        return int(row[column])
    except (KeyError, ValueError):
        # Fail loud: a guessed 0 would read as "no rank", "free" or "no faction".
        raise ValueError(f"teaching item {item_id}: {column} missing or not a number "
                         f"({row.get(column)!r})") from None


def recipe_facts(spell_id: str, name: str, ranks: "tuple[int, int]", indexes: dict,
                 ability: "tuple[int, int, str | None]" = (0, 0, None),
                 added_in: "str | None" = None) -> RecipeFacts:
    """ability is the spell's ability_facts entry (the default reads nothing from it)."""
    yellow, gray = ranks
    acquire, min_rank, leftover_category = ability
    crafted = indexes["crafted_items"].get(spell_id)
    # None for enchants (no created item) and for an unnamed item: the resolver then
    # matches by the spell name.
    item_name = indexes["item_names"].get(crafted) if crafted else None
    # extract's choice, so enrich, extract and generate agree on the one teaching item.
    item = indexes["recipe_items"].get(spell_id)
    rsr = buy_price = min_faction = 0
    faction_name = rep_level = None
    if item is not None:
        row = indexes["item_details"][item]
        rsr = _item_int(item, row, "RequiredSkillRank")
        buy_price = _item_int(item, row, "BuyPrice")
        min_faction = _item_int(item, row, "MinFactionID")
        if min_faction > 0:
            # WHY None instead of extract's error: the resolver turns a faction without a
            # name or level into a review naming it, instead of stopping the profession.
            faction_name = indexes["faction_names"].get(str(min_faction))
            rep_level = extract.REP_LEVELS.get(_item_int(item, row, "MinReputation"))
    # Items the build links to the spell without carrying their data, each once.
    unlisted = tuple(dict.fromkeys(
        i for i in indexes.get("teaching_links", {}).get(spell_id, ())
        if i not in indexes["item_details"]))
    return RecipeFacts(spell_id=spell_id, name=name, item_name=item_name, yellow=yellow,
                       gray=gray, teaching_item=item, rsr=rsr, buy_price=buy_price,
                       min_faction=min_faction, faction_name=faction_name,
                       rep_level=rep_level, acquire=acquire, min_rank=min_rank,
                       created_item=crafted,
                       created_missing=bool(crafted) and crafted not in indexes["item_details"],
                       leftover_category=leftover_category, unlisted_items=unlisted,
                       added_in=added_in)


# --- writing one recipe -------------------------------------------------------------

def review_source(reason: str, facts: "RecipeFacts | None") -> dict:
    """The source of a recipe under review: it replaces the DB2 source, so no PENDING
    source survives this step (the generator excludes it with this reason)."""
    source = {"type": "UNRESOLVED", "certainty": "REVIEW", "needsReview": True,
              "reviewReason": reason}
    if facts is not None and facts.teaching_item is not None:
        # Kept for REVIEW.md and for a human aligning the recipe: the item is a DB2 fact.
        source["itemId"] = int(facts.teaching_item)
    return source


def apply_resolution(recipe: dict, res: Resolution, facts: "RecipeFacts | None",
                     learn_from: "int | None" = None) -> None:
    """learn_from: for a review, the earliest learn skill any source gives (the coverage
    gate reads it as forever.learnFrom); ignored for a resolved recipe."""
    if res.review is None:
        recipe["source"] = res.source
        recipe["difficulty"] = res.difficulty
    else:
        recipe["source"] = review_source(res.review, facts)
        # WHY drop it: a review has no trustworthy thresholds, and one left from an earlier
        # run (or from Wowhead) would read as if it had. A hand-aligned (MANUAL) one is
        # kept: it is true whatever the source turns out to be, and the review excludes
        # the recipe anyway until the source is aligned.
        if (recipe.get("difficulty") or {}).get("certainty") != "MANUAL":
            recipe.pop("difficulty", None)
    forever = dict(recipe.get("forever") or {})
    # Rewritten every run: a note about an input that has changed since must not linger.
    if res.notes:
        forever["notes"] = list(res.notes)
    else:
        forever.pop("notes", None)
    if res.review is not None and learn_from is not None:
        forever["learnFrom"] = learn_from
    else:
        forever.pop("learnFrom", None)
    if forever:
        recipe["forever"] = forever
    else:
        recipe.pop("forever", None)


# --- one profession -----------------------------------------------------------------

@dataclass
class Summary:
    recipes: int = 0
    manual: int = 0
    orange_from: Counter = field(default_factory=Counter)
    source_types: Counter = field(default_factory=Counter)
    cross_trainers: int = 0               # TRAINER sources from a cross bucket
    guide_rows: int = 0                   # recipes the guide tables describe
    reviews: Counter = field(default_factory=Counter)


def check_recipes(doc, path: Path) -> None:
    """Fail on a sources file the enrich step cannot read entry by entry (exit 2)."""
    if not isinstance(doc, dict) or not isinstance(doc.get("recipes"), dict):
        raise ValueError(f"{path}: expected an object with a 'recipes' object")
    for sid, recipe in doc["recipes"].items():
        # Named per spell: a bare AttributeError would hide which entry is broken.
        if not isinstance(recipe, dict):
            raise ValueError(f"{path}: recipe {sid} is not an object")
        for key in ("source", "difficulty", "forever"):
            if recipe.get(key) is not None and not isinstance(recipe[key], dict):
                raise ValueError(f"{path}: recipe {sid}: '{key}' is not an object")


def enrich(doc: dict, bucket, profession, indexes: dict, rows, aliases: dict,
           capture: "dict | None", crosses: "dict[str, dict]", version: str,
           guide_doc: "dict | None" = None) -> Summary:
    """Resolve every non-MANUAL recipe of doc["recipes"] in place.

    crosses is load_crosses' result: cross bucket key -> spell id -> recipe. guide_doc is
    the bucket's guide facts (wowhead_guide.load_facts), None when there are none.
    """
    recipes = doc["recipes"]
    ranks = skill_ranks(indexes, profession, set(recipes))
    ability = ability_facts(indexes, bucket, profession, set(recipes))
    facts: dict[str, RecipeFacts] = {}
    for sid, recipe in recipes.items():
        if sid in ranks:
            name = indexes["spell_names"].get(sid) or recipe.get("name") or sid
            facts[sid] = recipe_facts(sid, name, ranks[sid], indexes,
                                      ability.get(sid, (0, 0, None)), recipe.get("addedIn"))
    index = index_rows(rows)
    # Guide rows are keyed by spell id; a commerce-table row is keyed by the recipe item
    # and reaches its spell through the items DB2 links to it (chosen or without data).
    guides = {}
    for sid, f in facts.items():
        linked = ([f.teaching_item] if f.teaching_item is not None else []) + list(f.unlisted_items)
        found = wowhead_guide.facts_for(guide_doc, sid, linked)
        if found is not None:
            guides[sid] = found
    ingame = {sid: ingame_facts(capture, sid, f.name, f.added_in) for sid, f in facts.items()}
    # A trainer entry shared by name goes to the spell DB2 has, not to one it marks absent.
    absent = {sid for sid, f in facts.items() if db2_absence(f) is not None}
    ingame = drop_shared_taught(list(facts.values()),
                                release_trainer_entries(ingame, absent), absent)
    # Over every recipe of the profession, MANUAL ones included: a row a hand-verified
    # recipe also reaches is still shared, and sharing is what makes a match ambiguous.
    # The capture and DB2's absent spells go in too: a spell not in game releases the rows
    # it reaches.
    claims = build_claims(list(facts.values()), index, ingame=ingame, absent=absent)
    # A shared row goes to the claimant whose teaching-item rank equals its skill.
    owners = assign_owners(list(facts.values()), index, claims, aliases)
    # A trainer entry that several spells reach by name decides none of them.
    trainer_reviews = trainer_ambiguities(ingame)

    summary = Summary(recipes=len(recipes), guide_rows=len(guides))
    for sid, recipe in recipes.items():
        if (recipe.get("source") or {}).get("certainty") == "MANUAL":
            summary.manual += 1
            continue
        f = facts.get(sid)
        learn_from = None
        if f is None:
            # An orphan extract kept from an earlier build: no DB2 facts to resolve from,
            # and its old (possibly PENDING) source must not survive.
            res = Resolution(None, None, f"not in DB2: no {profession.name} SkillLineAbility "
                                         f"row for spell {sid} in build {version}")
        else:
            match = match_wiki(f, index, aliases, claims, owners)
            oranges, trainer, learned = cross_evidence(bucket, crosses, f)
            # A MANUAL difficulty keeps its thresholds; only the source is resolved (a
            # recipe whose source is MANUAL too was skipped above, untouched).
            difficulty = recipe.get("difficulty") or {}
            manual = difficulty if difficulty.get("certainty") == "MANUAL" else None
            res = resolve(f, match, ingame[sid], oranges, trainer, manual_difficulty=manual,
                          trainer_review=trainer_reviews.get(sid),
                          guide=guides.get(sid), cross_learned=learned)
            if res.review is not None:
                linked = ([f.teaching_item] if f.teaching_item is not None else []) \
                    + list(f.unlisted_items)
                learn_from = earliest_learn_skill(
                    f, match, ingame[sid], cross_learn_hints(bucket, crosses, f),
                    wowhead_guide.skills_for(guide_doc, sid, linked))
        apply_resolution(recipe, res, f, learn_from)
        if res.review is None:
            # A MANUAL difficulty carries no orangeFrom; it counts under its certainty.
            summary.orange_from[res.difficulty.get("orangeFrom")
                                or res.difficulty["certainty"]] += 1
            summary.source_types[res.source["type"]] += 1
            if (res.source["type"] == "TRAINER"
                    and "CROSS" in (res.source["certainty"], res.source.get("typeFrom"))):
                summary.cross_trainers += 1
        else:
            summary.reviews[review_group(res.review)] += 1
    return summary


def print_summary(path: Path, s: Summary) -> None:
    out = sys.stderr
    print(f"\nWrote {path}", file=out)
    print(f"  Recipes: {s.recipes}", file=out)
    print(f"  Resolved: {sum(s.source_types.values())}", file=out)
    for origin in _ORANGE_ORDER:
        print(f"    orangeFrom {origin}: {s.orange_from.get(origin, 0)}", file=out)
    for kind in sorted(s.source_types):
        print(f"    source {kind}: {s.source_types[kind]}", file=out)
    print(f"  TRAINER from a cross bucket: {s.cross_trainers}", file=out)
    print(f"  Guide rows: {s.guide_rows} of {s.recipes} recipes", file=out)
    print(f"  UNKNOWN source: {s.source_types.get('UNKNOWN', 0)}", file=out)
    print(f"  Reviews: {sum(s.reviews.values())}", file=out)
    for reason, n in sorted(s.reviews.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"    {reason}: {n}", file=out)
    print(f"  MANUAL (kept): {s.manual}", file=out)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resolve recipe sources and learn skills from DB2, the wiki and in-game captures")
    add_bucket_argument(parser)
    parser.add_argument("--profession", required=True, help="Profession name, key or folder")
    parser.add_argument("--version", help="DB2 build version (default: the bucket's pinned build)")
    parser.add_argument("--data-dir", type=Path,
                        default=REPO_ROOT / "vendor" / "db2-parser" / "artifacts",
                        help="DB2 artifacts directory")
    parser.add_argument("--sources-dir", type=Path, default=REPO_ROOT / "Data" / "Sources",
                        help="Base sources directory (bucket folder added automatically)")
    parser.add_argument("--offline", action="store_true",
                        help="never fetch: use the cached wiki page, or fail when there is none")
    return parser


def main(argv: "list[str] | None" = None) -> int:
    args = build_parser().parse_args(argv)
    bucket = get_bucket(args.bucket)
    if bucket.enrich != "wiki":
        print(f"ERROR: bucket '{bucket.key}' is enriched by '{bucket.enrich}', not the wiki; "
              f"use {ENRICH_SCRIPTS[bucket.enrich]}.py", file=sys.stderr)
        return 1
    try:
        profession = bucket.profession(args.profession)
    except UnknownProfessionError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    version = args.version or bucket.build
    data_dir = args.data_dir / version
    if not data_dir.is_dir():
        print(f"ERROR: bucket '{bucket.key}': data directory not found: {data_dir}",
              file=sys.stderr)
        return 1
    folder = args.sources_dir / bucket.folder
    sources_file = folder / f"{profession.folder}.json"
    if not sources_file.is_file():
        print(f"ERROR: bucket '{bucket.key}': sources file not found: {sources_file}",
              file=sys.stderr)
        print("Run extract_db2_sources.py first.", file=sys.stderr)
        return 2

    title = bucket.wiki_pages[profession.folder]
    try:
        doc = load_json(sources_file)
        check_recipes(doc, sources_file)
        if doc.get("version") != version:
            # The recipe list and the facts must come from one build, or a spell's
            # thresholds and teaching item would describe a different client.
            print(f"ERROR: bucket '{bucket.key}': {sources_file} was extracted from build "
                  f"{doc.get('version')}, not {version}; re-run extract or pass --version",
                  file=sys.stderr)
            return 1
        # Local inputs first, the network last: a bad file must fail before a wiki request.
        aliases = load_aliases(folder / "wiki_aliases.json")
        capture = load_capture(folder / "ingame" / f"{profession.folder}.json", version)
        crosses = load_crosses(args.sources_dir, bucket, profession)
        indexes = extract.build_indexes(data_dir, bucket)
        # Written by fetch_wowhead_guides.py; absent = no guide evidence, not an error.
        guide_doc = wowhead_guide.load_facts(folder / "guide_facts.json")
        rows = parse_rows(fetch_wikitext(title, folder / ".wiki_cache", offline=args.offline,
                                         build=version,
                                         record=FetchRecord(folder / RECORD_NAME)))
        summary = enrich(doc, bucket, profession, indexes, rows, aliases, capture, crosses,
                         version, guide_doc)
    except (ValueError, FileNotFoundError, ColumnContractError, CanaryError, WikiError,
            HostBlockedError) as e:
        print(f"ERROR: bucket '{bucket.key}': {e}", file=sys.stderr)
        return 2

    if not rows:
        # Not an error: Mining's page has no recipe table (measured 2026-11-21). Every
        # recipe neither the in-game trainer nor a cross bucket's trainer source decides
        # becomes a review, visibly.
        print(f"WARNING: wiki page {title!r} has no recipe table (Item/Skill/Source); "
              f"recipes without an in-game or cross-bucket trainer source become reviews",
              file=sys.stderr)
    atomic_write_json(sources_file, doc)
    print_summary(sources_file, summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
