"""Where each PDF is, what it carries, and moving it when a correction changes its place.

A bill has one folder for all its letters. If its person or category is corrected, all of them move.

The JSON is written first. If the process dies before a file is moved, the PDF is still at one of
its former places: it is found there, and `sync` finishes the move.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from uuid import UUID

from christel import atomic, config, naming, pdf_sync
from christel.current import BillState, State
from christel.errors import ChristelError, PdfError, describe, trace
from christel.models import Addressee

logger = logging.getLogger(__name__)


def stamp(state: State, pdf_id: UUID) -> pdf_sync.Stamp:
    """The one JSON record that this PDF carries about itself, and a title for viewers."""
    holder, pdf = state.owner(pdf_id)
    title = f"{pdf.issuer}, {pdf.role.value.replace('_', ' ')}" if isinstance(holder, BillState) else pdf.title
    record = json.dumps(state.pdf_content(pdf_id), ensure_ascii=False)
    for char in "\x7f\ufffe\uffff":  # not allowed in XMP, and not escaped by json
        record = record.replace(char, f"\\u{ord(char):04x}")
    return pdf_sync.Stamp(pdf_id, title, record)


# --- Finding a free place -------------------------------------------------------


def person_folder(category: str, addressee: Addressee) -> Path:
    return config.archive_dir_for(category) / addressee.value


def recorded_places(state: State) -> set[str]:
    """Where a recorded PDF is or was. Never given to another one: a missing file may be restored."""
    return {path for pdf_id in state.pdf_ids() for path in state.places(pdf_id)}


_LONGEST_PATH = 259
_ROOM_FOR_A_NUMBER = len("_999.pdf")
_ROOM_FOR_A_LETTER = len("/2026-12-18_") + 12 + len("_final-reminder_") + 25 + _ROOM_FOR_A_NUMBER


def fitting(folder: Path, name: Callable[[int], str]) -> str:
    """The file name with company name and title as long as the whole path allows."""
    for limit in (naming.LONGEST, 30, 20, 12):
        if len(str(folder / name(limit))) + _ROOM_FOR_A_NUMBER <= _LONGEST_PATH:
            return name(limit)
    raise PdfError(f"The path would be longer than Windows allows: {folder}")


def fitting_folder(person: Path, name: Callable[[int], str]) -> str:
    """Leaves room for the letters that will be filed in it."""
    limits = (naming.LONGEST, 30, 20, 12)
    fits = (name(limit) for limit in limits if len(str(person / name(limit))) + _ROOM_FOR_A_LETTER <= _LONGEST_PATH)
    return next(fits, name(limits[-1]))


def free_places(recorded: set[str], folder: Path, name: str, pdf_id: UUID) -> Iterator[tuple[Path, bool]]:
    """Free paths for this PDF. The flag says that the file already there is our own, left by an
    interrupted run."""
    for attempt in naming.numbered(name):
        target = folder / f"{attempt}.pdf"
        if config.to_filed_path(target) in recorded:
            continue
        ours = _carries(target, pdf_id)
        if ours or not target.exists():
            yield target, ours


def free_folder(state: State, person: Path, wanted: str, pdf_id: UUID) -> str:
    """The name for a new bill's folder. It is unique among all bills, so that it never has to change."""
    known = {bill.folder for bill in state.stored.bills}
    for name in naming.numbered(wanted):
        folder = person / name
        there = list(folder.iterdir()) if folder.is_dir() else []
        if name not in known and all(_carries(path, pdf_id) for path in there):
            return name
    raise PdfError("No free folder name was found in the archive.")


def id_in(path: Path) -> UUID | None:
    try:
        embedded = pdf_sync.read_id(path) if path.is_file() else None
    except PdfError:
        return None
    return embedded.id if embedded else None


def _carries(path: Path, pdf_id: UUID) -> bool:
    return id_in(path) == pdf_id


# --- Where a filed PDF is, and moving it ------------------------------------------


