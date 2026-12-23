#!/usr/bin/env python3
"""Is there anything newer than our recipe data? Asks before anything is regenerated.

    make forever-check            (python3 scripts/check_updates.py --bucket forever)

Two small requests answer the usual case: the list of client builds (wago.tools) and the last
edit of each wiki recipe page (one request for all of them). Only when a newer build exists are
its recipe tables downloaded (a few seconds) and compared with the pinned build's; they stay on
disk, where the full pipeline finds them. No tracked file is written.

Wowhead's guide pages are not asked: they tell nothing about their age short of reading each.

Exit codes: 0 answered (new or not), 2 could not find out.
"""
import argparse
import contextlib
import io
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from buckets import PROFESSIONS, add_bucket_argument, get_bucket
from compare_builds import Build, compare, load_build
from pipeline_io import load_json
from polite import RECORD_NAME
from wiki import API_URL, USER_AGENT

REPO_ROOT = Path(__file__).resolve().parent.parent
DB2_DIR = REPO_ROOT / "vendor" / "db2-parser"
BUILDS_URL = "https://wago.tools/api/builds"
# What compare_builds reads; the full pipeline fetches the rest.
TABLES = ("SkillLineAbility", "SpellReagents", "SpellEffect", "SpellName", "ItemSparse")
# A check is for a person who waits: one short second try instead of the pipeline's minutes.
TIMEOUT, SECOND_TRY = 20, (5,)


def _http_get(url: str) -> bytes:
    from fetch import http_get          # vendor/db2-parser, on sys.path since main
    return http_get(url, timeout=TIMEOUT, cooldowns=SECOND_TRY)


def _fetch_tables(artifacts: Path):
    def fetch(version: str, tables) -> bool:
        from fetch import fetch_tables
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            ok = fetch_tables(version, list(tables), [], artifacts, fetcher=_http_get) == 0
        if not ok:
            print(said.getvalue(), file=sys.stderr)
        return ok
    return fetch


def _version_key(version: str) -> "tuple[int, ...]":
    try:
        return tuple(int(part) for part in version.split("."))
    except ValueError:
        return (-1,)


def newer_builds(builds: dict, product: str, pinned: str) -> "list[tuple[str, str]]":
    """(version, day) of the product's builds after the pinned one, oldest first."""
    found = {(str(b["version"]), str(b.get("created_at") or "?")[:10]) for b in builds[product]}
    return sorted(((v, day) for v, day in found if _version_key(v) > _version_key(pinned)),
                  key=lambda b: _version_key(b[0]))


def recipe_changes(bucket, old: Build, new: Build, sources: Path) -> "tuple[list[str], bool]":
    """(report lines, whether anything concerns a recipe we ship or do not have yet)."""
    lines, matters, unshipped = [], False, 0
    for folder in bucket.professions:
        prof = PROFESSIONS[folder]
        line = str(prof.skill_line)
        diff = compare(old.recipes(line), new.recipes(line), new.item)
        path = sources / bucket.folder / f"{folder}.json"
        ours = load_json(path)["recipes"] if path.exists() else {}
        # The tables are full of recipes the game does not offer; a change there is no news.
        shipped = {s for s, r in ours.items() if r["source"]["type"] != "UNRESOLVED"}
        changed = [s for s in diff.changed if s in shipped]
        removed = [s for s in diff.removed if s in shipped]
        unshipped += len(diff.changed) + len(diff.removed) - len(changed) - len(removed)
        if not (diff.added or changed or removed):
            continue
        matters = True
        counts = [(len(diff.added), "new"), (len(changed), "changed"), (len(removed), "removed")]
        lines.append(f"  {prof.name}: " + ", ".join(f"{n} {what}" for n, what in counts if n))
        lines += [f"    + {new.spell_names.get(s, s)}" for s in diff.added]
        lines += [f"    * {new.spell_names.get(s, s)}: {'; '.join(diff.changed[s])}"
                  for s in changed]
        lines += [f"    - {old.spell_names.get(s, s)}" for s in removed]
    if unshipped:
        lines.append(f"  ({unshipped} changed among recipes we leave out)")
    return lines, matters


def wiki_edits(bucket, record: dict, opener) -> "list[tuple[str, str]]":
    """(page, day) of each wiki recipe page edited after we last read it."""
    query = urllib.parse.urlencode({"action": "query", "prop": "revisions",
                                    "rvprop": "timestamp", "format": "json", "redirects": 1,
                                    "titles": "|".join(sorted(set(bucket.wiki_pages.values())))})
    request = urllib.request.Request(f"{API_URL}?{query}", headers={"User-Agent": USER_AGENT})
    with opener(request, timeout=TIMEOUT) as reply:
        pages = json.loads(reply.read())["query"]["pages"].values()
    read = record.get("pages") or {}
    edited = []
    for page in pages:
        if "revisions" not in page:
            continue
        when = page["revisions"][0]["timestamp"]        # both sides are ISO UTC: text order
        if when > ((read.get(f"wiki:{page['title']}") or {}).get("fetched") or ""):
            edited.append((page["title"], when[:10]))
    return sorted(edited)


def main(argv: "list[str] | None" = None, *, get=None, fetch=None,
         opener=urllib.request.urlopen) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_bucket_argument(ap)
    ap.add_argument("--sources-dir", type=Path, default=REPO_ROOT / "Data" / "Sources")
    ap.add_argument("--data-dir", type=Path, default=DB2_DIR / "artifacts")
    args = ap.parse_args(argv)
    bucket = get_bucket(args.bucket)
    if get is None or fetch is None:
        sys.path.insert(0, str(DB2_DIR / "scripts"))
    get, fetch = get or _http_get, fetch or _fetch_tables(args.data_dir)

    print(f"Our data: build {bucket.build}")
    try:
        newer = newer_builds(json.loads(get(BUILDS_URL)), bucket.product, bucket.build)
    # Everything: whatever went wrong, the answer is "not known", never "nothing new".
    except Exception as e:
        print(f"Could not read the list of game builds from wago.tools ({e}); "
              f"try again later.", file=sys.stderr)
        return 2
    matters = False
    if not newer:
        print("Game: no newer build")
    else:
        version, day = newer[-1]
        more = f" ({len(newer)} since ours)" if len(newer) > 1 else ""
        print(f"Game: newer build: {version} ({day}){more}; comparing the recipes ...")
        for wanted in (bucket.build, version):
            if not fetch(wanted, TABLES):
                print(f"Could not download the tables of {wanted}; try again later.",
                      file=sys.stderr)
                return 2
        lines, matters = recipe_changes(bucket, load_build(args.data_dir / bucket.build),
                                        load_build(args.data_dir / version), args.sources_dir)
        print("\n".join(lines) if lines else "  no recipe differs")

    edited, asked = [], bool(bucket.wiki_pages)
    if asked:
        try:
            path = args.sources_dir / bucket.folder / RECORD_NAME
            edited = wiki_edits(bucket, load_json(path) if path.exists() else {}, opener)
            print("Wiki: " + ("edited since we read them: " + ", ".join(
                f"{page} ({day})" for page, day in edited) if edited else "no recipe page edited"))
        except Exception as e:      # as above
            asked = False
            print(f"Wiki: the wiki did not answer ({e})")

    if matters:
        print("\nWorth updating: the game changed recipes.")
    elif edited:
        print("\nThe game changed no recipe we ship; the wiki may know more sources now.")
    elif not asked:
        print("\nNo recipe we ship changed in the game.")
    elif newer:
        print("\nNo recipe we ship changed. Nothing to do.")
    else:
        print("\nNothing new.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
