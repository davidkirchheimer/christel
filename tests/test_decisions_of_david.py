"""The seven gaps that David closed on 2026-12-26 (PLAN.md, "Gaps closed by David"), with his figures."""

from datetime import date

import pytest

from christel import amend, config, mutations, queries, recovery, store
from christel.errors import IngestError, MutationError
from tests.helpers import (
    COLLECTION,
    COLLECTOR,
    FINAL_REMINDER,
    INVOICE,
    PRACTICE,
    REMINDER,
    answer,
    assert_consistent,
    bill,
    confirmed,
    fee,
    file,
    paper,
    scan,
    sums,
    the_bill,
)


def item() -> dict:
    [only] = queries.query_bills()["outstanding"]["to_transfer"]
    return only


def charges() -> list[tuple[str, str]]:
    return [(charge.type.value, str(charge.amount)) for charge in the_bill().charges]


def test_1_a_difference_explained_by_transfers_is_filed_and_said():
    first = file(INVOICE)
    mutations.mark_paid([{"bill": first.id, "amount": "100.00"}], date(2027, 1, 10))
    result = scan(FINAL_REMINDER)
    assert result["outcome"] == "filed" and sums(first) == ("189.50", "100.00", "89.50")
    for warnings in (result["warnings"], item()["warnings"]):
        assert any("189.50 EUR" in w and "89.50 EUR is open" in w and "100.00 EUR of" in w for w in warnings)


@pytest.mark.parametrize("amount", ["150.00", "190.00"])
def test_1_any_other_difference_waits_for_david(amount):
    first = file(INVOICE)
    mutations.mark_paid([{"bill": first.id, "amount": "100.00"}], date(2027, 1, 10))
    assert scan(FINAL_REMINDER | {"fees": [], "amount_demanded": amount})["outcome"] == "pending_review"
    assert len(bill(first).letters) == 1


LATE = REMINDER | {"issued": "2027-02-20", "due": "2027-02-28", "amount_demanded": "221.90"}


def test_2_two_who_demand_the_same_money():
    first = file(INVOICE)
    file(COLLECTION)
    result = scan(LATE)
    assert result["outcome"] == "filed"
    for warnings in (result["warnings"], item()["warnings"]):
        [asked] = [warning for warning in warnings if warning.startswith("WHOM TO PAY?")]
        assert PRACTICE in asked and COLLECTOR in asked
    assert {choice["payee"] for choice in item()["whom_to_pay"]} == {PRACTICE, COLLECTOR}
    assert (item()["pay"]["payee"], item()["pay"]["iban"], item()["pay"]["reference"]) == (None, None, None)
    assert item()["missing"] == ["whom to pay"]
    [row] = queries.query_bills()["bills"]
    paid = mutations.mark_paid([{"bill": first.id, "amount": "10.00", "paid_to": COLLECTOR}], date(2027, 2, 24))
    for one in (row, paid["bills"][0]):  # in every list, not only in the one he pays from
        assert {choice["payee"] for choice in one["whom_to_pay"]} == {PRACTICE, COLLECTOR}
    with pytest.raises(MutationError, match="Ask David whom he paid"):
        mutations.mark_paid([{"bill": first.id, "amount": "1.00"}], date(2027, 2, 25))

    letters = {letter.role.value: letter.id for letter in bill(first).letters}
    for role, payee, reference in (("collection", COLLECTOR, "INK-99321"), ("reminder", PRACTICE, "PG-2026-0815")):
        confirmed(amend.correct_record, first.id, {"whom_to_pay": str(letters[role])}, "am Telefon geklärt")
        assert (item()["pay"]["payee"], item()["pay"]["reference"]) == (payee, reference)
        assert "whom_to_pay" not in item() and not any("WHOM" in warning for warning in item()["warnings"])
    with pytest.raises(MutationError, match="demands money"):
        amend.correct_record(first.id, {"whom_to_pay": str(first.id)}, "x")

    file(COLLECTION, number="INK-99321-2", issued="2027-02-27", due=None)  # the other side again: ask again
    assert len(item()["whom_to_pay"]) == 2
    assert_consistent()


def test_2_a_letter_from_before_the_handover_is_no_rival():
    file(COLLECTION)
    file(FINAL_REMINDER)
    assert "whom_to_pay" not in item() and item()["pay"]["payee"] == COLLECTOR


