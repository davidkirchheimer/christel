"""The one place that derives what is valid now from what is stored.

Stored entries keep their first values. `history` says which of them were cancelled, corrected or
moved, so the stored fields can be out of date. `store.load` therefore returns a `State`, and
queries, matching, totals, email and PDF metadata only ever see that.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from functools import cached_property
from itertools import product
from pathlib import PurePosixPath
from typing import Any, TypeVar
from uuid import UUID

from christel.models import (
    Addressee,
    Bill,
    Cancelled,
    Category,
    Charge,
    ChargeType,
    Corrected,
    Database,
    Entry,
    HoldReleased,
    Letter,
    LetterMoved,
    OnHold,
    Paper,
    Reclaim,
    ReclaimPart,
    RecordsOnly,
    Reference,
    Refund,
    RefundPart,
    RestWaived,
    Role,
    RolledInto,
    ThirdPartyPayment,
    Transfer,
    _Holder,
)

E = TypeVar("E", bound=Entry)


# --- What counts ----------------------------------------------------------------


def cancelled_ids(holder: _Holder) -> set[UUID]:
    cancelled: set[UUID] = set()
    for entry in reversed(holder.history):  # only later entries can cancel one
        if isinstance(entry, Cancelled) and entry.id not in cancelled:
            cancelled.add(entry.entry)
    return cancelled


def _corrected(holder: _Holder) -> dict[UUID, dict[str, Any]]:
    """The present values of the holder's own fields and of each of its entries."""
    own = {"history", "letters", "charges", "references", "transfers", "third_party_payments", "parts"}
    values = {holder.id: holder.model_dump(by_alias=False, exclude=own)}
    if isinstance(holder, Bill):
        values[holder.id]["whom_to_pay"] = None
    values |= {entry.id: entry.model_dump() for entry in holder.entries()}
    for change in holder.history:
        if isinstance(change, Corrected):
            *path, name = change.field.split(".")
            target = values[change.entry]
            for step in path:
                target = target[step]
            if name not in target:
                raise ValueError(f"{change.field} is not a field of the entry it corrects")
            target[name] = copy.copy(change.new)
    return values


def present(entry: E, corrections: list[Corrected]) -> E:
    """One PDF's values with the corrections that it carries itself."""
    values = entry.model_dump()
    for change in corrections:
        *path, name = change.field.split(".")
        target = values
        for step in path:
            target = target[step]
        target[name] = change.new
    return type(entry).model_validate(values)


def _valid(entries: Iterable[E], values: dict[UUID, dict[str, Any]], gone: set[UUID]) -> list[E]:
    return [type(entry).model_validate(values[entry.id]) for entry in entries if entry.id not in gone]


def _history_text(holder: _Holder) -> list[dict[str, Any]]:
    gone = cancelled_ids(holder)
    return [entry.model_dump(mode="json") | {"counts": entry.id not in gone} for entry in holder.history]


@dataclass(frozen=True)
class BillState:
    """A bill as it is now. Its lists hold only what counts, with the present values."""

    stored: Bill = field(repr=False)
    addressee: Addressee
    category: Category
    creditor: str
    tags: list[str]
    letters: list[Letter]
    charges: list[Charge]
    references: list[Reference]
    transfers: list[Transfer]
    waivers: list[RestWaived]
    third_party_payments: list[ThirdPartyPayment] = field(default_factory=list)
    whom_to_pay: Corrected | None = None  # David's last answer: `new` is a letter of the one he pays
    records_only: RecordsOnly | None = None
    rolled_into: RolledInto | None = None
    hold: OnHold | None = None

    @property
    def id(self) -> UUID:
        return self.stored.id

    @property
    def medical(self) -> bool:
        return self.category is Category.BILL_MEDICAL

    @property
    def currency(self) -> str:
        return (self.letters or self.stored.letters)[0].currency

    @property
    def principal(self) -> Charge | None:
        return next((charge for charge in self.charges if charge.type is ChargeType.PRINCIPAL), None)

    @property
    def invoice(self) -> Letter | None:
        return next((letter for letter in self.letters if letter.role is Role.INVOICE), None)

    @property
    def rolled_in(self) -> list[Charge]:
        return [charge for charge in self.charges if charge.type is ChargeType.ROLLED_IN]

    def letter(self, letter_id: UUID) -> Letter | None:
        return next((letter for letter in self.letters if letter.id == letter_id), None)

    def ever(self, *names: str) -> set[Any]:
        """Every value that these fields of the bill or its letters ever had.

        For finding a second copy only: what was corrected here may be read the old way again.
        """
        found: set[Any] = set()
        ids = {letter.id for letter in self.letters} | {self.id}
        for holder in (self.stored, *self.stored.letters):
            if holder.id in ids:
                found |= {getattr(holder, name) for name in names if hasattr(holder, name)}
        for change in self.stored.history:
            if isinstance(change, Corrected) and change.entry in ids and change.field in names:
                found |= {change.new}
        return found - {None}


