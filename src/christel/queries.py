"""Read-only searches over the database. Each bill appears once, with its letters inside."""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from christel import current, filing, outbox, pending, status, store
from christel.current import BillState, PaperState, State
from christel.errors import EmailError, QueryError
from christel.mutations import sums
from christel.naming import normalize_identifier

DETAILED = 5  # up to so many bills are shown with every entry
MOST_BILLS = 120  # Claude Desktop cuts off longer answers


class BillFilter(BaseModel):
    """All given conditions must hold."""

    model_config = ConfigDict(extra="forbid")

    bill_id: UUID | None = None
    category: Literal["bill", "bill_medical"] | None = None
    addressee: Literal["david", "christel", "jakob"] | None = None
    tags: list[str] | None = Field(None, description="All of these tags, ignoring case")
    creditor: str | None = Field(None, description="Part of the name of the creditor or of any letter's sender")
    reference: str | None = Field(
        None, description="Any payment reference, invoice or file number, also from a line of a bank statement"
    )
    issued_from: date | None = Field(None, description="A letter issued on this day or later")
    issued_to: date | None = None
    amount_min: Decimal | None = Field(None, description="Of what the bill costs, fees included")
    amount_max: Decimal | None = None
    paid: bool | None = Field(None, description="true: nothing is open there, also because it was rolled into another bill or is for the records only; false: something is")
    reclaim_status: Literal["not_submitted", "submitted", "partly_refunded", "refunded", "partly_refused", "refused"] | None = None


class PaperFilter(BaseModel):
    """All given conditions must hold."""

    model_config = ConfigDict(extra="forbid")

    addressee: Literal["david", "christel", "jakob"] | None = None
    tags: list[str] | None = Field(None, description="All of these tags, ignoring case")
    text: str | None = Field(None, description="Part of the title, the sender or a tag")
    date_from: date | None = None
    date_to: date | None = None


def _has_tags(wanted: list[str] | None, tags: list[str]) -> bool:
    return {tag.casefold() for tag in wanted or []} <= {tag.casefold() for tag in tags}


def _named(wanted: str, bill: BillState) -> bool:
    """A whole number, or a line of a bank statement that contains it."""
    text = normalize_identifier(wanted)
    known = status.references(bill).union(*(status.numbers(letter) for letter in bill.letters))
    known |= {normalize_identifier(t.reference) for t in bill.transfers if t.reference}
    return any(text == number or (len(number) >= 5 and number in text) for number in known)


def _matches(bill: BillState, state: State, where: BillFilter) -> bool:
    account, cost = status.account(bill), status.cost(bill)
    issued = [letter.issued for letter in bill.letters]
    names = [bill.creditor, *(letter.issuer for letter in bill.letters)]
    return (
        (where.bill_id is None or bill.id == where.bill_id)
        and (where.category is None or bill.category.value == where.category)
        and (where.addressee is None or bill.addressee.value == where.addressee)
        and _has_tags(where.tags, bill.tags)
        and (where.creditor is None or any(where.creditor.casefold() in name.casefold() for name in names))
        and (where.reference is None or _named(where.reference, bill))
        and any((where.issued_from or on) <= on <= (where.issued_to or on) for on in issued)
        and (where.amount_min is None or cost >= where.amount_min)
        and (where.amount_max is None or cost <= where.amount_max)
        and (where.paid is None or (account.open <= 0) == where.paid)
        and (where.reclaim_status is None or status.reclaim_status(bill, state) == where.reclaim_status)
    )


