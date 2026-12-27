"""All sums: what a bill costs, what is paid, open, reclaimed and refunded. None of it is stored."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from christel import bank
from christel.current import BillState, PaperState, State, cancelled_ids
from christel.models import (
    DEMANDING_ROLES,
    ChargeType,
    DeadlineDone,
    Letter,
    PayTo,
    RefundPart,
    Role,
    RolledInto,
)
from christel.naming import (
    normalize_identifier,
    same_vendor,
    several,
    vendor_key,
)

BODIES = ("health_insurance", "state_care_provider")
LATER_DEMANDS = {Role.REMINDER, Role.FINAL_REMINDER, Role.COLLECTION, Role.COURT_ORDER}
COURT_PERIOD = timedelta(weeks=2)
ZERO = Decimal("0.00")
PAYMENTS_UNKNOWN = "payments unknown"  # a tag set by `recovery`, until David removes it


def money(amount: Decimal, currency: str) -> str:
    return f"{amount} {currency}"


def total(amounts: Iterable[Decimal]) -> Decimal:
    return sum(amounts, ZERO)


# --- One bill -------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    owed: Decimal
    paid: Decimal  # by David
    waived: Decimal
    by_others: Decimal = ZERO  # paid directly by someone else
    rolled_on: Decimal = ZERO  # demanded with another bill now

    @property
    def open(self) -> Decimal:
        return self.owed - self.paid - self.by_others - self.waived - self.rolled_on


def cost(bill: BillState) -> Decimal:
    """What the bill comes to, whoever pays it."""
    return total(charge.amount for charge in bill.charges)


def account(bill: BillState) -> Account:
    if bill.records_only:
        return Account(ZERO, ZERO, ZERO)
    return Account(
        owed=cost(bill),
        paid=total(transfer.amount for transfer in bill.transfers),
        waived=total(waiver.amount for waiver in bill.waivers),
        by_others=total(payment.amount for payment in bill.third_party_payments),
        rolled_on=bill.rolled_into.amount if bill.rolled_into else ZERO,
    )


def demands(bill: BillState) -> list[Letter]:
    """The letters that ask for money, the newest last."""
    asking = [letter for letter in bill.letters if letter.role in DEMANDING_ROLES]
    return sorted(asking, key=lambda e: (e.issued, DEMANDING_ROLES.index(e.role), e.ingested_at.timestamp()))


def credited(bill: BillState, until: date) -> list[Decimal]:
    """What a letter of that day may already have deducted: nothing, or the payments up to some point."""
    levels = [ZERO]
    for payment in sorted([*bill.transfers, *bill.third_party_payments], key=lambda p: p.date):
        waived = total(w.amount for w in bill.waivers if w.transfer == payment.id)
        if payment.date <= until:
            levels.append(levels[-1] + payment.amount + waived)
    return levels


def control(bill: BillState) -> tuple[Letter, bool] | None:
    """The newest demand, and whether its figure is explained by the charges and the transfers."""
    asking = demands(bill)
    if not asking or bill.records_only or bill.rolled_into:
        return None
    newest = asking[-1]
    owed = account(bill).owed
    return newest, any(newest.amount_demanded == owed - level for level in credited(bill, newest.issued))


def settled_on(bill: BillState) -> date | None:
    if not bill.charges or account(bill).open > 0 or bill.rolled_into:
        return None
    return max((payment.date for payment in (*bill.transfers, *bill.third_party_payments)), default=None)


def debited(bill: BillState) -> bool:
    """Whether the creditor collects it himself, going by the newest letter that says anything about it."""
    said = [letter.payment_method for letter in demands(bill) if letter.payment_method]
    return said[-1:] == ["direct_debit"]


def invoice_number(bill: BillState) -> str | None:
    if bill.invoice:
        return bill.invoice.number
    combined = next((letter for letter in demands(bill) if len(several(letter.refers_to)) > 1), None)
    if combined and combined.number:  # the numbers it refers to belong to other bills
        return combined.number
    named = [letter.refers_to for letter in demands(bill) if letter.refers_to]
    named += [e.number for e in bill.letters if e.role in (Role.RECEIPT, Role.CORRECTION) and e.number]
    return named[0] if named else None


# --- Whom to pay -------------------------------------------------------------------


def _payee(letter: Letter) -> str | None:
    """None if a court order does not print it: the court itself is never the one to pay."""
    if letter.role is not Role.COURT_ORDER:
        return letter.pay_to.payee or letter.issuer
    printed = letter.pay_to.payee
    return printed if printed and not same_vendor(printed, letter.issuer) else None


def _no_payee(bill: BillState) -> dict[str, str]:
    return {"payee_note": "payee not printed", "claimant": bill.creditor}


def _account_of(letter: Letter, bill: BillState) -> dict[str, Any]:
    payee = _payee(letter)
    return {
        "letter_id": str(letter.id),
        "letter": f"{letter.role.value} of {letter.issued} from {letter.issuer}",
        "payee": payee,
        "iban": bank.grouped(letter.pay_to.iban) if letter.pay_to.iban else None,
    } | ({} if payee else _no_payee(bill))


def rivals(bill: BillState) -> list[Letter]:
    """The newest letter of each side, if the original creditor wrote again after a collection company or court.

    Empty once David has said whom he pays, until the other side writes again.
    """
    asking = demands(bill)
    claimed = [letter for letter in asking if letter.role in (Role.COLLECTION, Role.COURT_ORDER)]
    if not claimed or debited(bill):
        return []
    later = asking[asking.index(claimed[0]) + 1 :]
    again = [e for e in later if e not in claimed and not any(same_vendor(e.issuer, other.issuer) for other in claimed)]
    if not again:
        return []
    if answer := bill.whom_to_pay:
        chosen = next((letter for letter in asking if str(letter.id) == answer.new), None)
        other_side = again if chosen in claimed else claimed
        if chosen and all(letter.recorded_at <= answer.recorded_at for letter in other_side):
            return []
    return [again[-1], claimed[-1]]


def whom_to_pay(bill: BillState) -> list[dict[str, Any]]:
    """Both sides with their bank details, for every list, until David has answered."""
    return [_choice(letter, bill) for letter in rivals(bill)] if account(bill).open > 0 else []


def bank_details(bill: BillState, on: date | None = None) -> tuple[Letter, PayTo] | None:
    """From the newest demand, or from the newest one David can have had on that day.

    What it does not print, an earlier letter of the same sender supplies, but only for the same payee. If two sides
    demand the money, David's answer decides.
    """
    found = _bank(bill, on)
    return found and found[:2]


def iban_source(bill: BillState) -> Letter | None:
    """The earlier letter that the IBAN comes from, if the newest demand prints none."""
    found = _bank(bill)
    return found[2] if found else None


def _bank(bill: BillState, on: date | None = None) -> tuple[Letter, PayTo, Letter | None] | None:
    asking = demands(bill)
    chosen = next((e for e in asking if bill.whom_to_pay and str(e.id) == bill.whom_to_pay.new), None)
    if chosen:
        by_collector = chosen.role in (Role.COLLECTION, Role.COURT_ORDER)
        asking = [e for e in asking if (e.role in (Role.COLLECTION, Role.COURT_ORDER)) == by_collector]
    if on:
        asking = [letter for letter in asking if letter.issued <= on] or asking[:1]
    if not asking:
        return None
    newest = asking[-1]
    details, source = newest.pay_to, None
    if newest.role is Role.COURT_ORDER:
        details = details.model_copy(update={"payee": _payee(newest)})
    for letter in reversed(asking[:-1]):
        if vendor_key(letter.issuer) != vendor_key(newest.issuer):
            continue
        earlier = letter.pay_to
        if newest.pay_to.payee and not same_vendor(newest.pay_to.payee, earlier.payee or letter.issuer):
            continue  # somebody else's account
        update: dict[str, Any] = {}
        if details.iban is None and earlier.iban:
            update = {"iban": earlier.iban, "bic": earlier.bic, "payee": details.payee or earlier.payee}
            source = letter
        if details.reference is None and earlier.reference:
            update["reference"] = earlier.reference
        details = details.model_copy(update=update)
    return newest, details, source


def paid_to(bill: BillState, on: date) -> tuple[str | None, str | None]:
    """Payee, if known, and reference that a transfer of that day most likely carries."""
    found = bank_details(bill, on)
    if found is None:
        return bill.creditor, None
    letter, details = found
    return details.payee or _payee(letter), details.reference


def payees(bill: BillState) -> list[str | None]:
    """Everyone whom its letters name as the one to pay. None: a court order that names nobody."""
    found: list[str | None] = []
    for payee in map(_payee, demands(bill)):
        if not any(payee == known or (payee and known and same_vendor(payee, known)) for known in found):
            found.append(payee)
    return found


def earlier_references(bill: BillState) -> list[str]:
    """Every payment reference of the bill, except the one to pay with now."""
    found = bank_details(bill)
    current = found[1].reference if found else None
    return list(dict.fromkeys(r.reference for r in bill.references if r.reference != current))


def changed_payee(bill: BillState, state: State) -> list[dict[str, Any]]:
    """Earlier letters, of this bill or of the same sender's other bills, that name another account."""
    found = bank_details(bill)
    if found is None:
        return []
    newest, details = found
    payee = details.payee or _payee(newest)
    differing = [
        (letter, bill)
        for letter in demands(bill)[:-1]
        if (letter.pay_to.iban and details.iban and letter.pay_to.iban != details.iban)
        or (payee and _payee(letter) and not same_vendor(_payee(letter), payee))
    ]
    differing += [
        (letter, other)
        for other in state.bills
        if other.id != bill.id and details.iban
        for letter in demands(other)
        if letter.pay_to.iban and letter.pay_to.iban != details.iban and same_vendor(letter.issuer, newest.issuer)
    ]
    unique = {(letter.pay_to.iban, vendor_key(_payee(letter) or "")): (letter, of) for letter, of in differing}
    return [_account_of(letter, of) for letter, of in unique.values()]


