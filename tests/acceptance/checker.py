"""Independent checker for docs/acceptance_test.md. Read-only, never imports christel.

Written from PLAN.md and docs/stored_format.md, not from the source code.

    python tests/acceptance/checker.py baseline ROOT                what is there now, as JSON
    python tests/acceptance/checker.py check ROOT EXPECTED.json     exit code 1 and a list if anything is off

ROOT is the christel folder. Both commands take --state FOLDER (default: %USERPROFILE%\\.christel), christel's local
folder, where no backup may be either; `check` also needs two outputs of `baseline`:

    --start FILE    from before the first step: the live files must still be as they were then
    --before FILE   from right before this step: earlier entries and PDFs must still be as they were then

    --allow-copies  PLAN.md knows two hidden additions to a PDF: the text and one JSON. Single values stored beside
                    the JSON are therefore reported, unless this is given: then they only have to be true.
    --old-format    for a christel from before the special cases of a bill: `third_party_payments` of a bill and
                    `from_bill` of a charge may be missing

EXPECTED.json. A missing key is itself reported, so that no check is skipped unnoticed:

    scans      folder with the scans and their truth files, relative to EXPECTED.json (`truths` if those are elsewhere)
    database   "changed" or "unchanged" by this step
    inbox      exact file names
    pending    [{file, models: [exact, in order], flagged: [fields]}], exactly these items; `status` is "pending"
               unless given: "decision" is an insurer's letter that is filed, while David has yet to confirm it
    outbox     "absent": no mail was ever started; "empty": one was, and its outcome is recorded
    may_change paths of older PDFs that this step may change; all others must be byte-identical
    bills      exactly these, each with: label, letters, charges, references, transfers, history, totals, newest_demand
    reclaims, refunds, papers   exactly these

A letter or paper is the name of a truth file (scan_01), or {scan: name, field: value ...} where a later correction
changed something. The date "today" means the day on which the entry itself was recorded. A list means: any of these.
"""

from __future__ import annotations

import argparse
import copy
import fnmatch
import hashlib
import json
import re
import sys
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple
from xml.etree import ElementTree

import pikepdf
import pypdfium2

MODE = "_test"

# --- PLAN.md, Data model, and docs/stored_format.md ------------------------------------------------

BILL_LISTS = ("letters", "charges", "references", "transfers", "third_party_payments", "history")
PRINTED = ("role", "issuer", "number", "refers_to", "issued", "due", "currency", "amount_demanded", "pay_to",
           "payment_method", "discount_terms", "object_by", "delivered")
ENTRY = {"id", "recorded_at"}
FILE = {"original_filename", "filed_path", "checksum", "ingested_at"}
HISTORY = {  # beside id, recorded_at, type, date and, except for NO_REASON, reason: (never empty, may be null)
    "cancelled": ({"entry"}, set()),
    "corrected": ({"entry", "field"}, {"old", "new"}),
    "letter_moved": ({"letter", "direction"}, {"other"}),
    "rest_waived": ({"amount", "transfer"}, set()),
    "part_added": ({"part"}, set()),
    "deadline_done": ({"letter"}, set()),
    "records_only": ({"paid_by"}, {"note"}),
    "rolled_into": ({"bill", "amount"}, set()),
    "on_hold": ({"note"}, {"until"}),
    "hold_released": (set(), set()),
}
NO_REASON = {"records_only", "on_hold"}  # PLAN.md, "Special cases of a bill": paid_by or the note says why
NAMED = {"cancelled": "entry", "corrected": "entry", "letter_moved": "letter", "rest_waived": "transfer",
         "part_added": "part", "deadline_done": "letter"}  # the key with the id of what the entry is about; without one, the bill itself
NEW_KEYS = {("bill", "third_party_payments"), ("charge", "from_bill")}  # see --old-format
SHAPES: dict[str, tuple[set[str], set[str]]] = {  # (never empty, may be null); every key must be there
    "bill": ({"id", "addressee", "category", "creditor", "tags", "folder", *BILL_LISTS}, set()),
    "letter": (ENTRY | FILE | {"role", "issuer", "issued", "currency"},
               {"number", "refers_to", "due", "amount_demanded", "pay_to", "payment_method", "discount_terms", "object_by",
                "delivered"}),
    "charge": (ENTRY | {"type", "amount", "from_letter"}, {"replaces", "from_bill"}),
    "reference": (ENTRY | {"reference", "from_letter"}, set()),
    "transfer": (ENTRY | {"date", "amount", "paid_to"}, {"reference", "receipt_letter", "note"}),
    "third-party payment": (ENTRY | {"date", "paid_by", "amount"}, {"note"}),
    "reclaim": (ENTRY | {"to", "submitted", "sent_by", "parts", "history"}, set()),
    "reclaim part": (ENTRY | {"bill", "amount"}, set()),
    "refund": (ENTRY | {"from", "date", "amount", "parts", "history"}, {"paper"}),
    "refund part": (ENTRY | {"bill", "amount"}, {"reclaim", "refused", "reason"}),
    "paper": (ENTRY | FILE | {"title", "addressee", "tags", "history"}, {"issuer", "date", "object_by"}),
}
PENDING = {"id", "created_at", "status", "source_path", "original_filename", "checksum_sha256", "reason", "attempts",
           "candidates", "questions", "proposed_fields", "correction", "batch_defaults", "duplicate_of", "decision"}
ATTEMPT = {"tier", "model", "ok", "error", "confidence", "uncertain_fields", "doubts", "details", "read", "bill_count",
           "fields", "rejected"}
QUESTION = {"field", "problem", "values"}
KINDS = {"bills": "bill", "reclaims": "reclaim", "refunds": "refund", "papers": "paper"}
ENTRY_KINDS = {"letters": "letter", "charges": "charge", "references": "reference", "transfers": "transfer",
               "third_party_payments": "third-party payment",
               "history": "history"}
ALLOWED = {
    "category": {"bill", "bill_medical"},
    "addressee": {"david", "christel", "jakob"},
    "role": {"invoice", "reminder", "final_reminder", "collection", "court_order", "correction", "credit_note",
             "receipt", "other"},
    "payment_method": {"transfer", "direct_debit"},
    "to": {"health_insurance", "state_care_provider"},
    "sent_by": {"email", "other"},
    "direction": {"in", "out"},
}
CHARGES = {"principal", "late_fee", "collection_fee", "interest", "other", "credit", "rolled_in"}
DEMANDS = {"invoice", "reminder", "final_reminder", "collection", "court_order", "correction"}
DATES = {"issued", "due", "object_by", "delivered", "date", "submitted", "until"}
TIMES = {"recorded_at", "ingested_at"}
AMOUNTS = {"amount", "amount_demanded", "refused"}
PAY_TO = {"payee", "iban", "bic", "reference"}

