"""Which bill does a new letter belong to?

Only one situation is certain enough to link automatically: a later letter for the same person that
names the number, or else the payment reference, of exactly one bill and the same creditor (or comes from
a sender who already wrote about it). Anything else that could be about the same debt goes to David,
because a wrong or missed link means paying or reclaiming twice. The order of arrival makes no difference.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

from christel import status
from christel.current import BillState, PaperState, State
from christel.extraction import ExtractedFields
from christel.models import Letter, Role
from christel.naming import (
    normalize_identifier,
    same_vendor,
    several,
    similar_vendor,
    vendor_key,
)
from christel.status import LATER_DEMANDS

_LINKED_AUTOMATICALLY = LATER_DEMANDS | {Role.CORRECTION}


@dataclass(frozen=True)
class Match:
    bill_id: UUID | None = None
    question: str | None = None
    candidates: list[BillState] = field(default_factory=list)


def _numbers(values: Iterable[Any]) -> set[str]:
    """Each number by itself, also if one field names several."""
    split = (part for value in values if value for part in (value, *several(str(value))))
    return {normalize_identifier(value) for value in split} - {""}


def _amounts(bill: BillState) -> set[Decimal]:
    """The bill's own amount and every demand, also as they were read before a correction."""
    raw = {Decimal(str(amount)) for amount in bill.ever("amount_demanded")}
    return raw | ({bill.principal.amount} if bill.principal else set())


def _certain(fields: ExtractedFields, bills: list[BillState]) -> list[BillState]:
    """The bills that this letter names beyond doubt. More than one is doubt again."""
    named = _numbers([fields.refers_to, fields.number])
    creditor, issuer = vendor_key(fields.original_creditor or ""), vendor_key(fields.issuer or "")

    def same_side(bill: BillState, letters: list[Letter]) -> bool:
        return fields.addressee is bill.addressee and (
            bool(letters) and creditor == vendor_key(bill.creditor)
            or any(issuer == vendor_key(letter.issuer) for letter in letters)
        )

    by_number = [b for b in bills if same_side(b, [letter for letter in b.letters if named & status.numbers(letter)])]
    reference = _numbers([fields.reference])
    by_reference = [
        bill
        for bill in bills
        if same_side(bill, [e for e in bill.letters if reference & _numbers([e.pay_to.reference, e.number])])
        or (reference & status.references(bill) and creditor == vendor_key(bill.creditor) and same_side(bill, bill.letters))
    ]
    if by_number and by_reference and not set(_ids(by_number)) & set(_ids(by_reference)):
        return by_number + by_reference  # its number says one bill, its payment reference another
    return by_number or by_reference


def _ids(bills: list[BillState]) -> list[UUID]:
    return [bill.id for bill in bills]


def brief(bill: BillState) -> str:
    number = status.invoice_number(bill)
    amount = status.money(status.cost(bill), bill.currency)
    issued = min((letter.issued for letter in bill.letters), default="no letters")
    return f"{bill.creditor}, {f'number {number}' if number else 'no number'}, {amount}, {issued}"


def second_copies(fields: ExtractedFields, state: State) -> list[tuple[BillState | PaperState, Any]]:
    """What is filed with the same type, sender, date and amount (or title), unless it is about another number."""
    if fields.is_paper:
        return [
            (paper, paper.now)
            for paper in state.papers
            if paper.counts and fields.issued and paper.now.date == fields.issued
            and same_vendor(fields.issuer or "", paper.now.issuer or "")
            and normalize_identifier(fields.title) == normalize_identifier(paper.now.title)
        ]  # fmt: skip
    asked = None if fields.amount_demanded is None else abs(fields.amount_demanded)
    named = _numbers([fields.refers_to, fields.number])
    return [
        (bill, letter)
        for bill in state.bills
        for letter in bill.letters
        if (letter.role, letter.issued, letter.amount_demanded, letter.currency)
        == (fields.role, fields.issued, asked, fields.currency)
        and same_vendor(fields.issuer or "", letter.issuer)
        and (not named or not status.numbers(letter) or named & status.numbers(letter))
    ]


