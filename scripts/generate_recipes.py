#!/usr/bin/env python3
"""Generate CraftLib recipe Lua files from DB2 data and the bucket's resolved sources.

Usage:
    python generate_recipes.py --bucket tbc

Every bucket-specific switch comes from the registry (scripts/buckets.py), so the Classic
buckets regenerate byte for byte. A bucket with review_policy "exclude" (Forever) leaves
out the recipes its sources mark for review instead of failing, and on every run writes
<sources>/<Folder>/review/<Prof>.json and <sources>/<Folder>/REVIEW.md (review_report.py)
listing what was left out, the resolver's notes and the per-profession coverage; a
profession failing the coverage gate (coverage_floor / coverage_max_gap) fails the run
unless it is held back.
"""

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

import db2
import review_report
from buckets import (BUCKETS, ENRICH_SCRIPTS, PROFESSIONS, Profession,
                     UnknownProfessionError, add_bucket_argument, get_bucket)
from db2 import CanaryError, ColumnContractError
from pipeline_io import atomic_write_text, load_json

REPO_ROOT = Path(__file__).resolve().parent.parent


EMITTABLE_SOURCE_TYPES = ("TRAINER", "REPUTATION", "VENDOR", "DROP", "QUEST", "DISCOVERY", "STARTER")
# UNKNOWN ("source not established; usable only when learned, owned or bought") ships
# only from a bucket whose registry entry allows it (Forever); every other bucket still
# fails loud on it.
UNKNOWN_SOURCE_TYPE = "UNKNOWN"
EXCEPTION_CATEGORIES = {"exclude": "exclude", "reagentless": "reagentless",
                        "shipNeedsReview": "ship_needs_review"}


class GenerateError(ValueError):
    """A data gap that must be aligned (or explicitly excepted with a reason) before release."""


@dataclass(frozen=True)
class Exceptions:
    """spell id (str) -> reason, per category, for ONE bucket."""
    exclude: dict = field(default_factory=dict)
    reagentless: dict = field(default_factory=dict)
    ship_needs_review: dict = field(default_factory=dict)


def load_exceptions(path: Path, bucket) -> Exceptions:
    """Read this bucket's entries from generate_exceptions.json.

    WHY a missing file is an empty Exceptions: exceptions only ever RELAX a hard failure,
    so absence can only make generation stricter. WHY the whole file is validated (not just
    this bucket): a typo'd bucket key would otherwise silently exempt nothing.
    """
    path = Path(path)
    if not path.is_file():
        return Exceptions()
    raw = load_json(path)
    result = {k: {} for k in EXCEPTION_CATEGORIES.values()}
    for key, body in raw.items():
        if key == "_doc":
            continue
        if key not in BUCKETS:
            raise GenerateError(f"{path.name}: unknown bucket key {key!r}; valid: {sorted(BUCKETS)}")
        seen: set[str] = set()
        for category, groups in body.items():
            if category not in EXCEPTION_CATEGORIES:
                raise GenerateError(f"{path.name} {key}: unknown category {category!r}; "
                                    f"valid: {sorted(EXCEPTION_CATEGORIES)}")
            for group in groups:
                spells, reason = group.get("spells"), group.get("reason")
                if not spells:
                    raise GenerateError(f"{path.name} {key}/{category}: empty 'spells' list")
                if not isinstance(reason, str) or not reason.strip():
                    raise GenerateError(f"{path.name} {key}/{category}: every entry needs a reason")
                for sp in spells:
                    # bool is an int subclass; reject it explicitly.
                    if not isinstance(sp, int) or isinstance(sp, bool):
                        raise GenerateError(f"{path.name} {key}/{category}: spell {sp!r} is not an int")
                    if str(sp) in seen:
                        raise GenerateError(f"{path.name} {key}: spell {sp} listed twice in one bucket")
                    seen.add(str(sp))
                    if key == bucket.key:
                        result[EXCEPTION_CATEGORIES[category]][str(sp)] = reason
    return Exceptions(**result)


def emittable_source_types(bucket) -> tuple[str, ...]:
    if bucket.allow_unknown_source:
        return EMITTABLE_SOURCE_TYPES + (UNKNOWN_SOURCE_TYPE,)
    return EMITTABLE_SOURCE_TYPES


def escape_lua_string(s: str) -> str:
    """Escape special characters for Lua string literals."""
    return s.replace("\\", "\\\\").replace('"', '\\"')



def load_verified_sources(sources_dir: Path, profession_name: str) -> dict | None:
    """Load verified sources from Sources/{Profession}.json.

    Returns dict mapping spell_id (str) to recipe dict (with source and difficulty),
    or None if file doesn't exist.
    """
    sources_file = sources_dir / f"{profession_name.replace(' ', '')}.json"
    if not sources_file.exists():
        return None

    data = load_json(sources_file)

    # Convert to spell_id -> full recipe data lookup (includes source and difficulty)
    return {
        spell_id: recipe
        for spell_id, recipe in data.get("recipes", {}).items()
    }



def load_vendor_reagents(path: Path) -> dict:
    """Load the curated allowlist: itemIdStr -> {name, verified, flavors?}.

    Strict on purpose (like pipeline_io.load_keep_trainer): a missing or misspelled
    key must not read as an empty allowlist, or the bucket would ship an empty
    VendorPrices.lua and every vendor reagent would silently lose its price.
    """
    data = load_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("vendorReagents"), dict):
        raise GenerateError(f"{path}: expected an object with a 'vendorReagents' object "
                            f"(itemId -> {{name, verified}})")
    return data["vendorReagents"]


def load_item_details(data_dir: Path, bucket) -> dict:
    """itemIdStr -> ItemSparse row (column contract enforced by db2.load_table)."""
    return {row["ID"]: row for row in db2.load_table(data_dir, "ItemSparse", bucket)}


def compute_vendor_prices(allowlist: dict, item_details: dict, scope: str, *,
                          explicit: bool = False) -> list[dict]:
    """Per-unit vendor BUY prices for the allowlisted reagents present in this vendor scope.

    explicit (registry vendor_explicit_scope): only entries whose flavors name the scope.

    WHY divide by VendorStackCount: DB2 BuyPrice is the price for one VendorStackCount
    BATCH, not per unit; vials sell in stacks of 5, so storing the raw value would
    5x-overprice every Alchemy recipe. WHY fail loud (not emit 0/nil): an allowlisted
    reagent we cannot price is a release blocker to align by hand, exactly like the
    VENDOR-without-cost seam -- a silent 0 reads downstream as "free" and corrupts the
    cheapest path (PROJECT MANTRA: data truth over convenience).
    """
    entries: list[dict] = []
    for item_id_str, meta in allowlist.items():
        flavors = meta.get("flavors")
        if explicit:
            # An unscoped entry was verified on the Classic clients, which says nothing
            # about a vendor on another ruleset (Forever). Until an entry names the scope
            # it is absent, so the first Forever table is empty, never borrowed.
            if not flavors or scope not in flavors:
                continue
        # WHY skip (not fail) when flavor-scoped out: a DEFAULT-only reagent (e.g. Simple
        # Flour, absent from the Era/SoD build) must be ABSENT from the SoD table, not an error.
        elif flavors and scope not in flavors:
            continue
        name = meta.get("name", f"item {item_id_str}")
        row = item_details.get(item_id_str)
        if row is None:
            raise ValueError(
                f"Vendor reagent '{name}' (item {item_id_str}) is allowlisted but absent "
                f"from ItemSparse for scope {scope}; recover the true price or align the "
                f"allowlist before release (data-truth)."
            )
        buy_price = int(row.get("BuyPrice") or 0)
        if buy_price <= 0:
            raise ValueError(
                f"Vendor reagent '{name}' (item {item_id_str}) has BuyPrice<=0 in ItemSparse "
                f"(scope {scope}); cannot derive a true vendor price - align before release "
                f"(data-truth)."
            )
        vsc = max(1, int(row.get("VendorStackCount") or 1))
        per_unit = round(buy_price / vsc)
        if buy_price % vsc != 0:
            print(f"  WARNING: {name} ({item_id_str}) BuyPrice {buy_price} not divisible by "
                  f"VendorStackCount {vsc}; per-unit rounded to {per_unit}", file=sys.stderr)
        entries.append({
            "itemId": int(item_id_str), "perUnit": per_unit, "buyPrice": buy_price,
            "vsc": vsc, "name": name, "verified": bool(meta.get("verified")),
        })
    entries.sort(key=lambda e: e["itemId"])
    return entries