# --- Reclaims and refunds -------------------------------------------------------------


def reclaim_amount(bill: BillState, body: str, state: State) -> Decimal | None:
    """What was asked back. An appeal repeats the first request, so the two are not added up."""
    asked = [p.amount for r in state.reclaims if r.now.to == body for p in r.parts if p.bill == bill.id]
    return max(asked, default=None)


@dataclass(frozen=True)
class Claim:
    """What can be asked back for a bill, and for those that were rolled into it."""

    parts: list[tuple[BillState, Decimal]]
    deducted: Decimal  # from the sum as a whole: a credit note for several bills at once
    left_out: list[BillState]  # reclaimed on their own before

    @property
    def amount(self) -> Decimal:
        return total(amount for _, amount in self.parts) + self.deducted


def claim(bill: BillState, body: str, state: State) -> Claim:
    """What the treatment cost, never fees: principal minus credits, and minus what this body has paid directly."""
    own = total(charge.amount for charge in bill.charges if charge.type in (ChargeType.PRINCIPAL, ChargeType.CREDIT))
    own -= total(payment.amount for payment in bill.third_party_payments if payment.paid_by == body)
    parts, left_out = [(bill, own)] if own > 0 else [], []
    deducted = min(own, ZERO) if bill.rolled_in else ZERO
    for charge in bill.rolled_in:
        earlier = state.bill(charge.from_bill)
        if reclaim_amount(earlier, body, state) is not None:
            left_out.append(earlier)
            continue
        inner = claim(earlier, body, state)
        parts, left_out, deducted = [*parts, *inner.parts], [*left_out, *inner.left_out], deducted + inner.deducted
    return Claim(parts, deducted, left_out)


