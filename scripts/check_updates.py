#!/usr/bin/env python3
"""Is there anything newer than our recipe data? Asks before anything is regenerated.

    make forever-check            (python3 scripts/check_updates.py --bucket forever)

Two small requests answer the usual case: the list of client builds (wago.tools) and the last
edit of each wiki recipe page (one request for all of them). Only when a newer build exists are
its recipe tables downloaded (a few seconds) and compared with the pinned build's; they stay on
disk, where the full pipeline finds them. No tracked file is written.

Wowhead's guide pages are not asked: they tell nothing about their age short of reading each.

The last line is the verdict. An answer that cannot be right (a list without our own build, a
table that lacks recipes, a page the wiki does not mention) is "not known", never "nothing new".

Exit codes: 0 answered (new or not), 1 a fault of our own, 2 could not find out.
"""
import argparse
import contextlib
import http.client
import io
import json
import sys
import time
import traceback
import urllib.parse
import urllib.request
import zlib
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


MAX_WAIT = 30
# A site that is down, slow or cut off, as urllib tells it.
SITE_ERRORS = (OSError, http.client.HTTPException, EOFError, zlib.error)
# A new build never lost more than a few rows; fewer than this share means a broken table.
MIN_SHARE = 0.9


class NotKnown(Exception):
    """The question has no answer now; the message is the verdict and says what helps."""


def _wait(seconds: float) -> None:
    if seconds > MAX_WAIT:              # the site may ask for many minutes (Retry-After)
        raise TimeoutError(f"it asks to wait {seconds:.0f} s")
    time.sleep(seconds)


def _http_get(url: str) -> bytes:
    from fetch import http_get          # vendor/db2-parser, on sys.path since main
    return http_get(url, timeout=TIMEOUT, cooldowns=SECOND_TRY, sleep=_wait)


def _asking(get):
    """`get`, with the site's failures as NotKnown. Anything else is a fault of ours: it
    passes, so that nobody waits for a site that is up."""
    def ask(url: str, timeout: "float | None" = None) -> bytes:     # the fetcher passes its own
        try:
            return get(url)
        except Exception as e:
            # By name: the class lives in vendor/db2-parser, which may not be checked out.
            if type(e).__name__ == "HostBlockedError":
                raise NotKnown(f"This machine's network blocks wago.tools, waiting does not "
                               f"help: {' '.join(str(e).split())}") from e
            if isinstance(e, SITE_ERRORS):
                raise NotKnown(f"wago.tools did not answer ({e}); try again later.") from e
            raise
    return ask


def _fetch_tables(artifacts: Path, get):
    def fetch(version: str, tables) -> bool:
        from fetch import fetch_tables
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            ok = fetch_tables(version, list(tables), [], artifacts, fetcher=get) == 0
        if not ok:
            print(said.getvalue())
        return ok
    return fetch


def _version_key(version: str) -> "tuple[int, ...]":
    return tuple(int(part) for part in version.split("."))


def newer_builds(builds: dict, product: str, pinned: str) -> "list[tuple[str, str]]":
    """(version, day) of the product's builds after the pinned one, oldest first.

    ValueError for a list that cannot be the whole one: without our own build, or with a
    version that is no number and could be the newer one."""
    found = {(str(b["version"]), str(b.get("created_at") or "?")[:10]) for b in builds[product]}
    if pinned not in {v for v, _ in found}:
        raise ValueError(f"it lacks our own build {pinned}")
    return sorted(((v, day) for v, day in found if _version_key(v) > _version_key(pinned)),
                  key=lambda b: _version_key(b[0]))


def _load(folder: Path, bucket) -> Build:
    try:
        build = load_build(folder)
        for prof in bucket.professions:         # reads the columns load_build does not
            build.recipes(str(PROFESSIONS[prof].skill_line))
        return build
    except (KeyError, TypeError, ValueError, FileNotFoundError) as e:
        raise _unusable(folder, f"{type(e).__name__}: {e}") from e


