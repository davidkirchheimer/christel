"""Undoing and correcting what was recorded. Nothing is overwritten: both only add entries.

Both work like the insurer email: without `confirm` they return a preview of what would change and
its id; with the id David approved, exactly that is done.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import secrets
from collections import Counter
from decimal import Decimal
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from christel import charges as charge_rules
from christel import config, filing, matching, naming, outbox, status, store
from christel.current import BillState, PaperState, State, cancelled_ids, derive_bill
from christel.errors import EmailError, explain
from christel.extraction import ExtractedFields, implausible, plain_amount
from christel.ingest import (
    ESTIMATED_PAYMENT,
    AskDavid,
    GivenCharge,
    OptionalIban,
    add_charges,
    add_proven_transfer,
    why_not_delivered,
)
from christel.models import (
    Addressee,
    Bill,
    Body,
    Cancelled,
    Category,
    Charge,
    ChargeType,
    Corrected,
    DeadlineDone,
    Entry,
    Letter,
    LetterMoved,
    Paper,
    PartAdded,
    PaymentMethod,
    PayTo,
    Reclaim,
    ReclaimPart,
    Reference,
    Refund,
    RefundPart,
    RestWaived,
    Role,
    RolledInto,
    ThirdPartyPayment,
    Transfer,
)
from christel.mutations import refuse, save, say, sums, today
from christel.status import LATER_DEMANDS, ZERO, money

_COURT = "delivered"  # not read from the letter: David reads it from the envelope
_PAY_TO = {"payee", "iban", "bic", "reference"}
_LETTER_VALUES = (
    "role", "issuer", "number", "refers_to", "issued", "due", "currency", "amount_demanded", "payee", "iban", "bic",
    "reference", "payment_method", "discount_terms", "object_by",
)  # fmt: skip


class RecordChanges(BaseModel):
    """The new values, and only those that change. null removes a value that may be missing."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    addressee: Addressee | None = Field(None, description="Bill or paper. All letters of the bill move with it")
    category: Category | None = Field(None, description="Bill")
    creditor: str | None = Field(None, description="Bill, or a letter that opens a new one")
    tags: list[str] | None = Field(None, description="Bill or paper: the complete new list")
    role: Role | None = Field(None, description="Letter")
    issuer: str | None = Field(None, description="Letter")
    number: str | None = Field(None, description="Letter: its own number; for an invoice, the invoice number")
    refers_to: str | None = Field(None, description="Letter: the invoice number that a later letter names")
    issued: dt.date | None = Field(None, description="Letter")
    due: dt.date | None = Field(None, description="Letter")
    currency: str | None = Field(None, description="Letter; all letters of the bill get it")
    amount_demanded: str | None = Field(None, description="Letter: plain decimal text such as 1234.56")
    payee: str | None = Field(None, description="Letter")
    iban: OptionalIban = Field(None, description="Letter")
    bic: str | None = Field(None, description="Letter")
    reference: str | None = Field(None, description="Letter: the payment reference it prints. Transfer: the one David used")
    payment_method: PaymentMethod | None = Field(None, description="Letter")
    discount_terms: str | None = Field(None, description="Letter")
    object_by: dt.date | None = Field(None, description="Letter or paper: the last day to object")
    delivered: dt.date | None = Field(None, description="Court payment order: the date on the envelope")
    whom_to_pay: UUID | None = Field(
        None, description="Bill that two demand: the id of a letter from the one whom David pays"
    )
    deadline_done: StrictBool = Field(False, description="Letter or paper: David has dealt with the deadline to object")
    charges: list[GivenCharge] | None = Field(None, description="Letter: exactly what it adds to the debt; [] if nothing")
    credit_note: StrictBool = Field(False, description="Letter: David confirms that it is a credit note")
    new_transfer: StrictBool | None = Field(
        None, description="A letter that becomes a receipt: true if it proves a further payment, false if a recorded one"
    )
    bill_id: UUID | None = Field(None, description="Letter, paper or a whole bill: move it to this bill")
    new_bill: StrictBool = Field(False, description="Letter or paper: move it to a bill of its own")
    to_paper: StrictBool = Field(False, description="Letter: it belongs to no bill; give a title")
    move_transfers: StrictBool = Field(False, description="With a move: the transfers belong to the other bill too")
    move_reclaims: StrictBool = Field(False, description="With a move: so do the reclaims and refunds")
    charges_that_stay: list[GivenCharge] | None = Field(
        None, description="With a move, only if asked: which of the letter's charges a remaining letter lists too; [] if none"
    )
    title: str | None = Field(None, description="Paper")
    amount: str | None = Field(None, description="Charge, transfer, refund, or the part of a reclaim or refund")
    charge_type: ChargeType | None = Field(None, description="Charge")
    date: dt.date | None = Field(None, description="Transfer, refund or paper")
    paid_to: str | None = Field(None, description="Transfer")
    paid_by: str | None = Field(
        None, description="Payment by someone else: health_insurance, state_care_provider, or the name"
    )
    note: str | None = Field(None, description="Transfer, or payment by someone else")
    waive_rest: StrictBool = Field(False, description="Transfer: the creditor asks for no more than this")
    submitted: dt.date | None = Field(None, description="Reclaim")
    to: Body | None = Field(None, description="Reclaim")
    sent_by: Literal["email", "other"] | None = Field(None, description="Reclaim")
    source: Body | None = Field(None, description="Refund: from whom")
    paper: UUID | None = Field(None, description="Refund: the id of the insurer's letter")
    reclaim: UUID | None = Field(None, description="Part of a refund: the reclaim it answers")
    refused: str | None = Field(None, description="Part of a refund")
    refused_because: str | None = Field(None, description="Part of a refund: the insurer's reason")


_MOVES = {"bill_id", "new_bill", "to_paper", "move_transfers", "move_reclaims", "charges_that_stay"}
_ALLOWED: dict[type, set[str]] = {
    Bill: {"addressee", "category", "creditor", "tags", "whom_to_pay", "bill_id", "move_transfers", "move_reclaims"},
    Letter: {*_LETTER_VALUES, *_MOVES, "delivered", "deadline_done", "charges", "credit_note", "new_transfer"}
    | {"creditor", "category", "addressee", "title"},
    Paper: {*_LETTER_VALUES, "bill_id", "new_bill", "creditor", "category", "charges", "deadline_done"}
    | {"title", "addressee", "tags", "date"},
    Charge: {"amount", "charge_type"},
    Transfer: {"date", "amount", "paid_to", "reference", "note", "waive_rest"},
    ThirdPartyPayment: {"date", "amount", "paid_by", "note"},
    Reclaim: {"to", "submitted", "sent_by"},
    ReclaimPart: {"amount"},
    Refund: {"source", "date", "amount", "paper"},
    RefundPart: {"amount", "refused", "refused_because", "reclaim"},
}
_STORED_AS = {"charge_type": "type", "refused_because": "reason"}


# --- The two tools ------------------------------------------------------------


def undo_event(
    entry_id: UUID | str, reason: str, confirm: bool = False, preview_id: str | None = None
) -> dict[str, Any]:
    """Cancel a transfer, a fee, a reclaim, a refund, one part of these, a mark, or an earlier cancellation."""
    reason = given_reason(reason)
    with store.locked():
        before = store.load()
        holder, entry = _find(entry_id, before)
        if entry.id in cancelled_ids(holder):
            raise refuse("This entry has already been undone")
        _check_undo(holder, entry, before)
        draft = store.Draft(before)
        if isinstance(entry, RolledInto):
            what, warnings = _unroll(draft, before, entry, reason)
            return preview_or_save("undo_event", what, warnings, before, draft.finish(), confirm, preview_id)
        _stored(draft, holder).history.append(draft.new(Cancelled, date=today(), entry=entry.id, reason=reason))
        after = draft.finish()
        if isinstance(entry, Cancelled):
            _check_restored(holder, before, after)
        what = {"undone": _describe(entry), "reason": reason}
        warnings = _after_sending(holder, entry, before)
        return preview_or_save("undo_event", what, warnings, before, after, confirm, preview_id)