def generate_vendor_prices_lua(entries: list[dict], bucket) -> str:
    """Emit Data/<Folder>/VendorPrices.lua text; folder and load-guard profile come from the registry."""
    folder = bucket.folder
    profile_token = bucket.profile
    lines = [
        f"-- Data/{folder}/VendorPrices.lua",
        "-- AUTO-GENERATED by scripts/generate_recipes.py (--vendor-prices-only). Do not edit by hand.",
        "-- Per-unit vendor BUY price (copper) for CONFIRMED vendor-stocked reagents only.",
        "-- WHY a separate itemId-keyed table (not a field on each reagent): a reagent like Silken",
        "-- Thread appears in hundreds of recipes; one keyed table avoids duplicating the price and",
        "-- the drift that invites. WHY per-unit (not raw BuyPrice): BuyPrice is a per-",
        "-- VendorStackCount BATCH price (vials sell in 5s); storing it raw 5x-overprices Alchemy.",
        "-- WHY an allowlist (not BuyPrice>0): 73% of all items carry an intrinsic BuyPrice incl.",
        "-- drops/herbs/ore; vendor-buyability is human-verified. See Data/Sources/vendor_reagents.json.",
        "local ADDON_NAME, CraftLib = ...",
        "",
        "CraftLib:RegisterVendorPrices({",
    ]
    # Emit profile unconditionally - the runtime load-guard keys on this field for every bucket.
    # This generalizes the old SoD-only flavor field to all profiles (TBC, Vanilla, WotLK, etc.).
    lines.append(f'    profile = "{profile_token}",  -- runtime load-guard: registers only on the matching client profile')
    lines.append("    prices = {")
    for e in entries:
        lines.append(
            f'        [{e["itemId"]}] = {e["perUnit"]},'
            f'  -- {e["name"]} (BuyPrice {e["buyPrice"]} / VendorStackCount {e["vsc"]})'
        )
    lines.append("    },")
    lines.append("})")
    lines.append("")
    return "\n".join(lines)


def emit_vendor_prices(item_details: dict, bucket, output_dir: Path, allowlist_path: Path) -> Path:
    """Compute + write Data/<folder>/VendorPrices.lua; warn loudly on unverified entries."""
    allowlist = load_vendor_reagents(allowlist_path)
    # WHY bucket.vendor_scope: the allowlist 'flavors' field uses the legacy DEFAULT/SOD
    # vocabulary. Vanilla and SoD share the Era build, where DEFAULT-only reagents (e.g.
    # Simple Flour) are absent, so both scope to "SOD"; the emitted guard tag still
    # carries the real profile.
    entries = compute_vendor_prices(allowlist, item_details, bucket.vendor_scope,
                                    explicit=bucket.vendor_explicit_scope)  # may fail loud
    unverified = [e for e in entries if not e["verified"]]
    if unverified:
        names = ", ".join(f"{e['name']}({e['itemId']})" for e in unverified)
        print(f"  NOTE: {len(unverified)} vendor reagents are NOT in-game verified yet "
              f"(verified:false) - confirm before release: {names}", file=sys.stderr)
    lua = generate_vendor_prices_lua(entries, bucket)
    out_dir = output_dir / bucket.folder
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "VendorPrices.lua"
    atomic_write_text(out_file, lua)
    print(f"Generated {out_file}: {len(entries)} vendor reagents", file=sys.stderr)
    return out_file


def load_all_data(data_dir: Path, bucket) -> dict:
    """Load the DB2 tables the generator reads, through the column contract.

    Spell and Item are not loaded: they were never read. SkillLine is read only on the
    xitem teaching join (db2.teaching_skill_lines, below), never as a table of its own.
    """
    print(f"Loading data from {data_dir}...", file=sys.stderr)
    data = {}
    tables = ["SpellName", "SpellEffect", "SpellReagents", "ItemSparse",
              "SkillLineAbility", "Faction"]
    if bucket.has_tools:
        # Only tool buckets read these: the Classic paths must not start depending on two
        # more tables, and their Lua must stay byte for byte.
        tables += ["SpellTotems", "TotemCategory"]
    for table in tables:
        data[table] = db2.load_table(data_dir, table, bucket)
        print(f"  Loaded {table}: {len(data[table])} rows", file=sys.stderr)
    # ItemEffect (and ItemXItemEffect on Forever) are read through the bucket's
    # teaching join, the same one extract uses, instead of as a raw table.
    data["TeachingItems"] = db2.teaching_items(data_dir, bucket)
    print(f"  Loaded teaching items for {len(data['TeachingItems'])} spells", file=sys.stderr)
    # The skill lines each spell's teaching item may require ({} for the parent join,
    # which reads no SkillLine table).
    data["TeachingSkillLines"] = db2.teaching_skill_lines(
        data_dir, bucket, data["SkillLineAbility"],
        {PROFESSIONS[f].skill_line for f in bucket.professions})
    return data


def load_removed(sources_dir: Path, bucket) -> dict[str, set[str]]:
    """profession display name -> removed spell ids; {} when the bucket names no list."""
    if bucket.removed_recipes is None:
        print(f"Bucket '{bucket.key}' has no removed-recipes list; none applied.", file=sys.stderr)
        return {}
    path = sources_dir / bucket.removed_recipes
    if not path.is_file():
        # Registry names this file, so its absence is a config error, not "nothing removed".
        raise FileNotFoundError(
            f"bucket '{bucket.key}': removed-recipes file {bucket.removed_recipes} not found at {path}")
    removed_data = load_json(path)
    removed = {name: {str(r["spellId"]) for r in recs}
               for name, recs in removed_data.get("recipes", {}).items()}
    print(f"Loaded {sum(len(v) for v in removed.values())} removed recipes from {bucket.removed_recipes}",
          file=sys.stderr)
    return removed