def combined(fields: ExtractedFields, state: State) -> list[tuple[str, BillState | None]]:
    """The invoices that one letter names, each with its bill if it is filed; empty if it is about only one."""
    listed = [number for number in several(fields.refers_to) if number]
    if len(listed) < 2:
        return []
    found = []
    for number in listed:
        bills = [
            bill
            for bill in state.bills
            if bill.addressee is fields.addressee
            and normalize_identifier(status.invoice_number(bill)) == normalize_identifier(number)
            and any(similar_vendor(bill.creditor, name) for name in (fields.issuer, fields.original_creditor) if name)
        ]
        found.append((number, bills[0] if len(bills) == 1 else None))
    return found


def match(fields: ExtractedFields, state: State) -> Match:
    named, reference = _numbers([fields.refers_to, fields.number]), _numbers([fields.reference])
    first_letter = fields.role in (Role.INVOICE, Role.RECEIPT)
    names = [name for name in (fields.original_creditor, fields.issuer) if name]
    amounts = {fields.amount_demanded, fields.principal} - {None}

    possible: list[BillState] = []
    misread: list[BillState] = []
    orphans: list[BillState] = []
    for bill in state.bills:
        if not bill.letters:
            continue
        known = _numbers(bill.ever("number", "refers_to"))
        same_number = bool(named & known)
        numbers_differ = bool(named and known) and not same_number
        same_reference = bool(reference & (status.references(bill) | known)) or bool(named & status.references(bill))
        if first_letter and not numbers_differ:  # else it is a customer number, the same on every invoice
            same_number = same_number or same_reference
        alike = any(similar_vendor(name, other) for name in names for other in bill.ever("creditor", "issuer"))
        same_amount = fields.currency == bill.currency and bool(amounts & _amounts(bill))
        if not first_letter:
            if same_number or same_reference or alike or same_amount:
                possible.append(bill)
            continue
        same_day = alike and same_amount and any(letter.issued == fields.issued for letter in bill.letters)
        roles = {letter.role for letter in bill.letters}
        # The invoice of a filed reminder arrives with another date or amount, or without a number.
        awaited = bill.invoice is None and bool(roles & LATER_DEMANDS)
        if awaited and not numbers_differ and fields.issued <= min(letter.issued for letter in bill.letters):
            related = same_number or alike or same_amount
        elif awaited:
            related = same_number or (alike and same_amount)
        else:
            pair = (fields.role is Role.RECEIPT) is not (roles == {Role.RECEIPT})
            same_treatment = alike and same_amount and (pair or not numbers_differ)
            unpaid = status.account(bill).open > 0
            part = fields.role is Role.RECEIPT and alike and not numbers_differ and unpaid
            related = same_number or same_treatment or part or same_day
        if related:
            possible.append(bill)
            if awaited:
                orphans.append(bill)
            if same_day and numbers_differ:
                misread.append(bill)

    if not possible:
        return Match()
    if first_letter:
        return Match(question=_why_unsure(fields, possible, misread, orphans), candidates=possible)
    certain = _certain(fields, possible)
    if len(certain) == 1 and fields.role in _LINKED_AUTOMATICALLY:
        return Match(bill_id=certain[0].id, candidates=certain)
    number = fields.refers_to or fields.number
    return Match(
        question=(
            f"It is a {fields.role.value.replace('_', ' ')}{f' for number {number}' if number else ''}, but which bill it "
            "belongs to is not certain. It may be one of the candidates (bill_id); if not, that bill's invoice is "
            "missing, and new_bill files it as a debt of its own."
        ),
        candidates=certain or possible,
    )


def _why_unsure(
    fields: ExtractedFields, possible: list[BillState], misread: list[BillState], orphans: list[BillState]
) -> str:
    if misread:
        return (
            f"It has the number {fields.number}, but the same creditor, amount and issue date as a filed letter "
            f"({brief(misread[0])}). Two bills (new_bill), or one whose number was misread (duplicate_of)?"
        )
    if orphans:
        return (
            f"A bill is filed without its invoice ({brief(orphans[0])}). Does this {fields.role.value} belong to it "
            "(bill_id), or to another bill (new_bill)?"
        )
    return (
        "It may be a second copy of a filed letter (duplicate_of), or belong to a bill already filed (bill_id): "
        f"{brief(possible[0])}{', and others' if len(possible) > 1 else ''}. If neither, new_bill."
    )