def correct_record(
    record_id: UUID | str,
    changes: dict[str, Any],
    reason: str,
    confirm: bool = False,
    preview_id: str | None = None,
) -> dict[str, Any]:
    """Record new values for one bill, letter, paper, or any other entry, or move a letter."""
    reason = given_reason(reason)
    try:
        parsed = RecordChanges.model_validate(changes)
    except ValidationError as exc:
        raise refuse(f"The changes are not valid: {explain(exc)}") from None
    given = parsed.model_dump(mode="json", exclude_unset=True)
    given = {name: value for name, value in given.items() if value is not False or name == "new_transfer"}
    with store.locked():
        before = store.load()
        holder, entry = _find(record_id, before)
        kind = type(entry)
        if kind not in _ALLOWED:
            raise refuse(
                "An entry of the history cannot be corrected. Undo it with undo_event, or correct the entry it is about"
            )
        if not given:
            raise refuse("No new value was given")
        if wrong := sorted(set(given) - _ALLOWED[kind]):
            raise refuse(
                f"{', '.join(wrong)}: not a field of a {_kind(entry)}, which has {', '.join(sorted(_ALLOWED[kind]))}"
            )
        if entry.id in cancelled_ids(holder):
            raise refuse("This entry was undone and no longer counts. Restore it first, or record a new one")
        draft = store.Draft(before)
        edit = Edit(draft, reason)
        try:
            if kind is Bill and "bill_id" in given:
                _join_bills(edit, before, before.bill(entry.id), given)
            elif kind in (Letter, Paper) and {"bill_id", "new_bill", "to_paper"} & set(given):
                _move(edit, before, entry.id, given)
            elif kind is Letter:
                _correct_letter(edit, *before.owner(entry.id), given)
            elif kind is Paper:
                _correct_paper(edit, before.paper(entry.id), given)
            else:
                _correct_entry(edit, holder, entry, given, before)
            after = draft.finish()
        except AskDavid as exc:
            raise refuse(str(exc)) from None
        if not edit.done:
            raise refuse("It already has these values")
        _check_dates(after)
        what = {"corrected": _describe(entry), "changes": edit.done, "reason": reason}
        return preview_or_save("correct_record", what, edit.warnings, before, after, confirm, preview_id)


def preview_or_save(
    action: str,
    what: dict[str, Any],
    warnings: list[str],
    before: State,
    after: State,
    confirm: bool,
    preview_id: str | None,
) -> dict[str, Any]:
    moved = []
    for pdf_id in filing.outdated(before, after):
        old, new = before.filed_path(pdf_id), after.filed_path(pdf_id)
        if old != new:
            if problem := filing.why_not_free(after, pdf_id):
                raise refuse(problem)
            moved.append({"id": str(pdf_id), "from": old, "to": new})
    affected = _affected(before, after)
    warnings = warnings + [text for bill_id in affected for text in _consequences(bill_id, before, after)]
    preview = {"mode": config.mode(), "action": action, **what, "warnings": list(dict.fromkeys(warnings))}
    if moved:
        preview["pdfs_that_move"] = moved
    preview["before"] = _situation(affected, before)
    preview["after"] = _situation(affected, after)
    if shown := not_approved(preview, before, confirm, preview_id):
        return shown
    return {"changed": True, "done": preview} | save(after, before)


def not_approved(preview: dict[str, Any], before: State, confirm: bool, preview_id: str | None) -> dict[str, Any] | None:
    """The preview with its id, for David; None if he has approved exactly this one."""
    files = [before.stored.model_dump(mode="json"), preview]
    current_id = hashlib.sha256(json.dumps(files, sort_keys=True, default=str).encode()).hexdigest()[:32]
    if confirm is not True:
        return {"changed": False, "preview_id": current_id, "preview": preview}
    if not secrets.compare_digest(str(preview_id).encode(), current_id.encode()):
        raise refuse(
            "The preview_id is missing or belongs to a different or outdated preview. Call it again without "
            "confirm, show David the new preview and ask him again"
        )
    return None


# --- Finding and describing ------------------------------------------------------


def given_reason(reason: str) -> str:
    reason = " ".join(str(reason).split())
    if not reason:
        raise refuse("A reason is needed; ask David")
    return reason


def _find(raw: UUID | str, state: State) -> tuple[Any, Any]:
    """The stored bill, reclaim, refund or paper, and the entry in it, or itself, with this id."""
    try:
        wanted = UUID(str(raw))
    except ValueError:
        raise refuse("The id must be one from query_bills or query_papers") from None
    if owner := state.owner(wanted):  # a moved letter is listed twice, but counts once
        holder, _ = owner
        if isinstance(holder, PaperState):
            return holder.stored, holder.stored
        return holder.stored, next(letter for letter in holder.stored.letters if letter.id == wanted)
    for holder in state.holders():
        if holder.id == wanted:
            return holder, holder
        for entry in (*holder.entries(), *holder.history):
            if entry.id == wanted:
                return holder, entry
    raise refuse(f"There is no entry {wanted}; query_bills with a bill_id lists the ids")


def _stored(draft: store.Draft, holder: Any) -> Any:
    find = {Bill: draft.bill, Reclaim: draft.reclaim, Refund: draft.refund, Paper: draft.paper}
    return find[type(holder)](holder.id)


def _kind(entry: Any) -> str:
    names = {ReclaimPart: "part of a reclaim", RefundPart: "part of a refund", ThirdPartyPayment: "payment by someone else"}
    return names.get(type(entry), type(entry).__name__.lower())


def _describe(entry: Any) -> dict[str, Any]:
    content = entry.model_dump(mode="json", exclude_none=True)
    left_out = {"history", "letters", "charges", "references", "transfers", "third_party_payments"}
    left_out |= {"recorded_at", "checksum", "ingested_at"}
    return {"what": _kind(entry)} | {name: value for name, value in content.items() if name not in left_out}


def _affected(before: State, after: State) -> list[UUID]:
    """The bills for which anything differs, also in a reclaim or refund."""
    old = {bill.id: bill.stored.model_dump() for bill in before.bills}
    found = [bill.id for bill in after.bills if bill.stored.model_dump() != old.get(bill.id)]
    for name in ("reclaims", "refunds"):
        known = {holder.id: holder for holder in getattr(before, name)}
        for holder in getattr(after, name):
            earlier = known.get(holder.id)
            if earlier is None or earlier.stored.model_dump() != holder.stored.model_dump():
                parts = [*holder.stored.parts, *holder.parts, *(earlier.parts if earlier else [])]
                found += [part.bill for part in parts]
    return list(dict.fromkeys(found))


def _situation(bill_ids: list[UUID], state: State) -> dict[str, Any]:
    bills = [bill for bill_id in bill_ids if (bill := state.bill(bill_id)) and bill.letters]
    rows = [
        sums(bill, state)
        | {
            "charges": [f"{charge.type.value} {charge.amount}" for charge in bill.charges],
            "letters": [f"{letter.role.value} of {letter.issued} from {letter.issuer}" for letter in bill.letters],
        }
        for bill in bills
    ]
    found: dict[str, Any] = {"bills": rows}
    if waiting := status.unassigned(state):
        found["refunds_not_yet_assigned"] = waiting
    return found


# --- Undoing -------------------------------------------------------------------


