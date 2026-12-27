"""Recording transfers, reclaims and refunds. None of it changes a PDF.

Every call is all or nothing: the whole batch is checked first, then written once.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal, TypeVar
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    model_validator,
)

from christel import decisions, filing, outbox, status, store
from christel.current import BillState, RefundState, State
from christel.errors import (
    ChristelError,
    EmailError,
    MutationError,
    describe,
    explain,
)
from christel.extraction import plain_amount
from christel.models import (
    Body,
    Corrected,
    PartAdded,
    Reclaim,
    ReclaimPart,
    Refund,
    RefundPart,
    RestWaived,
    ThirdPartyPayment,
    Transfer,
)
from christel.naming import normalize_identifier, same_vendor
from christel.status import ZERO, money

Amount = Annotated[Decimal, BeforeValidator(plain_amount), Field(description="Plain decimal text such as 1234.56")]


M = TypeVar("M", bound=BaseModel)


class _Given(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class NewTransfer(_Given):
    """One payment for one bill: its amount, or everything_open."""

    bill: UUID = Field(description="bill_id from query_bills")
    amount: Amount | None = Field(None, description="What David transferred for this bill, such as 184.50")
    everything_open: StrictBool = Field(False, description="Only if David says that he paid all that is open")
    reference: str | None = Field(None, description="Only if David used another payment reference than the newest letter's")
    paid_to: str | None = Field(None, description="Only if David paid someone else than the newest letter names")
    waive_rest: StrictBool = Field(
        False, description="Only if David says that the creditor asks for no more, for example because of a discount"
    )
    note: str | None = None

    @model_validator(mode="after")
    def _one_of_them(self) -> NewTransfer:
        if (self.amount is None) != self.everything_open:
            raise ValueError("give either an amount, or everything_open: true if David says that he paid all of it")
        return self


class Share(_Given):
    """What one bill gets of a refund."""

    bill: UUID = Field(description="bill_id from query_bills")
    amount: Amount
    refused: Amount | None = Field(None, description="What the insurer refuses to pay for this bill, if it says so")
    reason: str | None = Field(None, description="Its reason, as printed")


class Refusal(_Given):
    """A bill for which the insurer pays nothing, or nothing more."""

    bill: UUID = Field(description="bill_id from query_bills")
    refused: Amount
    reason: str = Field(min_length=1, description="The insurer's reason, as printed")


def refuse(problem: str) -> MutationError:
    return MutationError(f"Nothing was changed. {problem.rstrip('.')}.")


def today() -> date:
    return date.today()  # noqa: DTZ011 - David's calendar


def _parsed(kind: type[M], items: Sequence[Any]) -> list[M]:
    try:
        return [item if isinstance(item, kind) else kind.model_validate(item) for item in items]
    except ValidationError as exc:
        raise refuse(f"Not valid: {explain(exc)}") from None


def _refuse_future(on: date) -> None:
    if on > today():
        raise refuse(f"The date {on} is in the future")


def find_bills(ids: Sequence[UUID | str], state: State) -> list[BillState]:
    if not ids:
        raise refuse("No bill was named")
    found, problems = [], []
    for raw in ids:
        try:
            bill = state.bill(UUID(str(raw)))
        except ValueError:
            bill = None
        if bill is None or not bill.letters:
            of_letter = _bill_of_letter(raw, state)
            problems.append(f"there is no bill {raw}" + (f"; it is a letter of the bill {of_letter}" if of_letter else ""))
        elif bill in found:
            problems.append(f"the bill {raw} is named twice")
        else:
            found.append(bill)
    if problems:
        raise refuse("; ".join(problems))
    return found


def _bill_of_letter(raw: Any, state: State) -> UUID | None:
    return next((bill.id for bill in state.bills for letter in bill.letters if str(letter.id) == str(raw).lower()), None)


def say(bill: BillState) -> str:
    number = status.invoice_number(bill)
    return f"{bill.creditor}, {number or 'no invoice number'}"


def save(after: State, before: State) -> dict[str, Any]:
    """One JSON write, then those PDFs whose own content or place changed. Needs store.locked()."""
    store.save(after)
    changed = filing.outdated(before, after)
    return report(after, changed, filing.sync_all(after, changed))


def report(state: State, pdf_ids: list[UUID], failures: list[dict[str, str]]) -> dict[str, Any]:
    found: dict[str, Any] = {
        "updated_pdfs": [{"id": str(pdf_id), "filed_path": state.filed_path(pdf_id)} for pdf_id in pdf_ids]
    }
    if failures:
        found["pdf_failures"] = failures
        found["note"] = (
            "The database is up to date, but these PDFs are not. Close them if they are open, then run "
            "resync_pdf_metadata."
        )
    return found


def _with_warnings(result: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
    everything = [*warnings, *result.pop("warnings", [])]
    return result | ({"warnings": everything} if everything else {})


def sums(bill: BillState, state: State) -> dict[str, Any]:
    account = status.account(bill)
    found = {
        "bill_id": str(bill.id),
        "bill": say(bill),
        "addressee": bill.addressee.value,
        "currency": bill.currency,
        "owed": str(account.owed),
        "paid": str(account.paid),
        "open": str(account.open),
    }
    if account.waived:
        found["waived"] = str(account.waived)
    if bill.third_party_payments:
        found["paid_directly_by_others"] = status.direct_payments(bill)
    if mark := bill.records_only:
        found["records_only"] = {"paid_by": mark.paid_by, "note": mark.note, "cost": str(status.cost(bill))}
    if mark := bill.rolled_into:
        found["rolled_into"] = {"bill": str(mark.bill), "amount": str(mark.amount)}
    if bill.rolled_in:
        found["rolled_in"] = [{"from_bill": str(c.from_bill), "amount": str(c.amount)} for c in bill.rolled_in]
    if bill.hold:
        found["on_hold"] = status.on_hold(bill, today())
    if both := status.whom_to_pay(bill):
        found["whom_to_pay"] = both
    if claimed := status.reclaims(bill, state):
        found["reclaims"] = claimed
    return found


# --- Transfers --------------------------------------------------------------------


def refuse_marked(bill: BillState) -> None:
    """Nothing can be paid on a bill that someone else paid, or whose rest is demanded with another one."""
    if mark := bill.records_only:
        raise refuse(
            f"{say(bill)}: it is for the records only, because {mark.paid_by} paid it. If David has to pay it after all, undo "
            f"that mark first (undo_event {mark.id})"
        )
    if mark := bill.rolled_into:
        raise refuse(
            f"{say(bill)}: it was rolled into the bill {mark.bill}, where the {money(mark.amount, bill.currency)} still open is "
            "demanded now. Record the transfer on that bill"
        )


def _amount_paid(item: NewTransfer, bill: BillState) -> Decimal:
    left, currency = status.account(bill).open, bill.currency
    if item.amount is not None:
        return item.amount
    if left <= 0:
        raise refuse(f"{say(bill)}: nothing is open, so there is nothing to pay")
    checked = status.control(bill)
    if checked and not checked[1]:
        raise refuse(
            f"{say(bill)}: {money(left, currency)} is open, but the newest letter demands "
            f"{money(checked[0].amount_demanded, currency)}, which is not explained. Ask David for the exact amount he paid"
        )
    return left


def _check_transfer(
    item: NewTransfer, amount: Decimal, bill: BillState, on: date, more_than_owed: bool, prepaid: bool
) -> None:
    left, currency = status.account(bill).open, bill.currency
    if amount == 0:
        raise refuse(f"{say(bill)}: a transfer has an amount")
    if amount < 0 and amount < left:
        raise refuse(
            f"{say(bill)}: a negative amount means that the creditor paid money back, but only "
            f"{money(max(ZERO, -left), currency)} was paid too much"
        )
    if amount > max(left, ZERO) and not more_than_owed:
        raise refuse(
            f"{say(bill)}: {money(amount, currency)} is more than the {money(max(left, ZERO), currency)} that is open. "
            "Ask David whether it is already recorded or a letter is missing. Only if he confirms it, repeat with "
            "more_than_owed=true"
        )
    first = min(letter.issued for letter in bill.letters)
    if on < first and not prepaid:
        raise refuse(
            f"{say(bill)}: its first letter was only issued on {first}, after this payment. Ask David; if it really was "
            "paid in advance, repeat with prepaid=true"
        )
    if item.waive_rest and amount >= left:
        raise refuse(f"{say(bill)}: nothing would be left to waive")


def _check_twice(bill: BillState, new: Transfer) -> None:
    """The same amount, day, payee and reference (PLAN.md, decision 22). What is not known does not count as different."""
    for old in bill.transfers:
        if (
            (old.date, old.amount) == (new.date, new.amount)
            and same_vendor(old.paid_to, new.paid_to)
            and not (
                old.reference
                and new.reference
                and normalize_identifier(old.reference) != normalize_identifier(new.reference)
            )
        ):
            raise refuse(
                f"{say(bill)}: a transfer of {money(new.amount, bill.currency)} on {new.date} to {old.paid_to}, reference "
                f"{old.reference or 'unknown'}, is already recorded. Ask David. Only if there really were two, repeat with "
                "another_one=true"
            )


def mark_paid(
    transfers: Sequence[NewTransfer | dict[str, Any]],
    on: date,
    more_than_owed: bool = False,
    prepaid: bool = False,
    another_one: bool = False,
    although_on_hold: bool = False,
) -> dict[str, Any]:
    """One transfer per bill. The flags are David's explicit answers to a refusal."""
    given = _parsed(NewTransfer, transfers)
    _refuse_future(on)
    with store.locked():
        before = store.load()
        draft = store.Draft(before)
        recorded = []
        for item, bill in zip(given, find_bills([item.bill for item in given], before), strict=True):
            refuse_marked(bill)
            if bill.hold and although_on_hold is not True:
                raise refuse(
                    f"{say(bill)}: it is on hold since {bill.hold.date} ({bill.hold.note}). Ask David whether he really paid it; "
                    "only then repeat with although_on_hold=true"
                )
            amount = _amount_paid(item, bill)
            _check_transfer(item, amount, bill, on, more_than_owed is True, prepaid is True)
            payee, reference = status.paid_to(bill, on)
            if both := status.rivals(bill):
                if not item.paid_to:
                    raise refuse(
                        f"{say(bill)}: both {both[0].issuer} and {both[1].issuer} demand it. Ask David whom he paid, and give "
                        "paid_to"
                    )
                reference = None  # it would be a guess
            if not (item.paid_to or payee):
                raise refuse(
                    f"{say(bill)}: the court order does not print whom to pay, and it is never the court. Ask David whom he "
                    "paid, and give paid_to"
                )
            transfer = draft.new(
                Transfer,
                date=on,
                amount=amount,
                paid_to=item.paid_to or payee,
                reference=item.reference or reference,
                note=item.note,
            )
            if another_one is not True:
                _check_twice(bill, transfer)
            target = draft.bill(bill.id)
            target.transfers.append(transfer)
            if item.waive_rest:
                rest = status.account(bill).open - amount
                reason = item.note or "David: the creditor asks for no more"
                target.history.append(draft.new(RestWaived, date=on, amount=rest, transfer=transfer.id, reason=reason))
            recorded.append({"bill": say(bill)} | transfer.model_dump(mode="json", exclude={"recorded_at"}))
        after = draft.finish()
        now = [after.bill(item.bill) for item in given]
        warnings = [f"{say(bill)}: {note}" for bill in now for note in _after_payment(bill)]
        saved = save(after, before)
    return _with_warnings(
        {"recorded": recorded, "bills": [sums(bill, after) for bill in now]} | saved, warnings
    )