def test_3_the_reminder_first_and_the_invoice_later():
    file(REMINDER, amount_demanded="72.80")
    result = scan(INVOICE | {"amount_demanded": "67.80"})
    again = answer(result, bill_id=str(the_bill().id))
    assert again["outcome"] == "pending_review"
    assert "difference of 5.00 EUR a late fee?" in again["reason"]
    assert "{'type': 'principal', 'amount': '67.80'}, {'type': 'late_fee', 'amount': '5.00'}" in again["reason"]
    answer(again, charges=[fee("principal", "67.80"), fee("late_fee", "5.00")])
    assert charges() == [("principal", "67.80"), ("late_fee", "5.00")]


def test_4_only_the_increase_of_the_interest_is_new():
    file(INVOICE)
    file(COLLECTION, amount_demanded="188.62", fees=[fee("interest", "4.12")])
    later = COLLECTION | {"issued": "2027-02-24", "due": None, "amount_demanded": "191.30", "fees": [fee("interest", "6.80")]}
    result = scan(later)
    assert result["outcome"] == "pending_review" and "4.12" in result["reason"] and "6.80" in result["reason"]
    assert "[{'type': 'interest', 'amount': '2.68'}]" in result["reason"]
    answer(result, charges=[fee("interest", "2.68")])
    assert sums(the_bill())[0] == "191.30"


@pytest.mark.parametrize("none", [None, "none"])
def test_5_david_may_say_that_there_is_no_iban(none):
    answer(scan(INVOICE | {"iban": "DE12 3456"}), iban=none)
    assert the_bill().letters[0].pay_to.iban is None
    assert "IBAN" in item()["missing"] and any(warning.startswith("IBAN missing") for warning in item()["warnings"])


def test_5_a_receipt_is_never_asked_about_its_iban():
    receipt = INVOICE | {"role": "receipt", "payment_method": None, "iban": "DE12 3456", "uncertain_fields": ["iban"]}
    assert scan(receipt)["outcome"] == "filed"


ORDER = COLLECTION | {"role": "court_order", "issuer": "Amtsgericht Beispielstadt", "number": "26-1", "issued": "2027-02-12", "due": None}


@pytest.mark.parametrize(
    ("delivered", "printed", "last_day"),
    [
        ("2027-02-13", None, "2027-02-27"),  # a Saturday
        ("2027-02-16", "2027-02-28", "2027-02-28"),
        ("2027-02-16", "2027-03-15", "2027-03-02"),
        (None, None, "2027-02-26"),
        (None, "2027-03-15", "2027-02-26"),
    ],
)
def test_6_a_court_orders_deadline_is_the_earliest_day(delivered, printed, last_day):
    file(ORDER, object_by=printed)
    letter = the_bill().letters[0]
    if delivered:
        confirmed(amend.correct_record, letter.id, {"delivered": delivered}, "steht auf dem Umschlag")
        assert the_bill().letters[0].delivered == date.fromisoformat(delivered)
    [deadline] = queries.query_bills()["deadlines_to_object"]
    assert deadline["object_by"] == last_day and ("warning" in deadline) is (delivered is None)


def test_6_the_delivery_date_is_kept_wherever_the_letter_is():
    other = file(INVOICE | {"issuer": "Labor Beispiel", "number": "L-1", "reference": "L-1", "amount_demanded": "20.00"})
    waiting = scan(ORDER | {"confidence": 0.2})
    answer(waiting, delivered="2027-02-15", new_bill=True)
    letter = store.load().bills[1].letters[0]
    confirmed(amend.correct_record, letter.id, {"bill_id": str(other.id), "charges": []}, "x")
    config.documents_json_path().unlink()
    recovery.rebuild(write=True)
    assert bill(other).letters[-1].delivered == date(2027, 2, 15)


@pytest.mark.parametrize(("role", "day"), [("invoice", "2027-02-15"), ("court_order", "2027-02-01"), ("court_order", "2027-03-05")])
def test_6_an_impossible_delivery_date_is_refused(role, day):
    waiting = scan(ORDER | {"role": role, "confidence": 0.2})
    with pytest.raises(IngestError, match="delivered"):
        answer(waiting, delivered=day)


def test_papers_say_who_wrote_them():
    filed = scan(paper(issuer="Krankenversicherung Beispiel AG", title="Ablehnung der Erstattung"))["document"]
    assert filed["filed_path"].endswith("/paper/david/2024-03-01_krankenversicherung-beispiel_ablehnung-der-erstattung.pdf")
    assert store.load().papers[0].now.issuer == "Krankenversicherung Beispiel AG"


def test_a_folder_has_no_legal_form_and_the_invoice_number_that_a_later_letter_names():
    found = file(COLLECTION, creditor="Physiotherapie Grünspecht GmbH")
    assert found.stored.folder == "physiotherapie-gruenspecht_pg-2026-0815"
