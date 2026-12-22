"""lua_data: Lua data files read as text, never run."""
import pytest

from lua_data import LuaDataError, read_assignments, read_globals


def test_saved_variables_table():
    text = '''DB = {
["char"] = { ["A \\"B\\""] = { [3400] = true, [1] = false } },
["n"] = -1.5, ["none"] = nil,
["list"] = { "x", { ["id"] = 7 }, },
}
OTHER = nil
'''
    got = read_globals(text)
    assert got["DB"] == {"char": {'A "B"': {3400: True, 1: False}}, "n": -1.5,
                         "list": ["x", {"id": 7}]}
    assert got["OTHER"] is None


def test_comments_escapes_and_mixed_tables():
    text = 'T = { -- a comment with { and "\n 5, k = "a\\nb\\65", --[[ long\n } ]] 6; [9] = [[raw "x"]] }'
    assert read_globals(text)["T"] == {1: 5, 2: 6, "k": "a\nbA", 9: 'raw "x"'}


def test_assignments_follow_local_names():
    text = '''local ADDON, ns = ...
ns.INFO = ns.INFO or {}
local R = ns.INFO
R["Alchemy"] = R["Alchemy"] or {}
do local P = R["Alchemy"]
P["Elixir"]={i=11461,t="trainer"}
end
ns.SEEN = { seen = {}, players = 106 }
local S = ns.SEEN
S.seen[2149]=38
'''
    got = dict(read_assignments(text))
    assert got[("ns", "INFO", "Alchemy", "Elixir")] == {"i": 11461, "t": "trainer"}
    assert got[("ns", "SEEN")] == {"seen": {}, "players": 106}
    assert got[("ns", "SEEN", "seen", 2149)] == 38


def test_code_is_skipped_and_never_evaluated():
    text = '''local function f(a) x = os.execute("rm") return a end
A = f(3)
B = { 1, 2 }
C = "a" .. "b"
if B == nil then D = 4 end
'''
    got = dict(read_assignments(text))
    assert got[("B",)] == [1, 2]
    assert ("A",) not in got and ("C",) not in got and ("x",) not in got


@pytest.mark.parametrize("text", ['T = { 1, ', 'T = "open', "T = { [f()] = 1 }"])
def test_a_broken_saved_file_is_an_error(text):
    with pytest.raises(LuaDataError):
        read_globals(text)