LIVE_FILES = ("data/documents.json", "data/pending_review.json", "data/outbox.json")
LIVE_FOLDERS = ("inbox", "archive")
LONGEST_NAME, LONGEST_PATH = 40, 259  # of a company or title; of a whole path, without Windows' closing character
REQUIRED = ("scans", "database", "inbox", "pending", "outbox", "may_change", "bills", "reclaims", "refunds", "papers")
REQUIRED_IN_BILL = ("label", "letters", "charges", "references", "transfers", "history", "totals", "newest_demand")
# `third_party_payments` of a bill may be left out of the expected state: then none may be on file
TOTALS = ("owed", "paid", "open", "reclaimed", "refunded", "missing")
RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
USUAL_XMP = ("http://purl.org/dc/", "http://ns.adobe.com/", "http://www.w3.org/", "http://www.aiim.org/")


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def sha256(path: Path) -> str | None:
    return digest(path.read_bytes()) if path.is_file() else None


# --- baseline -------------------------------------------------------------------------------------


def live(root: Path) -> dict[str, Any]:
    """Live files by content; live folders only by whether they exist and when an entry was last added or removed."""
    found: dict[str, Any] = {name: sha256(root / name) for name in LIVE_FILES}
    folders = {name: root / name for name in LIVE_FOLDERS}
    return found | {name: path.stat().st_mtime_ns if path.is_dir() else None for name, path in folders.items()}


def filed(root: Path) -> dict[str, str]:
    archive = root / f"archive{MODE}"
    paths = sorted(archive.rglob("*")) if archive.is_dir() else []
    return {path.relative_to(root).as_posix(): digest(path.read_bytes()) for path in paths if path.is_file()}


def backups(root: Path, state: Path) -> Iterator[str]:
    """David wants none: neither where the first design kept them nor in live mode's place."""
    for place, folder in (("in OneDrive", root / "data"), ("on this PC", state)):
        for name in ("backups", "backups_test"):
            found = [path for path in (folder / name).rglob("*") if path.is_file()] if (folder / name).is_dir() else []
            if found:
                yield f"there are backups {place}: {len(found)} file(s) in {name}"


def baseline(root: Path) -> dict[str, Any]:
    database, content = root / f"data/documents{MODE}.json", None
    if database.is_file():
        try:
            content = json.loads(database.read_text(encoding="utf-8"))
        except ValueError:
            pass  # `check` reports it
    return {"live": live(root), "database": content, "database_sha256": sha256(database), "files": filed(root)}


# --- What is true now: first readings plus history ------------------------------------------------


def not_counting(owner: dict) -> set[str]:
    """Ids of what a counting entry cancelled, and of letters and papers whose latest counting move leads away."""
    gone: set[str] = set()
    for entry in reversed(owner.get("history") or []):  # the newest are decided first
        if entry["type"] == "cancelled" and entry["id"] not in gone:
            gone.add(entry["entry"])
    latest = {entry["letter"]: entry["direction"] for entry in owner.get("history") or []
              if entry["type"] == "letter_moved" and entry["id"] not in gone}
    return gone | {letter for letter, direction in latest.items() if direction == "out"}


def find(owner: dict, wanted: str) -> dict | None:
    if owner["id"] == wanted:
        return owner
    return next((entry for entries in owner.values() if isinstance(entries, list) for entry in entries
                 if isinstance(entry, dict) and entry.get("id") == wanted), None)


def value_of(entry: Any, field: str) -> Any:
    for part in field.split("."):
        entry = entry.get(part) if isinstance(entry, dict) else None
    return entry


def set_value(entry: dict, field: str, value: Any) -> None:
    *parts, last = field.split(".")
    for part in parts:
        entry[part] = entry.get(part) or {}
        entry = entry[part]
    entry[last] = copy.deepcopy(value)


def corrected(owner: dict) -> dict:
    """A copy with every counting correction applied; entries that don't count are still in it."""
    history = owner.get("history") or []
    result, gone = copy.deepcopy(owner), not_counting(owner)
    for entry in history:
        if entry["type"] == "corrected" and entry["id"] not in gone:
            target = find(result, entry["entry"])
            if target is not None:
                set_value(target, entry["field"], entry["new"])
    return result


def current(owner: dict) -> dict:
    """Only what counts now, with corrected values. The charges of a letter that doesn't count don't either."""
    result, gone = corrected(owner), not_counting(owner)
    for name in ("letters", "transfers", "third_party_payments", "parts", "charges", "history"):
        if name in result:
            result[name] = [entry for entry in result[name] if entry["id"] not in gone]
    if "charges" in result:
        letters = {letter["id"] for letter in result["letters"]}
        charges = [charge for charge in result["charges"] if charge["from_letter"] in letters]
        replaced = {charge.get("replaces") for charge in charges}
        result["charges"] = [charge for charge in charges if charge["id"] not in replaced]
    return result


def current_database(database: dict) -> dict[str, list[dict]]:
    now = {name: [current(owner) for owner in owners if owner["id"] not in not_counting(owner)]
           for name, owners in database.items()}
    # A bill whose last letter was moved away stays on file, but is no bill any more, unless money still hangs on it.
    now["bills"] = [bill for bill in now["bills"] if bill["letters"] or bill["transfers"] or bill.get("third_party_payments")]
    return now


def total(entries: list[dict]) -> Decimal:
    return sum((Decimal(entry["amount"]) for entry in entries), Decimal(0))


def marks(bill: dict, kind: str) -> list[dict]:
    """The counting history entries of one type; `bill` as returned by `current`."""
    return [entry for entry in bill["history"] if entry["type"] == kind]


def about(owner: dict, entry: dict) -> str:
    """The id of what a history entry is about."""
    return entry[NAMED[entry["type"]]] if entry["type"] in NAMED else owner["id"]


def as_of(bill: dict, moment: str) -> dict:
    """What counted when something else was recorded."""
    limit = datetime.fromisoformat(moment)
    return current(bill | {name: [entry for entry in bill.get(name) or [] if datetime.fromisoformat(entry["recorded_at"]) <= limit]
                           for name in BILL_LISTS})


def claimable(bills: dict[str, dict], bill_id: str, moment: str, seen: frozenset = frozenset()) -> Decimal:
    """What a treatment really cost at that time: principal minus credits, also of the bills rolled into this one."""
    if bill_id not in bills or bill_id in seen:
        return Decimal(0)
    charges = as_of(bills[bill_id], moment)["charges"]
    return total([charge for charge in charges if charge["type"] in ("principal", "credit")]) + sum(
        claimable(bills, charge["from_bill"], moment, seen | {bill_id}) for charge in charges if charge["type"] == "rolled_in")


def totals(bill: dict, now: dict) -> dict[str, Decimal]:
    """The checker's own calculation, from the entries that count. Credits are stored as negative amounts."""
    owed, paid = total(bill["charges"]), total(bill["transfers"])
    waived, rolled = total(marks(bill, "rest_waived")), total(marks(bill, "rolled_into"))
    elsewhere = total(bill.get("third_party_payments") or [])  # lowers what is open, but David paid none of it
    if marks(bill, "records_only"):
        owed = open_ = Decimal(0)
    else:
        open_ = owed - paid - waived - elsewhere - rolled
    reclaimed, refunded = (total([part for entry in now[name] for part in entry["parts"] if part["bill"] == bill["id"]])
                           for name in ("reclaims", "refunds"))
    return {"owed": owed, "paid": paid, "open": open_, "reclaimed": reclaimed, "refunded": refunded,
            "missing": reclaimed - refunded}