def describe(bill: BillState, state: State, detailed: bool) -> dict[str, Any]:
    paid_on = status.settled_on(bill)
    row = sums(bill, state) | {
        "category": bill.category.value,
        "creditor": bill.creditor,
        "invoice_number": status.invoice_number(bill),
        "paid_off_on": paid_on.isoformat() if paid_on else None,
        "reclaim_status": status.reclaim_status(bill, state),
    }
    if not detailed:
        names = ("id", "role", "issuer", "issued")
        letters = [letter.model_dump(mode="json", include=set(names)) for letter in bill.letters]
        return row | {"letters": letters}
    letters = [
        letter.model_dump(mode="json", exclude={"filed_path"}) | {"filed_path": state.filed_path(letter.id)}
        for letter in bill.letters
    ]
    return row | current.as_dict(bill) | {
        "letters": letters,
        "reclaim_entries": _shared(state.reclaims, bill),
        "refund_entries": _shared(state.refunds, bill),
    }


def _shared(holders: list[Any], bill: BillState) -> list[dict[str, Any]]:
    """The reclaims or refunds with a share of this bill, with the ids needed to undo or correct them."""
    found = []
    for holder in holders:
        mine = [part for part in holder.stored.parts if part.bill == bill.id]
        if not mine and not any(part.bill == bill.id for part in holder.parts):
            continue
        entry = holder.now.model_dump(mode="json", exclude={"parts", "history", "recorded_at"})
        entry["counts"] = holder.counts
        entry["parts"] = [part.model_dump(mode="json", exclude={"recorded_at"}) for part in holder.parts]
        if holder.stored.history:
            entry["history"] = current.history(holder.stored)
        found.append(entry)
    return found


def query_bills(where: BillFilter | None = None) -> dict[str, Any]:
    """Matching bills, what is to be paid for them, and everything else that waits for David."""
    state = store.load()
    where = where or BillFilter()
    found = [bill for bill in state.bills if bill.letters and _matches(bill, state, where)]
    found.sort(key=lambda bill: min(letter.issued for letter in bill.letters), reverse=True)
    detailed = where.bill_id is not None or len(found) <= DETAILED
    result: dict[str, Any] = {}
    if deadlines := status.deadlines(state, today()):
        result["deadlines_to_object"] = deadlines
    result |= {"count": len(found), "outstanding": status.outstanding(found, state, today())}
    if suspicious := [note for bill in found if (note := _settled_but_demanded(bill))]:
        result["paid_but_still_demanded"] = suspicious
    if waiting := status.unassigned(state):
        result["refunds_not_yet_assigned"] = waiting
    try:
        if mails := outbox.unresolved(state):
            result["mails_with_unclear_outcome"] = mails
    except EmailError as exc:
        result["mails_with_unclear_outcome"] = str(exc)
    result["awaiting_review"] = _awaiting_review()
    result["bills"] = [describe(bill, state, detailed) for bill in found[:MOST_BILLS]]
    notes = []
    if not detailed:
        notes.append("Shortened. For every entry with its id, its history and the reclaims, ask for one bill_id.")
    if len(found) > MOST_BILLS:
        notes.append(f"Only the newest {MOST_BILLS} bills are listed; `outstanding` covers all {len(found)}. Narrow the filter.")
    if notes:
        result["note"] = " ".join(notes)
    return result | _unfinished(state)


def today() -> date:
    return date.today()  # noqa: DTZ011 - David's calendar


def _settled_but_demanded(bill: BillState) -> dict[str, Any] | None:
    """Nothing is open, but the newest letter demands more than the charges explain."""
    checked, account = status.control(bill), status.account(bill)
    if account.open != 0 or checked is None or checked[1] or checked[0].amount_demanded <= account.owed:
        return None
    return {"bill_id": str(bill.id), "creditor": bill.creditor, "notes": status.notes(bill, account)}


def _unfinished(state: State) -> dict[str, Any]:
    ids = [str(pdf_id) for pdf_id in state.pdf_ids() if filing.is_unfinished(state, pdf_id)]  # whatever the filter
    note = (
        "Tell David: these PDFs are missing or not moved to their new folder yet. Run resync_pdf_metadata for them. "
        f"If it says that one is missing: {filing.HOW_TO_RESTORE}"
    )
    return {"unfinished_pdfs": {"ids": ids, "note": note}} if ids else {}


