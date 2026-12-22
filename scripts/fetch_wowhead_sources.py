#!/usr/bin/env python3
"""Fetch recipe data from Wowhead spell pages.

Single-pass: fetches each spell page once, extracts ALL data:
- Difficulty colors (orange/yellow/green/gray)
- Source type resolution (TRAINER/VENDOR/DROP/QUEST/STARTER)
- Trainer reclassification (VENDOR/DROP -> TRAINER if trainable)
- Comprehensive wowhead metadata (reagents, creates, taughtBy NPCs)

Usage:
    python fetch_wowhead_sources.py --bucket tbc --profession Engineering
    python fetch_wowhead_sources.py --bucket tbc --profession Engineering --dry-run
    python fetch_wowhead_sources.py --bucket tbc --profession Engineering --spells 3922 3923
    python fetch_wowhead_sources.py --bucket tbc --profession Engineering --force
    python fetch_wowhead_sources.py --bucket forever --profession Mining --inspect
        [--pages-dir <folder>] [--offline] [--refetch]

The bucket registry decides the route: listview buckets fetch one profession
page, per-spell buckets fetch every spell page. A wiki-enriched bucket (Forever) is never
written by this command: --inspect only prints what its listview page carries next to the
resolved sources (see inspect_listview), reading the page through wowhead.PageStore.
"""

import argparse
import gzip
import json
import re
import sys
import time
import urllib.request
import urllib.error
from datetime import date
from pathlib import Path

import wowhead
from buckets import UnknownProfessionError, add_bucket_argument, get_bucket
from pipeline_io import InputFileError, atomic_write_json, load_json
from polite import RECORD_NAME, FetchRecord, HostBlockedError

REPO_ROOT = Path(__file__).resolve().parent.parent


def _fetch_page(url: str, retries: int = 3) -> str | None:
    """Fetch a web page (gzip-aware, retry on transient 403/503).

    Headers live in wowhead.HEADERS (the CloudFront WAF needs the full browser set).
    """
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=wowhead.HEADERS)
            with urllib.request.urlopen(req, timeout=30) as response:
                body = response.read()
                if (response.headers.get("Content-Encoding") or "") == "gzip":
                    body = gzip.decompress(body)
                text = body.decode("utf-8")
                if wowhead.is_challenge(text):
                    # WHY: urllib reports the challenge's HTTP 202 as success, and its body
                    # would parse as a page without any recipe. Never retried or worked
                    # around; save the page from a browser instead.
                    print(f"  {url} answered with a JavaScript challenge, not the page",
                          file=sys.stderr)
                    return None
                return text
        except urllib.error.HTTPError as e:
            if e.code in (403, 503) and attempt < retries - 1:
                time.sleep(2 * (attempt + 1))  # back off; Wowhead WAF cold-start
                continue
            print(f"  Error fetching {url}: {e}", file=sys.stderr)
            return None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            print(f"  Error fetching {url}: {e}", file=sys.stderr)
            return None
    return None


def _extract_spell_data(content: str, spell_id: int) -> dict | None:
    """Extract the g_spells data blob for a spell from page content.

    Wowhead embeds spell data as:
        $.extend(g_spells[SPELL_ID], {"key":value,...});

    Returns the parsed dict or None if not found.
    """
    # Pattern: $.extend(g_spells[SPELL_ID], {JSON_OBJECT});
    pattern = wowhead.g_spells_extend_pattern(spell_id)
    match = re.search(pattern, content)
    if match:
        raw = match.group(1)
        for text in [raw, wowhead.fix_js_object(raw)]:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                continue

    # Fallback: inline object assignment
    # g_spells[SPELL_ID] = {JSON_OBJECT};
    pattern2 = rf'g_spells\[{spell_id}\]\s*=\s*(\{{[^;]*?\}})\s*;'
    match2 = re.search(pattern2, content)
    if match2:
        raw = match2.group(1)
        for text in [raw, wowhead.fix_js_object(raw)]:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                continue

    return None


