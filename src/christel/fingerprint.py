"""Recognising that an older database was put back, for example by OneDrive (PLAN.md, decision 14).

After each save, a checksum of the database and the time of its newest entry are kept in the state folder of
this PC. That is no backup and contains no data. The database only ever grows, so the present one is right if
it still contains exactly what was saved then: whatever is newer was added since, perhaps on another PC.

While a save is under way, the file names both states. So wherever it is interrupted, one of them fits.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from christel import atomic, config
from christel.errors import StoreError, describe

Print = dict[str, str | None]  # digest, until


def _at(entry: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(entry["recorded_at"])


def _entries(holder: dict[str, Any]) -> Iterator[dict[str, Any]]:
    if "recorded_at" in holder:
        yield holder
    for value in holder.values():
        if isinstance(value, list):
            yield from (item for item in value if isinstance(item, dict))


def _moved_in(holder: dict[str, Any]) -> dict[str, datetime]:
    """Letters that came from another bill, and when. They keep the time at which they were first recorded."""
    first: dict[str, tuple[str, datetime]] = {}
    for entry in holder["history"]:
        if entry["type"] == "letter_moved":
            first.setdefault(entry["letter"], (entry["direction"], _at(entry)))
    return {letter: at for letter, (direction, at) in first.items() if direction == "in"}


def _until(holder: dict[str, Any], last: datetime) -> dict[str, Any] | None:
    """The bill, reclaim, refund or paper as it was at that moment; None if it did not exist yet."""
    if "recorded_at" in holder and _at(holder) > last:
        return None
    moved = _moved_in(holder)
    then = {
        name: [
            item
            for item in value
            if not isinstance(item, dict) or max(_at(item), moved.get(item["id"], _at(item))) <= last
        ]
        if isinstance(value, list)
        else value
        for name, value in holder.items()
    }
    return None if "letters" in then and not then["letters"] else then


def _digest(raw: dict[str, Any], until: str | None) -> str:
    then: dict[str, list[Any]] = {}
    if until:
        last = datetime.fromisoformat(until)
        kept = {kind: [then for holder in raw[kind] if (then := _until(holder, last))] for kind in sorted(raw)}
        then = {kind: holders for kind, holders in kept.items() if holders}
    return hashlib.sha256(json.dumps(then, sort_keys=True).encode()).hexdigest()


def of(raw: dict[str, Any]) -> Print:
    latest = max((_at(entry) for holders in raw.values() for holder in holders for entry in _entries(holder)), default=None)
    until = latest.isoformat() if latest else None
    return {"digest": _digest(raw, until), "until": until}


def _fits(raw: dict[str, Any], known: Print | None) -> bool:
    return known is not None and _digest(raw, known["until"]) == known["digest"]


def load() -> dict[str, Any] | None:
    """None if this PC has never saved this database."""
    path = config.fingerprint_path()
    try:
        known = json.loads(path.read_text(encoding="utf-8"))
        return known if set(known) == {"saved", "saving", "at"} else None
    except FileNotFoundError:
        return None
    except (ValueError, TypeError):  # damaged: as if it was not there, and the archive is compared instead
        return None
    except OSError as exc:
        raise StoreError(f"Nothing was changed. {path} cannot be read: {describe(exc)}") from exc


def write(saved: Print, saving: Print | None = None) -> None:
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    atomic.write_text(config.fingerprint_path(), json.dumps({"saved": saved, "saving": saving, "at": now}))


def matches(raw: dict[str, Any], known: dict[str, Any]) -> bool:
    return _fits(raw, known["saving"]) or _fits(raw, known["saved"])


def settle(raw: dict[str, Any], known: dict[str, Any] | None) -> None:
    """After an interrupted save, or the first time on this PC: from now on only the present state fits."""
    if any(raw.values()) and (known is None or known["saving"]):  # a missing database says nothing about the right one
        write(of(raw))
