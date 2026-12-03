import json
from pathlib import Path

import pytest

import generate_recipes as gr
from buckets import get_bucket

ALLOWLIST = Path(__file__).resolve().parent.parent.parent / "Data" / "Sources" / "vendor_reagents.json"


def test_allowlist_is_valid_and_well_shaped():
    data = json.loads(ALLOWLIST.read_text())
    assert "vendorReagents" in data
    reagents = data["vendorReagents"]
    assert reagents, "allowlist must not be empty"
    for item_id, meta in reagents.items():
        assert item_id.isdigit(), f"key {item_id!r} must be a numeric itemId string"
        assert isinstance(meta.get("name"), str) and meta["name"], f"{item_id} needs a name"
        assert "verified" in meta, f"{item_id} needs an explicit verified flag"
        if "flavors" in meta:
            # FOREVER: a Forever entry must name its scope (registry vendor_explicit_scope).
            assert set(meta["flavors"]) <= {"DEFAULT", "SOD", "FOREVER"}, f"{item_id} bad flavors"


def test_known_vendor_reagents_present_and_gating_items_absent():
    reagents = json.loads(ALLOWLIST.read_text())["vendorReagents"]
    # Canonical vendor-sold reagents must be allowlisted.
    for item_id in ("2320", "3371", "8925", "2678"):
        assert item_id in reagents
    # BuyPrice>0 but NOT vendor-stocked: must never be allowlisted (data-truth).
    for item_id in ("14047", "2770", "2318"):  # Runecloth, Copper Ore, Light Leather
        assert item_id not in reagents


def test_simple_flour_is_default_only():
    reagents = json.loads(ALLOWLIST.read_text())["vendorReagents"]
    # 30817 is absent from the Era/SoD DB2 build, so it must be flavor-scoped to DEFAULT
    # or generating the SoD table would fail loud.
    assert reagents["30817"]["flavors"] == ["DEFAULT"]


# --- compute_vendor_prices ---------------------------------------------------

def _isparse_row(item_id, buy, sell, vsc):
    return {"ID": str(item_id), "BuyPrice": str(buy), "SellPrice": str(sell),
            "VendorStackCount": str(vsc), "Display_lang": f"Item{item_id}"}


def _details(*rows):
    return {r["ID"]: r for r in rows}


def test_per_unit_pins_divide_by_vendor_stack_count():
    allowlist = {
        "3371": {"name": "Empty Vial", "verified": True},
        "3372": {"name": "Leaded Vial", "verified": True},
        "8925": {"name": "Crystal Vial", "verified": True},
        "2678": {"name": "Mild Spices", "verified": True},
    }
    details = _details(
        _isparse_row(3371, 20, 1, 5),
        _isparse_row(3372, 200, 10, 5),
        _isparse_row(8925, 2500, 125, 5),
        _isparse_row(2678, 10, 0, 5),
    )
    by_id = {e["itemId"]: e["perUnit"] for e in gr.compute_vendor_prices(allowlist, details, "DEFAULT")}
    assert by_id == {3371: 4, 3372: 40, 8925: 500, 2678: 2}


def test_membership_gates_not_buyprice():
    # Runecloth/Copper Ore have BuyPrice>0 in ItemSparse but are NOT allowlisted,
    # so they must never appear in the computed table.
    allowlist = {"2320": {"name": "Coarse Thread", "verified": True}}
    details = _details(
        _isparse_row(2320, 10, 2, 1),
        _isparse_row(14047, 1600, 400, 1),  # Runecloth
        _isparse_row(2770, 20, 5, 1),       # Copper Ore
    )
    ids = {e["itemId"] for e in gr.compute_vendor_prices(allowlist, details, "DEFAULT")}
    assert ids == {2320}


def test_missing_from_itemsparse_raises_named():
    allowlist = {"9999999": {"name": "Phantom Reagent", "verified": True}}
    with pytest.raises(ValueError) as exc:
        gr.compute_vendor_prices(allowlist, _details(), "DEFAULT")
    assert "Phantom Reagent" in str(exc.value) and "9999999" in str(exc.value)


def test_buyprice_zero_raises_named():
    allowlist = {"3371": {"name": "Empty Vial", "verified": True}}
    details = _details(_isparse_row(3371, 0, 0, 5))
    with pytest.raises(ValueError) as exc:
        gr.compute_vendor_prices(allowlist, details, "DEFAULT")
    assert "Empty Vial" in str(exc.value) and "3371" in str(exc.value)