def _extract_listview_spells(content: str) -> dict[int, dict]:
    """Parse the embedded `var listviewspells = [ ... ];` array.

    Returns {spell_id: row_dict}. Each row carries (when present): colors
    [orange,yellow,green,gray], learnedat, reagents, creates, source, seasonId,
    phaseId, nskillup, quality. Non-craft profession-rank rows lack `colors`.
    """
    match = re.search(r"var listviewspells = (\[.*?\]);", content, re.DOTALL)
    if not match:
        return {}
    raw = match.group(1)
    for text in (raw, wowhead.fix_js_object(raw)):
        try:
            rows = json.loads(text)
            break
        except json.JSONDecodeError:
            rows = None
    if not rows:
        return {}
    out: dict[int, dict] = {}
    for row in rows:
        if isinstance(row, dict) and "id" in row:
            out[int(row["id"])] = row
    return out


def _extract_taught_by_npcs(content: str) -> list[dict]:
    """Extract NPC trainer data from the taught-by-npc Listview."""
    pattern = r"id:\s*'taught-by-npc'[^]]*?data:\s*(\[.*?\])\s*\}"
    match = re.search(pattern, content, re.DOTALL)
    if not match:
        return []

    try:
        npc_list = json.loads(match.group(1))
    except json.JSONDecodeError:
        return []

    result = []
    for npc in npc_list:
        if not isinstance(npc, dict):
            continue

        npc_id = npc.get("id")
        name = npc.get("name", "")
        react = npc.get("react", [])

        if not npc_id or not name:
            continue

        ally = react[0] if len(react) > 0 else None
        horde = react[1] if len(react) > 1 else None

        if ally and horde:
            faction = "Neutral"
        elif ally:
            faction = "Alliance"
        elif horde:
            faction = "Horde"
        else:
            faction = "Neutral"

        result.append({"npcId": npc_id, "name": name, "faction": faction})

    return result


def fetch_wowhead_spell(spell_id: int, bucket) -> dict | None:
    """Fetch comprehensive spell data from Wowhead HTML page.

    Returns dict with all available data:
        orange, yellow, green, gray: difficulty thresholds (or None if not found)
        wowhead: {source, trainingCost, learnedAt, numSkillUps, quality,
                  reagents, creates, taughtBy, fetchedAt}

    Returns None on complete failure (page not found / network error).
    """
    url = wowhead.spell_url(bucket, spell_id)
    content = _fetch_page(url)
    if not content:
        return None

    result = {}

    # Extract the g_spells data blob — this is the authoritative source
    spell_data = _extract_spell_data(content, spell_id)

    if spell_data:
        # Difficulty (colors array: [orange, yellow, green, gray])
        colors = spell_data.get("colors")
        if colors and len(colors) == 4:
            result["orange"] = colors[0]
            result["yellow"] = colors[1]
            result["green"] = colors[2]
            result["gray"] = colors[3]

        # Wowhead comprehensive data — only store fields that exist
        wowhead = {}

        if "source" in spell_data:
            wowhead["source"] = spell_data["source"]

        if "trainingcost" in spell_data:
            wowhead["trainingCost"] = spell_data["trainingcost"]

        if "learnedat" in spell_data:
            wowhead["learnedAt"] = spell_data["learnedat"]

        if "nskillup" in spell_data:
            wowhead["numSkillUps"] = spell_data["nskillup"]

        if "quality" in spell_data:
            wowhead["quality"] = spell_data["quality"]

        if "reagents" in spell_data:
            wowhead["reagents"] = spell_data["reagents"]

        if "creates" in spell_data:
            wowhead["creates"] = spell_data["creates"]

        wowhead["fetchedAt"] = date.today().isoformat()
        result["wowhead"] = wowhead

    # No fallback regex — if _extract_spell_data fails, we report failure
    # rather than guessing from unreliable regex matches

    # Extract taught-by NPC data (separate from g_spells blob)
    taught_by = _extract_taught_by_npcs(content)
    if taught_by:
        if "wowhead" not in result:
            result["wowhead"] = {"fetchedAt": date.today().isoformat()}
        result["wowhead"]["taughtBy"] = taught_by

    return result if result else None