def _check_undo(holder: Any, entry: Any, state: State) -> None:
    if isinstance(entry, (Bill, Letter, Paper)):
        raise refuse(
            f"A {_kind(entry)} cannot be undone, since its PDF is filed. Use correct_record: a wrong value can be "
            "corrected there, and a letter can be moved to another bill"
        )
    if isinstance(entry, Corrected):
        raise refuse(f"This is a correction. To take it back, use correct_record with the old value ({entry.field}: {entry.old})")
    if isinstance(entry, LetterMoved):
        raise refuse("To take a move back, move the letter back with correct_record")
    if isinstance(entry, PartAdded):
        raise refuse(f"Undo the part itself: {entry.part}")
    if isinstance(entry, Reference):
        raise refuse("A payment reference is never dropped. If it was misread, correct the letter; both stay on the list")
    if isinstance(entry, Charge) and entry.type is ChargeType.ROLLED_IN:
        mark = state.bill(entry.from_bill).rolled_into
        raise refuse(f"This amount was rolled in from the bill {entry.from_bill}. Undo that{f': {mark.id}' if mark else ''}")
    if isinstance(entry, Cancelled) and (together := _done_together(entry, state)):
        raise refuse(together)
    if isinstance(entry, Charge) and entry.type is ChargeType.PRINCIPAL:
        raise refuse("This is the bill's own amount. If it is wrong, correct it with correct_record, so that the debt is not hidden")
    if isinstance(entry, Transfer) and entry.receipt_letter:
        bill = state.bill(holder.id)
        receipt = bill.letter(entry.receipt_letter)
        if receipt and receipt.role is Role.RECEIPT:
            raise refuse("A receipt proves this payment. If that letter is no receipt, correct its role")
    if isinstance(entry, (Reclaim, ReclaimPart)):
        bills = {part.bill for part in ([entry] if isinstance(entry, ReclaimPart) else holder.parts)}
        others = {p.bill for r in state.reclaims if r.id != holder.id and r.now.to == holder.to for p in r.parts}
        for refund in state.refunds:
            for part in refund.parts:
                if part.bill in bills and (part.reclaim == holder.id or part.bill not in others) and refund.now.source == holder.to:
                    raise refuse(
                        f"The answer to this reclaim is recorded: the refund of {refund.now.date}, {refund.id}. Undo that first"
                    )


def _done_together(entry: Cancelled, state: State) -> str | None:
    """A cancellation that was one step of a larger change. Taken back alone, the same money would count twice."""
    others = [
        other
        for holder in state.holders()
        for other in (*holder.entries(), *holder.history)
        if other.recorded_at == entry.recorded_at and other.id != entry.id
    ]
    if any(isinstance(other, LetterMoved) for other in others):
        return "This belongs to a letter that was moved. Move that letter back with correct_record; its payments and fees follow"
    if any(isinstance(other, RolledInto) or (isinstance(other, Charge) and other.from_bill) for other in others):
        return "This belongs to rolling bills into another one. Undo that as a whole, with the id of a rolled_into entry"
    if others:
        return (
            "This was recorded together with other changes, so taking it back alone would count something twice. Make the "
            "opposite change instead: correct_record for a correction, roll_into for bills that were rolled into another"
        )
    return None


def _unroll(draft: store.Draft, state: State, mark: RolledInto, reason: str) -> tuple[dict[str, Any], list[str]]:
    """Takes back everything that was recorded with it: all bills rolled in one go, and what they replaced."""
    target = state.bill(mark.bill)
    if target.rolled_into:
        raise refuse(
            f"{say(target)} was itself rolled into the bill {target.rolled_into.bill}, which demands this money now. Undo that "
            f"first (undo_event {target.rolled_into.id}), or it would be owed twice"
        )
    undone, gone = [], cancelled_ids(target.stored)

    def cancel(holder: Any, entry: Entry) -> None:
        _stored(draft, holder).history.append(draft.new(Cancelled, date=today(), entry=entry.id, reason=reason))

    for bill in state.bills:
        if bill.rolled_into and (bill.rolled_into.recorded_at, bill.rolled_into.bill) == (mark.recorded_at, mark.bill):
            cancel(bill.stored, bill.rolled_into)
            undone.append({"bill": str(bill.id), "creditor": bill.creditor, "open_again": str(bill.rolled_into.amount)})
    for entry in (*target.stored.charges, *target.stored.history):
        if entry.recorded_at == mark.recorded_at and entry.id not in gone and isinstance(entry, (Charge, Cancelled)):
            cancel(target.stored, entry)
    listed = [f"a transfer of {t.amount} on {t.date}" for t in target.transfers]
    listed += [f"a payment of {p.amount} by {p.paid_by} on {p.date}" for p in target.third_party_payments]
    for reclaim in state.reclaims:
        listed += [f"a reclaim of {p.amount} on {reclaim.now.submitted}" for p in reclaim.parts if p.bill == target.id]
    for refund in state.refunds:
        listed += [f"a refund of {p.amount} on {refund.now.date}" for p in refund.parts if p.bill == target.id]
    warnings = [
        f"{say(target)}: {', '.join(listed)} stay there, although they were meant for the rolled-in bills too. After this, "
        "those bills are open again and may be paid or claimed twice. Ask David what each of these amounts was for."
    ] if listed else []  # fmt: skip
    return {"undone": _describe(mark), "bills_no_longer_rolled_in": undone, "into": str(target.id), "reason": reason}, warnings


def _check_restored(holder: Any, before: State, after: State) -> None:
    """Counting again must not reclaim a bill twice. The models check everything else."""
    if not isinstance(holder, Reclaim):
        return
    earlier = {part.bill for r in before.reclaims if r.id == holder.id for part in r.parts}
    now = next(reclaim for reclaim in after.reclaims if reclaim.id == holder.id)
    for part in now.parts:
        rivals = [r for r in before.reclaims if r.id != holder.id and r.now.to == now.now.to]
        if part.bill not in earlier and any(p.bill == part.bill for r in rivals for p in r.parts):
            raise refuse(f"{say(after.bill(part.bill))} is in another reclaim by now. Undo that one first")


def _after_sending(holder: Any, entry: Any, state: State) -> list[str]:
    """What the insurer was told, since undoing cannot take that back."""
    if not isinstance(entry, (Reclaim, ReclaimPart)):
        return []
    now = next(reclaim for reclaim in state.reclaims if reclaim.id == holder.id)
    parts = [part for part in now.parts if entry.id in (holder.id, part.id)]
    listed = "; ".join(f"{say(bill := state.bill(part.bill))}, {part.amount} {bill.currency}" for part in parts)
    how = "was emailed" if now.now.sent_by == "email" else "was recorded as submitted"
    return [
        f"This reclaim {how} on {now.now.submitted}: {listed}, for {state.bill(parts[0].bill).addressee.value}. Undoing "
        "this changes only christel's records. It recalls nothing: the insurer may already have the claim and pay it. If "
        "something was wrong in it, David must tell the insurer himself. christel will send it again only if David "
        "explicitly asks for a second mail."
    ]


# --- Correcting -----------------------------------------------------------------


class Edit:
    """Collects the new history entries, and what they are for the preview."""

    def __init__(self, draft: store.Draft, reason: str) -> None:
        self.draft, self.reason = draft, reason
        self.done: list[dict[str, Any]] = []
        self.warnings: list[str] = []

    def change(self, holder: Any, entry: Any, name: str, old: Any, new: Any) -> None:
        """`holder` is the draft's own object."""
        if old == new:
            return
        values = {"date": today(), "entry": entry.id, "field": name, "old": old, "new": new, "reason": self.reason}
        holder.history.append(self.draft.new(Corrected, **values))
        self.done.append({"what": _kind(entry), "id": str(entry.id), "field": name, "old": old, "new": new})

    def cancel(self, holder: Any, entry: Entry, note: str) -> None:
        holder.history.append(self.draft.new(Cancelled, date=today(), entry=entry.id, reason=self.reason))
        self.done.append({"what": _kind(entry), "id": str(entry.id), "no_longer_counts": note})

    def note(self, **what: Any) -> None:
        self.done.append(what)


