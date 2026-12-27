"""Reading and writing the JSON database. It only ever grows."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

from filelock import FileLock, Timeout
from pydantic import ValidationError

from christel import atomic, config, filing, fingerprint
from christel.current import State, derive_bill
from christel.errors import (
    MutationError,
    StoreError,
    describe,
    explain,
    invalid_fields,
)
from christel.models import (
    Bill,
    Database,
    Entry,
    Letter,
    Paper,
    Reclaim,
    Reference,
    Refund,
)

LOCK_TIMEOUT_SECONDS = 30
_KINDS = ("bills", "reclaims", "refunds", "papers")
_GROWING = ("letters", "charges", "references", "transfers", "third_party_payments", "parts", "history")

E = TypeVar("E", bound=Entry)


@contextmanager
def writing(what: Path) -> Iterator[None]:
    """A full disk or a file that is in use must stop everything, with an answer that says what it means."""
    try:
        yield
    except OSError as exc:
        raise StoreError(
            f"Nothing was recorded. {what} cannot be written ({describe(exc)}). Is the disk full, or is the file open in "
            "another program? Everything is as it was; once that is solved, do it again."
        ) from exc


@contextmanager
def locked(even_if_doubtful: bool = False) -> Iterator[None]:
    """Exclusive access to the current mode's JSON files. Not re-entrant.

    Refused as long as the database may be an older one, since everything that changes anything needs this lock.
    """
    path = config.lock_path()
    lock = FileLock(path, timeout=LOCK_TIMEOUT_SECONDS)
    with writing(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            lock.acquire()
        except Timeout:
            raise StoreError("Another christel process is busy with the database; try again shortly.") from None
    try:
        if not even_if_doubtful:
            if doubt := why_doubtful():
                raise StoreError(f"Nothing was changed. {doubt['warning']}")
            with suppress(OSError):  # tried again the next time
                fingerprint.settle(_present(), fingerprint.load())
        yield
    finally:
        lock.release()


def _present() -> dict[str, Any]:
    target = config.documents_json_path()
    return read(target) if target.exists() else {}


def why_doubtful() -> dict[str, Any] | None:
    """Set if this is not the database that this PC saved last, nor a later one made from it."""
    raw, known = _present(), fingerprint.load()
    try:
        if known and fingerprint.matches(raw, known):
            return None
    except (KeyError, TypeError, ValueError, AttributeError):  # not a valid database: `parse` says what is wrong
        parse(raw, config.documents_json_path())
    archived = {config.to_filed_path(path) for path in config.archive_dir().rglob("*.pdf")}
    if not any(raw.values()) and archived:
        return None  # `load` refuses a lost database, and says how to restore it
    state = parse(raw, config.documents_json_path())
    unknown = sorted(archived - filing.recorded_places(state))
    if known is None and (not unknown or config.first_ingest_path().exists()):
        return None  # the first time on this PC, and nothing speaks against it
    newest = fingerprint.of(raw)["until"]
    found: dict[str, Any] = {
        "database": str(config.documents_json_path()),
        "its_newest_entry": newest and newest[:16],
        "saved_last_by_this_pc": known and known["at"][:16],
        "archived_pdfs_it_does_not_know": unknown,
    }
    named = f" These archived PDFs are not in it: {', '.join(unknown[:20])}{' ...' if len(unknown) > 20 else ''}." if unknown else ""
    before = f"what christel saved here last, on {found['saved_last_by_this_pc']}" if known else "the archive, on this PC's first use"
    found["warning"] = (
        f"OLDER DATABASE? {found['database']} does not match {before}. Its newest entry is of "
        f"{found['its_newest_entry'] or '(it is empty)'}. Perhaps OneDrive put an older version back, and then later payments, "
        f"reclaims and letters are missing from every list.{named} Tell David. Normally he restores the right version with "
        "OneDrive's version history, and this message disappears by itself. Only if he says that the present one is right, "
        "use confirm_database. Until then nothing can be changed."
    )
    return found


def accept_present() -> None:
    """David says that the present database is right. Needs locked(even_if_doubtful=True)."""
    with writing(config.fingerprint_path()):
        fingerprint.write(fingerprint.of(_present()))


def _refuse_lost(target: Path) -> None:
    """Nothing recorded, but filed PDFs: the database was lost, unless the first scan is being filed."""
    if config.first_ingest_path().exists():
        return
    if any(config.archive_dir().rglob("*.pdf")):
        raise StoreError(
            f"The database {target} is {'empty' if target.exists() else 'missing'}, although documents were "
            "filed before. Nothing was changed. Restore it first (OneDrive keeps deleted files and earlier "
            "versions). Only if that is impossible, rebuild it from the filed PDFs with `python -m "
            "christel.recovery`: transfers, reclaims and refunds are not in them."
        )


def announce_first_ingest() -> None:
    """Call before archiving into an empty database: a crash must not look like a lost one."""
    with writing(config.first_ingest_path()):
        atomic.write_text(config.first_ingest_path(), "")


def _forget_first_ingest() -> None:
    with suppress(OSError):  # tried again at the next load
        config.first_ingest_path().unlink(missing_ok=True)


def read(target: Path) -> dict[str, Any]:
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StoreError(f"Cannot read {target}; nothing was changed. {exc}") from exc
    if isinstance(raw, list) and raw:
        raise StoreError(
            f"{target} was written by an earlier version of christel, in which every PDF was a record of its own. "
            "It is not converted, and nothing was changed. If David agrees to start afresh, move this file, the "
            "archive folder and the pending-review file beside it away."
        )
    if raw == []:
        return {}
    if not isinstance(raw, dict):
        raise StoreError(f"Cannot read {target}; nothing was changed. It is not a christel database.")
    return raw


def parse(raw: dict[str, Any], target: Path) -> State:
    try:
        return State(Database.model_validate(raw))
    except ValidationError as exc:
        raise StoreError(f"Cannot read {target}; nothing was changed. {invalid_fields(exc)}") from None


def load() -> State:
    """Everything as it is now, whatever was filed first."""
    target = config.documents_json_path()
    state = parse(read(target), target) if target.exists() else State()
    if state.empty:
        _refuse_lost(target)
    else:
        _forget_first_ingest()
    return state


def _why_a_loss(old: dict[str, Any], new: dict[str, Any] | None) -> str | None:
    if new is None:
        return "is missing"
    for name, value in old.items():
        if name in _GROWING:
            if new[name][: len(value)] != value:
                return f"has other {name}"
        elif new[name] != value:
            return f"has another {name}"
    return None


def save(state: State) -> None:
    """Refuses anything but new objects, and new entries at the end of the known ones.

    There is no copy of this file, by David's decision, so what is written is read back before it replaces it.
    """
    target = config.documents_json_path()
    payload = state.stored.model_dump(mode="json")
    raw = _present()
    if target.exists():
        before = parse(raw, target).stored.model_dump(mode="json")
        for kind in _KINDS:
            new = {item["id"]: item for item in payload[kind]}
            for old in before[kind]:
                if problem := _why_a_loss(old, new.get(old["id"])):
                    raise StoreError(
                        f"Nothing was changed. This would remove or overwrite filed data in {target}: "
                        f"{old['id']} in {kind} {problem}. If another program has just changed the file, try again."
                    )
    now = fingerprint.of(payload)
    with writing(config.fingerprint_path()):
        fingerprint.write(fingerprint.of(raw), saving=now)
    with writing(target):
        atomic.write_text(target, json.dumps(payload, indent=2, ensure_ascii=False))
    with suppress(OSError):  # it is saved, and the fingerprint already fits
        fingerprint.write(now)
    if not state.empty:
        _forget_first_ingest()


class Draft:
    """A copy of the database to add to. Everything added in one go carries the same moment."""

    def __init__(self, before: State) -> None:
        self.before = before
        self.data = before.stored.model_copy(deep=True)
        self.at = before.next_moment()

    def new(self, kind: type[E], **values: Any) -> E:
        return kind(recorded_at=self.at, **values)

    def _find(self, items: list[Any], wanted: UUID) -> Any:
        return next(item for item in items if item.id == wanted)

    def bill(self, bill_id: UUID) -> Bill:
        return self._find(self.data.bills, bill_id)

    def reclaim(self, reclaim_id: UUID) -> Reclaim:
        return self._find(self.data.reclaims, reclaim_id)

    def refund(self, refund_id: UUID) -> Refund:
        return self._find(self.data.refunds, refund_id)

    def paper(self, paper_id: UUID) -> Paper:
        return self._find(self.data.papers, paper_id)

    def new_bill(self, letter: Letter, **values: Any) -> Bill:
        printed = letter.pay_to.reference
        references = [self.new(Reference, reference=printed, from_letter=letter.id)] if printed else []
        self.data.bills.append(bill := Bill(letters=[letter], references=references, **values))
        return bill

    def add_letter(self, bill: Bill, letter: Letter) -> None:
        bill.letters.append(letter)
        self.collect_reference(bill, letter)

    def collect_reference(self, bill: Bill, letter: Letter) -> None:
        """The bill lists every payment reference that ever appeared on its letters."""
        printed = letter.pay_to.reference
        if printed and printed not in {entry.reference for entry in derive_bill(bill).references}:
            bill.references.append(self.new(Reference, reference=printed, from_letter=letter.id))

    def finish(self) -> State:
        try:
            return State(Database.model_validate(self.data.model_dump()))
        except ValidationError as exc:
            raise MutationError(f"Nothing was changed. That is not possible: {explain(exc)}.") from None