def _after_payment(bill: BillState) -> list[str]:
    account = status.account(bill)
    if account.open < 0:
        return [f"{money(-account.open, bill.currency)} more than owed is now paid"]
    return status.notes(bill, account) if account.open > 0 else []


def mark_third_party_payment(
    bill_id: UUID | str,
    payer: Literal["health_insurance", "state_care_provider", "someone_else"],
    on: date,
    amount: Decimal | str,
    name: str | None = None,
    note: str | None = None,
    more_than_owed: bool = False,
    another_one: bool = False,
) -> dict[str, Any]:
    """Someone else paid part of a bill directly to the creditor. It is none of David's transfers."""
    if payer not in (*status.BODIES, "someone_else"):
        raise refuse(f"payer must be one of {', '.join(status.BODIES)}, someone_else")
    if payer == "someone_else" and not (name or "").strip():
        raise refuse("Who paid it? Give the name")
    try:
        exact = Decimal(plain_amount(amount))
    except ValueError as exc:
        raise refuse(f"amount: {exc}") from None
    if exact <= 0:
        raise refuse("The amount must be more than 0.00")
    _refuse_future(on)
    with store.locked():
        before = store.load()
        [bill] = find_bills([bill_id], before)
        refuse_marked(bill)
        left = max(ZERO, status.account(bill).open)
        if exact > left and more_than_owed is not True:
            raise refuse(
                f"{say(bill)}: {money(exact, bill.currency)} is more than the {money(left, bill.currency)} that is open. Ask David "
                "whether it is recorded already, or whether he and somebody else both paid. Only if he confirms it, repeat with "
                "more_than_owed=true"
            )
        if another_one is not True and any((p.date, p.amount) == (on, exact) for p in bill.third_party_payments):
            raise refuse(f"{say(bill)}: such a payment on {on} is already recorded. Only if there were two, repeat with another_one=true")
        draft = store.Draft(before)
        paid_by = " ".join(name.split()) if payer == "someone_else" else payer
        entry = draft.new(ThirdPartyPayment, date=on, paid_by=paid_by, amount=exact, note=note)
        draft.bill(bill.id).third_party_payments.append(entry)
        after = draft.finish()
        now = after.bill(bill.id)
        saved = save(after, before)
    warnings = [f"{say(now)}: {text}" for text in _after_payment(now)]
    warnings += [f"{say(now)}: {e['amount_changed']}" for e in status.reclaims(now, after) if "amount_changed" in e]
    return _with_warnings({"recorded": entry.model_dump(mode="json"), "bills": [sums(now, after)]} | saved, warnings)