def _resolve_source(recipe: dict, wh: dict) -> dict | None:
    """Resolve source type from Wowhead spell page data.

    Policy: if trainable, always classify as TRAINER. REPUTATION stays
    authoritative (DB2 faction data). Beyond resolving PENDING sources, an
    over-confident DB2 QUEST guess is demoted when Wowhead's acquisition array
    contradicts it (CRAFTED=1 is ignored as evidence). Over-confident DB2 TRAINER
    guesses are NOT demoted here — they lack a recipe itemId; cross-bucket
    reconciliation and verify_trainer_sources.py handle those.

    Returns a new source dict with WOWHEAD certainty, or None if no change.
    """
    existing_source = recipe.get("source", {})
    if existing_source.get("certainty") == "CROSS" or \
       existing_source.get("reviewReason") == "cross-bucket-uncorroborated":
        return None  # reconcile's cross-bucket outputs are authoritative; do not overwrite
    existing_type = existing_source.get("type", "")
    existing_cert = existing_source.get("certainty", "")

    # Hand-verified sources outrank a Wowhead trainer signal (same rule as extract's
    # preservation); otherwise the per-spell trainer audit would overwrite MANUAL ones.
    if existing_cert == "MANUAL":
        return None

    # Don't reclassify REPUTATION — DB2 faction data is authoritative.
    if existing_type == "REPUTATION":
        return None

    source_types = wh.get("source", [])
    has_training_cost = "trainingCost" in wh
    has_trainer_source = wowhead.TRAINER in source_types

    # Policy: if trainable, always classify as TRAINER.
    if has_training_cost or has_trainer_source:
        new_source = {"type": "TRAINER", "certainty": "WOWHEAD"}
        if "trainingCost" in wh:
            new_source["trainingCost"] = wh["trainingCost"]
        return new_source

    # Reclassify when the source is still PENDING, or an over-confident DB2 QUEST.
    demotable = (existing_cert == "PENDING"
                 or (existing_type == "QUEST" and existing_cert == "DB2"))
    meaningful = [c for c in source_types if c != wowhead.CRAFTED]  # CRAFTED is not acquisition
    if not (demotable and meaningful):
        return None

    item_id = existing_source.get("itemId")
    if 5 in source_types:  # VENDOR (needs cost)
        cost = existing_source.get("cost")
        if cost is None:
            print(f"  WARNING: cannot demote to VENDOR without cost "
                  f"(type={existing_type}, itemId={item_id}); left unchanged", file=sys.stderr)
            return None
        return {"type": "VENDOR", "certainty": "WOWHEAD", "itemId": item_id, "cost": cost}
    if 2 in source_types:  # DROP
        return {"type": "DROP", "certainty": "WOWHEAD", "itemId": item_id}
    if 4 in source_types:  # QUEST
        return {"type": "QUEST", "certainty": "WOWHEAD", "itemId": item_id}
    if 10 in source_types:  # STARTER
        return {"type": "STARTER", "certainty": "WOWHEAD"}
    if 7 in source_types:  # DISCOVERY
        return {"type": "DISCOVERY", "certainty": "WOWHEAD"}

    if existing_cert == "PENDING":
        print(f"  WARNING: PENDING recipe has unrecognized Wowhead sources: {source_types}", file=sys.stderr)
        return {"type": "UNKNOWN", "certainty": "WOWHEAD", "wowheadSources": source_types}
    return None


def _difficulty_from_colors(colors: list[int], expansion: str) -> dict:
    """Map a Wowhead colors array [orange,yellow,green,gray] to a difficulty dict."""
    return {
        "orange": colors[0], "yellow": colors[1], "green": colors[2], "gray": colors[3],
        "certainty": "WOWHEAD", "expansion": expansion,
    }