@dataclass(frozen=True)
class ReclaimState:
    stored: Reclaim = field(repr=False)
    now: Reclaim
    counts: bool
    parts: list[ReclaimPart]  # empty if the reclaim itself was cancelled

    @property
    def id(self) -> UUID:
        return self.stored.id


@dataclass(frozen=True)
class RefundState:
    stored: Refund = field(repr=False)
    now: Refund
    counts: bool
    parts: list[RefundPart]

    @property
    def id(self) -> UUID:
        return self.stored.id


@dataclass(frozen=True)
class PaperState:
    stored: Paper = field(repr=False)
    now: Paper
    counts: bool  # False once it was moved to a bill

    @property
    def id(self) -> UUID:
        return self.stored.id


def moved_away(bill: Bill) -> set[UUID]:
    """Letters that are listed here, but count in another bill now or are a paper."""
    moves = {move.letter: move.direction for move in bill.history if isinstance(move, LetterMoved)}
    return {letter_id for letter_id, direction in moves.items() if direction == "out"}


def _replaced(bill: Bill, valid: list[Charge]) -> set[UUID]:
    """Every charge that a valid one replaces, also through one that no longer counts itself."""
    earlier = {charge.id: charge.replaces for charge in bill.charges}
    found: set[UUID] = set()
    for charge in valid:
        step = charge.replaces
        while step and step not in found:
            found.add(step)
            step = earlier[step]
    return found


def derive_bill(bill: Bill, without: UUID | None = None) -> BillState:
    """`without`: as if that letter had never belonged to it."""
    gone, values = cancelled_ids(bill), _corrected(bill)
    away = moved_away(bill) | {without}
    valid = _valid(bill.charges, values, gone)
    valid = [charge for charge in valid if charge.from_letter not in away]
    replaced = _replaced(bill, valid)
    transfers = _valid(bill.transfers, values, gone)
    paying = {transfer.id for transfer in transfers}
    used = {transfer.reference for transfer in transfers}
    own = values[bill.id]
    marks = [entry for entry in bill.history if entry.id not in gone]

    def last(*kinds: type) -> Any:
        return next((entry for entry in reversed(marks) if isinstance(entry, kinds)), None)

    held = last(OnHold, HoldReleased)
    return BillState(
        stored=bill,
        addressee=Addressee(own["addressee"]),
        category=Category(own["category"]),
        creditor=own["creditor"],
        tags=own["tags"],
        letters=_valid(bill.letters, values, away),
        charges=[charge for charge in valid if charge.id not in replaced],
        references=[r for r in bill.references if r.from_letter not in away or r.reference in used],
        transfers=transfers,
        whom_to_pay=next((e for e in reversed(bill.history) if isinstance(e, Corrected) and e.field == "whom_to_pay"), None),
        waivers=[
            e for e in bill.history if isinstance(e, RestWaived) and e.id not in gone and e.transfer in paying
        ],
        third_party_payments=_valid(bill.third_party_payments, values, gone),
        records_only=last(RecordsOnly),
        rolled_into=last(RolledInto),
        hold=held if isinstance(held, OnHold) else None,
    )