def build_indexes(data: dict, bucket) -> dict:
    """Build lookup indexes from raw data (bucket selects the teaching-item rule)."""
    indexes = {}

    # Spell names: spell_id -> name
    indexes["spell_names"] = {
        row["ID"]: row.get("Name_lang", "")
        for row in data["SpellName"]
        if row.get("Name_lang")
    }

    # Item names: item_id -> name
    indexes["item_names"] = {
        row["ID"]: row.get("Display_lang", "")
        for row in data["ItemSparse"]
        if row.get("Display_lang")
    }

    # Item details: item_id -> full row
    indexes["item_details"] = {
        row["ID"]: row
        for row in data["ItemSparse"]
    }

    # Faction names: faction_id -> name
    indexes["faction_names"] = {
        row["ID"]: row.get("Name_lang", "")
        for row in data["Faction"]
        if row.get("Name_lang")
    }

    # Spell reagents: spell_id -> [(item_id, count), ...]
    indexes["spell_reagents"] = {}
    for row in data["SpellReagents"]:
        spell_id = row.get("SpellID") or row.get("ID")
        if not spell_id:
            continue
        reagents = []
        for i in range(8):
            item_id = row.get(f"Reagent_{i}", "0")
            count = row.get(f"ReagentCount_{i}", "0")
            if item_id and item_id != "0" and count and count != "0":
                reagents.append((item_id, int(count)))
        if reagents:
            indexes["spell_reagents"][spell_id] = reagents

    # Spell effects - crafted items: spell_id -> item_id (Effect=24)
    indexes["crafted_items"] = {}
    for row in data["SpellEffect"]:
        if row.get("Effect") == "24":  # SPELL_EFFECT_CREATE_ITEM
            spell_id = row.get("SpellID")
            item_id = row.get("EffectItemType", "0")
            if spell_id and item_id and item_id != "0":
                indexes["crafted_items"][spell_id] = item_id

    # Recipe items: spell_id -> item_id (items that teach spells)
    indexes["recipe_items"] = {}
    for spell_id, candidates in data["TeachingItems"].items():
        if bucket.item_effect_join == "parent":
            # WHY every candidate counts as present: generate's parent index never
            # filtered by ItemSparse (it only feeds the canary and the unemitted
            # recipe_item field), and the Classic buckets must regenerate byte for byte.
            # The rule itself (last row wins) stays in choose_teaching_item.
            present = dict.fromkeys(candidates, {})
        else:
            # xitem ranks candidates by RequiredSkillRank, which lives on the ItemSparse row.
            present = indexes["item_details"]
        item_id = db2.choose_teaching_item(bucket, candidates, present,
                                           data["TeachingSkillLines"].get(spell_id, frozenset()))
        if item_id is not None:
            indexes["recipe_items"][spell_id] = item_id

    if bucket.has_tools:
        indexes["totem_names"] = {row["ID"]: row["Name_lang"]
                                  for row in data["TotemCategory"] if row.get("Name_lang")}
        indexes["spell_tools"] = build_spell_tools(data["SpellTotems"])

    # item -> the spell a character must know to use it ("0" = none). On a teaching item
    # that is how the game says a recipe needs a specialization (Pattern: Chimeric Boots
    # requires 10660 Tribal Leatherworking).
    indexes["required_ability"] = {row["ID"]: (row.get("RequiredAbility") or "0").strip() or "0"
                                   for row in data["ItemSparse"]}
    # spell -> the skill lines it is an ability of (recipe_specialization below).
    spell_lines: dict[str, set[str]] = {}
    for row in data["SkillLineAbility"]:
        if row.get("Spell"):
            spell_lines.setdefault(row["Spell"], set()).add(row.get("SkillLine", ""))
    indexes["spell_lines"] = {spell: frozenset(lines) for spell, lines in spell_lines.items()}

    return indexes


SPECIALIZATION_FACTS_NAME = "specialization_facts.json"


def load_specialization_facts(sources_dir: Path, bucket) -> dict[str, str]:
    """item id -> the spell id its tooltip names ("0" = no specialization), for teaching
    items this build has no ItemSparse row for; {} when the bucket names no facts file.

    Shape: {"_note": "...", "items": {"<itemId>": {"spellId": <int, 0 = none>,
    "evidence": "<where it was read>"}}}. A fact without evidence is refused: it would be
    a guess with nothing to check it against.
    """
    if bucket.specialization_facts is None:
        return {}
    path = Path(sources_dir) / bucket.specialization_facts
    if not path.is_file():
        # The registry names it, so a missing file is a config error, not "no facts".
        raise FileNotFoundError(f"bucket '{bucket.key}': {bucket.specialization_facts} not found at {path}")
    doc = load_json(path)
    items = doc.get("items") if isinstance(doc, dict) else None
    if not isinstance(items, dict):
        raise GenerateError(f"bucket '{bucket.key}': {path}: expected an object with \"items\"")
    facts = {}
    for item, fact in items.items():
        where = f"bucket '{bucket.key}': {SPECIALIZATION_FACTS_NAME} item {item}"
        if not str(item).isdigit() or not isinstance(fact, dict):
            raise GenerateError(f"{where}: expected a numeric item id and an object")
        spell = fact.get("spellId")
        if isinstance(spell, bool) or not isinstance(spell, int) or spell < 0:
            raise GenerateError(f"{where}: spellId must be a spell id, or 0 for none")
        if not isinstance(fact.get("evidence"), str) or not fact["evidence"].strip():
            raise GenerateError(f"{where}: no evidence; say where the fact was read")
        facts[str(item)] = str(spell)
    return facts


def recipe_specialization(where: str, source: dict, profession: Profession,
                          indexes: dict, crafted_item: str | int | None = None) -> dict | None:
    """The specialization a recipe can only be learned with, from its teaching item.

    None: the data says none is needed (RequiredAbility 0, or a spell outside the
    profession's line, e.g. a riding skill). {"unknown": True}: the teaching item has no
    ItemSparse row in this build and no fact settles it. Never "none" for "not known".

    A recipe without a teaching item (a trainer recipe) is judged by the item it crafts:
    its RequiredAbility, when that is a spell of the profession's line (Dimensional
    Ripper - Everlook: item 18984 requires Goblin Engineer). WHY this is data, not a
    guess (ruling P126): measured 2026-11-26 on the Forever, SoD, TBC and WotLK builds,
    wherever a recipe has both a teaching item and a crafted item naming a specialization
    they name the same one (22 recipes, no disagreement), and no crafted item names one
    where the teaching item names none. The teaching item wins when there is one: it is
    the requirement to learn, and a product only a specialist can use still gives
    skill-ups to anyone who can learn the recipe.

    WHY source.itemId and not the DB2 teaching join (recipe_item): it is the item a
    consumer finds in the bags or buys, so it is the one whose requirement matters. On the
    Classic parent join, recipe_item can be a retired item without an ItemSparse row next
    to a trainer recipe (TBC Knothide Ammo Pouch, measured 2026-11-26); judging it would
    mark that trainer recipe unknown and take it out of every path.
    """
    facts = indexes.get("specialization_facts", {})
    line = str(profession.skill_line)

    def spec_of(spell: str) -> dict | None:
        if spell in ("", "0") or line not in indexes["spell_lines"].get(spell, ()):
            return None
        name = indexes["spell_names"].get(spell)
        if not name:
            raise GenerateError(f"{where}: specialization spell {spell} has no name in SpellName")
        return {"spellId": int(spell), "name": name}

    item = source.get("itemId")
    if item is None:
        if crafted_item is None:
            return None
        # A crafted item the build has no row for says nothing: no field, as before.
        return spec_of(indexes["required_ability"].get(str(crafted_item), "0"))
    item = str(item)
    in_build = item in indexes["required_ability"]

    if in_build:
        spec = spec_of(indexes["required_ability"][item])
        if item in facts:
            if spec_of(facts[item]) != spec:
                raise GenerateError(
                    f"{where}: {SPECIALIZATION_FACTS_NAME} item {item} says spell {facts[item]}, "
                    f"the build says {indexes['required_ability'][item]}; fix the fact")
            print(f"WARNING: {SPECIALIZATION_FACTS_NAME} item {item} is no longer needed "
                  f"(the build has its row)", file=sys.stderr)
        return spec
    if item in facts:
        spell = facts[item]
        if spell != "0" and line not in indexes["spell_lines"].get(spell, ()):
            raise GenerateError(
                f"{where}: {SPECIALIZATION_FACTS_NAME} item {item} names spell {spell}, "
                f"which is not an ability of the {profession.name} line {line}")
        return spec_of(spell)
    return {"unknown": True}


