"""What an insurer's letter says about each bill. Shown to David; recorded only after he confirms it."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from christel import pending, status
from christel.current import State
from christel.extraction import Decision, ExtractedFields
from christel.naming import normalize_identifier, similar_vendor

NOTE = (
    "Nothing is recorded yet. Show David, per bill, what was accepted, refused and why, next to the page. Once he has "
    "confirmed it, use mark_reclaimed for money that arrived (or its refund_id, if that refund is already recorded) "
    "and mark_reclaim_challenged for a refusal without money, both with this letter's id as `paper`."
)


def _find(decision: Decision, fields: ExtractedFields, state: State) -> tuple[dict[str, str | None], list[str]]:
    """The bill meant, if its number names exactly one; otherwise the ones it could be.

    The insurer knows a bill by its own number, even if it was claimed with the one it was rolled into.
    """
    bills = [b for b in state.bills if b.medical and b.addressee is fields.addressee and b.letters and not b.records_only]
    number = normalize_identifier(decision.number)
    named = [bill for bill in bills if number and number == normalize_identifier(status.invoice_number(bill))]
    named = named or [b for b in bills if number and any(number in status.numbers(letter) for letter in b.letters)]
    answered = {(claimed := status.claimed_with(bill, "health_insurance", state)).id: claimed for bill in named}
    if len(answered) == 1:
        [claimed] = answered.values()
        rolled = named[0].rolled_into if claimed.id != named[0].id else None
        return {"bill_id": str(claimed.id)} | ({"rolled_from": str(named[0].id)} if rolled else {}), []
    alike = [b for b in bills if decision.issuer and similar_vendor(decision.issuer, b.creditor)]
    billed = [b for b in bills if decision.billed and b.principal and b.principal.amount == decision.billed]
    return {"bill_id": None}, [str(bill.id) for bill in named or alike or billed]


def _together(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One share per bill, since bills that were rolled into one were claimed as one."""
    found = []
    for bill_id in dict.fromkeys(row["bill_id"] for row in rows if row["bill_id"]):
        mine = [row for row in rows if row["bill_id"] == bill_id]
        if len(mine) < 2:
            continue
        share: dict[str, Any] = {"bill_id": bill_id, "answers": [row["number"] for row in mine]}
        for name in ("accepted", "refused"):
            amounts = [row[name] for row in mine if row[name] is not None]
            complete = len(amounts) == len(mine) or name == "refused"
            share[name] = str(status.total(map(Decimal, amounts))) if amounts and complete else None
        share["reason"] = "; ".join(f"{row['number']}: {row['reason']}" for row in mine if row["reason"]) or None
        found.append(share)
    return found


def propose(fields: ExtractedFields, state: State, paper_id: UUID) -> dict[str, Any] | None:
    if not fields.decisions:
        return None
    rows = []
    for decision in fields.decisions:
        meant, candidates = _find(decision, fields, state)
        row = meant | decision.model_dump(mode="json")
        rows.append(row if meant["bill_id"] else row | {"candidates": candidates, "problem": "It is not certain which bill is meant."})
    proposal: dict[str, Any] = {"paper": str(paper_id), "bills": rows, "note": NOTE}
    if together := _together(rows):
        proposal["one_share_per_bill"] = together
        proposal["note"] += (
            " Bills that were rolled into another one were claimed with it, so record one share for that bill, as in "
            "one_share_per_bill."
        )
    if fields.object_by is None:
        proposal["deadline"] = "The letter prints no last day to object. Say so, and never name one."
    return proposal


def reminder(proposal: dict[str, Any], source_path: str, checksum: str) -> pending.PendingItem:
    """Keeps the proposal in list_pending_review, so that it is not lost if the conversation ends."""
    return pending.PendingItem(
        id=uuid4(),
        created_at=datetime.now().astimezone(),
        status="decision",
        source_path=source_path,
        original_filename=source_path.replace("\\", "/").rsplit("/", 1)[-1],
        checksum_sha256=checksum,
        reason="This insurer's letter is filed, but what it decided is not recorded yet.",
        decision=proposal,
    )


def settle(paper_id: UUID | None) -> None:
    """Take the reminder off the list once something was recorded with this letter. Needs store.locked()."""
    for item in pending.load():
        if paper_id and item.decision and item.decision["paper"] == str(paper_id):
            pending.remove(item.id)