def process_profession_listview(sources_file, profession, bucket, dry_run: bool) -> int:
    """One-request-per-profession Wowhead pass.

    Fills difficulty + seasonId/phaseId + resolves source for every recipe in the
    Sources JSON using a single profession-listview page.
    """
    data = load_json(sources_file)

    url = wowhead.listview_url(bucket, profession)
    print(f"Fetching listview: {url}", file=sys.stderr)
    content = _fetch_page(url)
    if not content:
        print("  FAILED to fetch profession page", file=sys.stderr)
        return 2

    listview = _extract_listview_spells(content)
    print(f"  Listview rows: {len(listview)}", file=sys.stderr)
    matched = sum(1 for sid in data["recipes"] if int(sid) in listview)
    # WHY fail here: a bot-challenge or redesigned page parses to zero rows (or rows that
    # are not this profession's), which used to read as "nothing to enrich" and exit 0,
    # so a whole bucket went green without one Wowhead value.
    if not listview:
        print(f"  ERROR: bucket '{bucket.key}': no listview rows parsed from {url} "
              f"(blocked, challenge page or changed page layout)", file=sys.stderr)
        return 2
    if data["recipes"] and matched == 0:
        print(f"  ERROR: bucket '{bucket.key}': none of the {len(data['recipes'])} recipes in "
              f"{sources_file} appear in the {len(listview)} listview rows of {url}",
              file=sys.stderr)
        return 2
    if dry_run:
        print(f"  Dry run - {len(data['recipes'])} recipes in sources, {matched} matched.",
              file=sys.stderr)
        return 0

    filled, missing, seasonal = 0, [], 0
    for spell_id, recipe in data["recipes"].items():
        row = listview.get(int(spell_id))
        if not row:
            missing.append(spell_id)
            continue
        colors = row.get("colors")
        if colors and len(colors) == 4:
            recipe["difficulty"] = _difficulty_from_colors(colors, bucket.key)
            filled += 1
        # Capture SoD flag + comprehensive wowhead data
        wh = recipe.setdefault("wowhead", {})
        for src, dst in (("learnedat", "learnedAt"), ("nskillup", "numSkillUps"),
                         ("quality", "quality"), ("reagents", "reagents"),
                         ("creates", "creates"), ("source", "source"),
                         ("trainingcost", "trainingCost")):
            if src in row:
                wh[dst] = row[src]
        wh["fetchedAt"] = date.today().isoformat()
        if row.get("seasonId"):
            recipe["seasonId"] = row["seasonId"]
            seasonal += 1
        if row.get("phaseId"):
            recipe["phaseId"] = row["phaseId"]
        new_source = _resolve_source(recipe, wh)
        if new_source:
            recipe["source"] = new_source

    atomic_write_json(sources_file, data)

    print(f"  Filled difficulty: {filled}; seasonal(seasonId): {seasonal}; "
          f"no listview match: {len(missing)}", file=sys.stderr)
    if missing:
        print(f"  Unmatched spell ids (check removed_recipes / per-spell): {missing[:20]}",
              file=sys.stderr)

    # Residual: recipes still PENDING (listview lacked source[]) -> per-spell fallback.
    # generate_recipes.py raises on PENDING sources, so resolve them here.
    # WHY skip seasonal ones on an exclude_seasonal bucket: generate drops them and
    # assert_no_pending ignores them there, so fetching them only adds requests that
    # can fail the run for recipes the bucket never ships.
    residual = [int(sid) for sid, r in data["recipes"].items()
                if r.get("source", {}).get("certainty") == "PENDING"
                and not (bucket.exclude_seasonal and r.get("seasonId"))]
    if residual:
        print(f"  Residual PENDING sources: {len(residual)} -> per-spell fallback", file=sys.stderr)
        # Propagate the result: a failed residual fetch used to leave PENDING
        # sources behind while the run exited 0.
        return process_profession(sources_file, False, residual, bucket, force=False)
    return 0


def _needs_fetch(recipe: dict, force: bool) -> bool:
    """Determine if a recipe needs Wowhead data fetched."""
    if force:
        return True

    difficulty = recipe.get("difficulty", {})
    source = recipe.get("source", {})

    # Need difficulty data
    if difficulty.get("certainty") != "WOWHEAD":
        return True

    # Need source resolution (PENDING)
    if source.get("certainty") == "PENDING":
        return True

    # Need trainer audit (VENDOR/DROP without wowhead source data)
    if source.get("type") in ("VENDOR", "DROP") and not recipe.get("wowhead", {}).get("source"):
        return True

    return False


