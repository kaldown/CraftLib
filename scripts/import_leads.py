#!/usr/bin/env python3
"""Collect what other addons' data files say about recipes, as leads.

    python3 scripts/import_leads.py --bucket forever --input <addon folder> [--input ...]

A lead is a hint where to look, never a source: it ranks below every source of our own, two
addons that agree are still a lead (they often copy the same database), and this script
writes no sources file. A lead ships only once one of our own sources says the same, and then
with that source's certainty.

The files are read as text (lua_data), never run. Other people's data does not belong in the
repository: the output goes to Data/Sources/<Bucket>/.leads/, which is not tracked.

    <Profession>.json   spell id -> list of {from: "<title> <version>", source, item, skill,
                        fee, price, favor, faction, vendors, trainers, makes, reagents, seen}
    REPORT.md           per profession: leads that agree with our source, differ from it, or
                        stand where we have none, the last ones by name

`seen` marks what the addon says its players' games showed, against what it was built with.

Exit codes: 0 ok, 1 usage/config, 2 an input folder without a recipe table.
"""
import argparse
import re
import sys
from collections import Counter
from pathlib import Path

from buckets import PROFESSIONS, add_bucket_argument, get_bucket
from compare_builds import load_build
from lua_data import LuaDataError, read_assignments
from pipeline_io import InputFileError, atomic_write_json, atomic_write_text, load_json

REPO_ROOT = Path(__file__).resolve().parent.parent
_MARKUP = re.compile(r"\|c[0-9a-fA-F]{8}|\|r|\|T.*?\|t")
_FOLDERS = {name: p.folder for p in PROFESSIONS.values() for name in (p.name, p.folder)}



def _put(lead: dict, **values) -> None:
    lead.update({k: v for k, v in values.items() if v not in (None, [], {})})


# --- format 1: Data.<Profession> = { recipes = {...} } and Data.ItemSources ---------------

def _from_item(found: dict) -> "str | None":
    for key, kind in (("v", "VENDOR"), ("q", "QUEST"), ("d", "DROP"), ("w", "DROP")):
        if found.get(key):
            return kind
    return None


def read_recipe_tables(assignments: list) -> "dict[str, dict[str, dict]]":
    items: dict = {}
    for path, value in assignments:
        if path[-1] == "ItemSources" and isinstance(value, dict):
            items.update(value)
    out: dict = {}
    for path, value in assignments:
        folder = _FOLDERS.get(path[-1])
        if folder is None or not isinstance(value, dict) or "recipes" not in value:
            continue
        for spell, r in _pairs(value["recipes"]):
            lead: dict = {}
            item, found = r.get("scroll"), items.get(r.get("scroll")) or {}
            if r.get("basic"):
                source = "STARTER"
            elif r.get("rep"):
                source = "REPUTATION"
            elif r.get("favor") or r.get("scrollPrice"):
                source = "VENDOR"
            elif item:
                source = _from_item(found)
            else:
                source = "TRAINER" if r.get("fee") or r.get("tr") else None
            made = r.get("out") or []
            _put(lead, source=source, item=item, skill=r.get("train"), fee=r.get("fee"),
                 price=r.get("scrollPrice"), favor=r.get("favor"), faction=r.get("rep"),
                 vendors=found.get("v"), quests=found.get("q"), trainers=r.get("tr"),
                 makes=made[1] if len(made) > 1 else None,
                 reagents={str(i): n for i, n in r.get("r") or []})
            out.setdefault(folder, {})[str(spell)] = lead
    return out


def _pairs(recipes) -> list:
    """The recipes as (spell id, table); ids 1, 2, ... read back as a list."""
    return list(recipes.items()) if isinstance(recipes, dict) else list(enumerate(recipes, 1))


# --- format 2: RECIPE_INFO[<Profession>][<name>] and GUIDE_SEEN ---------------------------

def read_recipe_info(assignments: list) -> "dict[str, dict[str, dict]]":
    seen: dict = {"trainer": {}, "tcost": {}, "vendor": {}}
    vendors: dict = {}
    for path, value in assignments:
        if len(path) >= 3 and path[-3] == "GUIDE_SEEN" and path[-2] in seen:
            seen[path[-2]][path[-1]] = value
        elif path[-1] == "MAT_VENDORS" and isinstance(value, dict):
            vendors = value
    out: dict = {}
    for path, r in assignments:
        if len(path) < 3 or path[-3] != "RECIPE_INFO" or not isinstance(r, dict):
            continue
        folder, spell = _FOLDERS.get(path[-2]), r.get("i")
        if folder is None or spell is None:
            continue
        item = r.get("p")
        source = {"trainer": "TRAINER", "start": "STARTER"}.get(r.get("t"))
        if item and (item in seen["vendor"] or item in vendors):
            source = "VENDOR"
        lead: dict = {}
        _put(lead, source=source, item=item, skill=seen["trainer"].get(spell, r.get("s")),
             fee=seen["tcost"].get(spell), vendors=vendors.get(item),
             makes=r.get("n") or (1 if r.get("o") else None),
             reagents={i: int(n) for i, n in
                       (pair.split(":") for pair in (r.get("r") or "").split(",") if pair)},
             seen=True if spell in seen["trainer"] or item in seen["vendor"] else None)
        out.setdefault(folder, {})[str(spell)] = lead
    return out


# --- folders ------------------------------------------------------------------------------

def addon_label(folder: Path) -> str:
    """"<title> <version>" from the folder's .toc."""
    for toc in sorted(folder.glob("*.toc")):
        head = dict(re.findall(r"^##\s*(Title|Version)\s*:\s*(.+?)\s*$",
                               toc.read_text(encoding="utf-8-sig"), re.M))
        if head:
            title = _MARKUP.sub("", head.get("Title", toc.stem)).strip()
            return f"{title} {head.get('Version', '?')}"
    return folder.name