# --- Reclaims -----------------------------------------------------------------------


def why_not_reclaimable(bill: BillState, body: str, state: State, by_mail: bool = False) -> str | None:
    if not bill.medical:
        return "it is not a medical bill"
    if bill.records_only:
        return f"it is for the records only, because {bill.records_only.paid_by} paid it"
    if bill.rolled_into:
        return f"it was rolled into the bill {bill.rolled_into.bill}; it is claimed with that one"
    if bill.principal is None and not bill.rolled_in:
        return "its original amount is not known, only fees"
    entry = next((e for e in status.reclaims(bill, state) if e["to"] == body), None)
    if entry is None or entry["reclaimed"] is None:
        claim = status.claim(bill, body, state)
        if claim.amount <= 0:
            return "nothing is left to claim, after credits and what was paid directly or claimed before"
        if claim.deducted and by_mail:
            return "a credit applies to several invoices together, which the standard mail cannot say, so send it yourself"
        return None
    if by_mail and entry["status"] == "partly_refunded":
        return "it was partly refunded; the standard mail is no objection, so David has to write to the insurer himself"
    if entry["status"] in ("refused", "partly_refused"):
        return f"its reclaim was {entry['status'].replace('_', ' ')}; an objection needs its own letter, so send it yourself" if by_mail else None
    return f"it was already submitted to {body} ({entry['status'].replace('_', ' ')})"


