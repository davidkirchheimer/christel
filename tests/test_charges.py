"""What each letter adds to the debt. The control sum decides; if it cannot, David does."""

from datetime import date
from decimal import Decimal

import pytest

from christel import mutations, queries, status, store
from tests.helpers import (
    COLLECTION,
    FINAL_REMINDER,
    INVOICE,
    REMINDER,
    SECOND_REMINDER,
    answer,
    bill,
    fee,
    file,
    scan,
    sums,
    the_bill,
)


def charges(which=None) -> list[tuple[str, str]]:
    return [(charge.type.value, str(charge.amount)) for charge in (bill(which) if which else the_bill()).charges]


def asked(fields, words: str) -> dict:
    result = scan(fields)
    assert result["outcome"] == "pending_review" and words in result["reason"], result
    return result


CORRECTION = INVOICE | {"role": "correction", "issued": "2026-12-01", "refers_to": "PG-2026-0815", "number": "PG-2026-0815-K"}


# --- Fees ----------------------------------------------------------------------------------


def test_a_listed_fee_that_is_not_in_the_sum_is_asked_about():
    """The sum is that of the bill alone, but a fee of 5.00 is listed that nobody knows."""
    file(INVOICE)
    asked(FINAL_REMINDER | {"amount_demanded": "184.50"}, "do not explain the difference")


def test_an_older_letter_is_asked_about_while_the_newest_is_unexplained():
    """Fees of 5.00 and 2.50 are known. A reminder over 7.50 more might repeat them, or add 7.50 that is missing."""
    file(INVOICE)
    newest = FINAL_REMINDER | {"issued": "2027-02-01", "due": None, "fees": [fee("late_fee", "5.00"), fee("late_fee", "2.50")]}
    answer(scan(newest | {"amount_demanded": "199.50"}), charges=newest["fees"])
    asked(REMINDER | {"amount_demanded": "192.00"}, "do not fit together")


def test_a_repeated_fee_is_not_added_again():
    file(INVOICE)
    file(FINAL_REMINDER)
    file(FINAL_REMINDER, issued="2027-01-30", due=None)
    assert charges() == [("principal", "184.50"), ("late_fee", "5.00")]


def test_a_second_fee_of_the_same_amount_is_told_apart_by_the_sum():
    file(INVOICE)
    file(FINAL_REMINDER)
    file(FINAL_REMINDER, issued="2027-01-30", due=None, amount_demanded="194.50", fees=[fee("late_fee", "5.00")] * 2)
    assert charges() == [("principal", "184.50"), ("late_fee", "5.00"), ("late_fee", "5.00")]


def test_only_the_new_fee_is_listed():
    file(INVOICE)
    file(FINAL_REMINDER)
    file(FINAL_REMINDER, issued="2027-01-30", due=None, amount_demanded="197.00", fees=[fee("late_fee", "7.50")])
    assert sums(the_bill())[0] == "197.00"


def test_a_fee_that_may_be_new_or_repeated_is_asked_about():
    """184.50 and a fee of 5.00, of which 5.00 was paid: 189.50 means the old fee unpaid, or a new one."""
    first = file(INVOICE)
    file(FINAL_REMINDER)
    mutations.mark_paid([{"bill": first.id, "amount": "5.00"}], date(2027, 1, 25))
    result = asked(FINAL_REMINDER | {"issued": "2027-01-30", "due": None}, "new, or repeated")
    answer(result, charges=[])
    assert sums(first) == ("189.50", "5.00", "184.50")


def test_a_sum_that_does_not_fit_is_asked_about_with_both_figures():
    file(INVOICE)
    result = asked(REMINDER | {"amount_demanded": "199.90"}, "199.90 EUR")
    assert "184.50 EUR" in result["reason"] and "{'type': 'other', 'amount': '15.40'}" in result["reason"]
    answer(result, charges=[fee("late_fee", "15.40")])
    assert sums(the_bill())[0] == "199.90"


def test_a_lower_demand_never_lowers_the_debt():
    file(INVOICE)
    result = asked(REMINDER | {"amount_demanded": "100.00"}, "does not lower the debt")
    answer(result, charges=[])
    assert sums(the_bill())[0] == "184.50"


def test_a_reminder_after_payment_over_an_unlisted_small_sum_is_asked_about():
    """184.50 is paid; a reminder over 2.50 lists no fee. That is a new debt, not a lower demand."""
    first = file(INVOICE)
    mutations.mark_paid([{"bill": first.id, "amount": "184.50"}], date(2026, 12, 1))
    result = asked(REMINDER | {"amount_demanded": "2.50"}, "2.50 EUR, but 184.50 EUR is owed so far, of which 0.00 EUR")
    assert "{'type': 'other', 'amount': '2.50'}" in result["reason"]
    answer(result, charges=[fee("late_fee", "2.50")])
    assert sums(first) == ("187.00", "184.50", "2.50")


@pytest.mark.parametrize("amount", ["184.50", "200.00"])
def test_a_late_fee_as_high_as_the_bill_is_asked_about(amount):
    file(INVOICE)
    total = str(Decimal("184.50") + Decimal(amount))
    asked(FINAL_REMINDER | {"amount_demanded": total, "fees": [fee("late_fee", amount)]}, "at least as high as the bill")