def read_folder(folder: Path) -> "dict[str, dict[str, dict]]":
    assignments: list = []
    for path in sorted(folder.rglob("*.lua")):
        if "Libs" in path.relative_to(folder).parts:
            continue
        try:
            assignments += read_assignments(path.read_text(encoding="utf-8", errors="replace"))
        except LuaDataError:
            continue        # code this reader cannot follow holds no recipe table
    out: dict = {}
    for read in (read_recipe_tables, read_recipe_info):
        for prof, leads in read(assignments).items():
            out.setdefault(prof, {}).update(leads)
    return out


# --- report -------------------------------------------------------------------------------

def standing(found: list, ours: "dict | None") -> str:
    """How the leads of one recipe stand to our own source."""
    kinds = {lead["source"] for lead in found if "source" in lead}
    if ours is None:
        return "not in our sources"
    if (ours.get("reviewReason") or "").startswith(("not in game", "no skill-up")):
        return "out of scope"
    if not kinds:
        return "no source named"
    if ours["type"] == "UNKNOWN":
        return "open: shipped as unknown"
    if ours["type"] == "UNRESOLVED":
        return "open: excluded"
    if ours["type"] == "REPUTATION":
        kinds = {"REPUTATION" if k == "VENDOR" else k for k in kinds}  # its vendor sells it
    return "agrees" if kinds == {ours["type"]} else "differs"


def report(all_leads: "dict[str, dict[str, list]]", sources: "dict[str, dict]",
           tables=None) -> str:
    head, tail = [], []
    for prof, leads in all_leads.items():
        ours = sources.get(prof, {})
        groups: dict = {}
        for spell, found in sorted(leads.items(), key=lambda kv: int(kv[0])):
            groups.setdefault(standing(found, (ours.get(spell) or {}).get("source")),
                              []).append(spell)
        n = {k: len(v) for k, v in groups.items()}
        head.append(f"| {prof} | {len(leads)} | {n.get('agrees', 0)} | {n.get('differs', 0)} | "
                    f"{n.get('open: shipped as unknown', 0)} | {n.get('open: excluded', 0)} |")
        agreed = Counter(ours[s]["source"].get("typeFrom") or ours[s]["source"].get("certainty")
                         for s in groups.get("agrees", ()))
        tail += ["", f"## {prof}", "",
                 "Confirmed by our own source: " + (", ".join(
                     f"{k} {v}" for k, v in sorted(agreed.items())) or "none") + "."]
        if tables is not None:
            built = tables.recipes(str(PROFESSIONS[prof].skill_line))
            for field, ask in (("reagents", lambda r: {str(i): c for i, c in r.reagents.items()}),
                               ("makes", lambda r: r.makes)):
                told = [(lead[field], ask(built[s])) for s, found in leads.items()
                        if s in built for lead in found if field in lead]
                same = sum(1 for a, b in told if a == b)
                tail.append(f"{field}: {same} of {len(told)} statements as in the build's tables.")
        for group in ("open: shipped as unknown", "open: excluded", "differs"):
            tail += ["", f"### {group} ({n.get(group, 0)})", ""]
            tail += [f"- {s} {ours[s].get('name')}: " + ", ".join(
                f"{lead.get('source', 'no source')} ({lead['from']})" for lead in leads[s])
                for s in groups.get(group, ())] or ["none"]
    return "\n".join(["# Leads from other addons' data", "",
                      "Written by `scripts/import_leads.py`. Not a source, not tracked, not "
                      "shipped.", "",
                      "| Profession | Recipes with a lead | Agrees with ours | Differs | Open: we "
                      "ship unknown | Open: we exclude |", "|---|---|---|---|---|---|",
                      *head, *tail]) + "\n"


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_bucket_argument(ap)
    ap.add_argument("--input", type=Path, action="append", required=True,
                    help="an addon's folder (repeatable)")
    ap.add_argument("--sources-dir", type=Path, default=REPO_ROOT / "Data" / "Sources")
    ap.add_argument("--out", type=Path, help="default: <sources-dir>/<Bucket>/.leads")
    ap.add_argument("--data-dir", type=Path,
                    default=REPO_ROOT / "vendor" / "db2-parser" / "artifacts")
    args = ap.parse_args(argv)
    bucket = get_bucket(args.bucket)
    out = args.out or args.sources_dir / bucket.folder / ".leads"
    collected: dict = {prof: {} for prof in bucket.professions}
    for folder in args.input:
        label, found = addon_label(folder), read_folder(folder)
        if not found:
            print(f"error: {folder}: no recipe table found", file=sys.stderr)
            return 2
        for prof, leads in found.items():
            for spell, lead in leads.items():
                if prof in collected:
                    collected[prof].setdefault(spell, []).append({"from": label, **lead})
        print(f"{label}: {sum(map(len, found.values()))} recipes")
    collected = {prof: leads for prof, leads in collected.items() if leads}
    sources = {}
    try:
        for prof in collected:
            path = args.sources_dir / bucket.folder / f"{prof}.json"
            sources[prof] = load_json(path)["recipes"] if path.exists() else {}
    except InputFileError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    build = args.data_dir / bucket.build
    out.mkdir(parents=True, exist_ok=True)
    for prof, leads in collected.items():
        atomic_write_json(out / f"{prof}.json", {"leads": dict(
            sorted(leads.items(), key=lambda kv: int(kv[0])))})
    atomic_write_text(out / "REPORT.md",
                      report(collected, sources, load_build(build) if build.is_dir() else None))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