def claimed_with(bill: BillState, body: str, state: State) -> BillState:
    """The bill that the insurer's answer belongs to: this one, unless it was claimed with the one it was rolled into."""
    while bill.rolled_into and reclaim_amount(bill, body, state) is None:
        bill = state.bill(bill.rolled_into.bill)
    return bill


def refund_parts(bill: BillState, body: str, state: State) -> list[RefundPart]:
    return [p for r in state.refunds if r.now.source == body for p in r.parts if p.bill == bill.id]


def rest(refund: Any) -> Decimal:
    """What is not assigned to a bill yet."""
    return refund.now.amount - total(part.amount for part in refund.parts) if refund.counts else ZERO


def unassigned(state: State) -> list[dict[str, Any]]:
    """Refunds that arrived, but whose split between the bills is not (completely) known."""
    return [
        {
            "refund_id": str(refund.id),
            "from": refund.now.source,
            "date": refund.now.date.isoformat(),
            "received": str(refund.now.amount),
            "not_yet_assigned": str(rest(refund)),
        }
        for refund in state.refunds
        if rest(refund) > 0
    ]


def reclaims(bill: BillState, state: State) -> list[dict[str, Any]]:
    """Per body: reclaimed, refunded and the difference. Empty for a bill that is not medical."""
    found = []
    for body in BODIES if bill.medical else ():
        asked = reclaim_amount(bill, body, state)
        parts = refund_parts(bill, body, state)
        if asked is None and not parts:
            continue
        refunded, refused = total(p.amount for p in parts), total(p.refused or ZERO for p in parts)
        said_no = bool(refused) or any(p.reason for p in parts)
        missing = max(ZERO, (asked or ZERO) - refunded)
        if missing == 0:
            state_now = "refunded"
        elif said_no:
            state_now = "partly_refused" if refunded else "refused"
        else:
            state_now = "partly_refunded" if refunded else "submitted"
        entry: dict[str, Any] = {
            "to": body,
            "status": state_now,
            "reclaimed": str(asked) if asked is not None else None,
            "refunded": str(refunded),
            "missing": str(missing),
        }
        if said_no:
            entry["refused"] = str(refused)
            entry["reasons"] = [part.reason for part in parts if part.reason]
        waiting = [item for item in unassigned(state) if item["from"] == body]
        if missing and waiting:
            entry["not_yet_assigned"] = waiting
            entry["note"] = "Part of this refund may be for this bill, so what is missing is not a refusal."
        costs = claim(bill, body, state).amount
        if asked is not None and asked != costs:
            entry["amount_changed"] = (
                f"{asked} was reclaimed, but by what is on file now it should be {costs}. The insurer does not know that: "
                "David must tell them himself."
            )
        if refunded > (asked or ZERO):
            entry["warning"] = f"More was refunded ({refunded}) than was reclaimed ({asked or ZERO})."
        found.append(entry)
    return found