def newest_demand(bill: dict) -> dict | None:
    demands = [letter for letter in bill["letters"] if letter["role"] in DEMANDS]
    return max(demands, key=lambda letter: (letter["issued"], letter["ingested_at"]), default=None)


# --- Structure ------------------------------------------------------------------------------------


def valid_iban(text: str) -> bool:
    text = text.replace(" ", "")
    return bool(re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", text)) and int(
        "".join(str(int(char, 36)) for char in text[4:] + text[:4])) % 97 == 1


def amount_problem(kind: str, key: str, entry: dict) -> str | None:
    value = entry[key]
    if not isinstance(value, str) or not re.fullmatch(r"-?\d+\.\d\d", value):
        return f"is {value!r}, not an exact amount as text with two decimals"
    credit = kind == "charge" and entry.get("type") == "credit"
    if credit and Decimal(value) >= 0:
        return f"is {value}, but a credit is stored as a negative amount"
    if Decimal(value) < 0 and not credit and kind != "transfer" and entry.get("role") != "credit_note":
        return "is negative"
    return None


def key_problems(kind: str, entry: dict, filled: set[str], nullable: set[str], old_format: bool) -> tuple[list[str], list[str]]:
    """(missing or empty, unknown)"""
    late = {key for owner, key in NEW_KEYS if owner == kind} if old_format else set()
    missing = {key for key in filled if entry.get(key) is None} | (nullable - set(entry))
    return sorted(missing - (late - set(entry))), sorted(set(entry) - filled - nullable)


def shape(kind: str, entry: Any, name: str, old_format: bool = False) -> Iterator[str]:
    if not isinstance(entry, dict):
        yield f"{name} is not an object"
        return
    if kind == "history":
        if entry.get("type") not in HISTORY:
            yield f"{name} has the unknown type {entry.get('type')!r}"
            return
        filled, nullable = HISTORY[entry["type"]]
        filled = filled | ENTRY | {"type", "date"} | (set() if entry["type"] in NO_REASON else {"reason"})
    else:
        filled, nullable = SHAPES[kind]
    missing, extra = key_problems(kind, entry, filled, nullable, old_format)
    if missing:
        yield f"{name} has no {', '.join(missing)}"
    if extra:
        yield f"{name} has the unknown key(s) {', '.join(extra)}"
    for key, value in entry.items():
        if value is None or key in ("old", "new"):
            continue
        if key in ALLOWED and value not in ALLOWED[key] or key == "type" and kind == "charge" and value not in CHARGES:
            yield f"{name}: {key} is {value!r}, which PLAN.md does not know"
        if key in ("history", "tags", "parts", *BILL_LISTS) and not isinstance(value, list):
            yield f"{name}: {key} is not a list"
        if key == "type" and kind == "charge" and (value == "rolled_in") != (entry.get("from_bill") is not None):
            yield f"{name}: from_bill belongs to charges of the type rolled_in, and only to them"
        if key == "pay_to" and not (isinstance(value, dict) and set(value) == PAY_TO):
            yield f"{name}: pay_to is not {{payee, iban, bic, reference}}"
        if key in AMOUNTS and (problem := amount_problem(kind, key, entry)):
            yield f"{name}: {key} {problem}"
        try:
            if key in DATES and date.fromisoformat(value).isoformat() != value:
                raise ValueError
            if key in TIMES and datetime.fromisoformat(value).tzinfo is None:
                raise ValueError
        except (TypeError, ValueError):
            yield f"{name}: {key} is {value!r}, not an exact date or time"


def structure(database: Any, old_format: bool = False) -> list[str]:
    """If this finds anything, nothing else can be judged reliably."""
    if not isinstance(database, dict) or set(database) != set(KINDS) or not all(
            isinstance(entries, list) for entries in database.values()):
        return ["the database is not {bills, reclaims, refunds, papers}, each a list"]
    problems: list[str] = []
    for name, owner_kind in KINDS.items():
        for number, owner in enumerate(database[name], start=1):
            label = f"{owner_kind} {number}"
            if found := list(shape(owner_kind, owner, label, old_format)):
                problems += found
                continue
            for key in (key for key in (*BILL_LISTS, "parts") if key in owner):
                kind = f"{owner_kind} part" if key == "parts" else ENTRY_KINDS[key]
                for position, entry in enumerate(owner[key] or [], start=1):
                    problems += shape(kind, entry, f"{label}, {kind} {position}", old_format)
            if not problems:  # what corrections made of it must be as sound as what was there first
                now = corrected(owner)
                now.pop("whom_to_pay", None)  # only ever set through the history
                problems += shape(owner_kind, now, f"{label} after corrections", old_format)
                for key in (key for key in ("letters", "charges", "transfers", "third_party_payments", "parts") if isinstance(now.get(key), list)):
                    kind = f"{owner_kind} part" if key == "parts" else ENTRY_KINDS[key]
                    for position, entry in enumerate(now[key], start=1):
                        problems += shape(kind, entry, f"{label}, {kind} {position} after corrections", old_format)
    return list(dict.fromkeys(problems))


def everything(database: dict) -> Iterator[tuple[str, dict]]:
    """(name, entry) for all that has or may have an id."""
    for name, kind in KINDS.items():
        for number, owner in enumerate(database[name], start=1):
            yield f"{kind} {number}", owner
            for key in (*BILL_LISTS, "parts"):
                for position, entry in enumerate(owner.get(key) or [], start=1):
                    yield f"{kind} {number}, {key} {position}", entry