def _derive_shared(holder: Any) -> tuple[Any, bool, list[Any]]:
    gone, values = cancelled_ids(holder), _corrected(holder)
    parts = _valid(holder.parts, values, gone)
    shown = parts or (holder.parts[:1] if isinstance(holder, Reclaim) else [])  # a reclaim must have one
    now = type(holder).model_validate(values[holder.id] | {"parts": [part.model_dump() for part in shown]})
    counts = holder.id not in gone
    return now, counts, parts if counts else []


def derive_reclaim(reclaim: Reclaim) -> ReclaimState:
    return ReclaimState(reclaim, *_derive_shared(reclaim))


def derive_refund(refund: Refund) -> RefundState:
    return RefundState(refund, *_derive_shared(refund))


def derive_paper(paper: Paper) -> PaperState:
    now = Paper.model_validate(_corrected(paper)[paper.id])
    moves = [move.direction for move in paper.history if isinstance(move, LetterMoved)]
    return PaperState(paper, now, moves[-1:] != ["out"])


# --- Checks, called by the models themselves ---------------------------------------


def _check_history(holder: _Holder) -> None:
    ids = [entry.id for entry in (*holder.entries(), *holder.history)]
    if len(set(ids) | {holder.id}) != len(ids) + 1:
        raise ValueError("two entries have the same id")
    known: dict[UUID, Entry | _Holder] = {holder.id: holder} | {entry.id: entry for entry in holder.entries()}
    for entry in holder.history:
        named = {
            Cancelled: "entry",
            Corrected: "entry",
            LetterMoved: "letter",
            RestWaived: "transfer",
        }.get(type(entry))
        wanted = known.get(getattr(entry, named)) if named else holder
        if wanted is None:
            raise ValueError("a history entry names something that is not there")
        if isinstance(entry, Cancelled) and isinstance(wanted, (Corrected, LetterMoved, Letter, Bill, Paper)):
            raise ValueError("this kind of entry cannot be cancelled")
        if isinstance(entry, Corrected) and wanted in holder.history:
            raise ValueError("a history entry cannot be corrected")
        if isinstance(entry, (Cancelled, Corrected)) and isinstance(wanted, Reference):
            raise ValueError("a payment reference is never dropped or changed")
        if isinstance(entry, Corrected) and entry.field in ("id", "recorded_at", "folder", "filed_path", "from_bill"):
            raise ValueError(f"{entry.field} cannot be corrected")
        known[entry.id] = entry


def _check_bill(bill: Bill) -> None:
    listed = {letter.id for letter in bill.letters}
    charges = {charge.id: number for number, charge in enumerate(bill.charges)}
    for number, charge in enumerate(bill.charges):
        if charge.from_letter not in listed:
            raise ValueError("a charge names a letter that is not in this bill")
        if charge.replaces and charges.get(charge.replaces, number) >= number:
            raise ValueError("a charge can only replace an earlier one of the same bill")
    if any(transfer.receipt_letter not in listed | {None} for transfer in bill.transfers):
        raise ValueError("a transfer names a receipt that is not in this bill")
    if any(reference.from_letter not in listed for reference in bill.references):
        raise ValueError("a payment reference names a letter that is not in this bill")
    now = derive_bill(bill)
    if sum(letter.role is Role.INVOICE for letter in now.letters) > 1:
        raise ValueError("a bill has only one invoice")
    if sum(charge.type is ChargeType.PRINCIPAL for charge in now.charges) > 1:
        raise ValueError("a bill has only one principal")
    if len({charge.from_bill for charge in now.rolled_in}) != len(now.rolled_in):
        raise ValueError("a bill can be rolled into another one only once")
    if len({letter.currency for letter in now.letters}) > 1:
        raise ValueError("a bill has only one currency")
    collected = {reference.reference for reference in now.references}
    if any(letter.pay_to.reference not in collected | {None} for letter in now.letters):
        raise ValueError("a letter's payment reference is not in the bill's list")