def _correct_entry(edit: Edit, holder: Any, entry: Any, given: dict[str, Any], state: State) -> None:
    """Bills, charges, transfers, reclaims, refunds and their parts: plain values."""
    stored = _stored(edit.draft, holder)
    now = _now(holder, entry, state)
    waive = given.pop("waive_rest", False)
    if isinstance(entry, Charge) and ChargeType.ROLLED_IN in (now.type, given.get("charge_type")):
        raise refuse("An amount rolled in from another bill is not corrected here. Undo the rolling, and repeat it with roll_into")
    if isinstance(entry, Bill) and status.PAYMENTS_UNKNOWN in now.tags and status.PAYMENTS_UNKNOWN not in (given.get("tags") or now.tags):
        edit.warnings.append(
            f"The tag '{status.PAYMENTS_UNKNOWN}' would go, and the bill would be listed as simply unpaid. Only if David has said "
            "that every payment, reclaim and refund of this bill is recorded; otherwise keep the tag in the list."
        )
    if entry.id == holder.id and isinstance(entry, Refund) and "paper" in given and given["paper"]:
        if state.paper(UUID(given["paper"])) is None:
            raise refuse(f"There is no paper {given['paper']}")
    if "whom_to_pay" in given and not any(str(e.id) == given["whom_to_pay"] for e in status.demands(now)):
        raise refuse("whom_to_pay: give the id of a letter of this bill that demands money")
    for name, value in given.items():
        field = _STORED_AS.get(name, name)
        if name in ("amount", "refused") and value is not None:
            value = _amount(value)
            if isinstance(entry, Charge) and now.type is ChargeType.CREDIT and given.get("charge_type") in (None, "credit"):
                value = f"-{value.lstrip('-')}"
        old = now.whom_to_pay and now.whom_to_pay.new if name == "whom_to_pay" else _json(now, field)
        if name == "whom_to_pay" and old == value:  # said again, because the other side has written again
            values = {"entry": entry.id, "field": field, "old": old, "new": value, "reason": edit.reason}
            stored.history.append(edit.draft.new(Corrected, date=today(), **values))
            edit.note(what="whom to pay", id=str(entry.id), now=value)
            continue
        edit.change(stored, entry, field, old, value)
    if isinstance(entry, Transfer):
        _check_transfer(edit, stored, entry, waive)
    if isinstance(entry, Bill) and "addressee" in given:
        named = [r for r in (*state.reclaims, *state.refunds) if any(part.bill == entry.id for part in r.parts)]
        if any(len(r.parts) > 1 for r in named):
            edit.warnings.append("It shares a reclaim or refund with other bills of the former person. Check whose insurer has it.")


def _check_transfer(edit: Edit, stored: Bill, entry: Transfer, waive: bool) -> None:
    now = derive_bill(stored)
    transfer = next(t for t in now.transfers if t.id == entry.id)
    if transfer.date > today():
        raise refuse(f"The date {transfer.date} is in the future")
    receipt = now.letter(transfer.receipt_letter) if transfer.receipt_letter else None
    if receipt and receipt.amount_demanded != transfer.amount:
        edit.warnings.append(f"The receipt of {receipt.issued} is over {receipt.amount_demanded}, not {transfer.amount}.")
    if transfer.date < min(letter.issued for letter in now.letters):
        edit.warnings.append(f"The payment of {transfer.date} is before the bill's first letter.")
    if any(waiver.transfer == entry.id for waiver in now.waivers):
        edit.warnings.append("A rest was waived with this transfer; that amount stays as it is. Undo it if it is no longer right.")
    if waive:
        left = status.account(now).open
        if left <= 0:
            raise refuse("Nothing is open, so there is nothing to waive")
        stored.history.append(
            edit.draft.new(RestWaived, date=today(), amount=left, transfer=entry.id, reason=edit.reason)
        )
        edit.note(what="rest waived", amount=str(left))


def _amount(value: str) -> str:
    try:
        return f"{Decimal(plain_amount(value)):.2f}"
    except ValueError as exc:
        raise refuse(f"amount: {exc}") from None


def _now(holder: Any, entry: Any, state: State) -> Any:
    """The entry with its present values."""
    if isinstance(holder, Bill):
        bill = state.bill(holder.id)
        if entry.id == holder.id:
            return bill
        found = next((e for e in (*bill.letters, *bill.charges, *bill.transfers, *bill.third_party_payments) if e.id == entry.id), None)
        if found is None:
            raise refuse("This entry no longer counts: another one replaced it, or its letter was moved")
        return found
    shared = next(s for s in (*state.reclaims, *state.refunds) if s.id == holder.id)
    if entry.id == holder.id:
        return shared.now
    found = next((part for part in shared.parts if part.id == entry.id), None)
    if found is None:
        raise refuse("This part no longer counts, because the whole entry was undone")
    return found


def _json(now: Any, field: str) -> Any:
    value = getattr(now, field)
    if isinstance(value, list) or value is None:
        return value
    return value.value if hasattr(value, "value") else value.isoformat() if isinstance(value, dt.date) else str(value)


def _check_dates(after: State) -> None:
    """The models know no calendar."""
    for shared in (*after.reclaims, *after.refunds):
        on = shared.now.submitted if isinstance(shared.now, Reclaim) else shared.now.date
        if on > today():
            raise refuse(f"The date {on} is in the future")
    for payment in (payment for bill in after.bills for payment in bill.third_party_payments):
        if payment.date > today():
            raise refuse(f"The date {payment.date} is in the future")


# --- Letters and papers --------------------------------------------------------------


def _fields(letter: Letter, bill: BillState) -> dict[str, Any]:
    """The letter as if it had just been read, to check it and derive its charges by the same rules."""
    kinds = {"late_fee", "collection_fee", "interest", "other"}
    fees = [
        {"type": charge.type.value, "amount": str(charge.amount)}
        for charge in bill.charges
        if charge.from_letter == letter.id and charge.type.value in kinds
    ]
    pay_to = letter.pay_to.model_dump(mode="json")
    values = {name: _json(letter, name) for name in _LETTER_VALUES if name not in _PAY_TO} | pay_to
    about = {"category": bill.category.value, "addressee": bill.addressee.value, "creditor": bill.creditor}
    return values | about | {"fees": fees}


def _checked(values: dict[str, Any], credit_note: bool) -> ExtractedFields:
    if credit_note:
        values = values | {"role": Role.CREDIT_NOTE.value}
    try:
        fields = ExtractedFields.model_validate(values)
    except ValidationError as exc:
        raise refuse(explain(exc)) from None
    if problems := implausible(fields, credit_note):
        raise refuse("; ".join(problems))
    return fields


def _values(fields: ExtractedFields) -> dict[str, Any]:
    dumped = fields.model_dump(mode="json")
    found = {name: dumped[name] for name in _LETTER_VALUES}
    if found["amount_demanded"] is not None:
        found["amount_demanded"] = f"{abs(Decimal(found['amount_demanded'])):.2f}"
    return found


def _set_letter(edit: Edit, stored: Bill, letter: Letter, old: dict[str, Any], new: dict[str, Any]) -> None:
    for name in _LETTER_VALUES:
        field = f"pay_to.{name}" if name in _PAY_TO else name
        edit.change(stored, letter, field, old[name], new[name])