def references(database: dict) -> Iterator[str]:
    """Ids are unique and every reference leads somewhere, also from entries that no longer count."""
    ids = Counter(entry["id"] for _, entry in everything(database) if entry.get("id"))
    moved = {entry["letter"] for bill in database["bills"] for entry in bill["history"] if entry["type"] == "letter_moved"}
    for name, entry in everything(database):
        if ids[entry.get("id")] > 1 and entry["id"] not in moved:
            yield f"{name} has an id that is used more than once"
    bills, papers, reclaims = ({entry["id"] for entry in database[name]} for name in ("bills", "papers", "reclaims"))
    for number, bill in enumerate(database["bills"], start=1):
        letters, charges = ({entry["id"] for entry in bill[name]} for name in ("letters", "charges"))
        for name, targets, key in (("charges", letters, "from_letter"), ("references", letters, "from_letter"),
                                   ("transfers", letters, "receipt_letter"), ("charges", charges, "replaces"),
                                   ("charges", bills - {bill["id"]}, "from_bill")):
            for entry in bill[name]:
                if entry.get(key) is not None and entry[key] not in targets:
                    yield f"bill {number}: {key} in {name} names nothing that it could belong to"
        if any(entry["type"] == "rolled_into" and entry["bill"] not in bills - {bill["id"]} for entry in bill["history"]):
            yield f"bill {number}: it was rolled into a bill that does not exist"
    everywhere = {entry["id"]: entry for name in ("bills", "papers") for entry in database[name]}
    for name in ("bills", "papers"):
        for number, owner in enumerate(database[name], start=1):
            for entry in (entry for entry in owner["history"] if entry["type"] == "letter_moved"):
                if entry["other"] is not None and entry["other"] not in everywhere:
                    yield f"{KINDS[name]} {number}: a letter was moved from or to a bill that does not exist"
    for bill_id, bill in ((entry["id"], entry) for entry in database["bills"]):
        for entry in bill["history"]:
            if entry["type"] == "corrected" and entry["field"] == "whom_to_pay" and not (
                    entry["entry"] == bill_id and entry["new"] in {None, *(letter["id"] for letter in bill["letters"])}):
                yield "whom_to_pay names no letter of its bill"
    for name in ("reclaims", "refunds"):
        for number, owner in enumerate(database[name], start=1):
            now = corrected(owner)
            for part in {part["id"]: part for part in owner["parts"] + now["parts"]}.values():
                if part["bill"] not in bills:
                    yield f"{KINDS[name]} {number}: a part names a bill that does not exist"
                if part.get("reclaim") is not None and part["reclaim"] not in reclaims:
                    yield f"{KINDS[name]} {number}: a part names a reclaim that does not exist"
            if now.get("paper") is not None and now["paper"] not in papers:
                yield f"refund {number}: its paper does not exist"


def histories(database: dict) -> Iterator[str]:
    """Every entry names something earlier, says truly what was there, and gives a reason."""
    for name, kind in KINDS.items():
        for number, owner in enumerate(database[name], start=1):
            history = owner.get("history") or []
            for position, entry in enumerate(history):
                before, where = owner | {"history": history[:position]}, f"{kind} {number}, history {position + 1}"
                if entry["type"] not in NO_REASON and not str(entry["reason"]).strip():
                    yield f"{where} gives no reason"
                if position and datetime.fromisoformat(entry["recorded_at"]) < datetime.fromisoformat(
                        history[position - 1]["recorded_at"]):
                    yield f"{where} was recorded before the entry it follows"
                target = about(owner, entry)
                found = find(corrected(before), target)
                if found is None:
                    yield f"{where} names nothing that existed before it"
                elif entry["type"] == "cancelled" and target in not_counting(before):
                    yield f"{where} cancels something that no longer counted"
                elif entry["type"] == "corrected":
                    old = value_of(found, entry["field"])
                    if old != entry["old"]:
                        yield f"{where} says that {entry['field']} was {entry['old']!r}, but it was {old!r}"
                    elif entry["new"] == old:
                        yield f"{where} corrects nothing"
            added = {entry["part"] for entry in history if entry["type"] == "part_added"}
            for position, part in enumerate(owner.get("parts") or [], start=1):
                if (part["recorded_at"] != owner["recorded_at"]) != (part["id"] in added):
                    yield f"{kind} {number}, part {position}: its time and the history disagree on whether it was added later"


def printed_references(bill: dict) -> dict[str, set]:
    """Per letter, every payment reference it was ever read to have, also before a correction."""
    printed = {letter["id"]: {value_of(letter, "pay_to.reference")} for letter in bill["letters"]}
    for entry in bill["history"]:
        if entry["type"] == "corrected" and entry["entry"] in printed:
            for value in (entry["old"], entry["new"]):
                if entry["field"] == "pay_to":
                    printed[entry["entry"]].add(value_of(value, "reference"))
                elif entry["field"] == "pay_to.reference":
                    printed[entry["entry"]].add(value)
    return {letter: values - {None} for letter, values in printed.items()}


def special_cases(database: dict, now: dict) -> Iterator[str]:
    """PLAN.md, "Special cases of a bill", third-party payments and court orders."""
    bills = {bill["id"]: bill for bill in now["bills"]}
    out = {(bill["id"], mark["bill"], mark["amount"]) for bill in now["bills"] for mark in marks(bill, "rolled_into")}
    into = {(charge["from_bill"], bill["id"], charge["amount"]) for bill in now["bills"] for charge in bill["charges"]
            if charge["type"] == "rolled_in"}
    if out != into:
        yield "the bills that were rolled into another and the charges of the type rolled_in don't match"
    for source, target, _ in out:
        seen, place = {source}, target
        while place not in seen:
            seen.add(place)
            place = next((next_ for bill, next_, _ in out if bill == place), source if place == source else None)
            if place is None:
                break
        else:
            yield "bills were rolled into each other in a circle"
        if source in bills and target in bills:
            one, other = bills[source], bills[target]
            currencies = {letter["currency"] for letter in one["letters"] + other["letters"]}
            if (one["addressee"], one["category"]) != (other["addressee"], other["category"]) or len(currencies) > 1:
                yield "a bill was rolled into one of another person, category or currency"
    for number, bill in enumerate(now["bills"], start=1):
        later = [(entry, "transfer") for entry in bill["transfers"]]
        later += [(reclaim, "reclaim") for reclaim in now["reclaims"] if any(part["bill"] == bill["id"] for part in reclaim["parts"])]
        for kind in ("records_only", "rolled_into"):
            if len(marks(bill, kind)) > 1:
                yield f"bill {number}: it is marked {kind} more than once"
            for mark in marks(bill, kind):
                for entry, what in later:
                    if datetime.fromisoformat(entry["recorded_at"]) > datetime.fromisoformat(mark["recorded_at"]):
                        yield f"bill {number}: a {what} was recorded after it was marked {kind}"
        courts = {slug(letter["issuer"]) for letter in bill["letters"] if letter["role"] == "court_order"}
        for letter in bill["letters"]:
            if slug(value_of(letter, "pay_to.payee") or "") in courts:
                yield f"bill {number}: a court is stored as the payee"
        if any(slug(transfer["paid_to"]) in courts for transfer in bill["transfers"]):
            yield f"bill {number}: a transfer went to a court"


