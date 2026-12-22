#!/usr/bin/env python3
"""Write what changed between two client builds, one report per profession.

    python3 scripts/compare_builds.py --bucket forever --old 1.60.1.71037 \\
        --out Data/Sources/Forever/changes

Reads only the two builds' DB2 tables (fetched into vendor/db2-parser/artifacts), so it says
what the client data holds and nothing about whether a recipe can be had: recipes added and
removed, and changed reagents, counts, created items, yields, thresholds and learn marks.
--new defaults to the bucket's pinned build. The report has no date, so a rerun gives the
same bytes.
"""
import argparse
import csv
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from buckets import PROFESSIONS, UnknownProfessionError, add_bucket_argument, get_bucket
from pipeline_io import atomic_write_text

REPO_ROOT = Path(__file__).resolve().parent.parent
CREATE_ITEM = "24"          # SpellEffect.Effect


class TableRecipe(NamedTuple):
    reagents: "dict[int, int]"        # item id -> count
    output: "int | None"
    makes: "float | None"             # items one craft makes
    yellow: int
    gray: int
    acquire: int                      # SkillLineAbility.AcquireMethod
    min_rank: int


@dataclass
class Build:
    spell_names: "dict[str, str]"
    item_names: "dict[int, str]"
    reagents: "dict[str, dict[int, int]]"
    outputs: "dict[str, tuple[int, float]]"
    abilities: "dict[str, dict[str, dict]]"      # skill line -> spell -> row

    def recipes(self, skill_line: str) -> "dict[str, TableRecipe]":
        """spell id -> recipe of a profession; only spells that make or use an item, which
        is the rule the extract step applies."""
        out = {}
        for spell, row in self.abilities[skill_line].items():
            if spell not in self.outputs and spell not in self.reagents:
                continue
            item, makes = self.outputs.get(spell, (None, None))
            out[spell] = TableRecipe(
                self.reagents.get(spell, {}), item, makes,
                int(row["TrivialSkillLineRankLow"]), int(row["TrivialSkillLineRankHigh"]),
                int(row["AcquireMethod"]), int(row["MinSkillLineRank"]))
        return out

    def item(self, item_id: int) -> str:
        return self.item_names.get(item_id) or f"item {item_id}"


def load_build(folder: Path) -> Build:
    def rows(table):
        with open(Path(folder) / f"{table}.csv", encoding="utf-8", newline="") as f:
            yield from csv.DictReader(f)
    reagents = {}
    for row in rows("SpellReagents"):
        used = {}
        for i in range(8):
            item, count = int(row[f"Reagent_{i}"]), int(row[f"ReagentCount_{i}"])
            if item > 0 and count > 0:
                used[item] = used.get(item, 0) + count
        if used:
            reagents[row["SpellID"]] = used
    # Newer spells write 0 where older ones write 1: a craft always makes at least one.
    outputs = {row["SpellID"]: (int(row["EffectItemType"]),
                                max(1.0, float(row["EffectBasePointsF"])))
               for row in rows("SpellEffect") if row["Effect"] == CREATE_ITEM}
    abilities = defaultdict(dict)
    for row in rows("SkillLineAbility"):
        abilities[row["SkillLine"]][row["Spell"]] = row
    return Build({r["ID"]: r["Name_lang"] for r in rows("SpellName")},
                 {int(r["ID"]): r["Display_lang"] for r in rows("ItemSparse")},
                 reagents, outputs, abilities)


class Changes(NamedTuple):
    added: "list[str]"
    removed: "list[str]"
    changed: "dict[str, list[str]]"       # spell id -> what changed


def compare(old: "dict[str, TableRecipe]", new: "dict[str, TableRecipe]",
            item_name=str) -> Changes:
    changed = {}
    for spell in sorted(set(old) & set(new), key=int):
        a, b = old[spell], new[spell]
        what = [f"{item_name(i)} {a.reagents.get(i, 0)} -> {b.reagents.get(i, 0)}"
                for i in sorted(set(a.reagents) | set(b.reagents))
                if a.reagents.get(i, 0) != b.reagents.get(i, 0)]
        what += [f"{label} {getattr(a, name)} -> {getattr(b, name)}"
                 for name, label in (("output", "created item"), ("makes", "makes"),
                                     ("yellow", "yellow"), ("gray", "gray"),
                                     ("acquire", "AcquireMethod"),
                                     ("min_rank", "MinSkillLineRank"))
                 if getattr(a, name) != getattr(b, name)]
        if what:
            changed[spell] = what
    return Changes(sorted(set(new) - set(old), key=int), sorted(set(old) - set(new), key=int),
                   changed)


def render(name: str, skill_line: str, old: Build, new: Build,
           old_version: str, new_version: str) -> str:
    a, b = old.recipes(skill_line), new.recipes(skill_line)
    diff = compare(a, b, new.item)

    def line(build, recipes, spell):
        r = recipes[spell]
        needs = ", ".join(f"{n} {build.item(i)}" for i, n in r.reagents.items()) or "no reagents"
        return (f"- {spell} {build.spell_names.get(spell, '?')} (yellow {r.yellow}, "
                f"gray {r.gray}): {needs}")
    out = [f"# {name}: build {old_version} to {new_version}", "",
           "Written by `scripts/compare_builds.py` from the two builds' DB2 tables; do not edit. "
           "The tables also hold recipes that cannot be had in game.", "",
           f"Recipes in the tables: {len(a)} -> {len(b)}. Added {len(diff.added)}, removed "
           f"{len(diff.removed)}, changed {len(diff.changed)}.", "",
           f"## Added ({len(diff.added)})", ""]
    out += [line(new, b, s) for s in diff.added] or ["none"]
    out += ["", f"## Removed ({len(diff.removed)})", ""]
    out += [line(old, a, s) for s in diff.removed] or ["none"]
    out += ["", f"## Changed ({len(diff.changed)})", ""]
    out += [f"- {s} {new.spell_names.get(s, '?')}: {'; '.join(what)}"
            for s, what in diff.changed.items()] or ["none"]
    return "\n".join(out) + "\n"


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_bucket_argument(ap)
    ap.add_argument("--old", required=True, help="the build to compare from")
    ap.add_argument("--new", help="the build to compare to (default: the bucket's pinned build)")
    ap.add_argument("--profession", action="append", help="only this one (repeatable)")
    ap.add_argument("--out", type=Path, required=True, help="folder for <Profession>.md")
    ap.add_argument("--data-dir", type=Path,
                    default=REPO_ROOT / "vendor" / "db2-parser" / "artifacts")
    args = ap.parse_args(argv)
    bucket = get_bucket(args.bucket)
    new_version = args.new or bucket.build
    try:
        folders = [bucket.profession(p).folder for p in args.profession or bucket.professions]
        old, new = load_build(args.data_dir / args.old), load_build(args.data_dir / new_version)
    except (UnknownProfessionError, FileNotFoundError, KeyError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    for folder in folders:
        prof = PROFESSIONS[folder]
        path = args.out / f"{folder}.md"
        atomic_write_text(path, render(prof.name, str(prof.skill_line), old, new,
                                       args.old, new_version))
        print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
