"""check_updates: is there anything newer than our data, asked with as few requests as possible."""
import http.client
import io
import json

import pytest

import check_updates as cu
from buckets import get_bucket
from compare_builds import load_build
from tests.test_compare_builds import build

FOREVER = get_bucket("forever")
NEXT = "1.60.1.99999"
ITEMS = {"10": "Boots", "1": "Leather"}
OLD = {"100": ("Boots", "10", 1, {"1": 8}, 40, 70, 0),
       "200": ("Leftover", "10", 1, {"1": 8}, 40, 70, 0)}
EDITED = "2026-12-24T10:00:00Z"


class OwnError(Exception):
    """The table fetcher raises error classes of its own (HostBlockedError)."""


def listing(*versions):
    return json.dumps({"wow": [{"version": "12.0.0.1", "created_at": "2027-01-01 00:00:00"}],
                       "wowf": [{"version": v, "created_at": f"2026-12-{18 + i} 09:00:00"}
                                for i, v in enumerate(versions)]}).encode()


class World:
    """The outside world: every request is recorded."""

    def __init__(self, tmp_path, versions=(FOREVER.build,), new=None, edited=()):
        self.artifacts, self.sources = tmp_path / "artifacts", tmp_path / "sources"
        self.versions, self.new, self.edited = versions, new, edited
        self.asked = []
        folder = self.sources / "Forever"
        folder.mkdir(parents=True)
        (folder / "Leatherworking.json").write_text(json.dumps({"recipes": {
            "100": {"name": "Boots", "source": {"type": "TRAINER"}},
            "200": {"name": "Leftover", "source": {"type": "UNRESOLVED"}}}}))
        (folder / ".fetch_record.json").write_text(json.dumps({"pages": {
            f"wiki:{page}": {"fetched": "2026-12-22T21:29:21Z"}
            for page in FOREVER.wiki_pages.values()}}))

    def get(self, url):
        self.asked.append(url)
        if isinstance(self.versions, Exception):
            raise self.versions
        return listing(*self.versions)

    def fetch(self, version, tables):
        self.asked.append(version)
        build(self.artifacts / version, OLD if version == FOREVER.build else self.new, ITEMS)
        return True

    def opener(self, request, timeout):
        self.asked.append(request.full_url)
        if self.edited is None:
            raise OSError("down")
        pages = [{"title": p, "revisions": [{"timestamp": EDITED if p in self.edited
                                             else "2026-12-01T00:00:00Z"}]}
                 for p in FOREVER.wiki_pages.values()]
        return io.BytesIO(json.dumps({"query": {"pages": dict(enumerate(pages))}}).encode())

    def run(self, capsys):
        rc = cu.main(["--bucket", "forever", "--sources-dir", str(self.sources),
                      "--data-dir", str(self.artifacts)],
                     get=self.get, fetch=self.fetch, opener=self.opener)
        out = capsys.readouterr()
        return rc, out.out + out.err


def test_nothing_new_costs_two_requests(tmp_path, capsys):
    world = World(tmp_path)
    rc, text = world.run(capsys)
    assert rc == 0 and len(world.asked) == 2
    assert "Nothing new" in text


def test_builds_are_compared_as_numbers_within_the_product():
    builds = json.loads(listing("1.60.1.9999", "1.60.1.100000", "1.60.1.71542"))
    assert [v for v, _ in cu.newer_builds(builds, "wowf", "1.60.1.71542")] == ["1.60.1.100000"]


def test_a_new_build_with_changed_recipes(tmp_path, capsys):
    new = {**OLD, "100": ("Boots", "10", 1, {"1": 3}, 40, 70, 0),
           "300": ("Hoofwarmers", "10", 1, {"1": 4}, 75, 105, 0)}
    rc, text = World(tmp_path, (FOREVER.build, NEXT), new).run(capsys)
    assert rc == 0
    assert f"newer build: {NEXT} (2026-12-19)" in text
    assert "Leatherworking: 1 new, 1 changed" in text
    assert "+ Hoofwarmers" in text and "* Boots: Leather 8 -> 3" in text
    assert "Worth updating" in text


def test_a_change_only_in_a_recipe_we_leave_out_is_not_worth_it(tmp_path, capsys):
    new = {**OLD, "200": ("Leftover", "10", 1, {"1": 3}, 40, 70, 0)}
    rc, text = World(tmp_path, (FOREVER.build, NEXT), new).run(capsys)
    assert rc == 0
    assert "Leftover" not in text and "1 changed among recipes we leave out" in text
    assert "Worth updating" not in text and "No recipe we ship changed" in text


def test_an_edited_wiki_page_is_named(tmp_path, capsys):
    page = FOREVER.wiki_pages["Cooking"]
    rc, text = World(tmp_path, edited=(page,)).run(capsys)
    assert rc == 0 and f"{page} (2026-12-24)" in text
    assert "Nothing new" not in text


def test_a_silent_wiki_does_not_hide_the_game_check(tmp_path, capsys):
    rc, text = World(tmp_path, edited=None).run(capsys)
    assert rc == 0 and "wiki did not answer" in text
    assert "Nothing new" not in text        # not known, so not said


def test_no_build_list_is_not_reported_as_nothing_new(tmp_path, capsys):
    rc, text = World(tmp_path, OSError("HTTP 525")).run(capsys)
    assert rc == 2 and "try again later" in text and "Nothing new" not in text


def test_an_unusable_build_list_is_an_error(tmp_path, capsys):
    world = World(tmp_path)
    world.get = lambda url: b"<html>down</html>"
    assert world.run(capsys)[0] == 2


def test_failed_tables_are_an_error(tmp_path, capsys):
    world = World(tmp_path, (FOREVER.build, NEXT), OLD)
    world.fetch = lambda version, tables: False
    rc, text = world.run(capsys)
    assert rc == 2 and NEXT in text


@pytest.mark.parametrize("error", [http.client.IncompleteRead(b""), OwnError("blocked")])
def test_any_failure_of_the_request_is_a_plain_message(tmp_path, capsys, error):
    rc, text = World(tmp_path, error).run(capsys)
    assert rc == 2 and "try again later" in text