def warn_unused_facts(facts: dict[str, str], bucket_sources: Path, bucket) -> None:
    """Warn about a fact whose item no recipe source of the bucket names (a typo, or a
    recipe that left the data): it would otherwise sit there unnoticed. All professions'
    sources are read, so a one-profession run does not warn about the others' facts."""
    if not facts:
        return
    taught = set()
    for folder in bucket.professions:
        for entry in (load_verified_sources(bucket_sources, PROFESSIONS[folder].name) or {}).values():
            item = ((entry or {}).get("source") or {}).get("itemId")
            if item is not None:
                taught.add(str(item))
    for item in sorted(set(facts) - taught, key=int):
        print(f"WARNING: {SPECIALIZATION_FACTS_NAME} item {item} is used by no recipe of bucket "
              f"'{bucket.key}'", file=sys.stderr)


def profession_specializations(recipes: list[dict]) -> list[dict]:
    """The distinct specializations the recipes need, by spell id (unknowns name none)."""
    seen: dict[int, dict] = {}
    for recipe in recipes:
        spec = recipe.get("specialization")
        if spec and "spellId" in spec:
            seen.setdefault(spec["spellId"], {"spellId": spec["spellId"], "name": spec["name"]})
    return [seen[k] for k in sorted(seen)]


def build_spell_tools(rows: list[dict]) -> dict[str, tuple[list[str], list[str]]]:
    """spell id -> (tool category ids, tool item ids), slot order, unset (0) slots dropped."""
    out: dict[str, tuple[list[str], list[str]]] = {}
    for row in rows:
        spell = row["SpellID"]
        if spell in out:
            # Measured none on 1.60.1.71037. Two rows could not both be the recipe's one
            # requirement, and picking one would drop a tool silently.
            raise GenerateError(f"spell {spell} has several SpellTotems rows; align the tools")
        cats = [row[f"RequiredTotemCategoryID_{i}"] for i in (0, 1)]
        items = [row[f"Totem_{i}"] for i in (0, 1)]
        # An unset slot is written as 0 by the DB2 dump; it names no tool.
        out[spell] = ([c for c in cats if c and c != "0"], [i for i in items if i and i != "0"])
    return out


def recipe_tools(where: str, spell_id: str, indexes: dict) -> list[dict]:
    """The tools a recipe needs: categories first (any item of the category works), then
    specific items. A tool without a name is a build data gap, never an unnamed tool."""
    cats, items = indexes["spell_tools"].get(spell_id, ([], []))
    tools = []
    for cat in cats:
        name = indexes["totem_names"].get(cat)
        if not name:
            raise GenerateError(f"{where}: tool category {cat} has no name in TotemCategory")
        tools.append({"categoryId": int(cat), "name": name})
    for item in items:
        name = indexes["item_names"].get(item)
        if not name:
            raise GenerateError(f"{where}: tool item {item} has no name in ItemSparse")
        tools.append({"itemId": int(item), "name": name})
    return tools


def build_trivial_ranks(data: dict) -> dict:
    """spell_id -> (yellow=TrivialLow, gray=TrivialHigh) from SkillLineAbility."""
    out = {}
    for row in data["SkillLineAbility"]:
        spell_id = row.get("Spell")
        if not spell_id:
            continue
        try:
            low = int(row.get("TrivialSkillLineRankLow", "0"))
            high = int(row.get("TrivialSkillLineRankHigh", "0"))
        except ValueError:
            continue
        if high > 0:
            out[spell_id] = (low, high)
    return out


def review_reason(source) -> str | None:
    """The review a source carries (needsReview / reviewReason), or None."""
    if not isinstance(source, dict) or not (source.get("needsReview") or source.get("reviewReason")):
        return None
    return source.get("reviewReason") or "needs review (no reason recorded)"


def difficulty_skip_reason(bucket, difficulty) -> str:
    if bucket.review_policy == "raise":
        return "no WOWHEAD difficulty"   # the Classic log wording, unchanged
    # An excluded recipe is listed in REVIEW.md, so say exactly why it was not shipped.
    if not difficulty:
        return "no difficulty"
    return (f"difficulty certainty {difficulty.get('certainty')!r} not accepted "
            f"({', '.join(bucket.difficulty_certainties)})")


def check_price(where: str, source: dict, bucket) -> None:
    """A VENDOR/REPUTATION source must carry a copper cost or a currency price.

    WHY fail loud: a missing price reads as free downstream and corrupts the cheapest
    path. A currency recipe (Forever's Merchant's Favor) has no copper price, so it
    carries no cost key at all; cost = 0 next to it would read as free.
    Currency is accepted only from a bucket whose registry entry allows it, and cost = 0
    is refused where the registry says so (reject_zero_cost).
    """
    currency = source.get("currency")
    if "cost" not in source and currency is None:
        raise GenerateError(f"{where} {source['type']} source has neither cost nor currency; "
                            f"align before release")
    if currency is not None and not bucket.allow_currency_cost:
        # A Classic consumer has never seen the field; it would read the recipe as unpriced.
        raise GenerateError(f"{where}: bucket '{bucket.key}' has no currency prices, but the "
                            f"source has currency {currency!r}; align before release")
    if currency is None:
        # WHY only where the registry says so: the Classic buckets ship cost-0 vendor and
        # reputation rows today (a known gap) and must regenerate byte for byte.
        if bucket.reject_zero_cost and not (type(source["cost"]) is int and source["cost"] > 0):
            raise GenerateError(f"{where}: cost {source['cost']!r} would read as free; give "
                                f"the true price, a currency, or exclude the recipe")
        return
    ok = (isinstance(currency, dict) and isinstance(currency.get("name"), str)
          and currency["name"].strip()
          # type() is int rejects bool, which Python counts as an int.
          and type(currency.get("amount")) is int and currency["amount"] > 0)
    if not ok:
        raise GenerateError(f"{where}: currency {currency!r} needs a name and a positive amount")
    if "cost" in source and not (type(source["cost"]) is int and source["cost"] > 0):
        raise GenerateError(f"{where}: cost {source['cost']!r} next to a currency would read as "
                            f"free; drop the cost key or align it")


def evidence_lines(where: str, source: dict, bucket) -> list[str]:
    """What proves the source, for a bucket whose data says so (SCHEMA.md, "Evidence")."""
    if not bucket.source_certainties:
        return []
    for key in ("certainty", "typeFrom"):
        if (key == "certainty" or key in source) and source.get(key) not in bucket.source_certainties:
            raise GenerateError(f"{where} source {key} {source.get(key)!r} is not one of "
                                f"{', '.join(bucket.source_certainties)}; align before release")
    lines = [f'            certainty = "{source["certainty"]}",']
    if "typeFrom" in source:
        lines.append(f'            typeFrom = "{source["typeFrom"]}",')
    if source.get("classic"):
        lines.append("            classic = true,")
    return lines


