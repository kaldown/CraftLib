"""How the pipeline asks a web site for a page, and the record of what it asked.

Shared by the Wowhead page store (wowhead.PageStore) and the wiki step (wiki.fetch_wikitext);
the DB2 tables follow the same rules in vendor/db2-parser/scripts/fetch.py.

An error answer (HTTP 403, 429, 5xx, no answer, an empty page) is followed by a cooldown and
the same page is asked again, a few times with growing waits; then the page counts as failed
and the run goes on with the next one. The record is written after every page, so a run that
was stopped is continued by starting it again.
"""
import email.utils
import http.client
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from pipeline_io import atomic_write_text

# Seconds to wait before each further round; both sites need about a minute to calm down.
COOLDOWNS = (60, 120, 300)
# A Retry-After beyond this is not waited for: the page fails and a later run asks again.
MAX_WAIT = 900
# One file per bucket, beside the page caches (gitignored like them).
RECORD_NAME = ".fetch_record.json"

# How a filtering proxy between this machine and the site words its own 403.
_BLOCK_WORDS = ("blocked by network policy", "approval required for", "blocked by local rule",
                "blocked by org policy", "tunnel connection failed: 403")


class HostBlockedError(RuntimeError):
    """This machine's own network refuses the host; waiting does not help."""


class Reply(NamedTuple):
    status: int                  # 0: no answer at all
    text: str
    retry_after: float = 0       # seconds the server asked for, 0 when it did not


def retry_after(headers) -> float:
    """Seconds a Retry-After header asks for (a number or a date); 0 without a usable one."""
    value = str((headers.get("Retry-After") if headers else "") or "").strip()
    if value.isdigit():
        return int(value)
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return 0


def error_text(error) -> str:
    """The page an HTTPError came with, "" when it broke off: the status is the answer."""
    try:
        return error.read().decode("utf-8", errors="replace")
    except (http.client.HTTPException, OSError):
        return ""


def problem(reply: Reply) -> "str | None":
    """Why the answer is not a page, or None when it is one."""
    if reply.status == 0:
        return "no answer"
    if reply.status != 200:
        return f"HTTP {reply.status}"
    return None if reply.text.strip() else "an empty page"


def ask(send, sleep=time.sleep, log=None, name: str = "the page") -> Reply:
    """The answer of send() (a Reply or (status, text)), asked again after each cooldown while
    it is an error worth waiting out. Any other status (202, 404, ...) is returned at once.

    Raises HostBlockedError, without waiting, when this machine's network refused.
    """
    log = log or (lambda msg: print(msg, file=sys.stderr))
    for wait in (*COOLDOWNS, None):
        reply = Reply(*send())
        if reply.status in (0, 403) and any(w in reply.text.lower() for w in _BLOCK_WORDS):
            raise HostBlockedError(reply.text.strip())
        why = problem(reply)
        transient = reply.status in (0, 200, 403, 429) or reply.status >= 500
        if why is None or not transient or wait is None or reply.retry_after > MAX_WAIT:
            return reply
        wait = max(wait, reply.retry_after)
        log(f"{name}: {why}; asking again in {wait:.0f} s")
        sleep(wait)
    raise AssertionError("unreachable")  # the last round always returns


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FetchRecord:
    """What was asked for, on disk: {"pages": {name: {"from", "fetched", "build", "failed"
    (times given up on), "lastError", "lastFailed"}}}. "build" is the client build the page
    was read for: a page of another build is asked for once more (pages follow the game)."""

    def __init__(self, path, now=_utc_now):
        self.path, self._now = Path(path), now
        try:
            pages = json.loads(self.path.read_text(encoding="utf-8"))["pages"]
            ok = isinstance(pages, dict) and all(isinstance(e, dict) for e in pages.values())
        except (OSError, ValueError, KeyError, TypeError):
            ok = False
        # A record that cannot be read costs a few requests, never data: start afresh.
        self.pages: dict = pages if ok else {}

    def build_of(self, name: str) -> "str | None":
        return self.pages.get(name, {}).get("build")

    def fetched(self, name: str, url: str, build: "str | None") -> None:
        entry = self.pages.setdefault(name, {})
        entry.update({"from": url, "fetched": self._now(), "build": build,
                      "failed": entry.get("failed", 0)})
        self._save()

    def failed(self, name: str, why: str) -> None:
        entry = self.pages.setdefault(name, {})
        entry.update({"failed": entry.get("failed", 0) + 1, "lastError": why,
                      "lastFailed": self._now()})
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.path, json.dumps({"pages": self.pages},
                                                indent=1, sort_keys=True) + "\n")