def _left_behind(state: State, pdf_id: UUID) -> list[Path]:
    """This PDF at places it had before."""
    places = [config.resolve_filed_path(path) for path in state.places(pdf_id)[1:]]
    return [place for place in places if _carries(place, pdf_id)]


HOW_TO_RESTORE = "Put the original scan, or a new one of the same letter, into the inbox and ingest it."


def is_missing(state: State, pdf_id: UUID) -> bool:
    return not locate(state, pdf_id).is_file()


def locate(state: State, pdf_id: UUID) -> Path:
    """The filed PDF; where it should be, if it is nowhere."""
    path = config.resolve_filed_path(state.filed_path(pdf_id))
    return path if path.is_file() else next(iter(_left_behind(state, pdf_id)), path)


def is_unfinished(state: State, pdf_id: UUID) -> bool:
    """Whether the PDF still has to be moved. Opens no file, unless one is left at a former place."""
    return not config.resolve_filed_path(state.filed_path(pdf_id)).is_file() or bool(_left_behind(state, pdf_id))


def why_not_free(state: State, pdf_id: UUID) -> str | None:
    """Whether another file is where this PDF has to go."""
    filed_path = state.filed_path(pdf_id)
    path = config.resolve_filed_path(filed_path)
    return f"another file is already at {filed_path}" if path.exists() and not _carries(path, pdf_id) else None


def sync(state: State, pdf_id: UUID) -> None:
    """Put the PDF in its place, with metadata that matches the database."""
    filed_path = state.filed_path(pdf_id)
    target = config.resolve_filed_path(filed_path)
    left_behind = _left_behind(state, pdf_id)
    content = stamp(state, pdf_id)
    if left_behind and not target.exists():
        pdf_sync.write_filed_pdf(left_behind[0], target, content, None)
    elif left_behind and not _carries(target, pdf_id):
        raise PdfError(f"{filed_path} is taken by another file; the PDF stays at {left_behind[0]}.")
    else:
        pdf_sync.sync_metadata(target, content)
    for old in left_behind:  # the new one has been read back and verified
        if pdf_sync.page_count(old) != pdf_sync.page_count(target):
            raise PdfError(f"{old.name} and {target.name} differ; both were kept.")
        try:
            atomic.retry_locked(old.unlink)
        except OSError as exc:
            raise PdfError(
                f"The PDF is now {filed_path}, but the old one, {old}, could not be removed. Is it open in a PDF viewer?"
            ) from exc
        remove_empty_folders(old.parent)


def remove_empty_folders(folder: Path) -> None:
    """This one and those above it, up to the archive itself."""
    archive = config.archive_dir().resolve()
    with suppress(OSError):  # not empty, or in use
        while folder.resolve() != archive and folder.resolve().is_relative_to(archive):
            folder.rmdir()
            folder = folder.parent


def outdated(before: State, after: State) -> list[UUID]:
    """The PDFs whose own content or place differs. Payments, reclaims and refunds change none."""
    known = set(before.pdf_ids())

    def same(pdf_id: UUID) -> bool:
        return pdf_id in known and (
            before.filed_path(pdf_id) == after.filed_path(pdf_id)
            and before.pdf_content(pdf_id) == after.pdf_content(pdf_id)
        )

    return [pdf_id for pdf_id in after.pdf_ids() if not same(pdf_id)]


def sync_all(state: State, pdf_ids: list[UUID]) -> list[dict[str, str]]:
    """Bring these PDFs in line with the JSON; returns the failures."""
    failures = []
    for pdf_id in pdf_ids:
        try:
            sync(state, pdf_id)
        except Exception as exc:  # noqa: BLE001 - the JSON is already saved, so every other PDF still gets its turn
            if not isinstance(exc, ChristelError):
                logger.error("Unexpected error while updating a PDF: %s", trace(exc))
            failures.append({"id": str(pdf_id), "filed_path": state.filed_path(pdf_id), "error": describe(exc)})
    return failures