def _unusable(folder: Path, why: str) -> NotKnown:
    return NotKnown(f"The tables of {folder.name} are not usable ({why}); delete the folder "
                    f"{folder} and run the check again.")


def _shipped(ours: dict) -> "set[str]":
    return {s for s, r in ours.items() if r["source"]["type"] != "UNRESOLVED"}


def _check_tables(bucket, artifacts: Path, old: Build, new: Build, new_version: str,
                  sources: "dict[str, dict]") -> None:
    """A cut-off or empty table reads as "nothing changed" or "all removed": refuse it.

    Our build must hold every recipe we ship, which was made from it; the new one may lose a
    few rows, not a tenth of them."""
    lines = {folder: str(PROFESSIONS[folder].skill_line) for folder in bucket.professions}
    for folder, line in lines.items():
        lacking = _shipped(sources[folder]) - set(old.recipes(line))
        if lacking:
            raise _unusable(artifacts / bucket.build, f"{len(lacking)} {folder} recipes missing")

    def sizes(build):
        return {"SpellName": len(build.spell_names), "ItemSparse": len(build.item_names),
                "SpellReagents": len(build.reagents), "SpellEffect": len(build.outputs),
                **{f"SkillLineAbility, {f}": len(build.recipes(n)) for f, n in lines.items()}}
    now = sizes(new)
    for table, before in sizes(old).items():
        if now[table] < MIN_SHARE * before:
            raise _unusable(artifacts / new_version, f"{table}: {now[table]} rows, was {before}")


def recipe_changes(bucket, old: Build, new: Build,
                   sources: "dict[str, dict]") -> "tuple[list[str], bool]":
    """(report lines, whether anything concerns a recipe we ship or do not have yet)."""
    lines, matters, unshipped = [], False, 0
    for folder in bucket.professions:
        prof = PROFESSIONS[folder]
        line = str(prof.skill_line)
        diff = compare(old.recipes(line), new.recipes(line), new.item)
        # The tables are full of recipes the game does not offer; a change there is no news.
        shipped = _shipped(sources[folder])
        # Except this one: many are left out because the item they make had no data.
        arrived = [s for s, r in new.recipes(line).items()
                   if s not in shipped and s not in diff.added and r.output in new.item_names
                   and r.output not in old.item_names]
        added = diff.added + arrived
        changed = [s for s in diff.changed if s in shipped]
        removed = [s for s in diff.removed if s in shipped]
        unshipped += len((set(diff.changed) | set(diff.removed)) - shipped - set(arrived))
        if not (added or changed or removed):
            continue
        matters = True
        counts = [(len(added), "new"), (len(changed), "changed"), (len(removed), "removed")]
        lines.append(f"  {prof.name}: " + ", ".join(f"{n} {what}" for n, what in counts if n))
        lines += [f"    + {new.spell_names.get(s, s)}" for s in added]
        lines += [f"    * {new.spell_names.get(s, s)}: {'; '.join(diff.changed[s])}"
                  for s in changed]
        lines += [f"    - {old.spell_names.get(s, s)}" for s in removed]
    if unshipped:
        lines.append(f"  ({unshipped} changed among recipes we leave out)")
    return lines, matters


def wiki_edits(bucket, record: dict, opener) -> "tuple[list[tuple[str, str]], list[str]]":
    """(page, day) of each wiki recipe page edited after we last read it, and the pages the
    answer says nothing about (a page moved without a redirect, half an answer)."""
    titles = sorted(set(bucket.wiki_pages.values()))
    query = urllib.parse.urlencode({"action": "query", "prop": "revisions",
                                    "rvprop": "timestamp", "format": "json", "redirects": 1,
                                    "titles": "|".join(titles)})
    request = urllib.request.Request(f"{API_URL}?{query}", headers={"User-Agent": USER_AGENT})
    with opener(request, timeout=TIMEOUT) as reply:
        answer = json.loads(reply.read())["query"]
    pages = {page["title"]: page for page in answer["pages"].values()} if answer["pages"] else {}
    read, edited, silent = record.get("pages") or {}, [], []
    for asked in titles:
        title = asked
        for kind in ("normalized", "redirects"):        # the wiki's order
            title = {m["from"]: m["to"] for m in answer.get(kind) or ()}.get(title, title)
        if not pages.get(title, {}).get("revisions"):
            silent.append(asked)
            continue
        when = pages[title]["revisions"][0]["timestamp"]    # both sides are ISO UTC: text order
        if when > ((read.get(f"wiki:{asked}") or {}).get("fetched") or ""):
            edited.append((asked, when[:10]))
    return edited, silent


