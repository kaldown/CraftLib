"""Write Data/<Bucket>/Cooldowns.lua: recipes and materials with a long cooldown.

A consumer that plans many crafts must know which of them can be made only once in a
while. Two tables per client, seconds as the pinned DB2 build has them:
  recipes  the shipped recipes whose spell has a long cooldown: the larger of
           SpellCooldowns.RecoveryTime and CategoryRecoveryTime (Mooncloth uses the first,
           the transmutes share a category and mostly use the second)
  items    materials only such a spell makes, from the hand-reviewed list
           Data/Sources/cooldown_items.json. An entry names its maker ("spell") or another
           listed item it is made from ("via"; one that takes several of it, "count", waits
           that many times as long). A maker may be the use spell of a tool (Salt
           Shaker): on that item the cooldown is in ItemEffect, so both tables are read.
Long = one hour or more. What is shorter, or has no cooldown in this build, is left out.

Offline: reads the cached DB2 build, the reviewed list and the Recipes.lua files.
Exit codes: 0 ok; 1 missing DB2 build directory; 2 bad input (table, column, list, recipes).
"""
import argparse
import re
import sys
from pathlib import Path
from typing import Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from buckets import add_bucket_argument, get_bucket  # noqa: E402
from db2 import ColumnContractError, load_table  # noqa: E402
from pipeline_io import InputFileError, atomic_write_text, load_json  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
SHIPPED_DIR = REPO_ROOT / "Data"
LONG_COOLDOWN_MS = 3600 * 1000

# Eight spaces in = the recipe's own id; ids of nested tables sit deeper.
_RECIPE_ID = re.compile(r"^ {8}id = (\d+),$", re.M)
_RECIPE = re.compile(r'^ {8}id = (\d+),\n {8}name = "(.*)",$', re.M)


class CooldownError(ValueError):
    pass


def load_reviewed(path: Path) -> dict:
    data = load_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("cooldownItems"), dict):
        raise CooldownError(f"{path}: expected an object with a 'cooldownItems' object")
    return data["cooldownItems"]


def _longest(rows: Iterable[dict], *columns: str) -> dict[int, int]:
    """spell id -> its largest value (ms) over the columns and rows (-1 = none in DB2)."""
    out: dict[int, int] = {}
    for row in rows:
        try:
            spell, values = int(row["SpellID"]), [int(row[c]) for c in columns]
        except ValueError as e:
            raise CooldownError(f"a cooldown row is not a number: {e} in {row}") from e
        out[spell] = max(out.get(spell, 0), *values)
    return out


