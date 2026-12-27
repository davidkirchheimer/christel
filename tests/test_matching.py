"""Which bill a letter belongs to: linked only if it is certain, otherwise David is asked."""

from datetime import date

import pytest

from christel import matching, status, store
from christel.errors import IngestError
from tests.helpers import (
    COLLECTION,
    INVOICE,
    PRACTICE,
    REMINDER,
    answer,
    bill,
    fee,
    file,
    iban,
    output,
    scan,
    sums,
    the_bill,
)

BILL = output(issuer="Praxis Müller", number="R 1", reference="R 1", issued="2026-01-10", due=None, amount_demanded="100.00")
LATER = BILL | {"role": "reminder", "number": None, "refers_to": "R-1", "reference": "R-1", "issued": "2026-02-10"}


def asked(result) -> list[str]:
    assert result["outcome"] == "pending_review", result
    return [candidate["bill_id"] for candidate in result["candidates"]]


def open_total() -> str:
    return str(status.total(status.account(found).open for found in store.load().bills))


def test_a_reminder_with_the_same_number_creditor_and_person_is_linked():
    first = file(BILL)
    assert scan(LATER)["bill"]["bill_id"] == str(first.id)


def test_a_reminder_may_put_the_invoice_number_in_either_field():
    first = file(BILL)
    assert scan(LATER | {"number": "R-1", "refers_to": None})["bill"]["bill_id"] == str(first.id)


@pytest.mark.parametrize(
    "overrides",
    [
        {"refers_to": None, "reference": None},
        {"refers_to": "R-2", "reference": None},
        {"issuer": "Inkasso Nord"},
        {"issuer": "Dr. med. Müller"},
        {"addressee": "christel"},
        {"role": "other", "amount_demanded": None},
        {"refers_to": None, "reference": None, "amount_demanded": "105.00"},
    ],
)
def test_an_uncertain_later_letter_is_asked_about(overrides):
    first = file(BILL)
    assert asked(scan(LATER | overrides)) == [str(first.id)]


def test_the_same_number_on_two_bills_is_asked_about():
    first = file(BILL)
    second = bill(answer(scan(BILL), new_bill=True)["bill"]["bill_id"])
    assert set(asked(scan(LATER))) == {str(first.id), str(second.id)}


def test_a_collection_letter_joins_through_the_number_and_creditor_it_names():
    first = file(INVOICE)
    assert scan(COLLECTION)["bill"]["bill_id"] == str(first.id)


@pytest.mark.parametrize("missing", [{"refers_to": None}, {"creditor": "Ganz Andere Praxis"}])
def test_a_collection_letter_without_a_certain_match_is_asked_about(missing):
    first = file(INVOICE)
    assert asked(scan(COLLECTION | missing)) == [str(first.id)]


def test_a_later_letter_from_the_same_collector_needs_only_his_file_number():
    first = file(INVOICE)
    file(COLLECTION, issued="2026-12-10", due=None)
    more = COLLECTION | {"refers_to": None, "issued": "2026-12-20", "due": None}
    assert scan(more)["bill"]["bill_id"] == str(first.id)


# --- Payment references -----------------------------------------------------------------------


def test_a_reference_alone_finds_its_bill():
    first = file(BILL, reference="KD-5/1")
    assert scan(LATER | {"refers_to": None, "reference": "KD 5/1"})["bill"]["bill_id"] == str(first.id)


def test_the_same_reference_on_two_bills_is_not_certain():
    file(BILL, reference="KD-5")
    file(BILL, number="R-9", reference="KD-5", issued="2026-01-20", amount_demanded="60.00")
    assert len(asked(scan(LATER | {"refers_to": None, "reference": "KD-5"}))) == 2
    assert scan(LATER | {"reference": "KD-5"})["outcome"] == "filed"  # the invoice number decides


def test_a_number_and_a_reference_that_name_different_bills_are_asked_about():
    first = file(BILL)
    second = file(BILL, number="R-9", reference="R-9", issued="2026-01-20", amount_demanded="60.00")
    assert set(asked(scan(LATER | {"reference": "R-9"}))) == {str(first.id), str(second.id)}