def _correct_letter(edit: Edit, bill: BillState, letter: Letter, given: dict[str, Any]) -> None:
    if about := {"creditor", "category", "addressee", "title"} & set(given):
        raise refuse(
            f"{', '.join(sorted(about))}: this belongs to the whole bill, so give the bill's id, {bill.id}; or move the "
            "letter with bill_id, new_bill or to_paper"
        )
    stored = edit.draft.bill(bill.id)
    was_credit = letter.role is Role.CREDIT_NOTE
    given = dict(given)
    delivered = given.pop(_COURT, _json(letter, _COURT))
    now = _fields(letter, bill)
    is_credit = bool(given.get("credit_note")) or (was_credit and given.get("role") in (None, "credit_note"))
    fields = _checked(now | {name: v for name, v in given.items() if name in _LETTER_VALUES}, is_credit)
    old, new = {name: now[name] for name in _LETTER_VALUES}, _values(fields)
    _set_letter(edit, stored, letter, old, new)
    if old["currency"] != new["currency"]:
        for other in bill.letters:
            if other.id != letter.id:
                edit.change(stored, other, "currency", other.currency, new["currency"])
    edit.change(stored, letter, _COURT, _json(letter, _COURT), delivered)
    changed = derive_bill(stored).letter(letter.id)
    if changed.delivered and (problem := why_not_delivered(changed.delivered, changed.issued, changed.role)):
        raise refuse(problem)
    edit.draft.collect_reference(stored, changed)
    if given.get("deadline_done"):
        _deadline_done(edit, stored, letter.id, letter.object_by is not None or changed.role is Role.COURT_ORDER)
    _recharge(edit, stored, bill, letter, changed, fields, given)
    _follow_with_transfers(edit, stored, letter, changed, given)


def _deadline_done(edit: Edit, stored: Any, pdf_id: UUID, has_one: bool) -> None:
    if not has_one:
        raise refuse("It has no deadline to object")
    gone = cancelled_ids(stored)
    if any(isinstance(e, DeadlineDone) and e.letter == pdf_id and e.id not in gone for e in stored.history):
        raise refuse("This deadline is already recorded as dealt with")
    stored.history.append(edit.draft.new(DeadlineDone, date=today(), letter=pdf_id, reason=edit.reason))
    edit.note(what="deadline to object", id=str(pdf_id), now="dealt with")


def _group(role: Role) -> Any:
    return "later demand" if role in LATER_DEMANDS else role


def _recharge(
    edit: Edit, stored: Bill, bill: BillState, old: Letter, new: Letter, fields: ExtractedFields, given: dict[str, Any]
) -> None:
    """What the corrected letter adds to the debt."""
    own = [charge for charge in bill.charges if charge.from_letter == old.id and not charge.from_bill]
    if bill.rolled_in and "charges" not in given and _group(old.role) != _group(new.role):
        raise refuse("Other bills were rolled into this one because of its letters. Undo that first, then correct the role")
    if "charges" in given or _group(old.role) != _group(new.role):
        rest = derive_bill(stored, without=old.id)
        found = _found(given, fields, rest)
        if sorted((c.type, c.amount) for c in own) == sorted((c.type, c.amount) for c in found.charges):
            return
        for charge in own:
            edit.cancel(stored, charge, f"{charge.type.value} {charge.amount}")
        add_charges(edit.draft, stored, old.id, found)
        for charge in found.charges:
            edit.note(what="charge", added=f"{charge.type.value} {charge.amount}")
        if not derive_bill(stored).principal:
            _restore_principal(edit, stored)
        return
    if old.amount_demanded == new.amount_demanded:
        return
    for charge in own:
        if charge.type is ChargeType.PRINCIPAL:
            amount = charge.amount + new.amount_demanded - (old.amount_demanded or ZERO)
            if amount <= 0:
                raise refuse(f"The bill's own amount would be {amount}. Name what the letter adds with charges")
            edit.change(stored, charge, "amount", str(charge.amount), str(amount))
        elif charge.type is ChargeType.CREDIT:
            edit.change(stored, charge, "amount", str(charge.amount), str(-new.amount_demanded))


def _found(given: dict[str, Any], fields: ExtractedFields, bill: BillState | None) -> charge_rules.Found:
    known = bill if bill and (bill.charges or bill.letters) else None
    if "charges" in given:
        return charge_rules.given(given["charges"], known)
    found = charge_rules.for_letter(fields, known)
    if found.question:
        raise AskDavid(found.question)
    return found


def _restore_principal(edit: Edit, stored: Bill) -> None:
    """The letter that stood for the bill's own amount is gone; the oldest demand left must keep the debt visible."""
    now = derive_bill(stored)
    asking = status.demands(now)
    if now.principal or now.rolled_in or not asking:
        return
    first = asking[0]
    fees = status.total(c.amount for c in now.charges if c.amount > 0 and now.letter(c.from_letter).issued <= first.issued)
    amount = first.amount_demanded - fees
    # A later letter's fees may be in that figure too. Then the newest demand says how much is left for the bill itself.
    newest, others = asking[-1], status.account(now).owed
    fitting = [newest.amount_demanded + level - others for level in status.credited(now, newest.issued)]
    amount = max((fit for fit in fitting if 0 < fit <= amount), default=amount)
    if amount <= 0:
        raise refuse(
            f"Without this letter it is not clear what the bill itself costs: the {first.role.value} of {first.issued} "
            f"demands {first.amount_demanded}, of which {fees} are fees"
        )
    stored.charges.append(
        edit.draft.new(Charge, type=ChargeType.PRINCIPAL, amount=amount, from_letter=first.id)
    )
    edit.note(what="charge", added=f"principal {amount}, from the {first.role.value} of {first.issued}")


def _follow_with_transfers(edit: Edit, stored: Bill, old: Letter, new: Letter, given: dict[str, Any]) -> None:
    """A receipt proves a transfer of its date and amount, and old bills got an estimated date."""
    now = derive_bill(stored)
    proven = [transfer for transfer in now.transfers if transfer.receipt_letter == old.id]
    if old.role is Role.RECEIPT and new.role is not Role.RECEIPT:
        for transfer in proven:
            edit.cancel(stored, transfer, f"transfer of {transfer.amount} on {transfer.date}")
        return
    if new.role is Role.RECEIPT and old.role is not Role.RECEIPT:
        count = len(stored.transfers)
        add_proven_transfer(edit.draft, now, new, given)
        for transfer in stored.transfers[count:]:
            edit.note(what="transfer", added=f"{transfer.amount} on {transfer.date}")
        return
    for transfer in now.transfers:
        estimated = transfer.note == ESTIMATED_PAYMENT and old.role is Role.INVOICE
        if transfer in proven or estimated:
            if transfer.date == old.issued:
                edit.change(stored, transfer, "date", old.issued.isoformat(), new.issued.isoformat())
            if transfer.amount == old.amount_demanded and transfer in proven:
                edit.change(stored, transfer, "amount", str(transfer.amount), str(new.amount_demanded))


def _correct_paper(edit: Edit, paper: PaperState, given: dict[str, Any]) -> None:
    if about := set(given) - {"title", "issuer", "addressee", "tags", "date", "object_by", "deadline_done"}:
        raise refuse(f"{', '.join(sorted(about))}: a paper has none. If it is a letter about a bill, move it there with bill_id")
    stored = edit.draft.paper(paper.id)
    if given.pop("deadline_done", False):
        _deadline_done(edit, stored, paper.id, paper.now.object_by is not None)
    for name, value in given.items():
        edit.change(stored, paper.stored, name, _json(paper.now, name), value)


# --- Moving letters ------------------------------------------------------------------


def _join_bills(edit: Edit, state: State, bill: BillState, given: dict[str, Any]) -> None:
    """All letters of one bill belong to another."""
    if other := set(given) - {"bill_id", "move_transfers", "move_reclaims", "charges_that_stay"}:
        raise refuse(f"{', '.join(sorted(other))}: correct that separately, before or after the move")
    order = sorted(bill.letters, key=lambda letter: (letter.issued, letter.ingested_at))
    for number, letter in enumerate(order, start=1):
        last = number == len(order)
        moving = {"bill_id": given["bill_id"]} | (given if last else {})
        _move(edit, state if number == 1 else edit.draft.finish(), letter.id, moving, last)