def _awaiting_review() -> dict[str, Any]:
    """Scans that may be debts too, but are not filed yet. Always all of them, whatever the filter."""
    items = [item for item in pending.load() if item.status == "pending"]
    decisions = [str(item.id) for item in pending.load() if item.status == "decision"]
    names = ("issuer", "amount_demanded", "currency")
    report: dict[str, Any] = {
        "count": len(items),
        "items": [
            {"pending_id": str(item.id), "file": item.original_filename}
            | {name: (item.proposed_fields or {}).get(name) for name in names}
            for item in items
        ],
    }
    if items:
        report["note"] = "These scans are not included in the totals until David has resolved them."
    if decisions:
        report["insurer_decisions_to_confirm"] = decisions
    return report


def query_papers(where: PaperFilter | None = None) -> dict[str, Any]:
    state = store.load()
    where = where or PaperFilter()
    found = [paper for paper in state.papers if paper.counts and _paper_matches(paper, where)]
    rows = []
    for paper in found:
        row = paper.now.model_dump(mode="json", exclude={"history", "filed_path"})
        row |= {"filed_path": state.filed_path(paper.id)}
        if paper.stored.history:
            row["history"] = current.history(paper.stored)
        rows.append(row)
    return {"count": len(rows), "papers": rows}


def _paper_matches(paper: PaperState, where: PaperFilter) -> bool:
    now = paper.now
    texts = [now.title, now.issuer or "", *now.tags]
    dated = where.date_from is not None or where.date_to is not None
    return (
        (where.addressee is None or now.addressee.value == where.addressee)
        and _has_tags(where.tags, now.tags)
        and (where.text is None or any(where.text.casefold() in text.casefold() for text in texts))
        and (
            not dated
            or (now.date is not None and (where.date_from or now.date) <= now.date <= (where.date_to or now.date))
        )
    )


def find_pdf(pdf_id: UUID | str) -> tuple[dict[str, Any], Path | bytes]:
    """What is recorded about a letter, a paper or a scan awaiting review, and its PDF."""
    try:
        wanted = UUID(str(pdf_id))
    except ValueError:
        raise QueryError(f"There is no letter, paper or pending scan {pdf_id}.") from None
    state = store.load()
    found = state.owner(wanted)
    if found is None:
        return _find_pending(wanted, state)
    holder, pdf = found
    path = filing.locate(state, wanted)
    if not path.is_file():
        raise QueryError(f"The filed PDF {state.filed_path(wanted)} is missing. {filing.HOW_TO_RESTORE}")
    if filing.id_in(path) != wanted:
        raise QueryError(f"{state.filed_path(wanted)} is another PDF, or damaged. Check the file; nothing is shown.")
    about: dict[str, Any] = {"id": str(wanted), "filed_path": state.filed_path(wanted)}
    record = pdf.model_dump(mode="json", exclude={"filed_path", "history", "checksum", "recorded_at"})
    if isinstance(holder, BillState):
        about |= {"bill": sums(holder, state)}
    return about | {"record": record}, path


def _find_pending(wanted: UUID, state: State) -> tuple[dict[str, Any], Path | bytes]:
    item = next((item for item in pending.load() if item.id == wanted), None)
    if item is None:
        hint = " It is a bill; give the id of one of its letters." if state.bill(wanted) else ""
        raise QueryError(f"There is no letter, paper or pending scan {wanted}.{hint}")
    if item.decision:
        return find_pdf(item.decision["paper"])
    try:
        scan = Path(item.source_path).read_bytes()
    except OSError:
        raise QueryError(f"The scan {item.source_path} can no longer be read. Was it moved?") from None
    if hashlib.sha256(scan).hexdigest() != item.checksum_sha256:
        raise QueryError(f"The scan {item.source_path} has changed since it was submitted; ingest it again.")
    about = {"id": str(wanted), "file": item.original_filename, "not_filed_yet": item.reason}
    return about | {"questions": item.questions, "proposed_fields": item.proposed_fields}, scan