def one_person(bills: list[BillState]) -> None:
    people = sorted({bill.addressee.value for bill in bills})
    if len(people) > 1:
        raise refuse(
            f"The bills are for different people ({', '.join(people)}), whose insurers differ. Submit them separately"
        )


def add_reclaim(draft: store.Draft, bills: list[BillState], to: Body, on: date, sent_by: str) -> Reclaim:
    """One reclaim for all bills, over what the treatment cost and never their fees."""
    parts = [draft.new(ReclaimPart, bill=bill.id, amount=status.claim(bill, to, draft.before).amount) for bill in bills]
    reclaim = draft.new(Reclaim, to=to, submitted=on, sent_by=sent_by, parts=parts)
    draft.data.reclaims.append(reclaim)
    return reclaim


def mark_submitted_to_insurer(ids: Sequence[UUID | str], on: date, submit_to: Body) -> dict[str, Any]:
    if submit_to not in status.BODIES:
        raise refuse(f"submit_to must be one of {', '.join(status.BODIES)}")
    _refuse_future(on)
    with store.locked():
        before = store.load()
        bills = find_bills(ids, before)
        problems = [f"{say(bill)}: {why}" for bill in bills if (why := why_not_reclaimable(bill, submit_to, before))]
        problems += [
            f"{say(bill)}: its first letter was only issued on {min(letter.issued for letter in bill.letters)}"
            for bill in bills
            if on < min(letter.issued for letter in bill.letters)
        ]
        if problems:
            raise refuse("; ".join(problems))
        one_person(bills)
        draft = store.Draft(before)
        reclaim = add_reclaim(draft, bills, submit_to, on, "other")
        after = draft.finish()
        saved = save(after, before)
        if submit_to == "health_insurance":
            with suppress(EmailError):  # harmless if it stays: these are now refused as submitted
                outbox.forget([str(bill.id) for bill in bills])
    return {"reclaim_id": str(reclaim.id), "bills": [sums(after.bill(bill.id), after) for bill in bills]} | saved