def _move(edit: Edit, state: State, pdf_id: UUID, given: dict[str, Any], last: bool = True) -> None:
    targets = [name for name in ("bill_id", "new_bill", "to_paper") if given.get(name)]
    if len(targets) != 1:
        raise refuse("Give only one of bill_id, new_bill and to_paper")
    holder, pdf = state.owner(pdf_id)
    if isinstance(holder, PaperState):
        _paper_to_bill(edit, state, holder, given)
        return
    _refuse_rolled(holder, pdf)
    if given.get("to_paper"):
        _letter_to_paper(edit, state, holder, pdf, given)
        return
    if extra := set(given) - {*_MOVES, "charges", "creditor", "category", "addressee"}:
        raise refuse(f"{', '.join(sorted(extra))}: correct that separately, before or after the move")
    if given.get("bill_id") and {"creditor", "category", "addressee"} & set(given):
        raise refuse("The other bill has its own creditor, category and person")
    fields = _checked(_fields(pdf, holder), pdf.role is Role.CREDIT_NOTE)
    target = _target(state, given, holder.id)
    second_copy = target is not None and pdf.role is Role.INVOICE and target.invoice is not None
    if second_copy:
        pdf = _as_second_copy(edit, pdf, target)
        fields = _checked(_fields(pdf, holder), False)
    found = charge_rules.Found() if second_copy and "charges" not in given else _found(given, fields, target)
    source = edit.draft.bill(holder.id)
    if target:
        if target.currency != pdf.currency:
            raise refuse(f"This letter is in {pdf.currency}, but that bill is in {target.currency}")
        if target.addressee is not holder.addressee:
            edit.warnings.append(f"The letter was filed for {holder.addressee.value}; the other bill is for {target.addressee.value}.")
        new = edit.draft.bill(target.id)
        _move_in(edit, state, new, source, holder, pdf)
    else:
        new = _open_bill(edit, state, holder, pdf, given)
    source.history.append(_moved(edit, pdf_id, "out", new.id))
    add_charges(edit.draft, new, pdf_id, found)
    edit.note(what="letter", id=str(pdf_id), moved_to=f"the bill {new.id} ({new.creditor})")
    _carry_unknown(edit, new, holder.tags)
    _move_payments(edit, state, holder, pdf_id, new, given)
    _finish_source(edit, source, state, last, holder, pdf_id, given)


def _refuse_rolled(bill: BillState, pdf: Letter) -> None:
    if any(charge.from_bill and charge.from_letter == pdf.id for charge in bill.charges):
        marks = [str(charge.from_bill) for charge in bill.rolled_in]
        raise refuse(f"Because of this letter, other bills were rolled into this one ({', '.join(marks)}). Undo that first")


def _as_second_copy(edit: Edit, pdf: Letter, target: BillState) -> Letter:
    """Two bills turn out to be one debt, scanned twice: its second invoice stays on file, but adds nothing."""
    first = target.invoice
    if (pdf.amount_demanded, pdf.currency) != (first.amount_demanded, first.currency):
        raise refuse(
            f"Both bills have an invoice, over {pdf.amount_demanded} and over {first.amount_demanded}. Only one with the same "
            "amount can be a second copy. If one of them was misread, correct its amount first; if it replaces the other, "
            "correct its role to correction"
        )
    edit.note(what="invoice", id=str(pdf.id), now=f"second copy of the invoice of {first.issued} (role other); it adds nothing")
    return pdf.model_copy(update={"role": Role.OTHER})


def _carry_unknown(edit: Edit, new: Bill, tags: list[str]) -> None:
    """What is not known about a restored bill's payments is not known about the bill its letters go to either."""
    there = derive_bill(new).tags
    if status.PAYMENTS_UNKNOWN in tags and status.PAYMENTS_UNKNOWN not in there:
        edit.change(new, new, "tags", there, [*there, status.PAYMENTS_UNKNOWN])


def _moved(edit: Edit, pdf_id: UUID, direction: str, other: UUID | None) -> LetterMoved:
    return edit.draft.new(
        LetterMoved, date=today(), letter=pdf_id, direction=direction, other=other, reason=edit.reason
    )


def _target(state: State, given: dict[str, Any], source: UUID | None) -> BillState | None:
    if given.get("new_bill"):
        return None
    target = state.bill(UUID(given["bill_id"]))
    if target is None or not target.letters:
        raise refuse(f"bill_id: there is no bill {given['bill_id']}")
    if target.id == source:
        raise refuse("It already belongs to that bill")
    return target


def _free_path(state: State, folder: Path, name: str, pdf_id: UUID) -> str:
    path, _ = next(filing.free_places(filing.recorded_places(state), folder, name, pdf_id))
    return config.to_filed_path(path)


def _bill_folder(bill: BillState) -> Path:
    return filing.person_folder(bill.category.value, bill.addressee) / bill.stored.folder


def _name(folder: Path, letter: Any) -> str:
    return filing.fitting(
        folder, lambda n: naming.letter_name(letter.issued, letter.issuer, letter.role.value, letter.number, n)
    )


def _move_in(edit: Edit, state: State, new: Bill, source: Bill, holder: BillState, pdf: Letter) -> None:
    """The entry with its first reading, and the corrections made to it so far."""
    listed = next((letter for letter in new.letters if letter.id == pdf.id), None)
    if listed is None:
        original = next(letter for letter in source.letters if letter.id == pdf.id)
        folder = _bill_folder(derive_bill(new))
        path = _free_path(state, folder, _name(folder, pdf), pdf.id)
        new.letters.append(listed := original.model_copy(update={"filed_path": path}, deep=True))
    counted = {charge.id for charge in derive_bill(new).charges}
    new.history.append(_moved(edit, pdf.id, "in", holder.id))
    # If it was here before, neither its old charges nor what those had replaced may count beside the present ones.
    while again := [charge for charge in derive_bill(new).charges if charge.id not in counted]:
        for charge in again:
            new.history.append(edit.draft.new(Cancelled, date=today(), entry=charge.id, reason=edit.reason))
    _same_reading(edit, new, pdf)
    _take_along(edit, new, source, pdf.id)


def _same_reading(edit: Edit, new: Bill, pdf: Letter) -> None:
    there = derive_bill(new).letter(pdf.id)
    old, now = (_flat(letter) for letter in (there, pdf))
    for name in (*_LETTER_VALUES, _COURT, "checksum"):
        if old[name] != now[name]:
            field = f"pay_to.{name}" if name in _PAY_TO else name
            values = {"entry": pdf.id, "field": field, "old": old[name], "new": now[name], "reason": edit.reason}
            new.history.append(edit.draft.new(Corrected, date=today(), **values))


def _flat(letter: Letter) -> dict[str, Any]:
    plain = {name: _json(letter, name) for name in (*_LETTER_VALUES, _COURT, "checksum") if name not in _PAY_TO}
    return plain | letter.pay_to.model_dump(mode="json")


def _take_along(edit: Edit, new: Bill, source: Bill, pdf_id: UUID) -> None:
    """Its payment references, also the misread ones, and that its deadline was dealt with."""
    known = {entry.reference for entry in derive_bill(new).references}
    for entry in source.references:
        if entry.from_letter == pdf_id and entry.reference not in known:
            new.references.append(edit.draft.new(Reference, reference=entry.reference, from_letter=pdf_id))
    edit.draft.collect_reference(new, derive_bill(new).letter(pdf_id))
    gone, there = cancelled_ids(source), {e.letter for e in new.history if isinstance(e, DeadlineDone)}
    if pdf_id not in there and any(
        isinstance(e, DeadlineDone) and e.letter == pdf_id and e.id not in gone for e in source.history
    ):
        new.history.append(edit.draft.new(DeadlineDone, date=today(), letter=pdf_id, reason=edit.reason))