def reclaim_status(bill: BillState, state: State) -> str | None:
    """None if it is not medical. The least finished one if two bodies were asked."""
    if not bill.medical or bill.records_only:
        return None
    if bill.rolled_into and not reclaims(bill, state):
        return None  # it is claimed with the other bill
    order = ("refused", "partly_refused", "submitted", "partly_refunded", "refunded")
    return min((entry["status"] for entry in reclaims(bill, state)), key=order.index, default="not_submitted")


# --- Deadlines to object ---------------------------------------------------------------


def deadlines(state: State, today: date) -> list[dict[str, Any]]:
    """Every last day to object that David has not dealt with, the nearest first."""
    holders: list[tuple[BillState | PaperState, Any]] = [(b, letter) for b in state.bills for letter in b.letters]
    holders += [(paper, paper.now) for paper in state.papers if paper.counts]
    found = []
    for holder, pdf in holders:
        by_court = isinstance(pdf, Letter) and pdf.role is Role.COURT_ORDER
        if pdf.object_by is None and not by_court:
            continue
        gone = cancelled_ids(holder.stored)
        if any(isinstance(e, DeadlineDone) and e.letter == pdf.id and e.id not in gone for e in holder.stored.history):
            continue
        # The earliest day that can be meant, even if it is a weekend and the law allows more.
        two_weeks = (pdf.delivered or pdf.issued) + COURT_PERIOD if by_court else None
        last_day = min(day for day in (pdf.object_by, two_weeks) if day)
        is_bill = isinstance(holder, BillState)
        entry = {
            "id": str(pdf.id),
            "what": f"{pdf.role.value} from {pdf.issuer}" if is_bill else pdf.title,
            "addressee": (holder.addressee if is_bill else pdf.addressee).value,
            "object_by": last_day.isoformat(),
            "days_left": (last_day - today).days,
        }
        if is_bill:
            entry["bill_id"] = str(holder.id)
        if by_court and pdf.delivered is None:
            entry["warning"] = (
                f"Counted from the letter's own date, {pdf.issued}, which is the earliest possible day. The two weeks "
                "run from delivery: ask David for the date on the envelope and record it with correct_record "
                "(delivered)."
            )
        found.append(entry)
    return sorted(found, key=lambda entry: entry["object_by"])