# --- Refunds --------------------------------------------------------------------------


def _reclaim_of(bill: BillState, body: str, state: State) -> UUID | None:
    """The request this answers, if there is only one."""
    asked = [r.id for r in state.reclaims if r.now.to == body for part in r.parts if part.bill == bill.id]
    return asked[0] if len(asked) == 1 else None


def _check_answer(bills: list[BillState], body: str, on: date, state: State) -> None:
    for bill in bills:
        if not bill.medical:
            raise refuse(f"{say(bill)}: only a medical bill can be reclaimed")
        asked = [r.now.submitted for r in state.reclaims if r.now.to == body for p in r.parts if p.bill == bill.id]
        claimed = status.claimed_with(bill, body, state)
        if not asked and claimed.id != bill.id:
            raise refuse(f"{say(bill)}: it was rolled into the bill {claimed.id} ({say(claimed)}) and claimed with it. Record it there")
        if not asked:
            raise refuse(
                f"{say(bill)}: no reclaim to {body} is recorded. If David submitted it himself, record that first with "
                "mark_submitted_to_insurer"
            )
        if on < min(asked):
            raise refuse(f"{say(bill)}: it was only submitted on {min(asked)}, after this answer")
    one_person(bills)


def _find_paper(paper: UUID | str | None, state: State) -> UUID | None:
    if paper is None:
        return None
    try:
        found = state.paper(UUID(str(paper)))
    except ValueError:
        found = None
    if found is None:
        raise refuse(f"There is no paper {paper}; query_papers lists the ids")
    return found.id


def refund_date(refund: Refund, state: State) -> date:
    return next((known.now.date for known in state.refunds if known.id == refund.id), refund.date)


def find_refund(refund_id: UUID | str, state: State) -> RefundState:
    found = next((refund for refund in state.refunds if str(refund.id) == str(refund_id).lower() and refund.counts), None)
    if found is None:
        raise refuse(f"There is no refund {refund_id}")
    return found


def _too_much(bills: list[BillState], body: str, state: State) -> list[str]:
    entries = [(bill, entry) for bill in bills for entry in status.reclaims(bill, state) if entry["to"] == body]
    return [f"{say(bill)}: {entry['warning']}" for bill, entry in entries if "warning" in entry]