def process_profession(
    sources_file: Path,
    dry_run: bool,
    specific_spells: list[int] | None,
    bucket,
    force: bool = False,
) -> int:
    """Single-pass Wowhead data fetch for a profession.

    For each recipe needing data, fetches the spell page and extracts:
    - Difficulty (orange/yellow/green/gray)
    - Source type resolution (TRAINER/VENDOR/DROP/QUEST)
    - Comprehensive wowhead data (reagents, creates, quality, NPCs)
    """
    data = load_json(sources_file)

    # Find recipes that need fetching
    recipes_to_fetch = []
    for spell_id, recipe in data["recipes"].items():
        if specific_spells and int(spell_id) not in specific_spells:
            continue

        if specific_spells or _needs_fetch(recipe, force):
            recipes_to_fetch.append((spell_id, recipe))

    if not recipes_to_fetch:
        print("All recipes already have complete Wowhead data.", file=sys.stderr)
        return 0

    # Categorize what needs fetching for reporting
    needs_difficulty = sum(
        1 for _, r in recipes_to_fetch
        if r.get("difficulty", {}).get("certainty") != "WOWHEAD"
    )
    needs_source = sum(
        1 for _, r in recipes_to_fetch
        if r.get("source", {}).get("certainty") == "PENDING"
    )
    needs_audit = sum(
        1 for _, r in recipes_to_fetch
        if r.get("source", {}).get("type") in ("VENDOR", "DROP")
        and not r.get("wowhead", {}).get("source")
    )

    print(f"Found {len(recipes_to_fetch)} recipes to fetch:", file=sys.stderr)
    print(f"  Need difficulty:    {needs_difficulty}", file=sys.stderr)
    print(f"  Need source (PENDING): {needs_source}", file=sys.stderr)
    print(f"  Need trainer audit: {needs_audit}", file=sys.stderr)

    if dry_run:
        for spell_id, recipe in recipes_to_fetch[:20]:
            src = recipe.get("source", {})
            diff = recipe.get("difficulty", {})
            status = []
            if diff.get("certainty") != "WOWHEAD":
                status.append("no-difficulty")
            if src.get("certainty") == "PENDING":
                status.append("PENDING")
            if src.get("type") in ("VENDOR", "DROP") and not recipe.get("wowhead", {}).get("source"):
                status.append(f"audit-{src['type']}")
            print(f"  - {recipe['name']} (spell {spell_id}) [{', '.join(status)}]", file=sys.stderr)
        if len(recipes_to_fetch) > 20:
            print(f"  ... and {len(recipes_to_fetch) - 20} more", file=sys.stderr)
        print("\nDry run - no changes made.", file=sys.stderr)
        return 0

    # Process
    print("\nFetching from Wowhead...", file=sys.stderr)
    updated = 0
    reclassified = 0
    no_colors = []
    failed = 0

    for spell_id, recipe in recipes_to_fetch:
        src_type = recipe.get("source", {}).get("type", "?")
        print(f"  Spell {spell_id} ({recipe['name']}, {src_type})...", file=sys.stderr, end=" ")

        wowhead_data = fetch_wowhead_spell(int(spell_id), bucket)
        if not wowhead_data:
            print("FAILED (no data)", file=sys.stderr)
            failed += 1
            continue

        # Update difficulty if we got colors
        if wowhead_data.get("yellow") is not None:
            data["recipes"][spell_id]["difficulty"] = {
                "orange": wowhead_data["orange"],
                "yellow": wowhead_data["yellow"],
                "green": wowhead_data["green"],
                "gray": wowhead_data["gray"],
                "certainty": "WOWHEAD",
                "expansion": bucket.key,
            }
        else:
            no_colors.append({"spell_id": spell_id, "name": recipe["name"]})

        # Store comprehensive wowhead data
        if "wowhead" in wowhead_data:
            data["recipes"][spell_id]["wowhead"] = wowhead_data["wowhead"]

            # Resolve source from spell page data
            wh = wowhead_data["wowhead"]
            new_source = _resolve_source(recipe, wh)
            if new_source:
                old_type = recipe.get("source", {}).get("type", "?")
                data["recipes"][spell_id]["source"] = new_source
                if new_source["type"] != old_type:
                    print(f"{old_type} -> {new_source['type']}", file=sys.stderr, end=" ")
                    reclassified += 1

        # Print status
        if wowhead_data.get("yellow") is not None:
            print(f"OK {wowhead_data['orange']}/{wowhead_data['yellow']}/{wowhead_data['green']}/{wowhead_data['gray']}", file=sys.stderr)
        else:
            print("NO_COLORS (likely removed)", file=sys.stderr)

        updated += 1

        # Save progress every 10 items
        if updated % 10 == 0:
            atomic_write_json(sources_file, data)
            print(f"  [Saved: {updated} fetched, {reclassified} reclassified]", file=sys.stderr)

        # Rate limit
        time.sleep(0.5)

    # Write back
    if updated > 0:
        atomic_write_json(sources_file, data)

    # Summary
    print(f"\nComplete for {sources_file.stem}:", file=sys.stderr)
    print(f"  Fetched:       {updated}", file=sys.stderr)
    print(f"  Reclassified:  {reclassified}", file=sys.stderr)
    print(f"  No colors:     {len(no_colors)}", file=sys.stderr)
    print(f"  Failed:        {failed}", file=sys.stderr)

    if no_colors:
        print(f"\nRecipes with NO difficulty colors (likely removed, add to removed_recipes.json):", file=sys.stderr)
        for r in no_colors:
            print(f"  - spell {r['spell_id']}: {r['name']}", file=sys.stderr)

    if failed > 0:
        return 2

    return 0