# --- The list David pays from -------------------------------------------------------------


def outstanding_item(bill: BillState, state: State) -> dict[str, Any] | None:
    """One bill with everything needed to pay it; None if nothing is open."""
    sums = account(bill)
    if sums.open == 0:
        return None
    currency = bill.currency
    item: dict[str, Any] = {
        "bill_id": str(bill.id),
        "addressee": bill.addressee.value,
        "creditor": bill.creditor,
        "category": bill.category.value,
        "invoice_number": invoice_number(bill),
        "currency": currency,
        "open": str(sums.open),
        "owed": str(sums.owed),
        "charges": [{"type": charge.type.value, "amount": str(charge.amount)} for charge in bill.charges],
        "paid": str(sums.paid),
        "transfers": [{"date": t.date.isoformat(), "amount": str(t.amount)} for t in bill.transfers],
    }
    if sums.waived:
        item["waived"] = str(sums.waived)
    if bill.third_party_payments:
        item["paid_directly_by_others"] = direct_payments(bill)
    warnings: list[str] = []
    if sums.open < 0:
        warnings.append(
            f"{money(-sums.open, currency)} more than owed was paid or credited. David has to get it back from the "
            "creditor; once it has arrived, record it with mark_paid and a negative amount."
        )
        return item | {"warnings": warnings}
    item["pay"], missing = _pay(bill, sums.open)
    if both := whom_to_pay(bill):
        item["whom_to_pay"] = both
    if "IBAN" in missing:
        warnings.append("IBAN missing: the newest letter prints none, and no earlier one names an IBAN of the same payee.")
    warnings += about_the_payee(bill)
    if doubled := combines(bill, state):
        warnings.append(doubled)
    item["invoice_due"] = bill.invoice.due.isoformat() if bill.invoice and bill.invoice.due else None
    if earlier := earlier_references(bill):
        item["earlier_references"] = earlier
    terms = [letter.discount_terms for letter in demands(bill) if letter.discount_terms]
    if terms:
        item["discount_terms"] = terms
    others = changed_payee(bill, state)
    if others and not debited(bill):
        item["other_accounts"] = others
        warnings.append(CHANGED_PAYEE)
    warnings += notes(bill, sums)
    return item | {"missing": missing, "warnings": warnings}


def about_the_payee(bill: BillState) -> list[str]:
    """What the newest demand leaves open about whom to pay, and where."""
    found = bank_details(bill)
    if found is None or rivals(bill) or debited(bill):
        return []
    warnings = []
    if not (found[1].payee or _payee(found[0])):
        warnings.append(
            f"PAYEE NOT PRINTED: the court order does not say whom to pay, and it is never the court. The claimant is "
            f"{bill.creditor}. Ask David whom to pay, and record his answer with correct_record (payee, and the IBAN)."
        )
    if source := iban_source(bill):
        warnings.append(f"The newest letter prints no IBAN. The one shown is {_from_earlier(source)}; the payee is unchanged.")
    return warnings


def _from_earlier(letter: Letter) -> str:
    return f"from the {letter.role.value.replace('_', ' ')} of {letter.issued}"


def direct_payments(bill: BillState) -> list[dict[str, str]]:
    return [{"date": p.date.isoformat(), "paid_by": p.paid_by, "amount": str(p.amount)} for p in bill.third_party_payments]


def combines(bill: BillState, state: State) -> str | None:
    """A letter of this bill names other bills that are still open by themselves."""
    named = {normalize_identifier(n) for e in demands(bill) if len(several(e.refers_to)) > 1 for n in several(e.refers_to)}
    others = [
        other
        for other in state.bills
        if other.id != bill.id and other.letters and normalize_identifier(invoice_number(other)) in named
        if not other.rolled_into and other.addressee is bill.addressee and account(other).open > 0
    ]
    if not others or bill.rolled_into or bill.records_only:
        return None
    listed = "; ".join(
        f"{invoice_number(other)} ({money(account(other).open, other.currency)} open, bill {other.id})" for other in others
    )
    return (
        f"OWED TWICE? A letter of this bill also names {listed}. The same money may be listed twice. Ask David; if the "
        "letter combines them, use roll_into."
    )


