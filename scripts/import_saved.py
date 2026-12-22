#!/usr/bin/env python3
"""Import what the leveling addon saved in game as tracked in-game captures.

The addon that uses this library keeps, in its saved-variables file, what the client showed
its player: each opened profession's recipe list with the build it was read on, the recipes
the characters have learned, and the trainers visited with the recipes they offered. Copy
that file out of WTF/Account/<account>/SavedVariables/ and run:

    python3 scripts/import_saved.py --bucket forever --input LazyProf.lua

It is read as text (lua_data), never run. Output, one file per profession, merged into what
import_probe.py writes there: <sources-dir>/<Bucket>/ingame/<Profession>.json

    recipes   spell id -> {name, learned}: the client's recipe list, replaced by a newer one.
              It is the client's own table (measured on 1.60.1.71542: the same recipes and
              reagents as the build's DB2), so a recipe in it exists in the client data;
              only `learned` proves that it can be had.
    learned   spell ids some character knows
    taught    spell id -> {trainers, seenCost}: a trainer was seen offering it. seenCost is
              what that character paid, reputation discount included, so it is kept here and
              never shipped as the recipe's price.

Character names stay out of the output: the files are tracked.

Exit codes follow pipeline.py: 0 ok, 1 usage/config, 2 nothing usable in the file or a
recipe list that is not complete (the rest is still imported).
"""
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from buckets import PROFESSIONS, add_bucket_argument, get_bucket
from compare_builds import load_build
from import_probe import build_order
from lua_data import LuaDataError, read_globals
from pipeline_io import InputFileError, atomic_write_json, load_json

REPO_ROOT = Path(__file__).resolve().parent.parent
DATABASE = "LazyProfDB"


def _table(value) -> dict:
    return value if isinstance(value, dict) else {}


def _day(stamp) -> "str | None":
    if not isinstance(stamp, (int, float)):
        return None
    return datetime.fromtimestamp(stamp, timezone.utc).date().isoformat()


def learned_ids(database: dict, key: str) -> "set[str]":
    out = set()
    for character in _table(database.get("char")).values():
        known = _table(_table(_table(character).get("learnedRecipes")).get(key))
        out |= {str(spell) for spell, yes in known.items() if yes is True}
    return out


def taught_recipes(database: dict, profile: str, key: str) -> "dict[str, dict]":
    shared = _table(database.get("global"))
    fees = _table(_table(shared.get("trainerFees")).get(profile))
    out: "dict[str, dict]" = {}
    visited = _table(_table(_table(shared.get("trainers")).get(profile)).get(key))
    for npc, trainer in sorted(visited.items(), key=lambda kv: str(kv[0])):
        for spell in _table(_table(trainer).get("teaches")):
            entry = out.setdefault(str(spell), {"trainers": []})
            entry["trainers"].append(f"{npc} {trainer.get('name') or '?'}")
            if type(fees.get(spell)) is int:
                entry["seenCost"] = fees[spell]
    return out


def compare_tables(book: "dict[str, dict]", tables: dict) -> dict:
    """The client's list against the same build's DB2 recipes (compare_builds.TableRecipe or
    any (reagents, output, ...) tuple): ids that agree, differ or are on one side only."""
    differ, same = [], 0
    for spell in sorted(set(book) & set(tables), key=int):
        reagents = {}
        for r in book[spell].get("reagents") or ():
            reagents[r["itemId"]] = reagents.get(r["itemId"], 0) + r["count"]
        if (reagents, book[spell].get("output")) == tuple(tables[spell][:2]):
            same += 1
        else:
            differ.append(spell)
    return {"same": same, "differ": differ,
            "onlyInGame": sorted(set(book) - set(tables), key=int),
            "onlyInTables": sorted(set(tables) - set(book), key=int)}


def _load_capture(path: Path) -> dict:
    cap = load_json(path) if path.exists() else {}
    for key, empty in (("build", None), ("profession", None), ("recipes", {}), ("trainer", {}),
                       ("recipesCaptured", None), ("trainerCaptured", None),
                       ("learned", []), ("taught", {})):
        cap.setdefault(key, empty)
    return cap


