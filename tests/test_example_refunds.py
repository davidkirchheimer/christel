"""David's required refund example: one reclaim and two refunds over two bills (PLAN.md)."""

from datetime import date
from decimal import Decimal

import pytest

from christel import amend, config, mutations, queries, status, store
from christel.errors import MutationError
from tests.helpers import (
    INVOICE,
    bill,
    confirmed,
    file,
    iban,
    output,
    pdf_hashes,
)

SUBMITTED, ANSWERED = date(2026, 12, 1), date(2026, 12, 20)
SECOND = INVOICE | {"issuer": "Augenarztpraxis Dr. Mustermann", "number": "AU-77", "amount_demanded": "90.00", "iban": iban(7)}


def reclaim_of(which) -> dict:
    [entry] = status.reclaims(bill(which), store.load())
    return {name: entry[name] for name in ("status", "reclaimed", "refunded", "missing")}


@pytest.fixture
def two():
    first, second = file(INVOICE), file(SECOND)
    mutations.mark_submitted_to_insurer([first.id, second.id], SUBMITTED, "health_insurance")
    return first, second


def share(which, amount: str) -> dict:
    return {"bill": str(which.id), "amount": amount}


def test_the_example(two):
    first, second = two
    files = pdf_hashes()
    [reclaim] = store.load().reclaims
    assert [part.amount for part in reclaim.parts] == [Decimal("184.50"), Decimal("90.00")]

    arrived = mutations.mark_reclaimed("health_insurance", ANSWERED, "220.00")
    assert arrived["not_yet_assigned"] == "220.00" and "never split it" in arrived["note_on_split"]
    [entry] = status.reclaims(bill(first), store.load())
    assert entry["missing"] == "184.50" and entry["not_yet_assigned"] and "not a refusal" in entry["note"]

    refund_id = arrived["refund_id"]
    parts = [share(first, "150.00"), share(second, "70.00")]
    assert mutations.mark_reclaimed("health_insurance", None, None, parts, refund_id=refund_id)["not_yet_assigned"] == "0.00"
    mutations.mark_reclaimed("health_insurance", ANSWERED, "20.00", [share(first, "20.00")])
    assert reclaim_of(first) == {"status": "partly_refunded", "reclaimed": "184.50", "refunded": "170.00", "missing": "14.50"}
    assert reclaim_of(second) == {"status": "partly_refunded", "reclaimed": "90.00", "refunded": "70.00", "missing": "20.00"}
    assert not status.unassigned(store.load())
    assert pdf_hashes() == files


def test_undo_works_at_every_point(two):
    first, second = two
    files, points = pdf_hashes(), []

    def situation():
        state = store.load()
        return [status.reclaims(b, state) for b in state.bills], status.unassigned(state)

    points.append(situation())
    refund_id = mutations.mark_reclaimed("health_insurance", ANSWERED, "220.00")["refund_id"]
    points.append(situation())
    for which, amount in ((first, "150.00"), (second, "70.00")):
        mutations.mark_reclaimed("health_insurance", None, None, [share(which, amount)], refund_id=refund_id)
        points.append(situation())
    last = mutations.mark_reclaimed("health_insurance", ANSWERED, "20.00", [share(first, "20.00")])["refund_id"]
    points.append(situation())

    refund = next(r for r in store.load().refunds if str(r.id) == refund_id)
    steps = [last, refund.parts[1].id, refund.parts[0].id, refund_id]
    for number, entry in enumerate(steps, start=2):
        confirmed(amend.undo_event, entry, "falsch")
        assert situation() == points[-number]
    # and back again: each undo is undone itself, the latest first
    for number in range(len(steps)):
        refund = next(r for r in store.load().refunds if str(r.id) == (refund_id if number < 3 else last))
        entry = [e for e in refund.stored.history if e.type == "cancelled"][2 - number if number < 3 else 0]
        confirmed(amend.undo_event, entry.id, "war richtig")
        assert situation() == points[number + 1]
    assert pdf_hashes() == files

    confirmed(amend.undo_event, last, "x")
    with pytest.raises(MutationError, match="answer to this reclaim is recorded"):
        amend.undo_event(store.load().reclaims[0].id, "x")
    confirmed(amend.undo_event, refund_id, "x")
    confirmed(amend.undo_event, store.load().reclaims[0].parts[1].id, "nur diese")
    assert status.reclaim_status(bill(first), store.load()) == "submitted"
    assert status.reclaim_status(bill(second), store.load()) == "not_submitted"


