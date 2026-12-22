"""What proves a Forever recipe: seen in game, the build's tables, a page, or only Classic."""
import pytest

from forever_resolve import (IngameFacts, assign_owners, build_claims, drop_shared_taught,
                             match_wiki, resolve)
from tests.test_forever_resolve import facts, row
from wiki import index_rows, parse_rows

LEFTOVER = dict(leftover_category="SEASON OF DISCOVERY", created_item="99", created_missing=True)
LISTED = IngameFacts(present=True, trainer_skill=None)
LEARNED = IngameFacts(present=True, trainer_skill=None, learned=True)
TAUGHT = IngameFacts(present=True, trainer_skill=None, taught=True)
ITEM = dict(teaching_item="6002", rsr=40, buy_price=500)


# --- in game: listed proves nothing, learned does ---------------------------------------

@pytest.mark.parametrize("absent", [LEFTOVER, dict(acquire=3)])
def test_a_listed_recipe_the_tables_mark_absent_stays_out(absent):
    # The client's list is its own table: it shows every leftover too.
    assert resolve(facts(**absent), row(), LISTED, None).review.startswith("not in game: DB2")


def test_a_learned_recipe_is_in_game_whatever_the_tables_say():
    res = resolve(facts(**LEFTOVER), row(), LEARNED, None)
    assert res.review is None
    assert "in-game capture has it" in res.notes[0]


def test_a_learned_recipe_is_proven_in_game_and_keeps_where_its_type_is_from():
    res = resolve(facts(**ITEM), row("VENDOR"), LEARNED, None)
    assert res.source == {"type": "VENDOR", "certainty": "INGAME", "typeFrom": "WIKI",
                          "itemId": 6002, "cost": 500}
    assert resolve(facts(**ITEM), row("VENDOR"), LISTED, None).source["certainty"] == "WIKI"


def test_a_learned_recipe_without_a_usable_source_is_still_a_review():
    assert resolve(facts(), "no wiki row", LEARNED, None).review == "no wiki row"


def test_a_recipe_seen_at_a_trainer():
    res = resolve(facts(), row("DROP", skill=40), TAUGHT, None)
    # No learn skill comes with it, so that still rests on the page.
    assert res.source == {"type": "TRAINER", "certainty": "INGAME"}
    assert res.difficulty["orangeFrom"] == "WIKI"
    assert res.notes == ("in-game trainer teaches it; wiki source 'Drop'",)


def test_learned_and_taught_needs_no_type_origin():
    both = IngameFacts(present=True, trainer_skill=None, learned=True, taught=True)
    assert resolve(facts(), row(), both, None).source == {"type": "TRAINER",
                                                          "certainty": "INGAME"}


def test_taught_is_dropped_when_another_live_spell_has_the_name():
    # The addon matches a trainer's list to recipes by name.
    old, new = facts(spell_id="1"), facts(spell_id="2")
    ingame = {"1": TAUGHT, "2": LISTED}
    assert drop_shared_taught([old, new], ingame, absent=set())["1"].taught is False
    assert drop_shared_taught([old, new], ingame, absent={"2"})["1"].taught is True
    assert drop_shared_taught([old, facts(spell_id="2", name="Other")], ingame,
                              absent=set())["1"].taught is True


# --- a wiki row the page marks as an old Classic recipe ---------------------------------

PAGE = """{| class="x"
! Item !! Skill !! Type !! New? !! Source
|-
| [[Linen Cloak]] || 40 || || Old || Trainer
|-
| [[Linen Vest]] || 40 || || {{text|uncommon|NEW}} || Trainer
|}
{| class="x"
! Item !! Skill !! Source
|-
| [[Linen Robe]] || 40 || Trainer
|}"""


def test_the_page_marks_old_rows():
    assert [(r.key, r.old) for r in parse_rows(PAGE)] == [
        ("linen cloak", True), ("linen vest", False), ("linen robe", False)]


@pytest.mark.parametrize("key, marked", [("linen cloak", True), ("linen vest", False)])
def test_a_source_from_an_old_row_says_so(key, marked):
    r = next(r for r in parse_rows(PAGE) if r.key == key)
    res = resolve(facts(), r, None, None)
    assert res.source.get("classic") is (True if marked else None)
    # Only where the type rests on the row: a guide or an in-game trainer says it itself.
    assert "classic" not in resolve(facts(), r, TAUGHT, None).source


# --- a leftover twin claims no wiki row -------------------------------------------------

def test_a_leftover_twin_leaves_the_row_to_the_real_recipe():
    real = facts(spell_id="7147")
    twin = facts(spell_id="439114", rsr=40, teaching_item="5", **LEFTOVER)
    index = index_rows([row("TRAINER", skill=40)])
    claims = build_claims([real, twin], index, absent={"439114"})
    owners = assign_owners([real, twin], index, claims)
    assert claims == {"linen cloak": ["7147"]}
    assert match_wiki(real, index, {}, claims, owners).kind == "TRAINER"


# --- first seen in a new build ----------------------------------------------------------

def test_a_recipe_new_in_a_build_ships_unknown_on_its_pattern_alone():
    res = resolve(facts(added_in="1.60.1.71542", **ITEM), "no wiki row", None, None)
    assert res.source == {"type": "UNKNOWN", "certainty": "DB2", "itemId": 6002}
    assert (res.difficulty["orange"], res.difficulty["orangeFrom"]) == (40, "ITEM")
    assert res.notes == ("first seen in build 1.60.1.71542; unverified: only the build's "
                         "tables describe it",)


@pytest.mark.parametrize("why, kw, wiki", [
    ("not new", ITEM, "no wiki row"),
    ("no pattern", dict(added_in="b"), "no wiki row"),
    ("pattern without a rank", dict(added_in="b", teaching_item="6002", rsr=0), "no wiki row"),
    ("ambiguous", dict(added_in="b", **ITEM), "ambiguous: wiki row 'x' matches spells 1, 2"),
])
def test_nothing_else_ships_that_way(why, kw, wiki):
    assert resolve(facts(**kw), wiki, None, None).review == wiki


# --- two rows of one name, the twin already out ------------------------------------------

def _pick(f, rows):
    index = index_rows(rows)
    claims = build_claims([f], index)
    return match_wiki(f, index, {}, claims, assign_owners([f], index, claims))


def _row(skill, line, kind="TRAINER"):
    import dataclasses
    return dataclasses.replace(row(kind, skill=skill), line_no=line)


def test_a_row_above_yellow_is_the_other_versions():
    f = facts(yellow=155, gray=175)
    assert _pick(f, [_row(135, 1), _row(160, 2)]).skill == 135


def test_two_rows_that_both_fit_stay_ambiguous():
    f = facts(yellow=155, gray=175)
    assert _pick(f, [_row(135, 1), _row(150, 2)]).startswith("ambiguous: 2 wiki rows")


def test_no_row_fits_stays_ambiguous():
    f = facts(yellow=100, gray=175)
    assert _pick(f, [_row(135, 1), _row(150, 2)]).startswith("ambiguous: 2 wiki rows")


def test_rows_that_say_the_same_are_one():
    f = facts(yellow=155, gray=175)
    assert _pick(f, [_row(135, 1), _row(135, 2)]).skill == 135
    assert _pick(f, [_row(135, 1), _row(135, 2, "DROP")]).startswith("ambiguous")


def test_a_pattern_whose_rank_matches_no_row_gets_none():
    # The rank names the recipe's own row; without a match neither row is shown to be it.
    f = facts(yellow=155, gray=175, teaching_item="6002", rsr=140)
    assert _pick(f, [_row(135, 1), _row(160, 2)]).startswith("ambiguous")