def _merge(cap: dict, book: "dict | None", learned: "set[str]", taught: dict) -> None:
    captured = _day((book or {}).get("savedAt"))
    # The build first: two saves of one day can come from two builds.
    if book and ((build_order(book.get("build")), captured or "")
                 >= (build_order(cap["build"]), cap["recipesCaptured"] or "")):
        # The newest list is the whole truth for the profession: replaced, never merged.
        cap["recipes"] = {str(s): {"name": r.get("name")} for s, r in book["recipes"].items()}
        cap["recipesCaptured"], cap["build"] = captured, book.get("build")
    cap["learned"] = sorted(learned | set(cap["learned"]), key=int)
    known = set(cap["learned"])
    cap["recipes"] = {s: {**r, "learned": r.get("learned") is True or s in known}
                      for s, r in sorted(cap["recipes"].items(), key=lambda kv: int(kv[0]))}
    for spell, seen in taught.items():
        entry = cap["taught"].setdefault(spell, {"trainers": []})
        entry["trainers"] = sorted(set(entry["trainers"]) | set(seen["trainers"]))
        if "seenCost" in seen:
            entry.setdefault("seenCost", seen["seenCost"])
    cap["taught"] = dict(sorted(cap["taught"].items(), key=lambda kv: int(kv[0])))


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_bucket_argument(ap)
    ap.add_argument("--input", type=Path, required=True, help="the saved-variables file")
    ap.add_argument("--sources-dir", type=Path, default=REPO_ROOT / "Data" / "Sources")
    ap.add_argument("--data-dir", type=Path,
                    default=REPO_ROOT / "vendor" / "db2-parser" / "artifacts")
    args = ap.parse_args(argv)
    bucket = get_bucket(args.bucket)
    try:
        saved = read_globals(args.input.read_text(encoding="utf-8"))
        database = _table(saved.get(DATABASE))
        books = _table(_table(database.get("global")).get("profitBooks"))
        folder = args.sources_dir / bucket.folder / "ingame"
        status, found = 0, False
        builds: dict = {}
        for name in bucket.professions:
            prof = PROFESSIONS[name]
            book = _table(books.get(prof.key)) or None
            learned = learned_ids(database, prof.key)
            taught = taught_recipes(database, bucket.profile, prof.key)
            if not (book or learned or taught):
                continue
            found = True
            if book:
                listed = _table(book.get("recipes"))
                if len(listed) != book.get("count"):
                    # Every recipe missing from a list reads as "not in game", so a partial
                    # list is worse than none.
                    print(f"error: {prof.name}: the list has {len(listed)} recipes but the "
                          f"client counted {book.get('count')}; list not imported",
                          file=sys.stderr)
                    book, status = None, 2
            path = folder / f"{prof.folder}.json"
            cap = _load_capture(path)
            _merge(cap, book, learned, taught)
            folder.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, cap)
            print(f"wrote {path}: build {cap['build']}, {len(cap['recipes'])} listed, "
                  f"{len(cap['learned'])} learned, {len(cap['taught'])} seen at trainers")
            build = (book or {}).get("build")
            if build and (args.data_dir / build).is_dir():
                if build not in builds:
                    builds[build] = load_build(args.data_dir / build)
                got = compare_tables({str(s): r for s, r in book["recipes"].items()},
                                     builds[build].recipes(str(prof.skill_line)))
                print(f"  against the tables of {build}: {got['same']} the same; differ "
                      f"{got['differ'] or 'none'}; only in game {got['onlyInGame'] or 'none'}; "
                      f"only in the tables {got['onlyInTables'] or 'none'}")
    except (OSError, LuaDataError, InputFileError) as e:
        print(f"error: {args.input}: {e}", file=sys.stderr)
        return 2
    if not found:
        print(f"error: {args.input}: no recipe list, learned recipe or trainer of bucket "
              f"'{bucket.key}'", file=sys.stderr)
        return 2
    return status


if __name__ == "__main__":
    sys.exit(main())