def test_a_split_is_never_guessed_or_exceeded(two):
    first, second = two
    refund_id = mutations.mark_reclaimed("health_insurance", ANSWERED, "220.00", [share(first, "150.00")])["refund_id"]
    for parts, reason in (
        ([share(second, "70.01")], "only 70.00"),
        ([share(first, "10.00")], "already recorded"),
        ([], "share of each bill"),
    ):
        before = config.documents_json_path().read_bytes()
        with pytest.raises(MutationError, match=reason):
            mutations.mark_reclaimed("health_insurance", None, None, parts, refund_id=refund_id)
        assert config.documents_json_path().read_bytes() == before
    with pytest.raises(MutationError, match="add up to more"):
        mutations.mark_reclaimed("health_insurance", ANSWERED, "50.00", [share(first, "50.01")])


def test_no_amount_is_asked_for_and_the_same_sum_twice_too(two):
    with pytest.raises(MutationError, match="exact sum"):
        mutations.mark_reclaimed("health_insurance", ANSWERED, None)
    with pytest.raises(MutationError, match="Ask David for the date"):
        mutations.mark_reclaimed("health_insurance", None, "10.00")
    mutations.mark_reclaimed("health_insurance", ANSWERED, "10.00")
    with pytest.raises(MutationError, match="already recorded"):
        mutations.mark_reclaimed("health_insurance", ANSWERED, "10.00")
    mutations.mark_reclaimed("health_insurance", ANSWERED, "10.00", another_one=True)
    assert len(store.load().refunds) == 2


def test_more_than_was_reclaimed_is_a_warning(two):
    result = mutations.mark_reclaimed("health_insurance", ANSWERED, "100.00", [share(two[1], "100.00")])
    assert any("More was refunded (100.00) than was reclaimed (90.00)" in warning for warning in result["warnings"])
    assert reclaim_of(two[1])["status"] == "refunded"


def test_a_refusal_without_money(two):
    first, second = two
    refusal = {"bill": str(first.id), "refused": "34.50", "reason": "Höchstsatz überschritten"}
    mutations.mark_reclaim_challenged([refusal], ANSWERED)
    [entry] = status.reclaims(bill(first), store.load())
    assert (entry["status"], entry["refused"], entry["reasons"]) == ("refused", "34.50", ["Höchstsatz überschritten"])
    assert reclaim_of(second)["status"] == "submitted"
    [refund] = store.load().refunds
    assert refund.now.amount == 0 and refund.parts[0].amount == 0
    with pytest.raises(MutationError, match="already recorded"):
        mutations.mark_reclaim_challenged([refusal], ANSWERED)
    with pytest.raises(MutationError, match="cannot be refused"):
        mutations.mark_reclaim_challenged([refusal | {"refused": "184.51"}], ANSWERED)


@pytest.mark.parametrize("paid, refused, wanted", [("96.00", "36.40", "partly_refused"), ("0.00", "132.40", "refused"), ("132.40", None, "refunded")])
def test_a_claim_that_was_partly_paid_is_not_called_refused(paid, refused, wanted):
    """David's test 13: 96.00 of 132.40 came, which the list called "refused"."""
    which = file(output(number="L-1", reference="L-1", amount_demanded="132.40", category="bill_medical"))
    mutations.mark_submitted_to_insurer([which.id], date(2027, 1, 5), "health_insurance")
    part = {"bill": which.id, "amount": paid} | ({"refused": refused, "reason": "nicht notwendig"} if refused else {})
    if paid == "0.00":
        mutations.mark_reclaim_challenged([{key: part[key] for key in ("bill", "refused", "reason")}], date(2027, 1, 20))
    else:
        mutations.mark_reclaimed("health_insurance", date(2027, 1, 20), paid, [part])
    assert status.reclaim_status(bill(which), store.load()) == wanted
    found = queries.query_bills(queries.BillFilter(reclaim_status=wanted))["bills"]
    assert [row["bill_id"] for row in found] == [str(which.id)]