def rules(database: dict, now: dict) -> Iterator[str]:
    """What PLAN.md says must have been refused."""
    medical = {bill["id"] for bill in now["bills"] if bill["category"] == "bill_medical"}
    everybody = {bill["id"]: bill for bill in database["bills"]}
    for number, bill in enumerate(database["bills"], start=1):
        printed, listed = printed_references(bill), {entry["reference"] for entry in bill["references"]}
        for reference in sorted(set().union(*printed.values()) - listed):
            yield f"bill {number}: the payment reference {reference} of a letter is not in the bill's list"
        for entry in bill["references"]:
            if entry["reference"] not in printed.get(entry["from_letter"], ()):
                yield f"bill {number}: the reference {entry['reference']} was never on the letter it is said to come from"
    for number, bill in enumerate(now["bills"], start=1):
        principal = [charge for charge in bill["charges"] if charge["type"] == "principal"]
        if not bill["letters"]:
            yield f"bill {number} has no letter"
        if sum(letter["role"] == "invoice" for letter in bill["letters"]) > 1:
            yield f"bill {number} has more than one invoice that counts"
        if len(principal) > 1:
            yield f"bill {number} has more than one principal that counts"
        if len({letter["currency"] for letter in bill["letters"]}) > 1:
            yield f"bill {number} has letters in several currencies"
        for letter in bill["letters"]:
            if (iban := value_of(letter, "pay_to.iban")) and not valid_iban(iban):
                yield f"bill {number}: a letter has an IBAN with wrong check digits"
    for name in ("reclaims", "refunds"):
        for number, entry in enumerate(now[name], start=1):
            label, ids = f"{KINDS[name]} {number}", [part["bill"] for part in entry["parts"]]
            if len(set(ids)) != len(ids):
                yield f"{label} has the same bill twice"
            if set(ids) - medical:
                yield f"{label} covers a bill that is not medical"
            if name == "refunds" and total(entry["parts"]) > Decimal(entry["amount"]):
                yield f"{label}: its parts are more than the sum received"
            if name == "reclaims" and any(Decimal(part["amount"]) > claimable(everybody, part["bill"], entry["recorded_at"])
                                          for part in entry["parts"]):
                yield f"{label} asks for more than a bill's principal, minus credits"
    counted = Counter(entry["checksum"] for bill in now["bills"] for entry in bill["letters"])
    counted.update(paper["checksum"] for paper in now["papers"])
    if max(counted.values(), default=0) > 1:
        yield "the same PDF counts more than once"


def append_only(before: dict | None, database: dict) -> Iterator[str]:
    """Every value and entry of the step before must still be there; only new entries may have been added."""
    for name, entries in (before or {}).items():
        now = {owner["id"]: owner for owner in database.get(name, [])}
        for number, old in enumerate(entries, start=1):
            label, new = f"append-only: {KINDS.get(name, name)} {number}", now.get(old["id"])
            if new is None:
                yield f"{label} is gone"
                continue
            for key in sorted(set(old) | set(new)):
                if key in BILL_LISTS or key == "parts" and name == "refunds":  # a split may become known later
                    for position, entry in enumerate(old.get(key) or []):
                        if (new.get(key) or [])[position: position + 1] != [entry]:
                            yield f"{label}: {key} {position + 1} was changed or removed"
                elif new.get(key) != old.get(key):
                    yield f"{label}: {key} was changed in place"


# --- Comparison with the expected state ------------------------------------------------------------


def same(actual: Any, wanted: Any, entry: dict, name: str) -> bool:
    if isinstance(wanted, list):
        return any(same(actual, option, entry, name) for option in wanted)
    if wanted == "today":
        return actual == datetime.fromisoformat(entry["recorded_at"]).astimezone().date().isoformat()
    if name == "iban" and actual and wanted:
        return actual.replace(" ", "") == wanted.replace(" ", "")
    if name in AMOUNTS and actual is not None and wanted is not None:
        return Decimal(actual) == Decimal(wanted)
    return actual == wanted


class Truths:
    def __init__(self, expected: dict, folder: Path) -> None:
        self.scans = folder / expected["scans"]
        self.folder = folder / expected.get("truths", expected["scans"])

    def __call__(self, item: str | dict) -> dict[str, Any]:
        """The truth after David's answers and later corrections."""
        changed = dict(item) if isinstance(item, dict) else {"scan": item}
        name = changed.pop("scan")
        content = json.loads((self.folder / f"{name}.truth.json").read_text(encoding="utf-8"))
        fields, wanted = content["truth"], content["expected"]
        paths = changed.pop("path", wanted["path"])
        for field, value in ((content["answer_if_asked"] or {}) | changed).items():
            set_value(fields, field, value)
        creditor = [fields["creditor"], *fields["creditor_also"]] if "creditor" in fields else []
        if creditor and fields["issuer"] == fields["creditor"]:
            fields["issuer"] = creditor
        scan = self.scans / content["file"]
        return {"name": name, "scan": scan, "checksum": sha256(scan), "fields": fields, "creditor": creditor,
                "path": [paths] if isinstance(paths, str) else paths, "text": wanted["text"], "text_once": wanted["text_once"]}


def compare_list(what: str, found: list[dict], wanted: list[dict]) -> Iterator[str]:
    """Same entries in the same order, compared in the keys that are expected."""
    if len(found) != len(wanted):
        yield f"{len(found)} {what}, expected {len(wanted)}"
    for number, (entry, want) in enumerate(zip(found, wanted, strict=False), start=1):
        for key, value in want.items():
            if not same(entry.get(key), value, entry, key):
                yield f"{what} {number}: {key} is {entry.get(key)!r}, expected {value!r}"


def compare_letter(letter: dict, fields: dict) -> Iterator[str]:
    for name in (*(name for name in PRINTED if name != "pay_to"), *(f"pay_to.{part}" for part in sorted(PAY_TO))):
        actual, wanted = value_of(letter, name), value_of(fields, name)
        if not same(actual, wanted, letter, name.split(".")[-1]):
            yield f"{name} is {actual!r}, expected {wanted!r}"


def bill_folder(bill: dict) -> str:
    return f"archive{MODE}/{bill['category']}/{bill['addressee']}/{bill['folder'].rstrip('/').split('/')[-1]}"


def place_of(entry: dict, bill: dict | None) -> str:
    """Where the PDF must be now. `filed_path` keeps the first path."""
    return f"{bill_folder(bill)}/{entry['filed_path'].rsplit('/', 1)[-1]}" if bill else entry["filed_path"]


def slug(text: str) -> str:
    for umlaut, plain in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.lower().replace(umlaut, plain)
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def cut(name: str) -> str:
    """At most 40 characters, whole words where possible."""
    if len(name) <= LONGEST_NAME:
        return name
    words = name[:LONGEST_NAME + 1].rpartition("-")[0]
    return words or name[:LONGEST_NAME]


def compare_place(entry: dict, truth: dict, bill: dict | None) -> Iterator[str]:
    place, first = place_of(entry, bill), entry["filed_path"].split("/")
    if not any(fnmatch.fnmatchcase(place, option) for option in truth["path"]):
        yield f"its place is {place}, expected {' or '.join(truth['path'])}"
    if not bill and not place.endswith(f"_{cut(slug(entry['title']))}.pdf"):
        yield f"its place is {place}, but its title is {entry['title']!r}"
    if first[0] != f"archive{MODE}" or len(first) != (5 if bill else 4):
        yield f"filed_path is {entry['filed_path']}"
    elif bill and first[-2] != bill_folder(bill).split("/")[-1]:
        yield "filed_path is not in the bill's own folder"