def mark_reclaimed(
    source: Body,
    on: date | None,
    amount: Decimal | str | None,
    parts: Sequence[Share | dict[str, Any]] | None = None,
    paper: UUID | str | None = None,
    refund_id: UUID | str | None = None,
    another_one: bool = False,
) -> dict[str, Any]:
    """Records the sum received and, as far as known, its share per bill.

    With `refund_id`, the shares are added to a refund that is already recorded; `on` and `amount` are
    not needed then.
    """
    shares = _parsed(Share, parts or [])
    if source not in status.BODIES:
        raise refuse(f"from must be one of {', '.join(status.BODIES)}")
    if on:
        _refuse_future(on)
    with store.locked():
        before = store.load()
        draft = store.Draft(before)
        bills = find_bills([share.bill for share in shares], before) if shares else []
        letter = _find_paper(paper, before)
        if refund_id is not None:
            refund = _assign_later(draft, before, refund_id, source, on, amount, shares, letter)
        else:
            refund = _new_refund(draft, before, source, on, amount, letter, another_one is True)
        if bills:
            _check_answer(bills, source, refund_date(refund, before), before)
        for share, bill in zip(shares, bills, strict=True):
            part = draft.new(
                RefundPart,
                bill=bill.id,
                reclaim=_reclaim_of(bill, source, before),
                amount=share.amount,
                refused=share.refused,
                reason=share.reason,
            )
            refund.parts.append(part)
            if refund_id is not None:
                added = draft.new(PartAdded, date=today(), part=part.id, reason="The share of this bill became known")
                refund.history.append(added)
        after = draft.finish()
        warnings = _too_much([after.bill(bill.id) for bill in bills], source, after)
        saved = save(after, before)
        if shares:
            warnings += _settle(letter)
    now = next(entry for entry in after.refunds if entry.id == refund.id)
    left = status.rest(now)
    result = {
        "refund_id": str(refund.id),
        "received": str(now.now.amount),
        "not_yet_assigned": str(left),
        "bills": [sums(after.bill(bill.id), after) for bill in bills],
    }
    if left:
        result["note_on_split"] = (
            f"{left} is not yet assigned to a bill. Ask David for the insurer's letter; never split it by guesswork. "
            "Once it is known, call this again with refund_id and parts."
        )
    return _with_warnings(result | saved, warnings)


def _new_refund(
    draft: store.Draft, state: State, source: Body, on: date | None, amount: Any, paper: UUID | None, another: bool
) -> Refund:
    if amount is None:
        raise refuse("How much arrived? Ask David for the exact sum; it is never assumed to be the full amount")
    if on is None:
        raise refuse("When did it arrive? Ask David for the date")
    try:
        exact = Decimal(plain_amount(amount))
    except ValueError as exc:
        raise refuse(f"amount: {exc}") from None
    if exact <= 0:
        raise refuse("A refund is more than 0.00. For a refusal, use mark_reclaim_challenged")
    if not another and any(
        r.counts and r.now.source == source and r.now.date == on and r.now.amount == exact for r in state.refunds
    ):
        raise refuse(
            f"A refund of {exact} on {on} is already recorded. To name its share per bill, use its refund_id. Only if David "
            "says that the same sum arrived twice that day, repeat with another_one=true"
        )
    refund = draft.new(Refund, source=source, date=on, amount=exact, paper=paper)
    draft.data.refunds.append(refund)
    return refund