# --- Second copies and the same treatment ----------------------------------------------------------

RECEIPT = dict(role="receipt", issued="2026-04-20", due=None, number=None, reference=None, payment_method=None)
RESCAN = dict(issued="2026-04-08", number=None, reference=None)
DUNNED = dict(role="reminder", issued="2026-06-01", due=None, number=None, reference=None)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({}, {}),
        ({}, RECEIPT),
        (RECEIPT, {}),
        ({}, RECEIPT | {"number": "OTHER-1"}),
        (RECEIPT | {"number": "OTHER-1"}, {}),
        ({}, RESCAN),
        (RESCAN, {}),
        ({}, DUNNED),
        (DUNNED, {}),
        (DUNNED | {"amount_demanded": "1274.56"}, {}),
        (DUNNED | {"refers_to": "M-99"}, {}),
        ({}, {"role": "other"}),
    ],
)
def test_possibly_the_same_treatment_is_asked_in_either_order(first, second):
    filed = file(**first)
    assert asked(scan(output(**second))) == [str(filed.id)]


def test_two_numbered_bills_of_the_same_amount_are_two_debts():
    file()
    file(number="ZX-4712", reference="ZX-4712", issued="2026-04-10")
    assert open_total() == "2469.12"


def test_a_misread_number_on_the_same_day_is_asked_about():
    file()
    result = scan(output(number="ZX-4717", reference="ZX-4717"))
    assert asked(result) and "ZX-4711" in result["reason"] and "ZX-4717" in result["reason"]
    assert scan(output(number="ZX-9", reference="ZX-9", issued="2026-04-10"))["outcome"] == "filed"


def test_two_bills_over_one_sum_and_day_are_kept_apart_by_their_creditor():
    file()
    assert scan(output(issuer="Labor Ost", number="LO-1", reference="LO-1"))["outcome"] == "filed"


def test_unrelated_and_recurring_bills_are_new():
    file(BILL)
    assert scan(BILL | {"number": "R-2", "reference": "R-2", "issued": "2026-02-10"})["outcome"] == "filed"
    assert scan(BILL | {"issuer": "Stadtwerke", "amount_demanded": "7.00", "number": None, "reference": None})["outcome"] == "filed"


# --- A reminder whose invoice is missing --------------------------------------------------------------


def test_a_reminder_without_its_invoice_is_an_unpaid_debt():
    result = scan(REMINDER | {"issued": "2026-12-18", "due": None})
    assert result["outcome"] == "filed" and any("invoice is missing" in warning for warning in result["warnings"])
    item = status.outstanding_item(the_bill(), store.load())
    assert (item["open"], item["creditor"]) == ("184.50", PRACTICE) and "the invoice" in item["missing"]


@pytest.mark.parametrize("number", ["PG-2026-0815", None, "M-1"])
def test_the_late_invoice_is_asked_about_and_joins(number):
    orphan = file(REMINDER, amount_demanded="189.50", due=None)
    result = scan(INVOICE | {"number": number, "reference": number})
    if number == "M-1":  # another number and amount: another bill
        assert result["outcome"] == "filed"
        return
    assert asked(result) == [str(orphan.id)] and "without its invoice" in result["reason"]
    again = answer(result, bill_id=str(orphan.id))
    assert "difference of 5.00 EUR a late fee?" in again["reason"]
    answer(again, charges=[fee("principal", "184.50"), fee("late_fee", "5.00")])
    now = the_bill()
    assert [(charge.type.value, str(charge.amount)) for charge in now.charges] == [("principal", "184.50"), ("late_fee", "5.00")]
    assert sums(now)[0] == "189.50"
    assert not any("missing" in note for note in status.notes(now, status.account(now)))


def test_an_unrelated_bill_is_not_the_missing_invoice():
    file(REMINDER, due=None)
    assert scan(INVOICE | {"number": "PG-5000", "reference": "PG-5000", "amount_demanded": "80.00"})["outcome"] == "filed"
    assert open_total() == "264.50"


