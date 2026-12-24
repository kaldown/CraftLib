"""check_updates: is there anything newer than our data, asked with as few requests as possible."""
import http.client
import http.server
import io
import json
import threading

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


def listing(*versions):
    return json.dumps({"wow": [{"version": "12.0.0.1", "created_at": "2027-01-01 00:00:00"}],
                       "wowf": [{"version": v, "created_at": f"2026-12-{18 + i} 09:00:00"}
                                for i, v in enumerate(versions)]}).encode()


class World:
    """The outside world: every request is recorded."""

    def __init__(self, tmp_path, versions=(FOREVER.build,), new=None, edited=(), items=ITEMS):
        self.artifacts, self.sources = tmp_path / "artifacts", tmp_path / "sources"
        self.versions, self.new, self.edited = versions, new, edited
        self.asked, self.items, self.answer = [], items, lambda query: query
        folder = self.sources / "Forever"
        folder.mkdir(parents=True)
        for other in FOREVER.professions:
            (folder / f"{other}.json").write_text('{"recipes": {}}')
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
        build(self.artifacts / version, OLD if version == FOREVER.build else self.new,
              ITEMS if version == FOREVER.build else self.items)
        return True

    def opener(self, request, timeout):
        self.asked.append(request.full_url)
        if self.edited is None:
            raise OSError("down")
        pages = [{"title": p, "revisions": [{"timestamp": EDITED if p in self.edited
                                             else "2026-12-01T00:00:00Z"}]}
                 for p in FOREVER.wiki_pages.values()]
        return io.BytesIO(json.dumps({"query": self.answer(
            {"pages": dict(enumerate(pages))})}).encode())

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


def last_line(text):
    return text.strip().splitlines()[-1]


def test_an_answer_that_breaks_off_is_a_plain_message(tmp_path, capsys):
    rc, text = World(tmp_path, http.client.IncompleteRead(b"")).run(capsys)
    assert rc == 2 and "try again later" in last_line(text)


@pytest.mark.parametrize("versions", [
    (), ("1.60.1.100",), (None,), (FOREVER.build, FOREVER.build + "9-beta")])
def test_a_build_list_that_cannot_be_right_is_not_nothing_new(tmp_path, capsys, versions):
    rc, text = World(tmp_path, versions).run(capsys)
    assert rc == 2 and "Nothing" not in text and "wago.tools" in last_line(text)


def test_a_fault_of_our_own_is_not_called_an_outage(tmp_path, capsys):
    rc, text = World(tmp_path, TypeError("wrong arguments")).run(capsys)
    assert rc == 1 and "try again later" not in text
    assert "The check itself failed" in last_line(text) and "wrong arguments" in last_line(text)


def test_a_broken_record_is_not_blamed_on_the_wiki(tmp_path, capsys):
    world = World(tmp_path)
    (world.sources / "Forever" / ".fetch_record.json").write_text("{")
    rc, text = world.run(capsys)
    assert rc == 1 and "did not answer" not in text and "malformed JSON" in last_line(text)


def test_a_missing_source_file_is_an_error(tmp_path, capsys):
    world = World(tmp_path, (FOREVER.build, NEXT), OLD)
    (world.sources / "Forever" / "Cooking.json").unlink()
    rc, text = world.run(capsys)
    assert rc == 1 and "Cooking.json" in last_line(text)


@pytest.mark.parametrize("gone", ["absent", "missing", "all"])
def test_a_wiki_page_without_an_answer_is_not_unedited(tmp_path, capsys, gone):
    page, world = FOREVER.wiki_pages["Cooking"], World(tmp_path)

    def answer(query):
        rest = {k: p for k, p in query["pages"].items() if p["title"] != page}
        if gone == "missing":
            rest["-1"] = {"title": page, "missing": ""}
        return {"pages": {} if gone == "all" else rest}
    world.answer = answer
    rc, text = world.run(capsys)
    assert rc == 0 and "Nothing new" not in text and page in text


@pytest.mark.parametrize("how", ["normalized", "redirects"])
def test_a_wiki_page_under_another_title_is_the_page_we_read(tmp_path, capsys, how):
    page, world = FOREVER.wiki_pages["Cooking"], World(tmp_path)

    def answer(query):
        for p in query["pages"].values():
            p["title"] = p["title"].replace(page, "Moved")
        return {**query, how: [{"from": page, "to": "Moved"}]}
    world.answer = answer
    rc, text = world.run(capsys)
    assert rc == 0 and "Nothing new" in text


def test_without_a_record_no_page_is_called_edited(tmp_path, capsys):
    world = World(tmp_path)
    (world.sources / "Forever" / ".fetch_record.json").unlink()
    rc, text = world.run(capsys)
    assert rc == 0 and "edited since" not in text and "Nothing new" not in text
    assert ".fetch_record.json" in text


def test_a_left_out_recipe_whose_item_arrives_is_new(tmp_path, capsys):
    """Left out because the created item had no data; a build that adds it makes it real."""
    old = {**OLD, "200": ("Draught", "20", 1, {"1": 8}, 40, 70, 0)}
    world = World(tmp_path, (FOREVER.build, NEXT), old, items={**ITEMS, "20": "Draught"})
    world.fetch = lambda version, tables: build(
        world.artifacts / version, old, ITEMS if version == FOREVER.build else world.items) or True
    rc, text = world.run(capsys)
    assert rc == 0 and "+ Draught" in text and "Worth updating" in text