def _assign_later(
    draft: store.Draft,
    state: State,
    refund_id: UUID | str,
    source: Body,
    on: date | None,
    amount: Any,
    shares: list[Share],
    paper: UUID | None,
) -> Refund:
    found = find_refund(refund_id, state)
    if not shares:
        raise refuse("With refund_id, give the share of each bill in parts")
    same = [
        source == found.now.source,
        on in (None, found.now.date),
        amount is None or str(amount) in (str(found.now.amount), str(found.now.amount.normalize())),
    ]
    if not all(same):
        raise refuse(
            f"This refund is recorded as {found.now.amount} from {found.now.source} on {found.now.date}. If that is wrong, "
            "correct it first with correct_record"
        )
    known = {part.bill for part in found.parts}
    if again := [str(share.bill) for share in shares if share.bill in known]:
        raise refuse(
            f"The share of {', '.join(again)} in this refund is already recorded. Correct it with correct_record, or undo it first"
        )
    if (given := status.total(share.amount for share in shares)) > status.rest(found):
        raise refuse(f"The shares add up to {given}, but only {status.rest(found)} of this refund is not yet assigned")
    stored = draft.refund(found.id)
    if paper and paper != found.now.paper:
        add_paper(draft, stored, found, paper)
    return stored


def add_paper(draft: store.Draft, stored: Refund, now: RefundState, paper: UUID) -> None:
    old = str(now.now.paper) if now.now.paper else None
    entry = draft.new(
        Corrected,
        date=today(),
        entry=stored.id,
        field="paper",
        old=old,
        new=str(paper),
        reason="The insurer's letter arrived",
    )
    stored.history.append(entry)


def mark_reclaim_challenged(
    parts: Sequence[Refusal | dict[str, Any]], on: date, source: Body = "health_insurance", paper: UUID | str | None = None
) -> dict[str, Any]:
    """A refusal without money: a refund of 0.00 whose parts say what was refused and why."""
    refusals = _parsed(Refusal, parts)
    if source not in status.BODIES:
        raise refuse(f"from must be one of {', '.join(status.BODIES)}")
    _refuse_future(on)
    with store.locked():
        before = store.load()
        bills = find_bills([item.bill for item in refusals], before)
        _check_answer(bills, source, on, before)
        for item, bill in zip(refusals, bills, strict=True):
            asked = status.reclaim_amount(bill, source, before)
            if not ZERO < item.refused <= asked:
                raise refuse(f"{say(bill)}: {item.refused} cannot be refused, since {asked} was reclaimed")
            if any(
                p.amount == 0 and p.refused == item.refused and p.reason == item.reason
                for p in status.refund_parts(bill, source, before)
            ):
                raise refuse(f"{say(bill)}: this refusal is already recorded")
        letter = _find_paper(paper, before)
        draft = store.Draft(before)
        shares = [
            draft.new(
                RefundPart,
                bill=bill.id,
                reclaim=_reclaim_of(bill, source, before),
                amount=ZERO,
                refused=item.refused,
                reason=item.reason,
            )
            for item, bill in zip(refusals, bills, strict=True)
        ]
        refund = draft.new(Refund, source=source, date=on, amount=ZERO, paper=letter, parts=shares)
        draft.data.refunds.append(refund)
        after = draft.finish()
        saved = save(after, before)
        warnings = _settle(letter)
    result = {"refund_id": str(refund.id), "bills": [sums(after.bill(bill.id), after) for bill in bills]}
    return _with_warnings(result | saved, warnings)


def _settle(paper: UUID | None) -> list[str]:
    try:
        decisions.settle(paper)
    except (ChristelError, OSError) as exc:  # already recorded, so this must not look like a failure
        return [f"It is recorded, but the letter is still listed as waiting: {describe(exc)}. Do not record it again."]
    return []


# --- PDFs ------------------------------------------------------------------------------


def resync_pdf_metadata(ids: Sequence[UUID | str]) -> dict[str, Any]:
    """Rewrite the PDFs' hidden JSON from the database. Repeatable; changes no status."""
    with store.locked():
        state = store.load()
        known = {str(pdf_id): pdf_id for pdf_id in state.pdf_ids()}
        wanted = [known.get(str(raw).lower()) for raw in ids]
        if not wanted or None in wanted:
            unknown = [str(raw) for raw, pdf_id in zip(ids, wanted, strict=True) if pdf_id is None]
            raise refuse(f"No such letter or paper: {', '.join(unknown) or '(none given)'}")
        return report(state, wanted, filing.sync_all(state, wanted))