def price_lines(where: str, source: dict, bucket) -> list[str]:
    check_price(where, source, bucket)
    lines = []
    if "cost" in source:
        lines.append(f'            cost = {source["cost"]},')
    if "currency" in source:
        c = source["currency"]
        lines.append(f'            currency = {{ name = "{escape_lua_string(c["name"])}", '
                     f'amount = {c["amount"]} }},')
    return lines


def check_strict_difficulty(where: str, difficulty: dict) -> None:
    """Thresholds a learn skill and DB2's yellow/gray can both be true of: orange 1 or
    more and below gray, green the midpoint of yellow and gray.

    WHY orange may exceed yellow: orange is the skill the recipe is learned at, and some
    recipes are learned after their yellow threshold (a teaching item whose required rank
    is 165 for yellow 160, Smelt Tin at 65 for yellow 50). Such a recipe is yellow from the
    moment it is learned; at or above gray it would give no skill-up and is excluded
    before it gets here.
    """
    values = [difficulty.get(k) for k in ("orange", "yellow", "green", "gray")]
    if any(type(v) is not int for v in values):
        raise GenerateError(f"{where} fails the strict difficulty check: thresholds {values} "
                            f"are not all integers")
    orange, yellow, green, gray = values
    # green = floor((yellow + gray) / 2) is how the Forever step derives it (DB2 has no
    # green column), so any other value means the difficulty was edited or mixed up.
    if not (1 <= orange < gray and yellow <= green <= gray) or green != (yellow + gray) // 2:
        raise GenerateError(
            f"{where} fails the strict difficulty check: orange {orange}, yellow {yellow}, "
            f"green {green}, gray {gray} (needs 1 <= orange < gray, yellow <= green <= gray "
            f"and green == (yellow + gray) // 2)")