def check(holder: _Holder) -> None:
    _check_history(holder)
    if isinstance(holder, Bill):
        _check_bill(holder)
    elif not holder.history:
        _check_parts(holder, getattr(holder, "parts", []))
    elif isinstance(holder, Paper):
        derive_paper(holder)
    else:
        now, _, parts = _derive_shared(holder)
        _check_parts(now, parts)


def _check_parts(holder: _Holder, parts: list[Any]) -> None:
    if holder.history or not parts:
        return
    if isinstance(holder, Refund) and sum(part.amount for part in parts) > holder.amount:
        raise ValueError("the parts add up to more than the refund")
    if len({part.bill for part in parts}) != len(parts):
        raise ValueError("a bill can have only one part")


def check_together(database: Database) -> None:
    """What only the whole database can show."""
    State(database).check()


# --- The database as it is now ------------------------------------------------------


@dataclass(frozen=True)
class State:
    stored: Database = field(default_factory=Database, repr=False)

    @cached_property
    def bills(self) -> list[BillState]:
        return [derive_bill(bill) for bill in self.stored.bills]

    @cached_property
    def reclaims(self) -> list[ReclaimState]:
        return [derive_reclaim(reclaim) for reclaim in self.stored.reclaims]

    @cached_property
    def refunds(self) -> list[RefundState]:
        return [derive_refund(refund) for refund in self.stored.refunds]

    @cached_property
    def papers(self) -> list[PaperState]:
        return [derive_paper(paper) for paper in self.stored.papers]

    @property
    def empty(self) -> bool:
        return not (self.stored.bills or self.stored.papers)

    def bill(self, bill_id: UUID) -> BillState | None:
        return next((bill for bill in self.bills if bill.id == bill_id), None)

    def paper(self, paper_id: UUID) -> PaperState | None:
        return next((paper for paper in self.papers if paper.id == paper_id and paper.counts), None)

    def holders(self) -> Iterator[_Holder]:
        yield from (*self.stored.bills, *self.stored.reclaims, *self.stored.refunds, *self.stored.papers)

    def next_moment(self) -> datetime:
        """Now, but later than anything recorded, even if the clock was set back."""
        latest = [
            entry.recorded_at
            for holder in self.holders()
            for entry in (*holder.entries(), *holder.history, *([] if isinstance(holder, Bill) else [holder]))
        ]
        return max([datetime.now().astimezone(), *(moment + timedelta(milliseconds=1) for moment in latest)])

    # PDFs: a letter and a paper are both one file, known by one id wherever it is listed.

    def owner(self, pdf_id: UUID) -> tuple[BillState, Letter] | tuple[PaperState, Paper] | None:
        """The bill in which this PDF counts, with the letter; or the paper."""
        for bill in self.bills:
            if letter := bill.letter(pdf_id):
                return bill, letter
        paper = self.paper(pdf_id)
        return (paper, paper.now) if paper else None

    def pdf_ids(self) -> list[UUID]:
        letters = (letter.id for bill in self.bills for letter in bill.letters)
        return [*letters, *(paper.id for paper in self.papers if paper.counts)]

    def checksums(self) -> Iterator[tuple[str, UUID]]:
        """Of every scan that was ever filed as one of these PDFs: a missing one can be replaced by a new scan."""
        counting = set(self.pdf_ids())
        for holder in (*self.stored.bills, *self.stored.papers):
            for pdf in holder.letters if isinstance(holder, Bill) else [holder]:
                if pdf.id in counting:
                    yield pdf.checksum, pdf.id
            for change in holder.history:
                if isinstance(change, Corrected) and change.field == "checksum" and change.entry in counting:
                    yield str(change.new), change.entry

    def find_checksum(self, checksum: str) -> UUID | None:
        return next((pdf_id for known, pdf_id in self.checksums() if known == checksum), None)

    def filed_path(self, pdf_id: UUID) -> str:
        holder, pdf = self.owner(pdf_id)
        if isinstance(holder, PaperState):
            return self._paper_path(holder.stored, pdf.addressee)
        return _in_folder(pdf, holder.stored, holder.category, holder.addressee)

    def _paper_path(self, paper: Paper, addressee: Addressee) -> str:
        """If the person was corrected, the name may be taken there; then part of the id makes it unique."""
        first = PurePosixPath(paper.filed_path)
        path = f"{first.parts[0]}/paper/{addressee.value}/{first.name}"
        if path == paper.filed_path:
            return path
        others = [other for other in self.stored.papers if PurePosixPath(other.filed_path).name == first.name]
        if any(other.id != paper.id and addressee in _ever(other, "addressee", Addressee) for other in others):
            return f"{first.parts[0]}/paper/{addressee.value}/{first.stem}_{str(paper.id)[:8]}{first.suffix}"
        return path

    def places(self, pdf_id: UUID) -> list[str]:
        """Everywhere this PDF belongs or ever belonged, the present place first."""
        found = [self.filed_path(pdf_id)] if self.owner(pdf_id) else []
        for bill in self.stored.bills:
            for letter in bill.letters:
                if letter.id == pdf_id:
                    folders, people = _ever(bill, "category", Category), _ever(bill, "addressee", Addressee)
                    found += [letter.filed_path]
                    found += [_in_folder(letter, bill, c, who) for c, who in product(folders, people)]
        for paper in self.stored.papers:
            if paper.id == pdf_id:
                found += [paper.filed_path]
                found += [self._paper_path(paper, who) for who in _ever(paper, "addressee", Addressee)]
        return list(dict.fromkeys(found))

    def pdf_content(self, pdf_id: UUID) -> dict[str, Any]:
        """What the PDF carries: only what it says itself, and which bill it belongs to.

        Its values are the first reading; `corrections` turn them into the present ones, as here.
        """
        holder, pdf = self.owner(pdf_id)
        if isinstance(holder, PaperState):
            kind, entry = "paper", holder.stored.model_dump(mode="json", exclude={"history"})
            about = {"category": "paper", "addressee": pdf.addressee.value}
        else:
            kind = "letter"
            entry = next(e for e in holder.stored.letters if e.id == pdf_id).model_dump(mode="json")
            about = {"bill": str(holder.id), "category": holder.category.value, "addressee": holder.addressee.value}
        changes = [e for e in holder.stored.history if isinstance(e, Corrected) and e.entry == pdf_id]
        return about | {kind: entry, "corrections": [change.model_dump(mode="json") for change in changes]}

    def _check_marks(self) -> None:
        """Whoever breaks one of these rules is told which mark has to be undone first."""
        bills = {bill.id: bill for bill in self.bills}
        shared = {part.bill for one in (*self.reclaims, *self.refunds) for part in one.parts}
        for bill in self.bills:
            if bill.records_only and (bill.transfers or bill.rolled_into or bill.rolled_in or bill.id in shared):
                raise ValueError(
                    f"{_named(bill)} is for the records only, so it has no transfers, reclaims or refunds of David's, and is "
                    f"not rolled into another. If that is wrong, undo the mark first (undo_event {bill.records_only.id})"
                )
            if mark := bill.rolled_into:
                undo = f"To change that, undo it first (undo_event {mark.id})"
                target = bills.get(mark.bill)
                if target is None or not target.letters:
                    raise ValueError(f"{_named(bill)} was rolled into a bill that is not there. {undo}")
                if [charge.amount for charge in target.rolled_in if charge.from_bill == bill.id] != [mark.amount]:
                    raise ValueError(f"{_named(target)} must contain the {mark.amount} rolled in from {_named(bill)}. {undo}")
                if _open(bill) != mark.amount:
                    raise ValueError(
                        f"{_named(bill)} was rolled into {_named(target)} with {mark.amount}, but {_open(bill)} would be open "
                        f"there. {undo}"
                    )
                if (bill.addressee, bill.category, bill.currency) != (target.addressee, target.category, target.currency):
                    raise ValueError(f"{_named(bill)} and {_named(target)} need the same person, category and currency. {undo}")
            seen, step = {bill.id}, bill
            while step.rolled_into and step.rolled_into.bill in bills:
                step = bills[step.rolled_into.bill]
                if step.id in seen:
                    raise ValueError("bills cannot be rolled into each other in a circle")
                seen.add(step.id)
            for charge in bill.rolled_in:
                mark = bills[charge.from_bill].rolled_into if charge.from_bill in bills else None
                if mark is None or mark.bill != bill.id:
                    raise ValueError(f"{_named(bill)} contains the amount of a bill that was not rolled into it")

    def check(self) -> None:
        holders = list(self.holders())
        ids = [holder.id for holder in holders]
        ids += [entry.id for holder in holders for entry in holder.entries() if not isinstance(entry, Letter)]
        ids += [entry.id for holder in holders for entry in holder.history]
        letters = {letter.id for bill in self.stored.bills for letter in bill.letters}
        papers = {paper.id for paper in self.stored.papers}
        if len(set(ids)) != len(ids) or letters & (set(ids) - papers):
            raise ValueError("two entries have the same id")
        counting = self.pdf_ids()
        if len(set(counting)) != len(counting):
            raise ValueError("a PDF counts in more than one place")
        if set(counting) != letters | papers:
            raise ValueError("a PDF counts nowhere")
        if len({bill.folder for bill in self.stored.bills}) != len(self.stored.bills):
            raise ValueError("two bills have the same folder")
        places = [self.filed_path(pdf_id) for pdf_id in counting]
        if len(set(places)) != len(places):
            raise ValueError("two PDFs have the same place in the archive")
        medical = {bill.id: bill.medical for bill in self.bills}
        reclaims = {reclaim.id for reclaim in self.reclaims}
        for shared in (*self.reclaims, *self.refunds):
            if any(part.bill not in medical for part in (*shared.stored.parts, *shared.parts)):
                raise ValueError("a part names a bill that is not there")
            if any(not medical[part.bill] for part in shared.parts):
                raise ValueError("only a medical bill can be reclaimed")
        self._check_marks()
        for refund in self.refunds:
            if any(part.reclaim not in reclaims | {None} for part in (*refund.stored.parts, *refund.parts)):
                raise ValueError("a refund names a reclaim that is not there")
            if refund.now.paper not in papers | {None}:
                raise ValueError("a refund names a paper that is not there")