def _ids(ids, limit: int = 12) -> str:
    ids = sorted(ids, key=int)
    more = f", +{len(ids) - limit} more" if len(ids) > limit else ""
    return ", ".join(str(i) for i in ids[:limit]) + more


def inspect_listview(sources_file: Path, profession, bucket, store) -> int:
    """Print what the profession's listview page carries, next to the sources; write nothing.

    For a bucket whose sources are resolved without Wowhead (Forever), this is the check
    to run before anything relies on listview facts: whether the page has the profession's
    recipes, whether its thresholds equal DB2's, and what `learnedat` means there. It
    equals the teaching item's rank on item-taught recipes if it is a learn skill at all;
    on trainer recipes a value below yellow is real trainer data, while one equal to
    yellow everywhere is only the first threshold repeated.
    """
    url = wowhead.listview_url(bucket, profession)
    page = store.get(url)
    if page is None:
        why = ("it answered with a JavaScript challenge" if store.challenged
               else store.failed.get(wowhead.page_key(url))
               or "not saved or cached, and --offline was given")
        print(f"ERROR: bucket '{bucket.key}': no page for {url}: {why}. Save it from a "
              f"browser and pass --pages-dir <folder>.", file=sys.stderr)
        return 2
    if wowhead.is_challenge(page.text):
        print(f"ERROR: bucket '{bucket.key}': the {page.origin} copy of {url} is a "
              f"JavaScript challenge page, not the listview", file=sys.stderr)
        return 2
    rows = _extract_listview_spells(page.text)
    if not rows:
        print(f"ERROR: bucket '{bucket.key}': no listview (var listviewspells) in the "
              f"{page.origin} copy of {url}; the page format may have changed", file=sys.stderr)
        return 2

    recipes = load_json(sources_file)["recipes"]
    have = lambda key: sum(1 for r in rows.values() if key in r)   # noqa: E731
    print(f"{url} [{page.origin}, {page.fetched}]")
    print(f"  rows {len(rows)}: colors {have('colors')}, learnedat {have('learnedat')}, "
          f"source {have('source')}, trainingcost {have('trainingcost')}, "
          f"creates {have('creates')}")
    on_page = [sid for sid in recipes if int(sid) in rows]
    missing = [sid for sid in recipes if int(sid) not in rows]
    print(f"  recipes in the sources {len(recipes)}: on the page {len(on_page)}, not on the "
          f"page {len(missing)}" + (f" ({_ids(missing)})" if missing else ""))
    extra = [sid for sid in rows if str(sid) not in recipes and "colors" in rows[sid]]
    print(f"  on the page but not in the sources: {len(extra)}"
          + (f" ({_ids(extra)})" if extra else ""))

    thresholds, item_equal, item_differ = [], [], []
    below = equal = above = 0
    compared = 0
    for sid in on_page:
        row, recipe = rows[int(sid)], recipes[sid]
        difficulty = recipe.get("difficulty") or {}
        source = recipe.get("source") or {}
        colors = row.get("colors")
        if not difficulty or not isinstance(colors, list) or len(colors) != 4:
            continue
        compared += 1
        if (colors[1], colors[3]) != (difficulty.get("yellow"), difficulty.get("gray")):
            thresholds.append(f"{sid} {colors[1]}/{colors[3]} vs "
                              f"{difficulty.get('yellow')}/{difficulty.get('gray')}")
        learned = row.get("learnedat")
        if type(learned) is not int:
            continue
        if difficulty.get("orangeFrom") == "ITEM":
            if learned == difficulty["orange"]:
                item_equal.append(sid)
            else:
                item_differ.append(f"{sid} {learned} vs {difficulty['orange']}")
        elif source.get("type") in ("TRAINER", "STARTER"):
            yellow = difficulty.get("yellow")
            below, equal, above = (below + (learned < yellow), equal + (learned == yellow),
                                   above + (learned > yellow))
    print(f"  yellow/gray equal to DB2 on {compared - len(thresholds)} of {compared}"
          + (f" (differs: {'; '.join(thresholds[:12])})" if thresholds else ""))
    items = len(item_equal) + len(item_differ)
    print(f"  item-taught, learn skill from the item rank: learnedat equal on "
          f"{len(item_equal)} of {items}"
          + (f" (differs: {'; '.join(item_differ[:12])})" if item_differ else ""))
    print(f"  trainer or automatic: learnedat below yellow {below}, equal to yellow {equal}, "
          f"above {above}")
    codes: dict[int, int] = {}
    for sid in on_page:
        for code in rows[int(sid)].get("source") or ():
            codes[code] = codes.get(code, 0) + 1
    print("  source codes: " + (", ".join(f"{c} x{n}" for c, n in sorted(codes.items()))
                                or "none"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch recipe data from Wowhead (single-pass: difficulty + source + trainer audit)"
    )
    add_bucket_argument(parser)
    parser.add_argument("--profession", required=True, help="Profession name, key or folder")
    parser.add_argument("--sources-dir", type=Path, default=REPO_ROOT / "Data" / "Sources",
                        help="Base sources directory (bucket folder added automatically)")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be fetched")
    parser.add_argument("--spells", type=int, nargs="+", help="Specific spell IDs to fetch")
    parser.add_argument("--force", action="store_true", help="Re-fetch all recipes even if already verified")
    parser.add_argument("--inspect", action="store_true",
                        help="print what the profession's listview page carries next to the "
                             "sources and write nothing (the page: --pages-dir, else the "
                             "page cache, else one polite request)")
    parser.add_argument("--pages-dir", type=Path,
                        help="with --inspect: folder of pages saved from a browser")
    parser.add_argument("--offline", action="store_true",
                        help="with --inspect: never request; saved and cached pages only")
    parser.add_argument("--refetch", action="store_true",
                        help="with --inspect: request the page again even when it is cached")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    bucket = get_bucket(args.bucket)
    try:
        profession = bucket.profession(args.profession)
    except UnknownProfessionError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    sources_file = args.sources_dir / bucket.folder / f"{profession.folder}.json"
    if not sources_file.exists():
        print(f"ERROR: bucket '{bucket.key}': sources file not found: {sources_file}", file=sys.stderr)
        print("Run extract_db2_sources.py first.", file=sys.stderr)
        return 2

    if not args.inspect and (args.pages_dir or args.offline or args.refetch):
        # The fetch routes below do not read pages through the store: silently ignoring
        # --offline would fetch and rewrite the sources anyway.
        print("ERROR: --pages-dir, --offline and --refetch only apply with --inspect",
              file=sys.stderr)
        return 1

    try:
        if args.inspect:
            try:
                wowhead.profession_slug(profession)
                store = wowhead.PageStore(
                    args.sources_dir / bucket.folder / ".wowhead_cache",
                    saved_dir=args.pages_dir, offline=args.offline, force=args.refetch,
                    build=bucket.build, record=FetchRecord(
                        args.sources_dir / bucket.folder / RECORD_NAME))
            except (ValueError, FileNotFoundError) as e:
                print(f"ERROR: bucket '{bucket.key}': {e}", file=sys.stderr)
                return 1
            try:
                return inspect_listview(sources_file, profession, bucket, store)
            except HostBlockedError as e:
                print(f"ERROR: this machine's network does not allow the request:\n{e}",
                      file=sys.stderr)
                return 2
        if bucket.enrich == "wiki":
            # Its sources are resolved by the wiki step (DB2, guides, wiki, captures); the
            # routes below would overwrite every source and difficulty with Wowhead's.
            print(f"ERROR: bucket '{bucket.key}' is resolved by fetch_wiki_sources.py; this "
                  f"command only inspects its listview pages (--inspect)", file=sys.stderr)
            return 1
        if bucket.enrich == "wowhead-listview":
            try:
                wowhead.profession_slug(profession)
            except ValueError as e:
                print(f"ERROR: bucket '{bucket.key}': {e}", file=sys.stderr)
                return 1
            return process_profession_listview(sources_file, profession, bucket, args.dry_run)

        return process_profession(sources_file, args.dry_run, args.spells, bucket, args.force)
    except InputFileError as e:   # the sources file is read before any fetch or write
        print(f"ERROR: bucket '{bucket.key}': {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