def compute_cooldowns(shipped_spells: set[int], spell_cooldowns: Iterable[dict],
                      item_effects: Iterable[dict], reviewed: dict,
                      ) -> tuple[dict[int, int], dict[int, dict]]:
    """(recipe spell id -> seconds, item id -> {"seconds", optional "via"})."""
    by_spell = _longest(spell_cooldowns, "RecoveryTime", "CategoryRecoveryTime")
    by_use = _longest(item_effects, "CoolDownMSec", "CategoryCoolDownMSec")
    recipes = {spell: ms // 1000 for spell, ms in by_spell.items()
               if spell in shipped_spells and ms >= LONG_COOLDOWN_MS}

    items: dict[int, dict] = {}
    for item, entry in reviewed.items():
        where = f"cooldown item {item} ({entry.get('name')})"
        if ("spell" in entry) == ("via" in entry):
            raise CooldownError(f"{where}: needs exactly one of 'spell' and 'via'")
        via, count = entry.get("via"), entry.get("count", 1)
        if count < 1 or ("count" in entry and via is None):
            raise CooldownError(f"{where}: 'count' goes with 'via' and is 1 or more")
        maker = entry if via is None else reviewed.get(str(via))
        # One step only: every 'via' so far names an item with a maker of its own.
        if maker is None or "spell" not in maker:
            raise CooldownError(f"{where}: 'via' {via} is not a listed item with a 'spell'")
        ms = max(by_spell.get(maker["spell"], 0), by_use.get(maker["spell"], 0))
        if ms >= LONG_COOLDOWN_MS:
            items[int(item)] = {"seconds": ms // 1000 * count}
            if via is not None:
                items[int(item)]["via"] = via
    return recipes, items


def recipe_files(bucket, output_dir: Path) -> list[Path]:
    """The bucket's Recipes.lua files: the one in output_dir, else the shipped one.

    WHY both: after a regeneration into output_dir the table must match those recipes; a
    run for one profession, or for this table alone, writes only some or none of them.
    """
    files = []
    for prof in bucket.professions:
        if prof in bucket.held_back:
            continue
        candidates = [Path(d) / bucket.folder / prof / "Recipes.lua"
                      for d in (output_dir, SHIPPED_DIR)]
        found = next((c for c in candidates if c.is_file()), None)
        if found is None:
            raise CooldownError(f"bucket '{bucket.key}': no Recipes.lua for {prof} "
                                f"({' or '.join(map(str, candidates))})")
        files.append(found)
    return files


def shipped_recipes(bucket, output_dir: Path) -> dict[int, str]:
    """spell id -> name (as escaped in the Lua) of every recipe the bucket ships.

    WHY from the Lua: Data/Sources also holds recipes the generator leaves out.
    """
    out: dict[int, str] = {}
    for path in recipe_files(bucket, output_dir):
        text = path.read_text(encoding="utf-8")
        found = _RECIPE.findall(text)
        # Fail loud when the generator's layout changes: a recipe missed here would look
        # like one without a cooldown.
        if not found or len(found) != len(_RECIPE_ID.findall(text)):
            raise CooldownError(f"{path}: cannot read its recipe ids (layout changed?)")
        out.update((int(spell), name) for spell, name in found)
    return out


def generate_cooldowns_lua(recipes: dict[int, int], items: dict[int, dict],
                           recipe_names: dict[int, str], reviewed: dict, bucket) -> str:
    lines = [
        f"-- Data/{bucket.folder}/Cooldowns.lua",
        "-- AUTO-GENERATED by scripts/generate_cooldowns.py. Do not edit by hand.",
        "-- Cooldowns of one hour or more, in seconds, from the game data of this client.",
        "-- recipes: by recipe spell id. items: materials only such a spell makes (reviewed list",
        "-- Data/Sources/cooldown_items.json); via = the listed material the item is made from.",
        "local ADDON_NAME, CraftLib = ...",
        "",
        "CraftLib:RegisterCooldowns({",
        f'    profile = "{bucket.profile}",  -- runtime load-guard: registers only on the matching client profile',
        "    recipes = {",
    ]
    for spell, seconds in sorted(recipes.items()):
        lines.append(f"        [{spell}] = {seconds},  -- {recipe_names[spell]} ({seconds / 3600:g} h)")
    lines += ["    },", "    items = {"]
    for item, info in sorted(items.items()):
        via = f", via = {info['via']}" if "via" in info else ""
        lines.append(f"        [{item}] = {{ seconds = {info['seconds']}{via} }},"
                     f"  -- {reviewed[str(item)]['name']} ({info['seconds'] / 3600:g} h)")
    lines += ["    },", "})", ""]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate Cooldowns.lua from DB2")
    add_bucket_argument(parser)
    parser.add_argument("--version", help="DB2 build version (default: the bucket's pinned build)")
    parser.add_argument("--data-dir", type=Path,
                        default=REPO_ROOT / "vendor" / "db2-parser" / "artifacts",
                        help="DB2 artifacts directory")
    parser.add_argument("--sources-dir", type=Path, default=SHIPPED_DIR / "Sources",
                        help="Directory holding cooldown_items.json")
    parser.add_argument("--output-dir", type=Path, default=SHIPPED_DIR,
                        help="Output directory for Lua files")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    bucket = get_bucket(args.bucket)
    build_dir = args.data_dir / (args.version or bucket.build)
    if not build_dir.exists():
        print(f"ERROR: bucket '{bucket.key}': data directory not found: {build_dir}", file=sys.stderr)
        return 1
    try:
        reviewed = load_reviewed(args.sources_dir / "cooldown_items.json")
        names = shipped_recipes(bucket, args.output_dir)
        recipes, items = compute_cooldowns(
            set(names), load_table(build_dir, "SpellCooldowns", bucket),
            load_table(build_dir, "ItemEffect", bucket), reviewed)
        text = generate_cooldowns_lua(recipes, items, names, reviewed, bucket)
    except (ColumnContractError, CooldownError, InputFileError, OSError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    out_file = args.output_dir / bucket.folder / "Cooldowns.lua"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_file, text)
    left_out = [f"{e['name']} ({i})" for i, e in reviewed.items() if int(i) not in items]
    print(f"Generated {out_file}: {len(recipes)} recipes, {len(items)} items"
          + (f"; no long cooldown in this build: {', '.join(left_out)}" if left_out else ""),
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
