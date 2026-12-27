"""Insurer mails that were started but are not recorded yet, by bill.

The file beside the database is written before sending and cleared once the reclaim is recorded. While
it lists a bill, that bill is not mailed again, so neither a crash nor an unclear SMTP error can lead to
a second claim. All bills of one mail have the same `started`; `amount` is what the mail claims for that bill.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from christel import atomic, config, status
from christel.current import BillState, State
from christel.errors import EmailError, describe

Waiting = dict[str, dict[str, str]]


def load() -> Waiting:
    path = config.outbox_path()
    if not path.exists():
        return {}
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
        found = {}
        for key, entry in entries.items():
            started, amount = datetime.fromisoformat(entry["started"]), Decimal(entry["amount"])
            found[str(UUID(key))] = {"started": started.isoformat(), "amount": str(amount)}
        return found
    except (OSError, ValueError, AttributeError, KeyError, TypeError, ArithmeticError) as exc:
        raise EmailError(f"Nothing was sent. {path} cannot be read: {exc}") from exc


def save(entries: Waiting) -> None:
    path = config.outbox_path()
    try:
        atomic.write_text(path, json.dumps(entries, indent=2))
    except OSError as exc:
        raise EmailError(
            f"Nothing was sent. {path} cannot be changed ({describe(exc)}). Is it open in another program?"
        ) from exc


def start(amounts: dict[str, Decimal], waiting: Waiting) -> None:
    now = datetime.now().astimezone().replace(microsecond=0)
    while now.isoformat() in {entry["started"] for entry in waiting.values()}:
        now += timedelta(seconds=1)  # it tells the mails apart
    save(waiting | {bill: {"started": now.isoformat(), "amount": str(amount)} for bill, amount in amounts.items()})


def forget(bill_ids: list[str]) -> None:
    """The reclaim is recorded, or David knows that it was not sent: the outcome is no longer open."""
    waiting = load()
    left = {bill_id: entry for bill_id, entry in waiting.items() if bill_id not in bill_ids}
    if left != waiting:
        save(left)


def unclear(bill: BillState, state: State, waiting: Waiting) -> list[str]:
    """Mails with this bill, or one that shared a letter with it, whose outcome is not known."""
    return [
        f"A mail with the bill {other.id} ({other.creditor}) was started on {waiting[str(other.id)]['started'][:16]}, but its "
        "outcome was never recorded"
        for other in status.ever_together(bill, state)
        if str(other.id) in waiting
    ]


def is_recorded(bill_id: str, state: State) -> bool:
    return any(str(p.bill) == bill_id for r in state.reclaims if r.now.to == "health_insurance" for p in r.parts)


def unresolved(state: State) -> list[dict[str, Any]]:
    """Each mail whose outcome only David's Sent folder can tell."""
    mails: dict[str, list[dict[str, str]]] = {}
    for bill_id, entry in load().items():
        bill = state.bill(UUID(bill_id))
        if bill and not is_recorded(bill_id, state):
            about = {"bill_id": bill_id, "creditor": bill.creditor, "amount": entry["amount"]}
            mails.setdefault(entry["started"], []).append(about)
    note = "Ask David to look in his mail account's Sent folder, then use resolve_unclear_mail."
    return [{"started": started, "bills": bills, "note": note} for started, bills in mails.items()]