def test_a_reminder_without_a_number_does_not_question_later_bills():
    phone = dict(category="bill", issuer="Telekom", due=None)
    file(**phone, role="reminder", amount_demanded="50.00", number=None, reference=None, issued="2026-01-02")
    for month in range(1, 6):
        later = phone | dict(amount_demanded=f"{30 + month}.00", issued=f"2026-0{month}-15")
        assert scan(output(**later, number=f"T{month}", reference=f"T{month}"))["outcome"] == "filed"
    earlier = phone | dict(amount_demanded="45.00", issued="2025-12-01")
    assert asked(scan(output(**earlier)))
    same = phone | dict(amount_demanded="50.00", issued="2026-02-20", number="T9", reference="T9")
    assert asked(scan(output(**same)))  # one of the dates may be misread


# --- Spelling -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Praxis Dr. Müller", "DR MUELLER"),
        ("Praxis Dr. Müller", "Dr. Muller"),
        ("Dr. Böhm", "Praxis Boehm"),
        ("Bäckerei Käfer", "Baeckerei Kaefer"),
        ("Zahnarztpraxis Weiß", "Zahnarzt Weiss"),
        ("Physiotherapie-Zentrum", "PHYSIOTHERAPIEZENTRUM"),
        ("Physiotherapie-Zentrum Köln", "PHYSIOTHERAPIEZENTRUM KOELN"),
        ("Physio Therapie Nord", "Physiotherapie"),
    ],
)
def test_spellings_of_one_name(a, b):
    assert matching.similar_vendor(a, b) and matching.similar_vendor(b, a)
    first = file(issuer=a)
    assert asked(scan(output(**RECEIPT | {"issuer": b}))) == [str(first.id)]


def test_different_names_stay_different():
    for a, b in [("Stadtwerke Köln", "Telekom"), ("Praxis Dr. Müller", "Praxis Dr. Weiß"), ("Obi", "Mobil")]:
        assert not matching.similar_vendor(a, b)


def test_numbers_are_not_folded_like_names():
    assert matching.normalize_identifier("AE-1") != matching.normalize_identifier("A-1")


# --- What an answer may not do ----------------------------------------------------------------------------


def test_a_bill_cannot_span_two_people():
    first = file(BILL, addressee="christel")
    waiting = scan(LATER)
    with pytest.raises(IngestError, match="is for david, but the bill is for christel"):
        answer(waiting, bill_id=str(first.id))
    assert answer(waiting, bill_id=str(first.id), addressee="christel")["outcome"] == "filed"


def test_a_second_invoice_cannot_join_a_bill():
    first = file(BILL)
    waiting = scan(BILL | {"number": None, "reference": None})
    with pytest.raises(IngestError, match="already has its invoice.*duplicate_of"):
        answer(waiting, bill_id=str(first.id))
    assert open_total() == "100.00"
    assert answer(waiting, new_bill=True)["outcome"] == "filed"


def test_another_currency_cannot_join_a_bill():
    first = file(BILL)
    with pytest.raises(IngestError, match="only one currency"):
        answer(scan(LATER | {"currency": "CHF"}), bill_id=str(first.id))


def test_an_unknown_bill_is_refused():
    file(BILL)
    with pytest.raises(IngestError, match="there is no bill"):
        answer(scan(LATER | {"refers_to": "R-2", "reference": None}), bill_id="00000000-0000-4000-8000-000000000000")


def test_a_reminder_of_a_paid_bill_leaves_nothing_open():
    from christel import mutations

    first = file(BILL)
    mutations.mark_paid([{"bill": first.id, "amount": "100.00"}], date(2026, 2, 5))
    result = scan(LATER)
    assert sums(first)[2] == "0.00" and any("crossed in the post" in warning for warning in result["warnings"])


def test_a_changed_account_of_another_bill_is_a_warning():
    file(BILL)
    result = scan(BILL | {"number": "R-7", "reference": "R-7", "issued": "2026-02-01", "amount_demanded": "50.00", "iban": iban(666)})
    assert any("CHANGED PAYEE" in warning for warning in result["warnings"])