class Comparison:
    def __init__(self, database: dict, now: dict, expected: dict, truths: Truths) -> None:
        self.database, self.now, self.expected, self.truths = database, now, expected, truths
        self.pdfs: list[tuple[dict, dict, dict | None]] = []  # (entry, truth, bill)
        self.ids: dict[str, str] = {}  # bill id: label

    def bills(self) -> Iterator[str]:
        remaining = {bill["id"]: bill for bill in self.now["bills"]}
        for want in self.expected["bills"]:
            letters = [self.truths(item) for item in want["letters"]]
            bill = next((bill for bill in remaining.values()
                         if any(letter["checksum"] == letters[0]["checksum"] for letter in bill["letters"])), None)
            if bill is None:
                yield f"bill {want['label']}: no separate bill has {letters[0]['name']}"
                continue
            del remaining[bill["id"]]
            self.ids[bill["id"]] = want["label"]
            for problem in self.bill(bill, want, letters):
                yield f"bill {want['label']}: {problem}"
        for bill in remaining.values():
            yield f"there is a bill too many: {bill['creditor']}, {len(bill['letters'])} letter(s)"

    def bill(self, bill: dict, want: dict, letters: list[dict]) -> Iterator[str]:
        first = letters[0]
        for name in ("category", "addressee"):
            if bill[name] != first["fields"][name]:
                yield f"{name} is {bill[name]!r}, expected {first['fields'][name]!r}"
        if bill["creditor"] not in first["creditor"]:
            yield f"creditor is {bill['creditor']!r}, expected {' or '.join(first['creditor'])}"
        by_checksum = {letter["checksum"]: letter for letter in bill["letters"]}
        names: dict[str | None, str] = {}
        for truth in letters:
            letter = by_checksum.pop(truth["checksum"], None)
            if letter is None:
                yield f"{truth['name']} is missing"
                continue
            names[letter["id"]] = truth["name"]
            self.pdfs.append((letter, truth, bill))
            for problem in (*compare_letter(letter, truth["fields"]), *compare_place(letter, truth, bill)):
                yield f"{truth['name']}: {problem}"
        for letter in by_checksum.values():
            yield f"it has a letter too many: {letter['original_filename']}"
        yield from compare_list("charges", [entry | {"from": names.get(entry["from_letter"])} for entry in bill["charges"]],
                                want["charges"])
        distinct = list(dict.fromkeys(entry["reference"] for entry in bill["references"]))
        if distinct != want["references"]:
            yield f"its payment references are {distinct}, expected {want['references']}"
        yield from compare_list("transfers", [entry | {"receipt": names.get(entry.get("receipt_letter"))}
                                              for entry in bill["transfers"]], want["transfers"])
        yield from compare_list("payments by others", bill.get("third_party_payments") or [], want.get("third_party_payments", []))
        raw = next(entry for entry in self.database["bills"] if entry["id"] == bill["id"])
        yield from compare_list("history entries", [entry | {"target": self.position(raw, entry)} for entry in raw["history"]],
                                want["history"])
        calculated = totals(bill, self.now)
        for name in TOTALS:
            if name not in want["totals"]:
                yield f"the expected state does not say {name!r}, so it could not be checked"
            elif calculated[name] != Decimal(want["totals"][name]):
                yield f"{name} is {calculated[name]}, expected {want['totals'][name]}"
        newest = newest_demand(bill)
        if (newest and names.get(newest["id"])) != want["newest_demand"]:
            yield f"the newest demand is {newest and names.get(newest['id'])}, expected {want['newest_demand']}"

    @staticmethod
    def position(bill: dict, entry: dict) -> str | None:
        """What a history entry points at, such as "transfers 3" for the bill's third transfer."""
        target = about(bill, entry)
        return next((f"{name} {number}" for name in BILL_LISTS for number, other in enumerate(bill.get(name) or [], start=1)
                     if other["id"] == target), "bill" if target == bill["id"] else None)

    def papers_and_money(self) -> Iterator[str]:
        """Papers, reclaims and refunds."""
        papers = {}
        for want in self.expected["papers"]:
            truth = self.truths(want)
            paper = next((entry for entry in self.now["papers"] if entry["checksum"] == truth["checksum"]), None)
            if paper is None:
                yield f"paper {truth['name']} is missing"
                continue
            papers[paper["id"]] = truth["name"]
            self.pdfs.append((paper, truth, None))
            for name in ("addressee", "issuer", "date", "object_by"):
                if paper.get(name) != truth["fields"][name]:
                    yield f"paper {truth['name']}: {name} is {paper.get(name)!r}, expected {truth['fields'][name]!r}"
            yield from (f"paper {truth['name']}: {problem}" for problem in compare_place(paper, truth, None))
        if len(self.now["papers"]) != len(self.expected["papers"]):
            yield f"{len(self.now['papers'])} paper(s), expected {len(self.expected['papers'])}"
        order = {entry["id"]: number for number, entry in enumerate(self.now["reclaims"], start=1)}
        for name in ("reclaims", "refunds"):
            wanted = self.expected[name]
            yield from compare_list(
                name, [entry | {"paper": papers.get(entry.get("paper"), entry.get("paper"))} for entry in self.now[name]],
                [{key: value for key, value in want.items() if key not in ("parts", "unassigned")} for want in wanted])
            for number, (entry, want) in enumerate(zip(self.now[name], wanted, strict=False), start=1):
                parts = [part | {"bill": self.ids.get(part["bill"], "?"), "reclaim": order.get(part.get("reclaim"))}
                         for part in entry["parts"]]
                yield from compare_list(f"parts of {KINDS[name]} {number}", sorted(parts, key=lambda part: part["bill"]),
                                        sorted(want["parts"], key=lambda part: part["bill"]))
                rest = Decimal(entry["amount"]) - total(entry["parts"]) if name == "refunds" else None
                if rest is not None and rest != Decimal(want["unassigned"]):
                    yield f"refund {number}: {rest} is not yet assigned, expected {want['unassigned']}"


# --- Folders, waiting scans, outbox ---------------------------------------------------------


def folders(root: Path, expected: dict, recorded: set[str]) -> Iterator[str]:
    inbox, archive = root / f"inbox{MODE}", root / f"archive{MODE}"
    found = {path.name for path in inbox.iterdir()} if inbox.exists() else set()
    if found != set(expected["inbox"]):
        yield f"the inbox holds {sorted(found)}, expected {sorted(expected['inbox'])}"
    there = set(filed(root))
    yield from (f"{path} is in the archive, but in no record" for path in sorted(there - recorded))
    yield from (f"{path} is recorded, but not in the archive" for path in sorted(recorded - there))
    if longest := [path for path in there if len(str(root / path)) > LONGEST_PATH]:
        yield f"{len(longest)} path(s) are too long for Windows, such as {longest[0]}"
    for path in archive.rglob("*") if archive.exists() else ():
        if path.is_dir() and len(path.relative_to(archive).parts) == 3 and not any(path.iterdir()):
            yield f"{path.relative_to(root).as_posix()} is an empty folder"
    allowed = {f"{name}{mode}.json" for name in ("documents", "pending_review", "outbox") for mode in ("", "_test")}
    for path in (root / "data").iterdir() if (root / "data").exists() else ():
        if path.name not in allowed | {"backups", "backups_test"}:
            yield f"unexpected file data/{path.name}"


def database_changed(root: Path, before: dict, wanted: str) -> Iterator[str]:
    changed = sha256(root / f"data/documents{MODE}.json") != before["database_sha256"]
    if changed != (wanted == "changed"):
        yield f"the database was {'changed' if changed else 'not changed'}, expected {wanted}"