def test_the_debt_david_did_not_accept_stays_visible():
    first = file(INVOICE)
    answer(scan(REMINDER | {"amount_demanded": "199.90"}), charges=[])
    [item] = queries.query_bills()["outstanding"]["to_transfer"]
    assert item["open"] == "184.50" and any("199.90 EUR" in w and "not explained" in w for w in item["warnings"])
    mutations.mark_paid([{"bill": first.id, "amount": "184.50"}], date(2026, 12, 20))
    [suspicious] = queries.query_bills()["paid_but_still_demanded"]
    assert suspicious["bill_id"] == str(first.id)


def test_a_new_bill_with_fees_keeps_them_apart():
    file(FINAL_REMINDER)
    assert charges() == [("principal", "184.50"), ("late_fee", "5.00")]


def test_several_reminders_are_one_debt():
    for fields in (INVOICE, REMINDER, SECOND_REMINDER):
        file(fields)
    assert charges() == [("principal", "184.50")] and len(the_bill().letters) == 3


def test_a_collector_who_lumps_everything_together_is_asked_about():
    file(INVOICE)
    file(FINAL_REMINDER)
    result = asked(COLLECTION | {"fees": [fee("collection_fee", "37.40")]}, "do not explain the difference")
    answer(result, charges=[fee("collection_fee", "32.40")])
    assert sums(the_bill())[0] == "221.90"


def test_a_letter_may_list_all_fees_and_demand_only_the_rest():
    """After 184.50 + 5.00 were paid, the collector demands 32.40, but lists 5.00 + 32.40."""
    first = file(INVOICE)
    file(FINAL_REMINDER)
    mutations.mark_paid([{"bill": first.id, "amount": "189.50"}], date(2027, 1, 30))
    file(COLLECTION, amount_demanded="32.40")
    assert sums(first) == ("221.90", "189.50", "32.40")


def test_the_same_letter_without_its_bill_is_asked_about():
    result = asked(COLLECTION | {"amount_demanded": "32.40"}, "What did the bill itself cost?")
    answer(result, charges=[fee("principal", "184.50"), fee("late_fee", "5.00"), fee("collection_fee", "32.40")])
    assert sums(the_bill())[0] == "221.90"


# --- Corrections ------------------------------------------------------------------------------


@pytest.mark.parametrize("order", [(INVOICE, CORRECTION), (CORRECTION, INVOICE)])
@pytest.mark.parametrize("amount", ["150.00", "200.00"])
def test_a_correction_replaces_the_principal_in_either_order(order, amount):
    first, second = (fields | ({"amount_demanded": amount} if fields is CORRECTION else {}) for fields in order)
    file(first)
    result = scan(second)
    if result["outcome"] == "pending_review":
        answer(result, bill_id=str(the_bill().id))
    assert charges() == [("principal", amount)] and len(the_bill().letters) == 2


def test_the_newest_correction_wins_whenever_it_arrives():
    file(INVOICE)
    file(CORRECTION, issued="2026-12-10", due=None, amount_demanded="140.00", number="K-2")
    file(CORRECTION, issued="2026-12-01", due=None, amount_demanded="150.00", number="K-1")
    assert charges() == [("principal", "140.00")]


def test_a_correction_leaves_fees_alone():
    file(INVOICE)
    file(FINAL_REMINDER)
    file(CORRECTION, issued="2027-02-01", due=None, amount_demanded="150.00")
    assert charges() == [("late_fee", "5.00"), ("principal", "150.00")]


def test_the_old_principal_stays_readable():
    first = file(INVOICE)
    file(CORRECTION, amount_demanded="150.00")
    stored = bill(first).stored.charges
    assert [str(charge.amount) for charge in stored] == ["184.50", "150.00"] and stored[1].replaces == stored[0].id


# --- The control sum -------------------------------------------------------------------------------


def test_a_crossed_letter_is_explained_and_an_unknown_sum_is_not():
    first = file(INVOICE)
    mutations.mark_paid([{"bill": first.id, "amount": "84.50"}], date(2026, 12, 10))
    file(REMINDER)  # written after the payment, but it does not know it
    assert status.control(bill(first))[1] is True
    [note] = status.notes(bill(first), status.account(bill(first)))
    assert "184.50 EUR" in note and "100.00 EUR is open" in note and "crossed" in note
    assert store.load().bills[0].principal.amount == Decimal("184.50")


@pytest.mark.parametrize("issued", ["2026-11-01", "2026-11-12"])
def test_a_misdated_reminder_does_not_hide_a_fee(issued):
    """Its printed or misread date lies before the invoice's, and the bill is already paid."""
    first = file(INVOICE)
    mutations.mark_paid([{"bill": first.id, "amount": "184.50"}], date(2026, 12, 1))
    file(FINAL_REMINDER, issued=issued, due=None)
    assert sums(first) == ("189.50", "184.50", "5.00")


def test_a_reminder_from_before_the_correction_adds_nothing():
    first = file(INVOICE)
    file(REMINDER)
    file(CORRECTION, issued="2026-12-28", due=None, amount_demanded="150.00")
    assert sums(first)[0] == "150.00"
    assert file(SECOND_REMINDER, amount_demanded="150.00").id == first.id
    assert sums(first)[0] == "150.00"