def test_tables_that_lack_most_recipes_give_no_verdict(tmp_path, capsys):
    half = {"300": ("Hoofwarmers", "10", 1, {"1": 4}, 75, 105, 0)}
    rc, text = World(tmp_path, (FOREVER.build, NEXT), half).run(capsys)
    assert rc == 2 and "Worth updating" not in text and NEXT in last_line(text)


def test_pinned_tables_without_a_recipe_we_ship_give_no_verdict(tmp_path, capsys):
    world = World(tmp_path, (FOREVER.build, NEXT), OLD)
    source = world.sources / "Forever" / "Leatherworking.json"
    data = json.loads(source.read_text())
    data["recipes"]["400"] = {"name": "Cloak", "source": {"type": "TRAINER"}}
    source.write_text(json.dumps(data))
    rc, text = world.run(capsys)
    assert rc == 2 and "Nothing" not in text and FOREVER.build in last_line(text)


def test_a_renamed_column_gives_no_verdict(tmp_path, capsys):
    world = World(tmp_path, (FOREVER.build, NEXT), OLD)
    real = world.fetch

    def fetch(version, tables):
        real(version, tables)
        path = world.artifacts / version / "SkillLineAbility.csv"
        path.write_text(path.read_text().replace("TrivialSkillLineRankLow", "Renamed"))
        return True
    world.fetch = fetch
    rc, text = world.run(capsys)
    assert rc == 2 and "Traceback" not in text and "not usable" in last_line(text)


# --- the real requests, against a server on this machine ---------------------------------

needs_fetcher = pytest.mark.skipif(not (cu.DB2_DIR / "scripts" / "fetch.py").exists(),
                                   reason="vendor/db2-parser is not checked out")


@pytest.fixture
def site(tmp_path, monkeypatch):
    """wago.tools and the wiki on this machine; `site.replies[table]` replaces one answer."""
    monkeypatch.syspath_prepend(str(cu.DB2_DIR / "scripts"))
    import fetch
    world = World(tmp_path, (FOREVER.build, NEXT),
                  {**OLD, "100": ("Boots", "10", 1, {"1": 3}, 40, 70, 0)})
    for version in world.versions:
        world.fetch(version, ())
    served = tmp_path / "served"
    world.artifacts.rename(served)
    world.replies, world.asked = {}, []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            world.asked.append(self.path)
            code, headers, body = 200, {}, None
            if self.path == "/builds":
                name, body = "builds", world.get("")
                world.asked.pop()
            elif self.path.startswith("/wiki"):
                name, body = "wiki", world.opener(cu.urllib.request.Request(
                    "http://x" + self.path), 1).read()
                world.asked.pop()
            else:
                name, _, build_no = self.path[len("/db2/"):].partition("/csv?build=")
                body = (served / build_no / f"{name}.csv").read_bytes()
            code, headers, body = world.replies.get(name, (code, headers, body))
            self.send_response(code)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(fetch, "WAGO_BASE_URL", base + "/db2")
    monkeypatch.setattr(cu, "BUILDS_URL", base + "/builds")
    monkeypatch.setattr(cu, "API_URL", base + "/wiki")
    monkeypatch.setattr(cu, "SECOND_TRY", (0,))

    def run(capsys):
        rc = cu.main(["--bucket", "forever", "--sources-dir", str(world.sources),
                      "--data-dir", str(world.artifacts)])
        out = capsys.readouterr()
        return rc, out.err + out.out        # the fetcher's progress first, the verdict last
    world.run = run
    yield world
    server.shutdown()
    server.server_close()


@needs_fetcher
def test_the_real_requests_find_a_changed_recipe(site, capsys):
    rc, text = site.run(capsys)
    assert rc == 0 and "* Boots: Leather 8 -> 3" in text and "Worth updating" in last_line(text)
    assert len(site.asked) == 2 + 2 * len(cu.TABLES)


@needs_fetcher
@pytest.mark.parametrize("reply", [(200, {}, b"Service temporarily\nunavailable\n"),
                                   (200, {}, b"SkillLine,Spell\n165,1"), (503, {}, b"down")])
def test_an_unusable_table_gives_no_verdict_and_is_not_kept(site, capsys, reply):
    site.replies["SkillLineAbility"] = reply
    rc, text = site.run(capsys)
    assert rc == 2 and "try again later" in last_line(text)
    del site.replies["SkillLineAbility"]
    assert "Worth updating" in site.run(capsys)[1]


@needs_fetcher
def test_a_blocked_host_is_not_told_to_try_later(site, capsys):
    for what in ("SkillLineAbility", "builds"):
        site.replies[what] = (403, {}, b"Approval required for wago.tools:443")
        rc, text = site.run(capsys)
        assert rc == 2 and "try again later" not in text
        assert "Approval required for wago.tools:443" in last_line(text)


@needs_fetcher
def test_a_site_that_asks_for_a_long_wait_is_not_waited_for(site, capsys, monkeypatch):
    monkeypatch.setattr(cu.time, "sleep", lambda s: pytest.fail(f"waited {s} s"))
    site.replies["SkillLineAbility"] = (503, {"Retry-After": "850"}, b"busy")
    rc, text = site.run(capsys)
    assert rc == 2 and "try again later" in last_line(text)
    assert len(site.asked) == 2             # the first failure decides; nothing more is asked