def test_flavor_scope_excludes_default_only_item_on_sod():
    allowlist = {"30817": {"name": "Simple Flour", "verified": True, "flavors": ["DEFAULT"]}}
    details = _details(_isparse_row(30817, 25, 0, 5))
    assert gr.compute_vendor_prices(allowlist, details, "SOD") == []
    # ...but present on DEFAULT:
    out = gr.compute_vendor_prices(allowlist, details, "DEFAULT")
    assert [e["itemId"] for e in out] == [30817]


def test_non_integer_per_unit_rounds():
    allowlist = {"3371": {"name": "Empty Vial", "verified": True}}
    details = _details(_isparse_row(3371, 21, 0, 5))  # 21/5 = 4.2
    out = gr.compute_vendor_prices(allowlist, details, "DEFAULT")
    assert out[0]["perUnit"] == 4


# --- generate_vendor_prices_lua ----------------------------------------------

def _entry(item_id, per, buy, vsc, name):
    return {"itemId": item_id, "perUnit": per, "buyPrice": buy, "vsc": vsc,
            "name": name, "verified": True}


def test_lua_sod_carries_profile_tag():
    # flavor -> profile rename: the emitter now always emits profile= for every bucket
    lua = gr.generate_vendor_prices_lua([_entry(3371, 4, 20, 5, "Empty Vial")], get_bucket("sod"))
    assert 'profile = "SOD",' in lua
    assert "flavor =" not in lua
    assert "[3371] = 4," in lua
    assert "CraftLib:RegisterVendorPrices({" in lua


def test_lua_tbc_carries_profile_tag():
    # TBC (formerly the "DEFAULT" token) now also carries an explicit profile= tag
    lua = gr.generate_vendor_prices_lua([_entry(3371, 4, 20, 5, "Empty Vial")], get_bucket("tbc"))
    assert 'profile = "TBC",' in lua
    assert "flavor =" not in lua
    assert "[3371] = 4," in lua


# --- emit_vendor_prices END-TO-END (profile->flavor split; the regression gap) --------------
# This is the seam the unit tests missed: emit_vendor_prices receives a PROFILE token but must
# pass the bucket's registry vendor_scope ("DEFAULT"/"SOD") to compute (for allowlist scoping)
# while emitting the PROFILE token as the guard tag. A token like "TBC" must NOT drop a "flavors": ["DEFAULT"] entry.

def _write_allowlist(tmp_path):
    # Two verified reagents: one GLOBAL (no flavors), one scoped DEFAULT-only (like Simple Flour).
    allowlist = {
        "vendorReagents": {
            "3371": {"name": "Empty Vial", "verified": True},  # global - all profiles
            "30817": {"name": "Simple Flour", "verified": True, "flavors": ["DEFAULT"]},
        }
    }
    p = tmp_path / "allowlist.json"
    p.write_text(json.dumps(allowlist))
    return p


def _emit_details():
    # Minimal ItemSparse rows so both reagents are priceable (BuyPrice / VendorStackCount).
    return _details(_isparse_row(3371, 20, 1, 5), _isparse_row(30817, 25, 0, 5))


@pytest.mark.parametrize("profile_token", ["TBC", "WOTLK"])
def test_emit_continuous_tier_keeps_default_only_reagent(tmp_path, profile_token):
    # TBC and WotLK have vendor_scope DEFAULT (Vanilla's is SOD: the Era build lacks DEFAULT-only
    # reagents), so the DEFAULT-only reagent MUST be present and the file MUST carry the real profile guard tag.
    out = gr.emit_vendor_prices(_emit_details(), get_bucket(profile_token.lower()), tmp_path,
                                allowlist_path=_write_allowlist(tmp_path))
    lua = out.read_text()
    assert f'profile = "{profile_token}",' in lua
    assert "[3371] = 4," in lua    # global reagent
    assert "[30817] = 5," in lua   # DEFAULT-only reagent NOT dropped (25/5 = 5)