CHANGED_PAYEE = (
    "CHANGED PAYEE: earlier letters name another payee or IBAN, see other_accounts. This can be fraud. Show David "
    "both, and ask him to check with the original creditor before he pays, using a phone number that is not from "
    "this letter."
)


def _choice(letter: Letter, bill: BillState) -> dict[str, Any]:
    return _account_of(letter, bill) | {"bic": letter.pay_to.bic, "reference": letter.pay_to.reference}


def _pay(bill: BillState, amount: Decimal) -> tuple[dict[str, Any], list[str]]:
    found = bank_details(bill)
    if found is None:
        return {"amount": str(amount)}, ["the invoice"]
    newest, details = found
    dues = [letter.due for letter in demands(bill) if letter.due]
    pay = {
        "payee": details.payee or _payee(newest),
        "iban": bank.grouped(details.iban) if details.iban else None,
        "bic": details.bic,
        "reference": details.reference,
        "amount": str(amount),
        "deadline": dues[-1].isoformat() if dues else None,  # of the newest letter that sets one
    }
    if rivals(bill):  # nothing here that could be paid by mistake
        return pay | dict.fromkeys(("payee", "iban", "bic", "reference")), ["whom to pay"]
    if source := iban_source(bill):
        pay["iban_from"] = _from_earlier(source).removeprefix("from ")
    if pay["payee"] is None:
        pay |= _no_payee(bill)
    names = (("payee", "payee"), ("iban", "IBAN"), ("reference", "reference"))
    missing = [] if debited(bill) else [name for key, name in names if not pay[key]]
    if not details.reference and invoice_number(bill):
        pay["instead_of_a_reference"] = f"none is printed; the invoice number is {invoice_number(bill)}"
    if not dues:
        missing.append("deadline")
    if bill.invoice is None:
        missing.append("the invoice")
    if not invoice_number(bill):
        missing.append("invoice number")
    return pay, missing


def notes(bill: BillState, sums: Account) -> list[str]:
    found, currency = [], bill.currency
    if mark := bill.records_only:
        said = f" ({mark.note})" if mark.note else ""
        return [f"FOR THE RECORDS ONLY: {mark.paid_by} paid it{said}. David owes nothing, and it cannot be claimed."]
    if mark := bill.rolled_into:
        return [f"ROLLED INTO the bill {mark.bill}: {money(mark.amount, currency)} is demanded there. It was not paid here."]
    if bill.hold and sums.open > 0:
        found.append(f"DON'T PAY YET, on hold since {bill.hold.date}: {bill.hold.note}")
    if PAYMENTS_UNKNOWN in bill.tags:
        found.append(
            "PAYMENTS UNKNOWN: this bill was restored from its PDFs after the database was lost, so it may be paid "
            "already, and reclaimed and refunded too. David has to look for its payment references in his bank's history "
            "and for the insurer's letters, and record what he finds. Once he says that this bill is complete, remove the "
            f"tag '{PAYMENTS_UNKNOWN}' with correct_record."
        )
    if sums.open > 0 and (both := rivals(bill)):
        sides = " or ".join(
            f"{_payee(letter) or f'payee not printed, claimant {bill.creditor}'} ({letter.role.value.replace('_', ' ')} of {letter.issued}, id {letter.id})" for letter in both
        )
        found.append(
            f"WHOM TO PAY? {both[0].issuer} wrote again although {both[1].issuer} has taken over: {sides}. Ask David, who should "
            "ask the original creditor by phone; don't let him pay before. Record his answer with correct_record on the "
            "bill: whom_to_pay, with the id of the letter from the one he pays."
        )
    if bill.invoice is None:
        kinds = " and ".join(sorted({letter.role.value.replace("_", " ") for letter in bill.letters}))
        found.append(f"The invoice is missing: only {kinds or 'no letter at all'} is filed.")
    if not invoice_number(bill):
        found.append("This bill has no invoice number.")
    checked = control(bill)
    if checked:
        newest, explained = checked
        asked = newest.amount_demanded
        said = f"The newest letter ({newest.role.value} of {newest.issued}) demands {money(asked, currency)}"
        paid = f", {money(sums.paid, currency)} of {money(sums.owed, currency)} is already paid" if sums.paid else ""
        if not explained:
            found.append(
                f"{said}, but {money(sums.open, currency)} is open{paid}. The difference is not explained: ask David."
            )
        elif asked != sums.open:
            found.append(f"{said}; {money(sums.open, currency)} is open{paid}. They may have crossed in the post.")
    if debited(bill) and any(letter.role in LATER_DEMANDS for letter in bill.letters):
        found.append("It is collected by direct debit, but a reminder came: the debit may have failed. Ask David.")
    return found


