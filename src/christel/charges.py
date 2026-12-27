"""Turning what a letter demands into charges: only what is new is owed, never a repeated figure.

A later letter usually repeats the invoice and earlier fees in its total. Which of its fees are new
follows from the control sum: what was owed before, plus the new ones, minus transfers it may
already know about, must be exactly what it demands. If that has no answer, or more than one, David
decides. Letters may arrive in any order.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import combinations
from typing import Any
from uuid import UUID

from christel import status
from christel.current import BillState
from christel.extraction import ExtractedFields, Fee
from christel.models import Charge, ChargeType, Letter, Role
from christel.status import LATER_DEMANDS, ZERO, money

_MOST_FEES = 8


@dataclass(frozen=True)
class NewCharge:
    type: ChargeType
    amount: Decimal
    replaces: UUID | None = None
    from_letter: UUID | None = None  # None: the letter that is being filed


@dataclass(frozen=True)
class Found:
    charges: list[NewCharge] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    question: str | None = None


def _ask(question: str, suggestion: list[dict[str, str]] | None = None) -> Found:
    example = f", for example {suggestion}" if suggestion else ""
    return Found(
        question=f"{question} Answer with `charges`: the charges that this letter adds, each with type and "
        f"amount{example}, or [] if it adds none."
    )


def _fee(fee: Fee, replaces: UUID | None = None) -> NewCharge:
    return NewCharge(ChargeType(fee.type), fee.amount, replaces)


def _sum(fees: list[Fee]) -> Decimal:
    return status.total(fee.amount for fee in fees)


def _too_high(fees: list[Fee], principal: Decimal | None, currency: str) -> Found | None:
    for fee in fees:
        if fee.type == "late_fee" and principal and fee.amount >= principal:
            return _ask(
                f"The late fee of {money(fee.amount, currency)} is at least as high as the bill itself "
                f"({money(principal, currency)}). It is probably the bill's own amount, demanded again."
            )
    return None


def given(answer: list[dict[str, Any]], bill: BillState | None) -> Found:
    """The charges exactly as David named them."""
    known = bill.principal if bill else None
    return Found(
        [
            NewCharge(
                ChargeType(item["type"]),
                Decimal(item["amount"]),
                known.id if known and item["type"] == ChargeType.PRINCIPAL.value else None,
            )
            for item in answer
        ]
    )


def for_letter(fields: ExtractedFields, bill: BillState | None) -> Found:
    """What this letter adds to its bill, or to a new one."""
    if fields.role is Role.CREDIT_NOTE:
        return Found([NewCharge(ChargeType.CREDIT, -abs(fields.amount_demanded))])
    if bill is None or not bill.charges:
        return _first(fields)
    if bill.records_only:
        return Found()  # nothing is owed; if the mark is undone, the control sum tells what is missing
    if fields.role is Role.RECEIPT:
        return Found()  # it proves a transfer; see `ingest`
    if fields.role is Role.OTHER:
        if fields.amount_demanded is None:
            return Found()
        return _ask(f"It names an amount of {money(fields.amount_demanded, fields.currency)}, but it is unclear for what.")
    if fields.role in (Role.INVOICE, Role.CORRECTION) and bill.rolled_in:
        return _ask(
            f"Other bills were rolled into this one, so it is unclear what an {fields.role.value} over "
            f"{money(fields.amount_demanded, fields.currency)} changes. Does it belong to one of those bills instead?"
        )
    if fields.role is Role.INVOICE:
        return _late_invoice(fields, bill)
    if fields.role is Role.CORRECTION:
        return _correction(fields, bill)
    return _later_demand(fields, bill)


def _first(fields: ExtractedFields) -> Found:
    if fields.amount_demanded is None:
        return Found()
    if fields.principal < 0:
        return _ask(
            f"Its fees add up to more than the {money(fields.amount_demanded, fields.currency)} it demands, so part of the "
            "bill seems to be paid already, but nothing is recorded. What did the bill itself cost?"
        )
    if problem := _too_high(fields.fees, fields.principal, fields.currency):
        return problem
    charges = [NewCharge(ChargeType.PRINCIPAL, fields.principal)] if fields.principal > 0 else []
    return Found(charges + [_fee(fee) for fee in fields.fees])


def _source(charge: Charge, bill: BillState) -> Letter:
    return next(letter for letter in bill.letters if letter.id == charge.from_letter)


def _split(principal: Decimal, fees: list[Fee], old: Charge, source: Letter, currency: str) -> Found:
    """A letter that was filed first gave one figure. This one shows what it is made of; the sum stays."""
    charges = [NewCharge(ChargeType.PRINCIPAL, principal, old.id)] + [_fee(fee) for fee in fees]
    if rest := old.amount - principal - _sum(fees):
        kind = "collection_fee" if source.role in (Role.COLLECTION, Role.COURT_ORDER) else "late_fee"
        return _ask(
            f"The {source.role.value.replace('_', ' ')} of {source.issued}, filed first, stands for "
            f"{money(old.amount, currency)}, but this letter shows {money(old.amount - rest, currency)}. Is the difference "
            f"of {money(rest, currency)} a {kind.replace('_', ' ')}?",
            [{"type": c.type.value, "amount": str(c.amount)} for c in charges] + [{"type": kind, "amount": str(rest)}],
        )
    parts = " + ".join(str(charge.amount) for charge in charges)
    return Found(charges, [f"The {money(old.amount, currency)} known so far are now split into {parts}. The sum is the same."])


def _late_invoice(fields: ExtractedFields, bill: BillState) -> Found:
    old, amount, currency = bill.principal, fields.amount_demanded, fields.currency
    if fields.fees:
        return _ask(f"It is an invoice, but lists fees within its {money(amount, currency)}.")
    if old is None:
        return Found([NewCharge(ChargeType.PRINCIPAL, amount)])
    source = _source(old, bill)
    if source.role is Role.CORRECTION:
        return Found(notes=[f"The bill was already corrected to {money(old.amount, currency)} on {source.issued}."])
    if amount == old.amount:
        return Found()
    if source.role is Role.RECEIPT and amount > old.amount:
        return Found(
            [NewCharge(ChargeType.PRINCIPAL, amount, old.id)],
            [f"Only the receipt over {money(old.amount, currency)} was known so far; the invoice is over {amount}."],
        )
    if source.role in LATER_DEMANDS and amount < old.amount:
        return _split(amount, [], old, source, currency)
    return _ask(
        f"The invoice is over {money(amount, currency)}, but the {source.role.value} of {source.issued} already filed "
        f"stands for {money(old.amount, currency)}. What does the bill itself cost?",
        [{"type": "principal", "amount": str(amount)}],
    )


def _correction(fields: ExtractedFields, bill: BillState) -> Found:
    old, amount, currency = bill.principal, fields.amount_demanded, fields.currency
    if fields.fees:
        return _ask(f"It corrects the bill, but lists fees within its {money(amount, currency)}.")
    if old is None:
        return Found([NewCharge(ChargeType.PRINCIPAL, amount)])
    source = _source(old, bill)
    if source.role is Role.CORRECTION and source.issued > fields.issued:
        return Found(notes=[f"A later correction of {source.issued} over {money(old.amount, currency)} stays valid."])
    note = f"The bill itself now costs {money(amount, currency)} instead of {money(old.amount, currency)}."
    return Found([NewCharge(ChargeType.PRINCIPAL, amount, old.id)], [note])


# --- Reminders, collection letters, court orders ----------------------------------------


def _choices(fees: list[Fee]) -> Iterator[tuple[list[Fee], list[Fee]]]:
    """Every way of dividing the fees into new and repeated ones."""
    for count in range(len(fees) + 1):
        for new in combinations(range(len(fees)), count):
            yield [fees[i] for i in new], [fee for i, fee in enumerate(fees) if i not in new]


def _known_fees(bill: BillState) -> list[Charge]:
    known = (ChargeType.PRINCIPAL, ChargeType.CREDIT, ChargeType.ROLLED_IN)
    return [charge for charge in bill.charges if charge.type not in known]


def _base(bill: BillState) -> Decimal | None:
    """What the bill costs without fees: its own principal and the bills rolled into it; None if not known."""
    base = [charge.amount for charge in (bill.principal, *bill.rolled_in) if charge]
    return status.total(base) if base else None


def _sums(amounts: list[Decimal]) -> set[Decimal]:
    found = {ZERO}
    for amount in amounts:
        found |= {known + amount for known in found}
    return found


def _later_demand(fields: ExtractedFields, bill: BillState) -> Found:
    if len(fields.fees) > _MOST_FEES:
        return _ask(f"It lists {len(fields.fees)} separate fees.")
    if problem := _too_high(fields.fees, _base(bill) or fields.principal, fields.currency):
        return problem
    asking = [letter for letter in status.demands(bill) if letter.role in LATER_DEMANDS]
    if asking and fields.issued < asking[-1].issued:
        return _older(fields, bill, asking[-1])
    return _newest(fields, bill)


def _newest(fields: ExtractedFields, bill: BillState) -> Found:
    asked, currency = fields.amount_demanded, fields.currency
    sums, old = status.account(bill), bill.principal
    known = Counter(charge.amount for charge in _known_fees(bill))
    levels = status.credited(bill, fields.issued)
    extra = ZERO if _base(bill) else max(ZERO, fields.principal)  # so far only a fee or a credit was known

    fitting: dict[tuple[Decimal, ...], list[Fee]] = {}
    for new, repeated in _choices(fields.fees):
        if Counter(fee.amount for fee in repeated) - known:
            continue  # it lists a fee as if it were known, but no such fee is
        if any(asked == sums.owed + extra + _sum(new) - level for level in levels):
            fitting[tuple(sorted(fee.amount for fee in new))] = new
    if len(fitting) == 1:
        principal = [NewCharge(ChargeType.PRINCIPAL, extra)] if extra else []
        return Found(principal + [_fee(fee) for fee in next(iter(fitting.values()))])
    known_text = f"{money(sums.owed, currency)} is owed so far, of which {money(sums.open, currency)} is open"
    if len(fitting) > 1:
        listed = " and ".join(f"{fee.type} {fee.amount}" for fee in fields.fees)
        return _ask(f"It demands {money(asked, currency)} including {listed}; {known_text}. Are these fees new, or repeated?")

    if old and _source(old, bill).role in LATER_DEMANDS and asked in {sums.owed - level for level in levels}:
        spare = known.copy()
        unknown = [fee for fee in fields.fees if not _take(spare, fee.amount)]
        principal = old.amount - _sum(unknown)
        if unknown and principal > 0:  # the first letter had them inside its one figure
            return _split(principal, unknown, old, _source(old, bill), currency)
    open_then = sums.owed + extra - max(levels)
    if grown := _grown_interest(fields, bill, sums.owed + extra, levels):
        before, suggestion = grown
        return _ask(
            f"It demands {money(asked, currency)}; {known_text}. The interest was {before} so far and is "
            f"{before + Decimal(suggestion[0]['amount'])} now, so only the increase of {suggestion[0]['amount']} would be new. "
            "Is that right?",
            suggestion,
        )
    if not fields.fees and asked < open_then:
        return _ask(
            f"It demands only {money(asked, currency)}, although {known_text}, and the recorded transfers do not explain "
            "that. A lower demand does not lower the debt. Was a transfer not recorded, or does the creditor ask for less?"
        )
    more = asked - (sums.owed + extra if asked > sums.owed + extra else open_then) - _sum(fields.fees)
    suggestion = [{"type": fee.type, "amount": str(fee.amount)} for fee in fields.fees]
    if more > 0:
        suggestion.append({"type": "other", "amount": str(more)})
    return _ask(
        f"It demands {money(asked, currency)}, but {known_text}. The fees it lists "
        f"({', '.join(str(fee.amount) for fee in fields.fees) or 'none'}) do not explain the difference.",
        suggestion,
    )


def _grown_interest(
    fields: ExtractedFields, bill: BillState, owed: Decimal, levels: list[Decimal]
) -> tuple[Decimal, list[dict[str, str]]] | None:
    """The interest known so far, and the charges that are new if this letter gives its present total."""
    before = status.total(c.amount for c in bill.charges if c.type is ChargeType.INTEREST)
    now = [fee for fee in fields.fees if fee.type == "interest"]
    if not before or len(now) != 1 or now[0].amount <= before:
        return None
    increase = now[0].amount - before
    for new, _ in _choices([fee for fee in fields.fees if fee.type != "interest"]):
        if any(fields.amount_demanded == owed + increase + _sum(new) - level for level in levels):
            listed = [("interest", increase), *((fee.type, fee.amount) for fee in new)]
            return before, [{"type": kind, "amount": str(amount)} for kind, amount in listed]
    return None


def _take(spare: Counter[Decimal], amount: Decimal) -> bool:
    if spare[amount] <= 0:
        return False
    spare[amount] -= 1
    return True


def _older(fields: ExtractedFields, bill: BillState, newest: Letter) -> Found:
    """It was written before a letter that is already filed, which normally repeats what it demands."""
    currency, old, principal = fields.currency, bill.principal, fields.principal
    named, unknown, spare = [], [], _known_fees(bill)
    for fee in fields.fees:
        match = next((charge for charge in spare if charge.amount == fee.amount), None)
        if match is None:
            unknown.append(fee)
            continue
        spare.remove(match)
        if match.type is ChargeType.OTHER and fee.type != "other":  # now it is known what that was
            named.append(_fee(fee, match.id))

    unexplained = _unexplained(fields, bill, newest)
    if _base(bill) is None:
        if unknown:
            return unexplained
        found = Found([NewCharge(ChargeType.PRINCIPAL, principal)] if principal > 0 else [])
    elif old and _source(old, bill).role in LATER_DEMANDS and (unknown or principal < old.amount):
        if principal <= 0 or principal + _sum(unknown) > old.amount:
            return unexplained
        found = _split(principal, unknown, old, _source(old, bill), currency)
        if found.question:
            return found
    elif unknown:
        owed = status.account(bill).owed + _sum(unknown)
        if not any(newest.amount_demanded == owed - level for level in status.credited(bill, newest.issued)):
            return unexplained
        found = Found([_fee(fee) for fee in unknown])
    elif principal > _base(bill) and (
        not status.control(bill)[1]  # then the known fees are not complete, and a sum that fits may be a coincidence
        or principal - _base(bill) not in _sums([charge.amount for charge in spare])
    ):
        return unexplained
    else:
        found = Found()
    return Found(found.charges + named, found.notes)


def _unexplained(fields: ExtractedFields, bill: BillState, newest: Letter) -> Found:
    currency = fields.currency
    listed = ", ".join(f"{fee.type} {fee.amount}" for fee in fields.fees) or "no fees"
    return _ask(
        f"It demands {money(fields.amount_demanded, currency)} ({listed}), but the later {newest.role.value} of "
        f"{newest.issued} demands {money(newest.amount_demanded, currency)}, and "
        f"{money(status.account(bill).owed, currency)} is known to be owed. The figures do not fit together.",
        [{"type": fee.type, "amount": str(fee.amount)} for fee in fields.fees],
    )