def outbox(path: Path, wanted: str) -> Iterator[str]:
    if wanted not in ("absent", "empty"):
        yield f"the expected outbox must be 'absent' or 'empty', not {wanted!r}"
    elif not path.exists():
        if wanted == "empty":
            yield f"there is no outbox at data/{path.name}, although a mail was sent"
    elif wanted == "absent":
        yield f"there is an outbox at data/{path.name}, so a mail was started"
    else:
        try:
            waiting = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            yield "the outbox is not valid JSON"
            return
        if waiting:
            yield "the outbox still lists a mail whose outcome was never recorded"


def waiting_scans(path: Path, expected: list[dict]) -> Iterator[str]:
    """What is waiting for David. Items he dismissed or answered may stay on file, but not as waiting."""
    try:
        everything_there = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        for item in everything_there:
            keys = [(item, PENDING), *((attempt, ATTEMPT) for attempt in item["attempts"]),
                    *((question, QUESTION) for question in item["questions"])]
            for found, wanted in keys:
                if set(found) != wanted:
                    yield f"{path.name}: unknown or missing key(s) {', '.join(sorted(set(found) ^ wanted))}"
            if item["status"] not in ("pending", "dismissed", "decision"):
                yield f"{path.name}: the status {item['status']!r} is unknown"
        items = {(item["original_filename"], item["status"]): item for item in everything_there if item["status"] != "dismissed"}
    except (ValueError, TypeError, KeyError) as exc:
        yield f"{path.name} cannot be read: {type(exc).__name__} {exc}"
        return
    needed = [(want["file"], want.get("status", "pending")) for want in expected]
    if sorted(items) != sorted(needed):
        yield f"waiting for David: {sorted(items)}, expected {needed}"
    for want, key in zip(expected, needed, strict=True):
        if (item := items.get(key)) is None:
            continue
        models = [str(attempt["model"]) for attempt in item["attempts"]]
        # The service may answer with a dated version of the model, such as name-20261001.
        if len(models) != len(want["models"]) or not all(
                re.fullmatch(re.escape(name) + r"(-\d{8})?", model)
                for model, name in zip(models, want["models"], strict=True)):
            yield f"{want['file']} was read by {models}, expected {want['models']}"
        asked = {question["field"] for question in item["questions"]}
        yield from (f"{want['file']}: {name} is not flagged" for name in want["flagged"] if name not in asked)
        if not item["reason"]:
            yield f"{want['file']}: no reason is given"


# --- PDFs -------------------------------------------------------------------------------------------


def hidden_json(pdf: pikepdf.Pdf) -> tuple[list[dict], dict[str, str]]:
    """(JSON objects in the XMP, whatever their property is called; other unusual properties)."""
    if "/Metadata" not in pdf.Root:
        return [], {}
    objects, others = [], {}
    for node in ElementTree.fromstring(pdf.Root.Metadata.read_bytes()).iter(f"{RDF}Description"):
        for name, text in [*node.attrib.items(), *((child.tag, "".join(child.itertext())) for child in node)]:
            try:
                content = json.loads(text)
            except ValueError:
                content = None
            if isinstance(content, dict):
                objects.append(content)
            elif not name.removeprefix("{").startswith(USUAL_XMP):
                others[name.rsplit("}", 1)[-1]] = text
    return objects, others


def check_hidden_json(pdf: pikepdf.Pdf, first: dict, bill: dict | None, now: dict, corrections: list[dict],
                      copies: bool) -> Iterator[str]:
    """`first`: the letter or paper as first stored. `now`: its bill or itself, corrected.

    `corrections`: the history entries about it that count.
    """
    objects, others = hidden_json(pdf)
    if copies:
        true = find(now, first["id"])
        true = true | (true.get("pay_to") or {}) | {"addressee": now["addressee"], "category": bill["category"] if bill else "paper"}
        true |= {"bill": bill["id"]} if bill else {"issued": true["date"]}
        for name in [name for name, value in others.items() if name in true and value == true[name]]:
            del others[name]
    if others:
        yield f"the PDF has other hidden properties: {', '.join(sorted(others))}"
    if len(objects) != 1:
        yield f"the PDF has {len(objects)} hidden JSON entries, expected 1"
        return
    found, kind = objects[0], "letter" if bill else "paper"
    entry = {key: value for key, value in first.items() if key != "history"}
    wanted = {"category": bill["category"] if bill else "paper", "addressee": now["addressee"], kind: entry,
              "corrections": corrections} | ({"bill": bill["id"]} if bill else {})
    ours = found.get(kind) if isinstance(found.get(kind), dict) else {}
    if foreign := sorted((set(found) - set(wanted)) | (set(ours) - set(entry))):
        yield f"the hidden JSON contains what does not belong there: {', '.join(foreign)}"
    for key in sorted(set(wanted) - {kind, "corrections"}):
        if found.get(key) != wanted[key]:
            yield f"hidden JSON: {key} is {found.get(key)!r}, but the database says {wanted[key]!r}"
    for key in entry:
        if key not in ours or ours[key] != entry[key]:
            yield f"hidden JSON: {key} is {ours.get(key)!r}, but was first stored as {entry[key]!r}"
    if found.get("corrections") != corrections:
        yield f"hidden JSON: its {len(found.get('corrections') or [])} correction(s) are not the {len(corrections)} in the database"


def names_others(pdf: pikepdf.Pdf, others: set[str]) -> bool:
    """Looks through every object of the PDF except pictures, so nothing can hide in an attachment either."""
    for item in pdf.objects:
        if isinstance(item, pikepdf.Stream):
            content = b"" if item.get("/Subtype") == "/Image" else item.read_bytes()
        else:
            content = item.unparse()
        if any(other.encode(encoding) in content for other in others for encoding in ("utf-8", "utf-16-be")):
            return True
    return False


def drawn(pdf: pikepdf.Pdf) -> list:
    """Per page: its pictures byte by byte, its size, rotation and number of annotations."""
    def pictures(page: pikepdf.Page) -> list[str]:
        objects = page.resources.get("/XObject", {})
        return sorted(digest(objects[name].read_raw_bytes()) for name in objects.keys()
                      if objects[name].get("/Subtype") == "/Image")

    return [(pictures(page),
             [round(float(value), 2) for value in page.mediabox], int(page.obj.get("/Rotate", 0)),
             len(page.obj.get("/Annots", []))) for page in pdf.pages]


class Look(NamedTuple):
    images: list[str]  # checksum of size and pixels, per page
    texts: list[str]


@lru_cache(maxsize=64)
def rendered(content: bytes) -> Look:
    """What a PDF reader shows and finds on each page."""
    document = pypdfium2.PdfDocument(content)
    try:
        images = [page.render(scale=1.5).to_pil() for page in document]
        return Look([digest(repr(image.size).encode() + image.tobytes()) for image in images],
                    [" ".join(page.get_textpage().get_text_range().split()) for page in document])
    finally:
        document.close()