def _open(bill: BillState) -> Decimal:
    """What `status.account` calls open, before anything was rolled on."""
    paid = [*bill.transfers, *bill.waivers, *bill.third_party_payments]
    return sum((charge.amount for charge in bill.charges), Decimal(0)) - sum((e.amount for e in paid), Decimal(0))


def _named(bill: BillState) -> str:
    return f"the bill {bill.id} ({bill.creditor})"


def _ever(holder: _Holder, name: str, kind: Any) -> list[Any]:
    changes = [e for e in holder.history if isinstance(e, Corrected) and e.entry == holder.id and e.field == name]
    return list(dict.fromkeys([getattr(holder, name), *(kind(change.new) for change in changes)]))


def _in_folder(letter: Letter, bill: Bill, category: Category, addressee: Addressee) -> str:
    """Where the PDF belongs. Computed, so that a stored path never has to change."""
    first = PurePosixPath(letter.filed_path)
    return f"{first.parts[0]}/{category.value}/{addressee.value}/{bill.folder}/{first.name}"


def as_dict(bill: BillState) -> dict[str, Any]:
    """For answers to David: what is valid now, and the history if there is one."""
    content = {"id": str(bill.id), "addressee": bill.addressee.value, "category": bill.category.value}
    content |= {"creditor": bill.creditor, "tags": bill.tags}
    for name in ("charges", "references", "transfers", "third_party_payments"):
        content[name] = [entry.model_dump(mode="json") for entry in getattr(bill, name)]
    return content | ({"history": _history_text(bill.stored)} if bill.stored.history else {})


history = _history_text