def _open_bill(edit: Edit, state: State, holder: BillState, pdf: Letter, given: dict[str, Any]) -> Bill:
    source = edit.draft.bill(holder.id)
    creditor = given.get("creditor") or (holder.creditor if _writes_for(pdf, holder) else pdf.issuer)
    category = Category(given.get("category") or holder.category)
    addressee = Addressee(given.get("addressee") or holder.addressee)
    original = next(letter for letter in source.letters if letter.id == pdf.id)
    folder, path = _new_place(state, pdf, creditor, category, addressee)
    entry = original.model_copy(update={"filed_path": path}, deep=True)
    new = edit.draft.new_bill(
        entry,
        id=uuid5(pdf.id, f"bill {len(state.stored.bills)}"),  # the same in the preview and when it is confirmed
        addressee=addressee,
        category=category,
        creditor=creditor,
        tags=list(holder.tags),
        folder=folder,
    )
    new.history.append(_moved(edit, pdf.id, "in", holder.id))
    _same_reading(edit, new, pdf)
    _take_along(edit, new, source, pdf.id)
    return new


def _writes_for(pdf: Letter, bill: BillState) -> bool:
    return pdf.role in (Role.COLLECTION, Role.COURT_ORDER) or naming.similar_vendor(pdf.issuer, bill.creditor)


def _new_place(
    state: State, letter: Any, creditor: str, category: Category, addressee: Addressee
) -> tuple[str, str]:
    person = filing.person_folder(category.value, addressee)
    number = letter.number if letter.role is Role.INVOICE else naming.only_one(letter.refers_to) or letter.number
    wanted = filing.fitting_folder(person, lambda n: naming.folder_name(creditor, number, letter.issued, n))
    folder = filing.free_folder(state, person, wanted, letter.id)
    return folder, _free_path(state, person / folder, _name(person / folder, letter), letter.id)


def _move_payments(
    edit: Edit, state: State, holder: BillState, pdf_id: UUID, new: Bill, given: dict[str, Any]
) -> None:
    source, everything = edit.draft.bill(holder.id), bool(given.get("move_transfers"))
    for transfer in holder.transfers:
        if everything or transfer.receipt_letter == pdf_id:
            edit.cancel(source, transfer, f"transfer of {transfer.amount} on {transfer.date}, moved with the letter")
            listed = transfer.receipt_letter in {letter.id for letter in new.letters}
            values = transfer.model_dump(exclude={"id", "recorded_at"})
            values["receipt_letter"] = transfer.receipt_letter if listed else None
            moved = edit.draft.new(Transfer, **values)
            new.transfers.append(moved)
            for waiver in holder.waivers:
                if waiver.transfer == transfer.id:
                    values = {"date": waiver.date, "amount": waiver.amount, "reason": waiver.reason}
                    new.history.append(edit.draft.new(RestWaived, transfer=moved.id, **values))
    for payment in holder.third_party_payments if everything else ():
        edit.cancel(source, payment, f"{payment.amount} paid by {payment.paid_by} on {payment.date}, moved with the letter")
        values = payment.model_dump(exclude={"id", "recorded_at"})
        new.third_party_payments.append(edit.draft.new(ThirdPartyPayment, **values))
    if given.get("move_reclaims"):
        for shared in (*state.reclaims, *state.refunds):
            for part in shared.parts:
                if part.bill == holder.id:
                    stored = _stored(edit.draft, shared.stored)
                    edit.change(stored, part, "bill", str(holder.id), str(new.id))


def _what_stays(edit: Edit, source: Bill, holder: BillState, pdf_id: UUID, given: dict[str, Any]) -> None:
    """A charge stays with the bill as long as a remaining letter lists it too (PLAN.md, decision 9).

    What a letter lists is not stored, only its total. So of the moved letter's charges those stay that are
    needed for the newest demand left to come out exactly. If that has no answer, or more than one, David says it.
    """
    now, own = derive_bill(source), [charge for charge in holder.charges if charge.from_letter == pdf_id]
    asking = status.demands(now)
    if "charges_that_stay" in given:
        stay = [(ChargeType(item["type"]), Decimal(item["amount"])) for item in given["charges_that_stay"]]
    elif not own or not asking:
        return
    else:
        newest, owed = asking[-1], status.account(now).owed
        fitting: dict[Any, list[tuple[ChargeType, Decimal]]] = {}
        for some in (some for count in range(len(own) + 1) for some in combinations(own, count)):
            replaced = now.principal.amount if now.principal and any(c.type is ChargeType.PRINCIPAL for c in some) else ZERO
            sum_then = owed - replaced + status.total(charge.amount for charge in some)
            if any(newest.amount_demanded == sum_then - level for level in status.credited(now, newest.issued)):
                pairs = [(charge.type, charge.amount) for charge in some]
                fitting[frozenset(Counter(pairs).items())] = pairs
        if len(fitting) != 1:
            names = ", ".join(f"{charge.type.value} {charge.amount}" for charge in own)
            raise AskDavid(
                f"The moved letter stands for {names}. Without them, {money(owed, now.currency)} would be owed on the old bill, whose "
                f"newest letter left ({newest.role.value.replace('_', ' ')} of {newest.issued}) demands "
                f"{money(newest.amount_demanded, now.currency)}. It is not clear which of them a remaining letter lists too. Ask "
                "David to look at those letters, then answer with charges_that_stay: those that do, each with type and amount, or "
                "[] if none"
            )
        [stay] = fitting.values()
    for kind, amount in stay:
        principal = kind is ChargeType.PRINCIPAL
        letter = (asking[0] if principal else asking[-1]) if asking else now.letters[0]
        values = {"amount": amount, "from_letter": letter.id, "replaces": now.principal.id if principal and now.principal else None}
        source.charges.append(edit.draft.new(Charge, type=kind, **values))
        edit.note(what="charge", stays=f"{kind.value} {amount}, which the {letter.role.value} of {letter.issued} demands too")


def _finish_source(
    edit: Edit, source: Bill, state: State, last: bool, holder: BillState, pdf_id: UUID, given: dict[str, Any]
) -> None:
    now = derive_bill(source)
    if not last:
        return
    if now.letters:
        for letter in now.letters:  # the one that is gone may have been listed for a reference they print too
            edit.draft.collect_reference(source, letter)
        _what_stays(edit, source, holder, pdf_id, given)
        return
    if now.transfers or now.third_party_payments:
        raise refuse(
            "No letter is left in the old bill, but its transfers are. Ask David whether they belong to the other bill too, "
            "then repeat with move_transfers: true; otherwise undo them first"
        )
    moved = {e.entry for shared in (*edit.draft.data.reclaims, *edit.draft.data.refunds) for e in shared.history}
    for shared in (*state.reclaims, *state.refunds):
        if any(part.bill == source.id and part.id not in moved for part in shared.parts):
            raise refuse(
                "No letter is left in the old bill, but a reclaim or refund still names it. Ask David whether it belongs to "
                "the other bill too, then repeat with move_reclaims: true; otherwise undo it first"
            )