def _doubled(parts: list[bytes]) -> bool:
    half = len(parts) // 2
    return half > 0 and parts[:half] == parts[half:]


def written(source: Any, resources: Any, depth: int = 0) -> list[bytes]:
    """All text the page's instructions write, in order, including text in nested forms.

    A PDF reader leaves out text that lies exactly on top of the same text, so it can't notice a second copy.
    """
    found = []
    for instruction in pikepdf.parse_content_stream(source):
        operator, operands = str(instruction.operator), list(instruction.operands)
        if operator in ("Tj", "TJ", "'", '"'):
            for operand in operands:
                parts = list(operand) if isinstance(operand, pikepdf.Array) else [operand]
                found += [bytes(part) for part in parts if isinstance(part, pikepdf.String)]
        elif operator == "Do" and depth < 5:
            form = resources.get("/XObject", {}).get(str(operands[0]))
            if form is not None and form.get("/Subtype") == "/Form":
                found += written(form, form.get("/Resources", resources), depth + 1)
    return found


def pages(path: Path, truth: dict) -> Iterator[str]:
    """The page looks as in the scan, pixel by pixel, its picture is the same file, and the text is there once."""
    with pikepdf.open(path) as now, pikepdf.open(truth["scan"]) as scan:
        if len(now.pages) != len(scan.pages):
            yield f"{len(now.pages)} page(s), but the scan has {len(scan.pages)}"
            return
        if drawn(now) != drawn(scan):
            yield "its pages are not made of the scan's own pictures any more"
        layers = [written(page, page.resources) for page in now.pages]
    texts = []
    content = path.read_bytes()
    looks, before = rendered(content), rendered(truth["scan"].read_bytes())
    for number, words in enumerate(looks.texts):
        if looks.images[number] != before.images[number]:
            yield f"page {number + 1} does not look like the scan any more"
        half = len(words) // 2
        if not words:
            yield f"page {number + 1} has no hidden text"
        elif words[:half].strip() == words[half:].strip() or _doubled(layers[number]):
            yield f"page {number + 1}: the hidden text is there twice"
        texts.append(words)
    joined = " ".join(texts)
    for word in truth["text"]:
        if word not in joined:
            yield f"the hidden text does not contain {word!r}"
    for word in truth["text_once"]:
        if (count := joined.count(word)) != 1:
            yield f"the hidden text contains {word!r} {count} times, expected once"


def check_pdf(path: Path, entry: dict, truth: dict, bill: dict | None, database: dict, copies: bool = False) -> Iterator[str]:
    top = bill or entry
    raw = next(owner for owner in database["bills" if bill else "papers"] if owner["id"] == top["id"])
    first = find(raw, entry["id"]) or entry
    own = [item for item in raw["history"] if item["type"] == "corrected" and item["entry"] == entry["id"]]
    gone, mine = not_counting(raw), {entry["id"], top["id"], *(item["id"] for item in own)}
    others = {item["id"] for _, item in everything(database)} - mine
    try:
        with pikepdf.open(path, attempt_recovery=False) as pdf:
            yield from check_hidden_json(pdf, first, bill, top, [item for item in own if item["id"] not in gone], copies)
            if names_others(pdf, others):
                yield "the PDF names another entry of the database: a letter, charge, transfer, reclaim, refund or bill"
        yield from pages(path, truth)
    except (pikepdf.PdfError, pypdfium2.PdfiumError, ElementTree.ParseError, AttributeError, TypeError) as exc:
        yield f"the filed PDF cannot be checked: {type(exc).__name__}: {exc}"


# --- check ------------------------------------------------------------------------------------------


def check(root: Path, expected: dict, folder: Path, state: Path, start: dict, before: dict,
          copies: bool = False, old_format: bool = False) -> list[str]:
    """Everything that differs from the expected state; an empty list means it is right. `folder`: of EXPECTED.json."""
    missing = [name for name in REQUIRED if name not in expected]
    missing += [f"{name} of a bill" for bill in expected.get("bills", []) for name in REQUIRED_IN_BILL if name not in bill]
    if missing:
        return [f"the expected state does not say {name!r}, so it could not be checked" for name in missing]
    problems = [f"live: {name} was changed, created or deleted"
                for name, now in live(root).items() if name not in start["live"] or start["live"][name] != now]
    problems += outbox(root / f"data/outbox{MODE}.json", expected["outbox"])
    problems += waiting_scans(root / f"data/pending_review{MODE}.json", expected["pending"])
    problems += backups(root, state)
    problems += database_changed(root, before, expected["database"])
    now_filed = filed(root)
    problems += [f"{name} was changed, moved or deleted by this step" for name, checksum in before["files"].items()
                 if name not in expected["may_change"] and now_filed.get(name) != checksum]
    path, database = root / f"data/documents{MODE}.json", {name: [] for name in KINDS}
    try:
        database = json.loads(path.read_text(encoding="utf-8")) if path.exists() else database
    except (ValueError, OSError) as exc:
        return [*problems, f"{path.name} is not valid JSON: {type(exc).__name__}"]
    if broken := structure(database, old_format):
        return [*problems, *broken, "the structure is wrong, so amounts and PDFs were not checked"]
    now = current_database(database)
    problems += [*references(database), *histories(database), *rules(database, now),
                 *special_cases(database, now), *append_only(before["database"], database)]
    comparison = Comparison(database, now, expected, Truths(expected, folder))
    problems += comparison.bills()
    problems += comparison.papers_and_money()
    recorded = {place_of(letter, bill) for bill in now["bills"] for letter in bill["letters"]}
    problems += folders(root, expected, recorded | {place_of(paper, None) for paper in now["papers"]})
    for entry, truth, bill in comparison.pdfs:
        place = root / place_of(entry, bill)
        if place.is_file():
            problems += [f"{truth['name']}: {problem}" for problem in check_pdf(place, entry, truth, bill, database, copies)]
    return problems


def load(path: Path) -> dict:
    """PowerShell's > may write UTF-16, or UTF-8 with a mark in front."""
    content = path.read_bytes()
    return json.loads(content.decode("utf-16" if content[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"))


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("baseline", "check"))
    parser.add_argument("root", type=Path)
    parser.add_argument("expected", type=Path, nargs="?")
    parser.add_argument("--state", type=Path, default=Path.home() / ".christel")
    parser.add_argument("--start", type=Path)
    parser.add_argument("--before", type=Path)
    parser.add_argument("--allow-copies", action="store_true")
    parser.add_argument("--old-format", action="store_true")
    given = parser.parse_args()
    if not given.root.is_dir():
        parser.error(f"{given.root} is not a folder")
    if given.command == "baseline":
        print(json.dumps(baseline(given.root), indent=2))
        return
    if not (given.expected and given.start and given.before):
        parser.error("check needs EXPECTED.json, --start and --before")
    problems = check(given.root, load(given.expected), given.expected.resolve().parent, given.state, load(given.start), load(given.before),
                     given.allow_copies, given.old_format)
    print("\n".join(f"WRONG  {problem}" for problem in problems) or "OK")
    sys.exit(bool(problems))


if __name__ == "__main__":
    main()