def on_hold(bill: BillState, today: date) -> dict[str, Any]:
    hold = bill.hold
    entry: dict[str, Any] = {"note": hold.note, "since": hold.date.isoformat()}
    if hold.until:
        entry["until"] = hold.until.isoformat()
        if hold.until < today:
            entry["reminder"] = f"{hold.until} has passed. Ask David whether he wants to pay now (release_hold) or go on waiting."
    return entry


def outstanding(bills: list[BillState], state: State, today: date) -> dict[str, Any]:
    transfer, debit, credit, unknown, waiting = [], [], [], [], []
    held: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    sums: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    for bill in bills:
        item = outstanding_item(bill, state)
        if item is None:
            continue
        amount = account(bill).open
        if bill.hold:
            item["on_hold"] = on_hold(bill, today)
        if amount < 0:
            credit.append(item)
        elif PAYMENTS_UNKNOWN in bill.tags:
            unknown.append(item)
        elif debited(bill):
            debit.append(item)
        else:
            (waiting if bill.hold else transfer).append(item)
            sums[bill.addressee.value][bill.currency] += amount
            if bill.hold:
                held[bill.addressee.value][bill.currency] += amount
    for items in (transfer, debit, unknown, waiting):
        items.sort(key=lambda item: item["pay"].get("deadline") or "9999")
    report: dict[str, Any] = {
        "to_transfer": transfer,
        "totals_to_transfer": {who: {cur: str(value) for cur, value in by.items()} for who, by in sums.items()},
    }
    if waiting:
        report["on_hold_do_not_pay_yet"] = waiting
        report["of_which_on_hold"] = {who: {cur: str(value) for cur, value in by.items()} for who, by in held.items()}
    if debit:
        report["will_be_debited_do_not_transfer"] = debit
    if unknown:
        report["payments_unknown_do_not_transfer_yet"] = unknown
    if credit:
        report["paid_too_much"] = credit
    return report


# --- Finding a bill ---------------------------------------------------------------------


def numbers(letter: Letter) -> set[str]:
    return {normalize_identifier(number) for number in (letter.number, letter.refers_to, *several(letter.refers_to))} - {""}


def references(bill: BillState) -> set[str]:
    return {normalize_identifier(entry.reference) for entry in bill.references} - {""}


def ever_together(bill: BillState, state: State) -> list[BillState]:
    """This bill and all that ever shared a letter with it, or were rolled into each other, even if that was undone:
    the insurer may know it from one of them."""
    listed = {other.id: {letter.id for letter in other.stored.letters} for other in state.bills}
    into = {o.id: {e.bill for e in o.stored.history if isinstance(e, RolledInto)} for o in state.bills}
    from_ = {o.id: {other for other, targets in into.items() if o.id in targets} for o in state.bills}

    def reached(rolled: dict[Any, set[Any]]) -> set[Any]:
        found, waiting = set(), {bill.id}
        while waiting:
            found |= waiting
            letters = set().union(*(listed[known] for known in waiting))
            near = {other for other, theirs in listed.items() if theirs & letters}
            waiting = near.union(*(rolled[known] for known in waiting)) - found
        return found

    together = reached(into) | reached(from_)  # but not two bills that were only rolled into the same one
    return [other for other in state.bills if other.id in together]