def _letter_to_paper(edit: Edit, state: State, holder: BillState, pdf: Letter, given: dict[str, Any]) -> None:
    if extra := set(given) - {"to_paper", "title", "addressee", "charges_that_stay"}:
        raise refuse(f"{', '.join(sorted(extra))}: a paper has none of it. Undo or correct that separately")
    if not given.get("title"):
        raise refuse("A paper needs a title; ask David")
    source, addressee = edit.draft.bill(holder.id), given.get("addressee") or holder.addressee.value
    listed = next((paper for paper in edit.draft.data.papers if paper.id == pdf.id), None)
    if listed is None:
        folder = filing.person_folder("paper", Addressee(addressee))
        name = filing.fitting(folder, lambda n: naming.paper_name(pdf.issued, pdf.issuer, given["title"], n))
        listed = edit.draft.new(
            Paper,
            id=pdf.id,
            title=given["title"],
            issuer=pdf.issuer,
            addressee=addressee,
            tags=list(holder.tags),
            date=pdf.issued,
            object_by=pdf.object_by,
            original_filename=pdf.original_filename,
            filed_path=_free_path(state, folder, name, pdf.id),
            checksum=pdf.checksum,
            ingested_at=pdf.ingested_at,
        )
        edit.draft.data.papers.append(listed)
    else:
        now = next(paper.now for paper in state.papers if paper.id == pdf.id)
        for name, value in (("title", given["title"]), ("addressee", addressee)):
            edit.change(listed, listed, name, _json(now, name), value)
    listed.history.append(_moved(edit, pdf.id, "in", holder.id))
    source.history.append(_moved(edit, pdf.id, "out", None))
    edit.note(what="letter", id=str(pdf.id), moved_to=f"the papers, as {given['title']}")
    if any(transfer.receipt_letter == pdf.id for transfer in holder.transfers):
        raise refuse("It is the receipt of a transfer. Correct its role, or undo that transfer, first")
    _finish_source(edit, source, state, True, holder, pdf.id, given)


def _paper_to_bill(edit: Edit, state: State, paper: PaperState, given: dict[str, Any]) -> None:
    if any(refund.counts and refund.now.paper == paper.id for refund in state.refunds):
        raise refuse("A refund names this paper as the insurer's letter. Correct the refund first")
    if extra := {"title", "tags", "date", "deadline_done"} & set(given):
        raise refuse(f"{', '.join(sorted(extra))}: a letter has none of it")
    target = _target(state, given, None)
    if target is None and not given.get("category"):
        raise refuse("Give the category of the new bill: bill or bill_medical")
    now = paper.now
    known = {"issued": _json(now, "date"), "object_by": _json(now, "object_by"), "issuer": now.issuer}
    if target:
        about = {"category": target.category.value, "addressee": target.addressee.value, "creditor": target.creditor}
    else:
        about = {"category": given["category"], "addressee": given.get("addressee") or now.addressee.value}
        about["creditor"] = given.get("creditor")
    values = {name: value for name, value in given.items() if name in _LETTER_VALUES}
    if "role" not in values:
        raise refuse(f"A letter needs a role: {', '.join(role.value for role in Role)}")
    fields = _checked(known | about | values, False)
    found = _found(given, fields, target)
    creditor = target.creditor if target else fields.original_creditor
    if target:
        path = _free_path(state, _bill_folder(target), _name(_bill_folder(target), fields), paper.id)
    else:
        category, person = Category(about["category"]), Addressee(about["addressee"])
        folder, path = _new_place(state, SimpleNamespace(**dict(fields), id=paper.id), creditor, category, person)
    flat = _values(fields)
    letter = edit.draft.new(
        Letter,
        id=paper.id,
        pay_to=PayTo(**{name: flat.pop(name) for name in sorted(_PAY_TO)}),
        **flat,
        original_filename=now.original_filename,
        filed_path=path,
        checksum=now.checksum,
        ingested_at=now.ingested_at,
    )
    if target:
        new = edit.draft.bill(target.id)
        if any(known.id == paper.id for known in new.letters):  # it was moved out of this bill before
            new.history.append(_moved(edit, paper.id, "in", None))
            for charge in derive_bill(new).charges:
                if charge.from_letter == paper.id:
                    new.history.append(edit.draft.new(Cancelled, date=today(), entry=charge.id, reason=edit.reason))
            _same_reading(edit, new, letter)
            edit.draft.collect_reference(new, derive_bill(new).letter(paper.id))
        else:
            edit.draft.add_letter(new, letter)
            new.history.append(_moved(edit, paper.id, "in", None))
    else:
        new_id = uuid5(paper.id, f"bill {len(state.stored.bills)}")
        new = edit.draft.new_bill(
            letter, id=new_id, addressee=person, category=category, creditor=creditor, tags=list(now.tags), folder=folder
        )
        new.history.append(_moved(edit, paper.id, "in", None))
    add_charges(edit.draft, new, paper.id, found)
    _carry_unknown(edit, new, now.tags)
    edit.draft.paper(paper.id).history.append(_moved(edit, paper.id, "out", new.id))
    edit.note(what="paper", id=str(paper.id), moved_to=f"the bill {new.id} ({new.creditor})")
    if fields.role is Role.RECEIPT:
        after = derive_bill(new)
        add_proven_transfer(edit.draft, after, after.letter(paper.id), given)


# --- What David has to know --------------------------------------------------------------


def _consequences(bill_id: UUID, before: State, after: State) -> list[str]:
    old, new = before.bill(bill_id), after.bill(bill_id)
    if new is None or not new.letters:
        return []
    warnings = [f"{say(new)}: {note}" for note in status.notes(new, status.account(new))]
    left = status.account(new).open
    if left < 0:
        warnings.append(f"{say(new)}: {money(-left, new.currency)} more than owed would be paid.")
    if left == 0 and old and status.account(old).open > 0 and not (new.rolled_into or new.records_only):
        warnings.append(
            f"SETTLED: {say(new)} is open with {money(status.account(old).open, old.currency)} now, and would leave the "
            "outstanding list. Is it really paid?"
        )
    warnings += _duplicates(old, new, before, after)
    warnings += _reclaimed(old, new, after)
    try:
        unclear = outbox.unclear(new, after, outbox.load())
        warnings += [f"{text}. Mails with this bill stay blocked until David has checked it." for text in unclear]
    except EmailError as exc:  # it matters for mails only
        warnings.append(f"Whether a mail with this bill has an unclear outcome could not be checked: {exc}")
    return warnings


def _look_alikes(bill: BillState | None, state: State) -> set[UUID]:
    """Other bills that would raise the duplicate question if this one arrived now."""
    if bill is None or not bill.letters:
        return set()
    first = bill.invoice or min(bill.letters, key=lambda letter: letter.issued)
    values = _fields(first, bill) | {"role": Role.INVOICE.value, "number": status.invoice_number(bill), "fees": []}
    others = SimpleNamespace(bills=[other for other in state.bills if other.id != bill.id])
    return {twin.id for twin in matching.match(ExtractedFields.model_validate(values), others).candidates}


def _duplicates(old: BillState | None, new: BillState, before: State, after: State) -> list[str]:
    return [
        f"POSSIBLE DUPLICATE: it would then look like the bill {twin} ({matching.brief(after.bill(twin))}). Ask David "
        "whether these are two debts. If they are the same one, do not confirm; join them instead (bill_id)."
        for twin in sorted(_look_alikes(new, after) - _look_alikes(old, before))
    ]


def _reclaimed(old: BillState | None, new: BillState, after: State) -> list[str]:
    """A reclaim that no longer says what the bill says."""
    warnings = []
    for reclaim in after.reclaims:
        for part in reclaim.parts:
            if part.bill != new.id:
                continue
            how = f"{'emailed' if reclaim.now.sent_by == 'email' else 'submitted'} on {reclaim.now.submitted}"
            own = status.claim(new, reclaim.now.to, after).amount
            if own != part.amount:
                warnings.append(
                    f"{say(new)}: {part.amount} was reclaimed ({how}), but by what is on file it should be {own}. This does not reach "
                    "the insurer; David must tell them himself if it matters."
                )
            if old and old.addressee is not new.addressee:
                warnings.append(
                    f"{say(new)}: a reclaim was {how} to {old.addressee.value}'s insurer. To claim it for "
                    f"{new.addressee.value}, undo the part {part.id} afterwards."
                )
            elif old and _identity(old) != _identity(new):
                warnings.append(
                    f"{say(new)}: a reclaim was {how} as {say(old)}. This correction does not reach the insurer; David must "
                    "tell them himself if it matters."
                )
    return warnings


def _identity(bill: BillState) -> tuple[Any, ...]:
    return bill.creditor, status.invoice_number(bill), bill.invoice and bill.invoice.issued