def check(args, get, fetch, opener) -> str:
    """Prints what was found out and returns the verdict."""
    bucket = get_bucket(args.bucket)
    folder = args.sources_dir / bucket.folder
    # Our own files first: a fault in them must not look like one of the sites.
    sources = {f: load_json(folder / f"{f}.json")["recipes"] for f in bucket.professions}
    record = load_json(folder / RECORD_NAME) if (folder / RECORD_NAME).exists() else None

    print(f"Our data: build {bucket.build}")
    reply = get(BUILDS_URL)
    try:
        newer = newer_builds(json.loads(reply), bucket.product, bucket.build)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise NotKnown(f"wago.tools sent an unusable list of game builds "
                       f"({type(e).__name__}: {e}); try again later.") from e
    matters = False
    if not newer:
        print("Game: no newer build")
    else:
        version, day = newer[-1]
        more = f" ({len(newer)} since ours)" if len(newer) > 1 else ""
        print(f"Game: newer build: {version} ({day}){more}; comparing the recipes ...")
        for wanted in (bucket.build, version):
            if not fetch(wanted, TABLES):
                raise NotKnown(f"wago.tools sent no usable tables of {wanted}; try again later.")
        old, new = (_load(args.data_dir / v, bucket) for v in (bucket.build, version))
        _check_tables(bucket, args.data_dir, old, new, version, sources)
        lines, matters = recipe_changes(bucket, old, new, sources)
        print("\n".join(lines) if lines else "  no recipe differs")

    edited, asked = [], bool(bucket.wiki_pages)
    if asked and record is None:
        asked = False
        print(f"Wiki: not asked, there is no record of when we read its pages ({RECORD_NAME})")
    elif asked:
        try:
            edited, silent = wiki_edits(bucket, record, opener)
        except (*SITE_ERRORS, KeyError, TypeError, ValueError, AttributeError) as e:
            asked = False
            print(f"Wiki: the wiki did not answer ({e})")
        else:
            asked = not silent
            if silent:
                print(f"Wiki: no answer about {', '.join(silent)}")
            if edited:
                print("Wiki: edited since we read them: "
                      + ", ".join(f"{page} ({day})" for page, day in edited))
            elif not silent:
                print("Wiki: no recipe page edited")

    if matters:
        return "Worth updating: the game changed recipes."
    if edited:
        return "The game changed no recipe we ship; the wiki may know more sources now."
    if not asked:
        return "No recipe we ship changed in the game."
    if newer:
        return "No recipe we ship changed. Nothing to do."
    return "Nothing new."


def main(argv: "list[str] | None" = None, *, get=None, fetch=None,
         opener=urllib.request.urlopen) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_bucket_argument(ap)
    ap.add_argument("--sources-dir", type=Path, default=REPO_ROOT / "Data" / "Sources")
    ap.add_argument("--data-dir", type=Path, default=DB2_DIR / "artifacts")
    args = ap.parse_args(argv)
    if get is None or fetch is None:
        sys.path.insert(0, str(DB2_DIR / "scripts"))
    get = _asking(get or _http_get)
    # All of it on stdout: piped, two streams would mix up and the verdict would not come last.
    try:
        verdict, code = check(args, get, fetch or _fetch_tables(args.data_dir, get), opener), 0
    except NotKnown as e:
        verdict, code = str(e), 2
    except Exception as e:
        traceback.print_exc(file=sys.stdout)
        verdict, code = (f"The check itself failed ({type(e).__name__}: {e}); "
                         f"whether there is anything new is not known."), 1
    print(f"\n{verdict}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
