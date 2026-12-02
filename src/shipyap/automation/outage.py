"""GitHub could not be reached: how long, per repository, and when the owner is told.

A temporary failure (ingestion's RETRYABLE codes) is retried by the next run and stays quiet. An
outage is told once, after MIN_RUNS failed runs in a row AND MIN_AGE since the first of them.
Tracked per repository, so one that keeps failing is never hidden by another that works; a
successful check of a repository ends its outage. Kept in `<state>/github-outage.json`; an
unusable record starts over.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from shipyap.automation.plan_route import _json_bytes, _read_json, _write_atomic, owner_clock

RECORD = "github-outage.json"
RECORD_VERSION = "1"
MIN_RUNS = 3
MIN_AGE = timedelta(hours=24)
_UTC = "%Y-%m-%dT%H:%M:%SZ"


def _load(path: Path) -> dict[str, dict]:
    try:
        value = _read_json(path)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(value, dict) or value.get("outage_version") != RECORD_VERSION:
        return {}
    entries = value.get("repositories")
    if not isinstance(entries, dict):
        return {}
    return {repo: entry for repo, entry in entries.items() if _valid(entry)}


def _valid(entry: object) -> bool:
    if not isinstance(entry, dict) or type(entry.get("runs")) is not int:
        return False
    if type(entry.get("told")) is not bool or not isinstance(entry.get("since"), str):
        return False
    try:
        datetime.strptime(entry["since"], _UTC)
    except ValueError:
        return False
    return True


def update(
    state_dir: Path,
    tracked: set[str],
    reached: set[str],
    failed: dict[str, str],  # repository: code
    now: datetime,
    utc_offset: str,
    *,
    new_run: bool,  # False: a later round of the same plan run, which counts no failure again
) -> str:
    """Record this run's checks; the sentence to tell the owner now, or "" (nothing to tell).
    Raises OSError when the record cannot be written: the caller must then say so itself."""
    path = state_dir / RECORD
    entries = _load(path)
    before = json.dumps(entries, sort_keys=True)
    entries = {r: e for r, e in entries.items() if r in tracked and r not in reached}
    due = {}
    for repo, code in failed.items() if new_run else ():
        entry = entries.setdefault(repo, {"since": now.strftime(_UTC), "runs": 0, "told": False})
        since = datetime.strptime(entry["since"], _UTC).replace(tzinfo=UTC)
        if since > now:  # the clock was set back: count from now
            since = now
            entry.update(since=now.strftime(_UTC), runs=0)
        entry["runs"] += 1
        if entry["runs"] >= MIN_RUNS and now - since >= MIN_AGE and not entry["told"]:
            entry["told"] = True
            due[repo] = (since, code)
    if json.dumps(entries, sort_keys=True) != before:
        record = {"outage_version": RECORD_VERSION, "repositories": entries}
        _write_atomic(path, _json_bytes(record))
    if not due:
        return ""
    first = owner_clock(min(since for since, _ in due.values()), utc_offset)
    where = ", ".join(f"{repo}: {code}" for repo, (_, code) in sorted(due.items()))
    return (
        f"Shipyap hasn't reached GitHub since {first:%d %b %H:%M} ({where[:100]}). "
        "It keeps retrying; check your internet connection."
    )