def test_emit_sod_excludes_default_only_reagent(tmp_path):
    # SoD maps to the SOD allowlist bucket: the DEFAULT-only reagent is absent (only the global one),
    # and the file carries profile = "SOD".
    out = gr.emit_vendor_prices(_emit_details(), get_bucket("sod"), tmp_path,
                                allowlist_path=_write_allowlist(tmp_path))
    lua = out.read_text()
    assert 'profile = "SOD",' in lua
    assert "[3371] = 4," in lua       # global reagent present
    assert "[30817]" not in lua       # DEFAULT-only reagent correctly excluded on SoD


# --- real-DB2 integration (self-skips when the cached build is absent, e.g. bare CI) ---

_TBC_ISPARSE = (Path(__file__).resolve().parent.parent.parent
                / "vendor" / "db2-parser" / "artifacts" / "2.5.5.65895" / "ItemSparse.csv")


_ALLOWLIST = Path(__file__).resolve().parent.parent.parent / "Data" / "Sources" / "vendor_reagents.json"


@pytest.mark.skipif(not _TBC_ISPARSE.exists(), reason="cached TBC DB2 build not present")
def test_real_db2_pins_and_gating():
    allowlist = gr.load_vendor_reagents(_ALLOWLIST)
    details = gr.load_item_details(_TBC_ISPARSE.parent, get_bucket("tbc"))
    by_id = {e["itemId"]: e["perUnit"] for e in gr.compute_vendor_prices(allowlist, details, "DEFAULT")}
    # Per-unit pins straight from the real DB2 build (guards against a schema/data shift).
    assert by_id[3371] == 4 and by_id[3372] == 40 and by_id[8925] == 500 and by_id[2678] == 2
    # BuyPrice>0 but not allowlisted: must be absent.
    for gated in (14047, 2770, 2318):
        assert gated not in by_id


# --- Forever entries: recorded at Forever merchants, Classic scopes kept ---------------
# Evidence: LazyProf's merchant memory (vendorPrices) of the 2026-12-01 Forever walk, which
# records only gold-priced, unlimited-stock items that are profession reagents.

_ORIGINAL_28 = {
    "2320", "2321", "4291", "8343", "14341", "3371", "3372", "8925", "18256", "2880",
    "3466", "18567", "3857", "4289", "2678", "2692", "3713", "1179", "30817", "2604",
    "6260", "4341", "6261", "2605", "2325", "4342", "4340", "10290",
}
_SEEN_ON_FOREVER_26 = _ORIGINAL_28 - {"3857", "30817"}
_FOREVER_ONLY_23 = {
    "159", "1205", "1645", "1708", "2324", "2594", "2596", "2723", "3030", "4399", "4400",
    "4470", "4536", "4605", "6217", "6530", "8766", "10284", "11291", "16583", "17034",
    "17035", "247786",
}


def test_forever_entries_are_recorded_and_classic_scopes_kept():
    allowlist = gr.load_vendor_reagents(ALLOWLIST)
    for item_id in _SEEN_ON_FOREVER_26:
        assert set(allowlist[item_id].get("flavors", [])) == {"DEFAULT", "SOD", "FOREVER"}, item_id
    # Coal was not seen at a Forever merchant: stays unscoped (Classic clients only).
    assert "flavors" not in allowlist["3857"]
    # The Classic Simple Flour was not seen on Forever either.
    assert allowlist["30817"]["flavors"] == ["DEFAULT"]
    for item_id in _FOREVER_ONLY_23:
        assert allowlist[item_id]["flavors"] == ["FOREVER"], item_id
        assert allowlist[item_id]["verified"] is True, item_id
    assert set(allowlist) == _ORIGINAL_28 | _FOREVER_ONLY_23

    details = _details(*(_isparse_row(int(i), 100, 25, 1) for i in allowlist))
    default_ids = {str(e["itemId"]) for e in gr.compute_vendor_prices(allowlist, details, "DEFAULT")}
    sod_ids = {str(e["itemId"]) for e in gr.compute_vendor_prices(allowlist, details, "SOD")}
    forever_ids = {str(e["itemId"]) for e in
                   gr.compute_vendor_prices(allowlist, details, "FOREVER", explicit=True)}
    # No Classic table changes.
    assert default_ids == _ORIGINAL_28
    assert sod_ids == _ORIGINAL_28 - {"30817"}
    # Forever gets exactly the 49 recorded items.
    assert forever_ids == _SEEN_ON_FOREVER_26 | _FOREVER_ONLY_23
    assert len(forever_ids) == 49
