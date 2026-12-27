"""The special cases of a bill (PLAN.md): for the records only, rolled into another bill, on hold.

Each is one mark in the bill's history, set by its own function and shown to David first, like every
correction (see `amend`). None of them changes a PDF. `undo_event` takes each of them back.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from christel import config, status, store
from christel.amend import given_reason, not_approved, preview_or_save
from christel.current import BillState, State, cancelled_ids
from christel.errors import explain
from christel.ingest import GivenCharge
from christel.models import (
    Cancelled,
    Charge,
    ChargeType,
    HoldReleased,
    Letter,
    OnHold,
    RecordsOnly,
    RolledInto,
)
from christel.mutations import find_bills, refuse, refuse_marked, say, today
from christel.naming import several
from christel.status import money

_CHARGES = TypeAdapter(list[GivenCharge])


def mark_records_only(
    bill_id: UUID | str, paid_by: str, note: str | None = None, confirm: bool = False, preview_id: str | None = None
) -> dict[str, Any]:
    """Someone else paid the whole bill: nothing is owed, and nothing can be claimed."""
    paid_by = " ".join(str(paid_by).split())
    if not paid_by:
        raise refuse("Who paid it? Ask David")
    with store.locked():
        before = store.load()
        [bill] = find_bills([bill_id], before)
        refuse_marked(bill)
        if bill.transfers or bill.third_party_payments:
            paid = [f"{t.amount} on {t.date} by David" for t in bill.transfers]
            paid += [f"{p.amount} on {p.date} by {p.paid_by}" for p in bill.third_party_payments]
            raise refuse(
                f"{say(bill)}: payments are recorded: {'; '.join(paid)}. If somebody else paid only a part, record that with "
                "mark_third_party_payment. If a payment was recorded by mistake, undo it first"
            )
        if any(part.bill == bill.id for shared in (*before.reclaims, *before.refunds) for part in shared.parts):
            raise refuse(f"{say(bill)}: a reclaim or refund of David's is recorded for it. If that is wrong, undo it first")
        if bill.rolled_in:
            raise refuse(f"{say(bill)}: other bills were rolled into it. Undo that first")
        draft = store.Draft(before)
        mark = draft.new(RecordsOnly, date=today(), paid_by=paid_by, note=note)
        draft.bill(bill.id).history.append(mark)
        what = {"bill": say(bill), "for_the_records_only": {"paid_by": paid_by, "note": note}}
        return preview_or_save("mark_records_only", what, [], before, draft.finish(), confirm, preview_id)


# --- Rolled into ------------------------------------------------------------------


def _why_not_rolled(bill: BillState, target: BillState) -> str | None:
    if bill.records_only:
        return "it is for the records only"
    if bill.rolled_into:
        return f"it was already rolled into the bill {bill.rolled_into.bill}"
    if status.PAYMENTS_UNKNOWN in bill.tags:
        return "its payments are not known since the database was lost, so neither is what is open. David has to complete it first"
    if status.account(bill).open <= 0:
        return "nothing is open there, so there is nothing to roll in. If the new letter demands it all the same, David should write to the creditor"
    for name in ("addressee", "category", "currency"):
        ours, theirs = getattr(bill, name), getattr(target, name)
        if ours != theirs:
            return f"its {name} is {getattr(ours, 'value', ours)}, but that of the new bill is {getattr(theirs, 'value', theirs)}"
    return None


def _combining_letter(target: BillState) -> Letter:
    asking = status.demands(target)
    if not asking:
        raise refuse(f"{say(target)}: none of its letters demands money, so nothing can be rolled into it")
    naming_several = [letter for letter in asking if len(several(letter.refers_to)) > 1]
    source = target.letter(target.principal.from_letter) if target.principal else None
    return (naming_several or [source or asking[-1]])[0]


def _payments(bills: Sequence[BillState]) -> list[tuple[dt.date, Decimal]]:
    return sorted((p.date, p.amount) for bill in bills for p in (*bill.transfers, *bill.third_party_payments))


def _own_charges(target: BillState, rolled: Decimal, letter: Letter, listed: str, bills: Sequence[BillState]) -> str | None:
    """Without David's word, the new bill's principal must be exactly what the earlier bills still owe.

    Or that plus what was paid since the letter was written, which it cannot know: then that is returned in words.
    """
    own, currency = target.principal, target.currency
    if own is None or own.amount == rolled:
        return None
    fees = status.total(charge.amount for charge in target.charges if charge.type is not ChargeType.PRINCIPAL)
    rest = own.amount - rolled
    since = [(day, amount) for day, amount in _payments(bills) if day >= letter.issued]
    before = [(day, amount) for day, amount in _payments(bills) if day < letter.issued]
    if since and status.total(amount for _, amount in since) == rest:
        paid = ", ".join(f"{money(amount, currency)} on {day}" for day, amount in since)
        return f"PAID AFTER THE LETTER WAS WRITTEN: {paid}. So the letter of {letter.issued} still demands it, and it is not owed again."
    if before and status.total(amount for _, amount in before) == rest:
        paid = ", ".join(f"{money(amount, currency)} on {day}" for day, amount in before)
        advice = (
            f"So {money(rest, currency)} is too much: exactly what was paid before the letter was written ({paid}). The creditor may "
            "have overlooked it, so David should ask. If they agree, answer with `charges`: only the letter's own fees"
        )
    elif rest > 0:
        advice = (
            f"So {money(rest, currency)} is not explained. If the letter shows a fee or a new treatment of that amount, answer with "
            f"`charges`: everything the new bill costs by itself, for example [{{'type': 'late_fee', 'amount': '{rest + fees}'}}]"
        )
    else:
        advice = (
            f"That is {money(-rest, currency)} less than is open. Perhaps a transfer was not recorded, or the creditor asks for "
            "less. Only if David wants to go on all the same, answer with `charges`: what the new bill costs by itself, or []"
        )
    raise refuse(
        f"The figures do not fit. The letter of {letter.issued} demands {money(letter.amount_demanded, currency)}, of which "
        f"{money(fees, currency)} are fees. Still open on the earlier bills: {listed}, together {money(rolled, currency)}. {advice}. "
        "Otherwise David has to write to the creditor first; put_on_hold keeps the bill waiting until then"
    )


def _about_earlier(bill: BillState, state: State) -> list[str]:
    """What David must know about payments and claims that are already on a bill before it is rolled on."""
    found, left = [], status.account(bill).open
    paid = [f"{money(t.amount, bill.currency)} on {t.date}" for t in bill.transfers]
    paid += [f"{money(p.amount, bill.currency)} on {p.date} by {p.paid_by}" for p in bill.third_party_payments]
    if paid:
        found.append(f"{say(bill)}: already paid there: {', '.join(paid)}. So only {money(left, bill.currency)} is rolled in.")
    for entry in status.reclaims(bill, state):
        if entry["reclaimed"]:
            found.append(
                f"{say(bill)}: {entry['reclaimed']} was already reclaimed from {entry['to']}, so it is left out of the new bill's claim."
            )
    if bill.hold:
        found.append(f"{say(bill)}: it is on hold ({bill.hold.note}). That does not carry over to the new bill.")
    return found


def roll_into(
    ids: Sequence[UUID | str],
    into: UUID | str,
    reason: str,
    charges: Sequence[Any] | None = None,
    confirm: bool = False,
    preview_id: str | None = None,
) -> dict[str, Any]:
    """The creditor combined these bills in the letter that opened `into`. From now on only that one is owed.

    `charges` is David's answer if the figures do not explain themselves: what the new bill costs besides them.
    """
    reason = given_reason(reason)
    try:
        own = None if charges is None else _CHARGES.validate_python(list(charges))
    except ValidationError as exc:
        raise refuse(f"charges: {explain(exc)}") from None
    with store.locked():
        before = store.load()
        bills = find_bills(ids, before)
        [target] = find_bills([into], before)
        if target in bills:
            raise refuse("A bill cannot be rolled into itself")
        refuse_marked(target)
        if status.PAYMENTS_UNKNOWN in target.tags:
            raise refuse(f"{say(target)}: its payments are not known since the database was lost. David has to complete it first")
        if any(part.bill == target.id for shared in (*before.reclaims, *before.refunds) for part in shared.parts):
            raise refuse(
                f"{say(target)}: it was already reclaimed, so what is rolled in now could no longer be claimed. Claim the earlier "
                "bills first, or undo that reclaim"
            )
        if problems := [f"{say(bill)}: {why}" for bill in bills if (why := _why_not_rolled(bill, target))]:
            raise refuse("; ".join(problems))
        letter = _combining_letter(target)
        amounts = {bill.id: status.account(bill).open for bill in bills}
        rolled = status.total(amounts.values())
        listed = ", ".join(f"{say(bill)}: {amounts[bill.id]}" for bill in bills)
        crossed = None
        if own is None:
            crossed = _own_charges(target, rolled, letter, listed, bills)
            replaced = [ChargeType.PRINCIPAL]
        else:
            replaced = [kind for kind in ChargeType if kind not in (ChargeType.ROLLED_IN, ChargeType.CREDIT)]

        draft = store.Draft(before)
        new = draft.bill(target.id)
        done = cancelled_ids(new)
        for charge in new.charges:  # also one that was replaced: it would count again without the later one
            # David's `charges` are all that it costs by itself, so its own amount goes, whichever letter it came from.
            here = own is None or charge.type is ChargeType.PRINCIPAL or charge.from_letter == letter.id
            if charge.type in replaced and charge.id not in done and here:
                new.history.append(draft.new(Cancelled, date=today(), entry=charge.id, reason=reason))
        for bill in bills:
            amount = amounts[bill.id]
            values = {"amount": amount, "from_letter": letter.id, "from_bill": bill.id}
            new.charges.append(draft.new(Charge, type=ChargeType.ROLLED_IN, **values))
            draft.bill(bill.id).history.append(draft.new(RolledInto, date=today(), bill=target.id, amount=amount, reason=reason))
        for item in own or []:
            new.charges.append(draft.new(Charge, type=ChargeType(item.type), amount=item.amount, from_letter=letter.id))
        after = draft.finish()
        now = after.bill(target.id)
        checked = status.control(now)
        unknown_to_it = status.total(amount for day, amount in _payments(bills) if day >= letter.issued) if crossed else 0
        fits = checked is None or checked[1] or checked[0].amount_demanded - status.account(now).owed == unknown_to_it != 0
        if not fits and own is None:
            raise refuse(
                f"The figures do not fit. With {listed}, {money(status.account(now).owed, now.currency)} would be owed on the new "
                f"bill, but its newest letter demands {money(checked[0].amount_demanded, now.currency)}. Ask David; he may have to "
                "write to the creditor first. If the letter lists other fees, give them as `charges`"
            )
        warnings = [*([crossed] if crossed else []), *(text for bill in bills for text in _about_earlier(bill, before))]
        what: dict[str, Any] = {
            "rolled_in": [{"bill": str(b.id), "name": say(b), "amount": str(amounts[b.id])} for b in bills],
            "into": {"bill": str(target.id), "name": say(target)},
            "to_pay_there": str(status.account(now).open),
            "reason": reason,
        }
        if now.medical:
            claim = status.claim(now, "health_insurance", after)
            what["can_be_claimed_with_it"] = {
                "amount": str(claim.amount),
                "of": [{"bill": say(bill), "amount": str(amount)} for bill, amount in claim.parts],
                "left_out_because_claimed_before": [say(bill) for bill in claim.left_out],
            }
        return preview_or_save("roll_into", what, warnings, before, after, confirm, preview_id)


# --- On hold -------------------------------------------------------------------------


def put_on_hold(
    bill_id: UUID | str,
    note: str,
    until: dt.date | None = None,
    confirm: bool = False,
    preview_id: str | None = None,
) -> dict[str, Any]:
    """The bill stays open, but is listed under "don't pay yet". Again for one that is on hold: a new note."""
    note = " ".join(str(note).split())
    if not note:
        raise refuse("Why is it on hold? The note is shown with the bill; ask David")
    if until and until < today():
        raise refuse(f"until: {until} is in the past")
    with store.locked():
        before = store.load()
        [bill] = find_bills([bill_id], before)
        refuse_marked(bill)
        if status.account(bill).open <= 0:
            raise refuse(f"{say(bill)}: nothing is open, so there is nothing to hold back")
        draft = store.Draft(before)
        draft.bill(bill.id).history.append(draft.new(OnHold, date=today(), note=note, until=until))
        what = {"bill": say(bill), "on_hold": {"note": note, "until": until and until.isoformat()}}
        found = status.bank_details(bill)
        dues = [letter.due for letter in status.demands(bill) if letter.due]
        warnings = [f"The newest deadline, {dues[-1]}, goes on running; holding the bill back does not stop it."] if found and dues else []
        return preview_or_save("put_on_hold", what, warnings, before, draft.finish(), confirm, preview_id)


def release_hold(
    bill_id: UUID | str, reason: str, confirm: bool = False, preview_id: str | None = None
) -> dict[str, Any]:
    reason = given_reason(reason)
    with store.locked():
        before = store.load()
        [bill] = find_bills([bill_id], before)
        if bill.hold is None:
            raise refuse(f"{say(bill)}: it is not on hold")
        draft = store.Draft(before)
        draft.bill(bill.id).history.append(draft.new(HoldReleased, date=today(), reason=reason))
        what = {"bill": say(bill), "no_longer_on_hold": bill.hold.note, "reason": reason}
        return preview_or_save("release_hold", what, [], before, draft.finish(), confirm, preview_id)


# --- An older database ---------------------------------------------------------------


def confirm_database(confirm: bool = False, preview_id: str | None = None) -> dict[str, Any]:
    """David says that the present database is right although it is not the one that was saved here last."""
    with store.locked(even_if_doubtful=True):
        doubt = store.why_doubtful()
        if doubt is None:
            raise refuse("The database is the one that christel saved last, so there is nothing to confirm")
        state = store.load()
        preview = {
            "mode": config.mode(),
            "action": "confirm_database",
            **doubt,
            "it_contains": {"bills": len(state.bills), "papers": len(state.papers)},
            "then": (
                "The present database becomes the valid one. Whatever only the newer one knew is lost, such as payments and "
                "reclaims. The PDFs named above stay in the archive, but in no list; their scans have to be ingested again."
            ),
        }
        if shown := not_approved(preview, state, confirm, preview_id):
            return shown
        store.accept_present()
        return {"changed": True, "done": preview}