def extract_recipes(
    data: dict,
    indexes: dict,
    profession: Profession,
    bucket,
    verified_sources: dict | None = None,
    removed: set[str] | None = None,
    exceptions: Exceptions | None = None,
    used: set[str] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Extract recipes for a profession from SkillLineAbility.

    Returns:
        Tuple of (recipes, skipped_recipes) where skipped_recipes are those
        without verified difficulty data (likely removed/never-implemented).
    """
    skill_line_id = profession.skill_line
    exceptions = exceptions or Exceptions()
    used = used if used is not None else set()
    sources = verified_sources or {}
    force_expansion = bucket.fixed_expansion
    exclude_seasonal = bucket.exclude_seasonal
    recipes = []
    skipped_recipes = []
    # WHY seen_spell_ids: WotLK SkillLineAbility carries class-specific duplicate rows for the
    # same Spell within a SkillLine (e.g. First Aid spell 3276 has a general row with ClassMask
    # 1503 AND a Death-Knight-specific row with ClassMask 32). CraftLib serves exactly one recipe
    # per spell, so the first row wins and later duplicates are skipped.
    seen_spell_ids: set[str] = set()

    for row in data["SkillLineAbility"]:
        if row.get("SkillLine") != str(skill_line_id):
            continue

        spell_id = row.get("Spell")
        if not spell_id:
            continue

        # Skip class-specific duplicate rows (same spell already processed above)
        if spell_id in seen_spell_ids:
            continue
        seen_spell_ids.add(spell_id)

        # Skip explicitly removed recipes
        if removed and spell_id in removed:
            continue

        # Get crafted item (optional - enchantments don't create items)
        item_id = indexes["crafted_items"].get(spell_id)

        # Sources first: a spell absent from them was never a recipe of this bucket (rank
        # rows, removed/never-implemented). Only reagent-bearing ones are worth logging.
        verified_recipe = sources.get(spell_id)
        has_reagents = bool(indexes["spell_reagents"].get(spell_id))
        spell_name = indexes["spell_names"].get(spell_id, "")
        if verified_recipe is None:
            if has_reagents:
                skipped_recipes.append({"id": spell_id, "name": spell_name or f"spell {spell_id}",
                                        "reason": "not in sources"})
            continue

        where = (f"bucket '{bucket.key}' {profession.name} spell {spell_id} "
                 f"({spell_name or verified_recipe.get('name', '?')!r})")

        # One name for every skipped entry, so a recipe without a SpellName row is still
        # named in the log and in REVIEW.md (the sources keep extract's name for it).
        display_name = spell_name or verified_recipe.get("name") or f"spell {spell_id}"

        # WHY exclude_seasonal: the Era build's Wowhead /classic listview returns BOTH
        # Vanilla and Season-of-Discovery recipes; SoD-only ones carry seasonId==2. These
        # do not exist on a non-SoD Era/Vanilla client and must be excluded from the Vanilla
        # bucket (registry field exclude_seasonal).
        if exclude_seasonal and verified_recipe.get("seasonId"):
            skipped_recipes.append({"id": spell_id, "name": display_name,
                                    "reason": "seasonal (seasonId)"})
            continue

        if spell_id in exceptions.exclude:
            used.add(spell_id)
            skipped_recipes.append({"id": spell_id, "name": display_name,
                                    "reason": f"excluded: {exceptions.exclude[spell_id]}"})
            continue

        if bucket.review_policy == "exclude":
            # A recipe under review (UNRESOLVED, no difficulty) is excluded with its own
            # reason BEFORE the difficulty and source-type gates, or REVIEW.md would
            # record "no difficulty" instead of why it is under review.
            reason = review_reason(verified_recipe.get("source"))
            if reason is not None:
                skipped_recipes.append({"id": spell_id, "name": display_name, "reason": reason})
                continue

        # Get verified difficulty — the bucket names which certainties may carry one
        # (Wowhead for Classic, no DB2 fallback; in-game/DB2/cross/wiki for Forever).
        verified_difficulty = verified_recipe.get("difficulty") if verified_recipe else None

        if (not verified_difficulty
                or verified_difficulty.get("certainty") not in bucket.difficulty_certainties):
            skipped_recipes.append({"id": spell_id, "name": display_name,
                                    "reason": difficulty_skip_reason(bucket, verified_difficulty)})
            continue

        # Fail-loud gates, in the order the exceptions file documents. WHY here (after the
        # difficulty skip): recipes without difficulty are not shipped, so they cannot ship bad data.
        if not has_reagents:
            if spell_id not in exceptions.reagentless:
                raise GenerateError(f"{where} has no reagents; add it to generate_exceptions.json "
                                    f"reagentless with a reason, or fix the data")
            used.add(spell_id)
        if not spell_name:
            raise GenerateError(f"{where} has no name in SpellName (build data gap)")
        unnamed = [r for r, _count in indexes["spell_reagents"].get(spell_id, [])
                   if not indexes["item_names"].get(r)]
        if unnamed:
            if bucket.review_policy != "exclude":
                raise GenerateError(f"{where}: reagent item {unnamed[0]} has no name in ItemSparse")
            # Measured on 1.60.1.71037 (2026-11-21): 8 resolved recipes, all SoD-era spells
            # whose reagent this build does not name. No faithful reagent line can be
            # written, and one such recipe must not stop its whole profession. Listed in
            # REVIEW.md.
            skipped_recipes.append({"id": spell_id, "name": display_name,
                                    "reason": f"reagent {unnamed[0]} has no name in this build"})
            continue
        source = verified_recipe.get("source")
        # The bucket's own enrich step fills the source (the wiki step for Forever).
        enrich_script = f"{ENRICH_SCRIPTS[bucket.enrich]}.py"
        if not source:
            raise GenerateError(f"{where} has no source data. Run {enrich_script} to populate.")
        if source.get("certainty") == "PENDING":
            raise GenerateError(f"{where} has a PENDING source. Run {enrich_script} to verify.")
        if source.get("type") not in emittable_source_types(bucket):
            raise GenerateError(f"{where} has source type {source.get('type')!r}, which cannot be emitted; "
                                f"add it to generate_exceptions.json exclude with a reason, or align the source")
        if source.get("needsReview") or source.get("reviewReason"):
            if spell_id not in exceptions.ship_needs_review:
                raise GenerateError(f"{where} source is flagged for review "
                                    f"({source.get('reviewReason') or 'needsReview'}); align it, or add it to "
                                    f"generate_exceptions.json shipNeedsReview with a reason")
            used.add(spell_id)
        if source["type"] == "REPUTATION":
            missing = [k for k in ("factionId", "factionName", "level", "itemId") if k not in source]
            if "cost" not in source and "currency" not in source:
                missing.append("cost or currency")
            if missing:
                raise GenerateError(f"{where} REPUTATION source is missing {missing}; align before release")
        if source["type"] in ("VENDOR", "REPUTATION"):
            check_price(where, source, bucket)
        if source["type"] == UNKNOWN_SOURCE_TYPE and "itemId" not in source:
            # UNKNOWN is "usable when owned or bought"; without the item there is
            # nothing to own or buy, and the recipe would read as freely available.
            raise GenerateError(f"{where} UNKNOWN source has no itemId; align before release")
        if bucket.strict_difficulty:
            check_strict_difficulty(where, verified_difficulty)

        orange = verified_difficulty["orange"]
        yellow = verified_difficulty["yellow"]
        green = verified_difficulty["green"]
        gray = verified_difficulty["gray"]

        db2_ranks = indexes.get("trivial_ranks", {}).get(spell_id)
        if db2_ranks:
            db2_yellow, db2_gray = db2_ranks
            if (yellow, gray) != (db2_yellow, db2_gray):
                print(f"  CROSS-CHECK MISMATCH spell {spell_id}: "
                      f"wowhead y/g={yellow}/{gray} vs db2={db2_yellow}/{db2_gray}",
                      file=sys.stderr)

        # Determine skill_required (minimum skill to acquire AND craft this recipe)
        #
        # IMPORTANT: orange=0 handling (see ADR-005 in docs/architecture/DECISIONS.md)
        #
        # When orange=0, the recipe is "always orange" (100% skillup) until yellow.
        # However, orange=0 appears in two different contexts:
        #
        # 1. EARLY-GAME recipes (yellow <= 75): Meant to be available from skill 1
        #    Example: Delicate Copper Wire (JC) - orange=0, yellow=20
        #    These are starter recipes that should show at skill 1.
        #
        # 2. LATE-GAME recipes (yellow > 75): High-level recipes with skill requirements
        #    Example: Flask of Fortification (Alchemy) - orange=0, yellow=390
        #    These require high skill to LEARN from trainer, even though once learned
        #    they're "always orange". Players shouldn't see these at skill 1.
        #
        # The threshold of 75 corresponds to the first profession milestone (Journeyman).
        # Recipes below this are "Apprentice level" and meant to be available from start.
        #
        # Without this fix, the pathfinder would suggest Flask of Fortification at skill 1
        # if the player has AH prices for the reagents (Fel Lotus, etc.).
        #
        EARLY_GAME_THRESHOLD = 75  # First profession milestone (Apprentice -> Journeyman)

        if orange > 0:
            skill_required = orange
        elif yellow == 0:
            # Special case: orange=0, yellow=0 means recipe is always trivial (gray)
            # but requires specific skill to LEARN. Use gray as the requirement.
            # Example: Large Prismatic Shard (orange=0, yellow=0, gray=335)
            skill_required = gray
        elif yellow <= EARLY_GAME_THRESHOLD:
            # Early-game recipe: available from skill 1
            skill_required = 1
        else:
            # Late-game recipe: use yellow as the effective skill requirement
            # This prevents high-level recipes from appearing at low skill levels
            skill_required = yellow

        # Get reagents
        reagents = []
        for reagent_id, count in indexes["spell_reagents"].get(spell_id, []):
            reagents.append({
                "itemId": int(reagent_id),
                "name": indexes["item_names"][reagent_id],
                "count": count,
            })

        # Determine expansion based on skill required
        # Vanilla: 1-300, TBC: 301-375, WotLK: 376-450, Cata: 451-525, MoP: 526-600
        if force_expansion:
            expansion = force_expansion
        elif skill_required <= 300:
            expansion = "VANILLA"
        elif skill_required <= 375:
            expansion = "TBC"
        elif skill_required <= 450:
            expansion = "WOTLK"
        elif skill_required <= 525:
            expansion = "CATA"
        elif skill_required <= 600:
            expansion = "MOP"
        else:
            raise ValueError(f"Unknown expansion for skill_required={skill_required} (spell {spell_id})")

        recipe = {
            "id": int(spell_id),
            "name": spell_name,
            "skillRequired": skill_required,
            "skillRange": {
                "orange": orange,
                "yellow": yellow,
                "green": green,
                "gray": gray,
            },
            "reagents": reagents,
            "expansion": expansion,
            "recipe_item": indexes["recipe_items"].get(spell_id),
            # Not emitted: the review report counts where each shipped orange came from.
            "difficultyOrigin": verified_difficulty.get("orangeFrom") or verified_difficulty.get("certainty"),
        }

        if bucket.has_tools:
            tools = recipe_tools(where, spell_id, indexes)
            # WHY only when non-empty: most recipes need no tool, and an absent field (nil)
            # already says so without one empty table per recipe.
            if tools:
                recipe["tools"] = tools

        if item_id:
            recipe["itemId"] = int(item_id)
            recipe["itemName"] = indexes["item_names"].get(item_id, f"Unknown-{item_id}")

        # WHY only when set: most recipes need no specialization, and the absent field
        # already says so (an unknown requirement is written, never left out).
        specialization = recipe_specialization(where, source, profession, indexes, item_id)
        if specialization is not None:
            recipe["specialization"] = specialization

        recipe["source"] = source

        recipes.append(recipe)

    # Sort by skill required
    recipes.sort(key=lambda r: (r["skillRequired"], r["id"]))

    return recipes, skipped_recipes


def _generated_from(bucket) -> str:
    if bucket.enrich != "wiki":
        return "-- Generated from DB2 data"
    if bucket.wowhead_guides:
        return "-- Generated from DB2 data, Wowhead guide tables and the Warcraft Wiki recipe tables"
    return "-- Generated from DB2 data and the Warcraft Wiki recipe tables"


def _specialization_lua(spec: dict) -> str:
    if spec.get("unknown"):
        return "{ unknown = true }"
    return f'{{ spellId = {spec["spellId"]}, name = "{escape_lua_string(spec["name"])}" }}'


def generate_lua(recipes: list[dict], profession: Profession, bucket) -> str:
    """Generate Lua code for recipes."""
    profile = bucket.profile
    exp_name = bucket.folder
    prof_name = profession.name
    prof_key = profession.key
    prof_constant = profession.constant

    lines = [
        f"-- Data/{exp_name}/{prof_name.replace(' ', '')}/Recipes.lua",
        f"-- {prof_name} recipes for {bucket.client_name or f'{exp_name} Classic'}",
        # A wiki-enriched bucket takes sources and some learn skills from the wiki tables,
        # and from Wowhead guide tables where the registry names guide pages; the Classic
        # headers stay as they are (byte-for-byte baseline).
        _generated_from(bucket),
        "local ADDON_NAME, CraftLib = ...",
        "local C = CraftLib.Constants",
        "",
        "local recipes = {",
    ]

    for recipe in recipes:
        # Reagents (escape names for Lua strings)
        reagent_lines = []
        for r in recipe["reagents"]:
            escaped_name = escape_lua_string(r["name"])
            reagent_lines.append(
                f'            {{ itemId = {r["itemId"]}, name = "{escaped_name}", count = {r["count"]} }},'
            )
        reagents_str = "\n".join(reagent_lines) if reagent_lines else ""

        # Source
        source = recipe["source"]
        where = f"spell {recipe['id']} ({recipe['name']!r})"
        source_lines = [f'            type = C.SOURCE_TYPE.{source["type"]},']
        if source["type"] == "TRAINER":
            # WHY the source's own npcName first: the Forever wiki marks some recipes
            # "Special trainer", and the generic text would send the player to any
            # trainer. Only Forever sources carry npcName, so Classic output is unchanged.
            npc_name = source.get("npcName") or f"Any {prof_name} Trainer"
            source_lines.append(f'            npcName = "{escape_lua_string(npc_name)}",')
            if "trainingCost" in source:
                source_lines.append(f'            trainingCost = {source["trainingCost"]},')
        elif source["type"] == "REPUTATION":
            escaped_faction = escape_lua_string(source["factionName"])
            source_lines.append(f'            factionId = {source["factionId"]},')
            source_lines.append(f'            factionName = "{escaped_faction}",')
            source_lines.append(f'            level = "{source["level"]}",')
            source_lines.append(f'            itemId = {source["itemId"]},')
            source_lines += price_lines(where, source, bucket)
        elif source["type"] == "VENDOR":
            if "itemId" not in source:
                raise GenerateError(f"VENDOR source for {where} missing itemId; align before release")
            source_lines.append(f'            itemId = {source["itemId"]},')
            source_lines += price_lines(where, source, bucket)
        elif source["type"] == "DROP":
            if "itemId" in source:
                source_lines.append(f'            itemId = {source["itemId"]},')
        elif source["type"] == "QUEST":
            if "itemId" in source:
                source_lines.append(f'            itemId = {source["itemId"]},')
        elif source["type"] == "DISCOVERY":
            # DISCOVERY recipes are learned by interacting with a world object/puzzle (e.g. the
            # SoD New Avalon Mage Tower), not bought or trained. Mirror QUEST/DROP: emit the
            # teaching formula/recipe itemId when known so consumers can link it, but GUARD it --
            # a pure puzzle recipe may have no item, in which case the bare type line is correct.
            if "itemId" in source:
                source_lines.append(f'            itemId = {source["itemId"]},')
        elif source["type"] == "STARTER":
            pass   # structural source: bare type line only (no itemId/cost)
        elif source["type"] == UNKNOWN_SOURCE_TYPE and bucket.allow_unknown_source:
            # Always with the item, so a consumer can offer it only when owned or bought.
            if "itemId" not in source:
                raise GenerateError(f"UNKNOWN source for {where} has no itemId; align before release")
            source_lines.append(f'            itemId = {source["itemId"]},')
        else:
            raise ValueError(f"Unhandled source type {source['type']!r} for spell "
                             f"{recipe['id']} ({recipe['name']!r})")
        source_lines += evidence_lines(where, source, bucket)
        source_str = "\n".join(source_lines)

        # Skill range
        sr = recipe["skillRange"]

        # Escape recipe name for Lua strings
        escaped_recipe_name = escape_lua_string(recipe["name"])

        lines.append(f"    -- {recipe['name']} ({recipe['skillRequired']})")
        lines.append("    {")
        lines.append(f"        id = {recipe['id']},")
        lines.append(f'        name = "{escaped_recipe_name}",')
        if recipe.get("itemId"):
            lines.append(f"        itemId = {recipe['itemId']},")
        lines.append(f"        skillRequired = {recipe['skillRequired']},")
        lines.append(f"        skillRange = {{ orange = {sr['orange']}, yellow = {sr['yellow']}, green = {sr['green']}, gray = {sr['gray']} }},")
        lines.append("        reagents = {")
        if reagents_str:
            lines.append(reagents_str)
        lines.append("        },")
        if recipe.get("tools"):
            # One line: a recipe needs at most four tools, and categories come first.
            tools = ", ".join(
                f'{{ categoryId = {t["categoryId"]}, name = "{escape_lua_string(t["name"])}" }}'
                if "categoryId" in t else
                f'{{ itemId = {t["itemId"]}, name = "{escape_lua_string(t["name"])}" }}'
                for t in recipe["tools"])
            lines.append(f"        tools = {{ {tools} }},")
        if recipe.get("specialization"):
            lines.append(f"        specialization = {_specialization_lua(recipe['specialization'])},")
        lines.append("        source = {")
        lines.append(source_str)
        lines.append("        },")
        lines.append(f"        expansion = C.EXPANSION.{recipe['expansion']},")
        lines.append("    },")

    lines.append("}")
    lines.append("")

    milestones = "{ " + ", ".join(str(m) for m in bucket.milestones) + " }"

    # Highest expansion tier present among this bucket's recipes.
    _EXP_ORDER = {"VANILLA": 1, "TBC": 2, "WOTLK": 3, "CATA": 4, "MOP": 5, "SOD": 12}
    max_exp = bucket.fixed_expansion or max(
        (r["expansion"] for r in recipes),
        key=lambda e: _EXP_ORDER.get(e, 0), default="VANILLA")

    lines.append(f'CraftLib:RegisterProfession("{prof_key}", {{')
    lines.append(f"    id = C.PROFESSION_ID.{prof_constant},")
    lines.append(f'    name = "{prof_name}",')
    lines.append(f"    expansion = C.EXPANSION.{max_exp},")
    lines.append(f'    profile = "{profile}",')  # runtime load-guard tag; generalizes the old SoD-only flavor field
    lines.append(f"    milestones = {milestones},")
    specializations = profession_specializations(recipes)
    if specializations:
        listed = ", ".join(_specialization_lua(s) for s in specializations)
        lines.append(f"    specializations = {{ {listed} }},")
    lines.append("    recipes = recipes,")
    lines.append("})")
    lines.append("")

    return "\n".join(lines)


def gate_profession(recipes: list[dict], skipped: list[dict], profession: Profession, bucket,
                    bucket_sources: Path, output_file: Path,
                    sources: dict | None = None, ranks: dict | None = None) -> bool:
    """Review report + coverage gate; True when the Lua is to be written.

    sources: the profession's sources, whose resolver notes the review lists.
    ranks: spell id -> DB2 (yellow, gray), for the gap check of a bucket that counts only
    the skill points an excluded recipe could cover (gap_skill_up_only).
    WHY the review files are written before the gate raises: a failing profession is
    exactly the one whose excluded recipes a human has to read.
    """
    if bucket.review_policy != "exclude" and bucket.coverage_floor is None:
        return True   # the Classic buckets: no review report, no gate
    excluded = [(r["id"], r["name"], r.get("reason", "unknown")) for r in skipped]
    cap = max(bucket.milestones)
    possible = (review_report.skill_up_ranges(excluded, sources, ranks, cap)
                if bucket.gap_skill_up_only else None)
    cov = review_report.coverage(recipes, excluded, cap, possible)
    held = profession.folder in bucket.held_back
    if bucket.review_policy == "exclude":
        review_dir = bucket_sources / "review"
        review_report.write_profession(
            review_dir, profession.folder,
            review_report.profession_data(cov, held, recipes, excluded, bucket,
                                          review_report.source_notes(sources)))
        atomic_write_text(bucket_sources / "REVIEW.md", review_report.render(review_dir, bucket))
    failures = review_report.gate_failures(cov, bucket)
    where = f"bucket '{bucket.key}' {profession.name}"
    if held:
        if not failures and bucket.coverage_floor is not None:
            print(f"WARNING: {where} passes the coverage gate (share {cov.share:.3f}, largest "
                  f"gap {cov.max_gap}) but is in held_back; remove it from held_back to ship it",
                  file=sys.stderr)
        print(f"{where} held back: {output_file} not written", file=sys.stderr)
        if output_file.exists():
            # Not deleted (a generate run never removes files), but a stale file would
            # ship data the gate no longer stands behind.
            print(f"WARNING: {output_file} is left from an earlier run; delete it", file=sys.stderr)
        return False
    if failures:
        raise GenerateError(f"{where} fails the coverage gate: {'; '.join(failures)}; "
                            f"see {bucket_sources / 'REVIEW.md'}, align the data, or list "
                            f"the profession in the registry's held_back")
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate CraftLib recipes from DB2")
    add_bucket_argument(parser)
    parser.add_argument("--version", help="DB2 build version (default: the bucket's pinned build)")
    parser.add_argument("--data-dir", type=Path, default=REPO_ROOT / "vendor" / "db2-parser" / "artifacts",
                        help="DB2 artifacts directory")
    parser.add_argument("--sources-dir", type=Path, default=REPO_ROOT / "Data" / "Sources",
                        help="Directory holding <Bucket>/<Prof>.json, removed_recipes.json, vendor_reagents.json")
    parser.add_argument("--output-dir", type=Path, default=REPO_ROOT / "Data",
                        help="Output directory for Lua files")
    parser.add_argument("--profession", help="Generate only this profession (optional)")
    parser.add_argument("--vendor-prices-only", action="store_true",
                        help="Emit only Data/<Bucket>/VendorPrices.lua (skips recipe generation)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    bucket = get_bucket(args.bucket)
    version = args.version or bucket.build
    data_dir = args.data_dir / version
    if not data_dir.exists():
        print(f"ERROR: bucket '{bucket.key}': data directory not found: {data_dir}", file=sys.stderr)
        return 1

    if args.profession:
        try:
            professions = [bucket.profession(args.profession)]
        except UnknownProfessionError as e:
            print(f"Unknown profession: {e}", file=sys.stderr)
            return 1
    else:
        professions = [PROFESSIONS[f] for f in bucket.professions]

    try:
        # Vendor-price emission is DECOUPLED from recipe generation on purpose: it has a
        # different input (the curated allowlist + ItemSparse only) and must NOT trigger a
        # full recipe regen (which could drift the committed Recipes.lua).
        if args.vendor_prices_only:
            emit_vendor_prices(load_item_details(data_dir, bucket), bucket, args.output_dir,
                               args.sources_dir / "vendor_reagents.json")
            return 0

        data = load_all_data(data_dir, bucket)
        indexes = build_indexes(data, bucket)
        indexes["trivial_ranks"] = build_trivial_ranks(data)
        indexes["specialization_facts"] = load_specialization_facts(args.sources_dir, bucket)
        warn_unused_facts(indexes["specialization_facts"], args.sources_dir / bucket.folder, bucket)
        print(f"Built indexes: {len(indexes['spell_names'])} spells, "
              f"{len(indexes['item_names'])} items, "
              f"{len(indexes['recipe_items'])} recipe items", file=sys.stderr)

        # Canaries run once, before anything is written: a broken join must not
        # produce a plausible-looking partial output.
        result = db2.measure_canaries(
            data["SkillLineAbility"], {PROFESSIONS[f].skill_line for f in bucket.professions},
            indexes["crafted_items"], indexes["spell_reagents"], indexes["recipe_items"])
        db2.check_canaries(bucket, result, version)

        removed_spells = load_removed(args.sources_dir, bucket)
        bucket_sources = args.sources_dir / bucket.folder
        exceptions_path = args.sources_dir / "generate_exceptions.json"
        exceptions = load_exceptions(exceptions_path, bucket)
        if not bucket.milestones_verified:
            # Every recipe range and the coverage cap rest on these; say so on every run
            # until an in-game capture confirms them (REVIEW.md says it too).
            print(f"NOTE: bucket '{bucket.key}' milestones "
                  f"({', '.join(str(m) for m in bucket.milestones)}) not yet confirmed in game",
                  file=sys.stderr)

        for profession in professions:
            verified_sources = load_verified_sources(bucket_sources, profession.name)
            if verified_sources is None and bucket.review_policy == "exclude":
                # WHY before anything is written: without a sources file every recipe reads
                # "not in sources", and the tracked review files would report that as data.
                raise GenerateError(f"bucket '{bucket.key}': no sources file for {profession.name} "
                                    f"in {bucket_sources}; run the pipeline's extract and enrich "
                                    f"steps first")
            if verified_sources:
                print(f"Loaded {len(verified_sources)} verified sources for {profession.name}", file=sys.stderr)

            used: set[str] = set()
            recipes, skipped = extract_recipes(
                data, indexes, profession, bucket, verified_sources,
                removed_spells.get(profession.name, set()), exceptions, used)

            if skipped:
                print(f"Skipped {len(skipped)} recipes for {profession.name}:", file=sys.stderr)
                for r in skipped:
                    print(f"  - {r['id']}: {r['name']} ({r.get('reason', 'unknown')})", file=sys.stderr)

            # WHY stale-entry warnings: an exception that no longer fires means the data was
            # aligned (or the spell left the sources); keeping it would hide a future regression.
            for category, entries in (("exclude", exceptions.exclude),
                                      ("reagentless", exceptions.reagentless),
                                      ("shipNeedsReview", exceptions.ship_needs_review)):
                for spell, _reason in entries.items():
                    if spell in (verified_sources or {}) and spell not in used:
                        nm = (verified_sources[spell] or {}).get("name", "?")
                        print(f"WARNING: generate_exceptions.json {bucket.key}/{category} spell "
                              f"{spell} ({nm}) is no longer needed", file=sys.stderr)

            output_file = args.output_dir / bucket.folder / profession.folder / "Recipes.lua"
            if not gate_profession(recipes, skipped, profession, bucket, bucket_sources,
                                   output_file, verified_sources, indexes["trivial_ranks"]):
                continue

            if not recipes:
                raise GenerateError(f"bucket '{bucket.key}': no recipes emitted for {profession.name}; "
                                    f"check its sources and exceptions")

            lua_code = generate_lua(recipes, profession, bucket)
            output_file.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(output_file, lua_code)
            print(f"Generated {output_file}: {len(recipes)} recipes", file=sys.stderr)
    except (ValueError, ColumnContractError, CanaryError, FileNotFoundError) as e:
        # Always name the bucket (vanilla and sod share one DB2 build); GenerateErrors already do.
        msg = str(e)
        print(f"ERROR: {msg if f'bucket {chr(39)}{bucket.key}{chr(39)}' in msg else f'bucket {chr(39)}{bucket.key}{chr(39)}: {msg}'}",
              file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
