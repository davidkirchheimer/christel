"""Transfers: several per bill until it is paid off, each with an exact amount, none counted twice."""

import itertools
import json
from datetime import date
from decimal import Decimal

import pytest
from filelock import FileLock, Timeout

from christel import (
    atomic,
    bank,
    config,
    filing,
    mutations,
    naming,
    pdf_sync,
    queries,
    status,
    store,
)
from christel.errors import IngestError, MutationError
from tests.helpers import (
    COLLECTION,
    EXAMPLE,
    FINAL_REMINDER,
    INVOICE,
    REMINDER,
    answer,
    assert_consistent,
    bill,
    fee,
    file,
    iban,
    output,
    pdf_hashes,
    scan,
    sums,
    the_bill,
)

DAY = date(2027, 2, 20)


def lock_is_held() -> bool:
    try:
        with FileLock(config.lock_path(), timeout=0):
            return False
    except Timeout:
        return True


def pay(which, amount=None, on=DAY, **more):
    flags = {name: more.pop(name) for name in ("more_than_owed", "prepaid", "another_one") if name in more}
    how = {"amount": amount} if amount else {"everything_open": True}
    return mutations.mark_paid([{"bill": which.id} | how | more], on, **flags)


def refused(match, *args, **more):
    path = config.documents_json_path()
    before = path.read_bytes()
    with pytest.raises(MutationError, match=match) as error:
        pay(*args, **more)
    assert "Nothing was changed" in str(error.value) and path.read_bytes() == before


def item(which=None) -> dict | None:
    return status.outstanding_item(bill(which) if which else the_bill(), store.load())


# --- One bill, several transfers --------------------------------------------------------------


@pytest.fixture
def whole():
    """David's example: five letters, three charges, 221.90."""
    for fields in EXAMPLE.values():
        file(fields)
    return the_bill()


@pytest.mark.parametrize(
    "amounts",
    [["221.90"], ["184.50", "5.00", "32.40"], ["37.40", "184.50"], ["0.01", "221.89"], ["50.00", "50.00", "50.00", "71.90"]],
)
def test_transfers_add_up_until_the_bill_is_paid_off(whole, amounts):
    files, left = pdf_hashes(), Decimal("221.90")
    for number, amount in enumerate(amounts):
        assert Decimal(item()["open"]) == left
        assert item()["pay"]["amount"] == str(left)
        pay(whole, amount, date(2027, 2, 11 + number))
        left -= Decimal(amount)
    assert left == 0 and item() is None and sums(whole) == ("221.90", "221.90", "0.00")
    assert pdf_hashes() == files
    refused("more than the 0.00 EUR that is open", whole, "221.90")


def test_everything_open_is_calculated_shown_and_stored(whole):
    pay(whole, "100.00")
    result = pay(whole)
    assert result["recorded"][0]["amount"] == "121.90" and str(bill(whole).transfers[1].amount) == "121.90"
    refused("nothing is open", whole)


@pytest.mark.parametrize("order", list(itertools.permutations(["bill", "fee", "reminder"])))
def test_a_transfer_fits_wherever_it_falls(order):
    """184.50 paid before the fee is known, between, or after it: 5.00 stays open."""
    file(INVOICE)
    for step in order:
        if step == "bill":
            pay(the_bill(), "184.50", date(2027, 1, 25))
        else:
            scan(FINAL_REMINDER if step == "fee" else REMINDER)
    assert sums(the_bill()) == ("189.50", "184.50", "5.00")


def test_a_letter_written_after_a_part_payment_may_demand_only_the_rest():
    first = file(INVOICE)
    pay(first, "100.00", date(2026, 12, 1))
    result = scan(REMINDER | {"amount_demanded": "84.50"})
    assert result["outcome"] == "filed" and sums(first) == ("184.50", "100.00", "84.50")
    assert not any("not explained" in warning for warning in result["warnings"])
    more = scan(FINAL_REMINDER | {"amount_demanded": "89.50"})
    assert more["outcome"] == "filed" and sums(first) == ("189.50", "100.00", "89.50")


def test_paying_only_the_fee_leaves_the_bill_open():
    file(INVOICE)
    file(FINAL_REMINDER)
    pay(the_bill(), "5.00")
    assert sums(the_bill()) == ("189.50", "5.00", "184.50")


def test_a_fee_that_arrives_after_payment_is_open_again():
    first = file(INVOICE)
    pay(first, "184.50", date(2026, 12, 20))
    result = scan(FINAL_REMINDER)
    assert result["outcome"] == "filed" and item()["open"] == "5.00"
    assert any("189.50 EUR" in w and "5.00 EUR is open" in w and "184.50 EUR" in w for w in result["warnings"])
    pay(first)
    assert item() is None


def test_more_than_is_open_needs_davids_word(whole):
    refused("more than the 221.90 EUR", whole, "221.91")
    for not_a_yes in ("yes", 1):
        refused("more_than_owed", whole, "221.91", more_than_owed=not_a_yes)
    assert any("0.01 EUR more than owed" in w for w in pay(whole, "221.91", more_than_owed=True)["warnings"])
    report = queries.query_bills()["outstanding"]
    assert report["to_transfer"] == [] and report["paid_too_much"][0]["open"] == "-0.01"
    refused("only 0.01 EUR was paid too much", whole, "-0.02")
    pay(whole, "-0.01")  # the creditor sent it back
    assert item() is None


def test_the_same_transfer_twice_on_one_day_needs_davids_word(whole):
    pay(whole, "50.00")
    refused("already recorded", whole, "50.00")
    pay(whole, "50.00", another_one=True)
    pay(whole, "50.00", date(2027, 2, 21))
    assert sums(whole)[1] == "150.00"


def test_the_same_sum_to_somebody_else_or_with_another_reference_is_no_double_entry():
    """100.00 to the practice and 100.00 to the collection company on one day (PLAN.md, decision 22)."""
    for letter in (INVOICE, REMINDER):
        file(letter)
    which = the_bill()
    first = pay(which, "100.00")["bills"]  # with the practice's reference
    assert first and which.id == the_bill().id
    refused("already recorded", which, "100.00", more_than_owed=True)
    for letter in (FINAL_REMINDER, COLLECTION):
        file(letter)
    pay(which, "100.00")
    assert [(t.paid_to, t.reference) for t in the_bill().transfers][1] == ("Inkasso Beispiel GmbH", "INK-99321")
    refused("already recorded", which, "100.00", more_than_owed=True)
    assert sums(which)[1:] == ("200.00", "21.90")


def test_an_unknown_reference_does_not_count_as_different():
    which = file(output(reference=None, amount_demanded="90.00"))
    pay(which, "20.00")
    refused("already recorded", which, "20.00", reference="PG-1")
    pay(which, "30.00", reference="PG-1")
    refused("already recorded", which, "30.00", reference="pg 1")
    pay(which, "30.00", reference="PG-2")
    pay(which, "20.00", paid_to="Inkasso Beispiel GmbH", more_than_owed=True)


def test_dates_are_checked(whole):
    refused("in the future", whole, "1.00", on=date(2099, 1, 1))
    refused("only issued on 2026-11-12", whole, "1.00", on=date(2026, 11, 11))
    for not_a_yes in (False, "yes", 1):
        refused("prepaid", whole, "1.00", on=date(2026, 11, 11), prepaid=not_a_yes)
    pay(whole, "1.00", date(2026, 11, 11), prepaid=True)


@pytest.mark.parametrize("amount", ["1.234,56", "1.234", "NaN", "abc", "10.005", ""])
def test_only_plain_amounts_are_accepted(whole, amount):
    with pytest.raises(MutationError, match="Nothing was changed"):
        mutations.mark_paid([{"bill": whole.id, "amount": amount}], DAY)


@pytest.mark.parametrize("wrong", [{}, {"amount": "1.00", "everything_open": True}, {"everything_open": "yes"}, {"amount": "0.00"}])
def test_either_an_amount_or_everything(whole, wrong):
    with pytest.raises(MutationError):
        mutations.mark_paid([{"bill": whole.id} | wrong], DAY)
    assert not the_bill().transfers


def test_everything_open_is_refused_if_the_newest_demand_is_not_explained():
    first = file(INVOICE)
    answer(scan(FINAL_REMINDER | {"fees": [], "amount_demanded": "199.50"}), charges=[fee("late_fee", "5.00")])
    refused("199.50 EUR, which is not explained", first)
    pay(first, "189.50")


# --- What a transfer stores ---------------------------------------------------------------------


def test_a_transfer_stores_payee_and_reference_of_its_time():
    first = file(INVOICE, payee="Abrechnungsstelle Beispiel")
    file(COLLECTION)
    pay(first, "50.00", date(2027, 1, 5))  # before the collector wrote
    pay(first, "50.00", DAY)
    pay(first, "10.00", DAY, reference="KD-7", paid_to="Jemand", note="bar")
    stored = [(t.paid_to, t.reference, t.note) for t in bill(first).transfers]
    assert stored == [
        ("Abrechnungsstelle Beispiel", "PG-2026-0815", None),
        ("Inkasso Beispiel GmbH", "INK-99321", None),
        ("Jemand", "KD-7", "bar"),
    ]
    for reference in ("PG-2026-0815", "ink-99321", "KD-7", "SEPA UEBERW. INK 99321 VOM 20.02."):
        where = queries.BillFilter(reference=reference)
        assert queries.query_bills(where)["count"] == 1


# --- Several bills at once -------------------------------------------------------------------------


def test_two_bills_are_two_transfers_in_one_write(monkeypatch):
    first, second = file(INVOICE), file(output())
    writes, real = [], store.save
    monkeypatch.setattr(store, "save", lambda state: (writes.append(1), real(state))[1])
    mutations.mark_paid([{"bill": first.id, "amount": "1.00"}, {"bill": second.id, "amount": "2.00"}], DAY)
    assert len(writes) == 1 and (sums(first)[1], sums(second)[1]) == ("1.00", "2.00")


def test_a_batch_is_all_or_nothing():
    first, second = file(INVOICE), file(output())
    before = config.documents_json_path().read_bytes()
    good = {"bill": first.id, "amount": "1.00"}
    for bad in (
        {"bill": "00000000-0000-4000-8000-000000000000", "amount": "1.00"},
        {"bill": "x", "amount": "1.00"},
        {"bill": second.id, "amount": "9999.00"},
        {"bill": first.id, "amount": "2.00"},
    ):
        with pytest.raises(MutationError, match="Nothing was changed"):
            mutations.mark_paid([good, bad], DAY)
    with pytest.raises(MutationError, match="No bill"):
        mutations.mark_paid([], DAY)
    assert config.documents_json_path().read_bytes() == before


def test_the_id_of_a_letter_names_its_bill():
    first = file(INVOICE)
    with pytest.raises(MutationError, match=f"letter of the bill {first.id}"):
        mutations.mark_paid([{"bill": first.letters[0].id, "amount": "1.00"}], DAY)


def test_everything_is_read_and_written_under_the_lock(monkeypatch):
    first = file(INVOICE)
    seen = []
    for name in ("load", "save"):
        real = getattr(store, name)
        monkeypatch.setattr(store, name, lambda *a, _n=name, _r=real: (seen.append((_n, lock_is_held())), _r(*a))[1])
    letter = str(first.letters[0].id)
    for change in (
        lambda: pay(first, "1.00"),
        lambda: mutations.mark_submitted_to_insurer([first.id], DAY, "health_insurance"),
        lambda: mutations.mark_reclaim_challenged([{"bill": first.id, "refused": "1.00", "reason": "x"}], DAY),
        lambda: mutations.mark_reclaimed("health_insurance", DAY, "1.00"),
    ):
        change()
        assert seen == [("load", True), ("save", True)]
        seen.clear()
    mutations.resync_pdf_metadata([letter])
    assert seen == [("load", True)]
    seen.clear()
    scan(output())
    assert seen[-2:] == [("load", True), ("save", True)]


# --- Discounts, credits, receipts ----------------------------------------------------------------------


def test_a_discount_settles_the_bill_only_if_david_says_so():
    first = file(INVOICE, discount_terms="2 % Skonto bis 22.11.2026")
    assert item()["discount_terms"] == ["2 % Skonto bis 22.11.2026"]
    pay(first, "180.81")
    assert item()["open"] == "3.69"
    refused("nothing would be left to waive", first, "3.69", waive_rest=True)
    pay(first, "3.00", waive_rest=True)
    assert item() is None and sums(first) == ("184.50", "183.81", "0.00")
    [waived] = bill(first).waivers
    assert (str(waived.amount), waived.transfer) == ("0.69", bill(first).transfers[1].id)


def credit_note(amount="34.50", **more):
    return INVOICE | {"role": "credit_note", "number": "GS-1", "refers_to": "PG-2026-0815", "issued": "2026-12-01", "due": None, "amount_demanded": amount, "iban": None, "reference": None, "payment_method": None} | more


def test_a_credit_note_lowers_the_debt_only_when_david_confirms_it():
    first = file(INVOICE)
    waiting = scan(credit_note())
    assert waiting["outcome"] == "pending_review" and "credit note" in waiting["reason"]
    with pytest.raises(IngestError, match="credit_note: true"):
        answer(waiting, bill_id=str(first.id))
    answer(waiting, bill_id=str(first.id), credit_note=True)
    assert sums(first) == ("150.00", "0.00", "150.00")
    pay(first, "184.50", more_than_owed=True)
    assert queries.query_bills()["outstanding"]["paid_too_much"][0]["open"] == "-34.50"


RECEIPT = INVOICE | {"role": "receipt", "number": None, "issued": "2026-12-20", "due": None, "payment_method": None}


def receipt(first, **more):
    return answer(scan(RECEIPT | more), bill_id=str(first.id))


def test_a_receipt_records_the_payment_it_proves():
    first = file(INVOICE)
    receipt(first)
    [transfer] = bill(first).transfers
    assert (transfer.date, str(transfer.amount)) == (date(2026, 12, 20), "184.50")
    assert transfer.receipt_letter == bill(first).letters[1].id and item() is None


def test_a_receipt_over_less_is_a_part_payment():
    first = file(INVOICE)
    receipt(first, amount_demanded="84.50")
    assert sums(first) == ("184.50", "84.50", "100.00")


def test_a_receipt_never_counts_twice_with_a_recorded_transfer():
    first = file(INVOICE)
    pay(first, "184.50", date(2026, 12, 20))
    assert "already recorded" in " ".join(receipt(first)["warnings"])
    assert sums(first) == ("184.50", "184.50", "0.00")


@pytest.mark.parametrize(("further", "paid"), [(True, "200.00"), (False, "100.00")])
def test_a_similar_receipt_is_asked_about(further, paid):
    first = file(INVOICE)
    pay(first, "100.00", date(2026, 12, 18))
    waiting = scan(RECEIPT | {"amount_demanded": "100.00"})
    again = answer(waiting, bill_id=str(first.id))
    assert again["outcome"] == "pending_review" and "new_transfer" in again["reason"]
    answer(again, new_transfer=further)
    assert sums(first)[1] == paid


def test_a_receipt_without_a_bill_opens_one_that_is_paid():
    first = file(RECEIPT)
    assert sums(first) == ("184.50", "184.50", "0.00") and item() is None


def test_a_receipt_in_another_currency_settles_nothing():
    first = file(INVOICE)
    with pytest.raises(IngestError, match="only one currency"):
        receipt(first, currency="USD")
    assert sums(first)[2] == "184.50"


# --- Direct debit -----------------------------------------------------------------------------------------


def test_a_debited_bill_is_never_in_the_list_to_transfer():
    first = file(INVOICE, payment_method="direct_debit", iban=iban(5))
    report = queries.query_bills()["outstanding"]
    assert report["to_transfer"] == [] and report["totals_to_transfer"] == {}
    [entry] = report["will_be_debited_do_not_transfer"]
    assert (entry["open"], entry["pay"]["deadline"], entry["pay"]["iban"]) == ("184.50", "2026-12-12", None)
    pay(first, "184.50", date(2026, 12, 12))
    assert "will_be_debited_do_not_transfer" not in queries.query_bills()["outstanding"]


def test_a_reminder_for_a_debited_bill_is_asked_about():
    file(INVOICE, payment_method="direct_debit")
    waiting = scan(REMINDER)
    assert waiting["outcome"] == "pending_review" and "debit failed" in waiting["reason"]
    answer(waiting, payment_method="transfer")
    assert queries.query_bills()["outstanding"]["to_transfer"][0]["open"] == "184.50"


# --- What David sees before he pays ------------------------------------------------------------------------


def test_everything_needed_to_pay_is_shown():
    file(INVOICE, payee="Abrechnungsstelle Beispiel", bic="ABCDDEFFXXX")
    file(REMINDER, payee="Abrechnungsstelle Beispiel", bic="ABCDDEFFXXX")
    shown = item()
    assert shown["pay"] == {
        "payee": "Abrechnungsstelle Beispiel",
        "iban": bank.grouped(INVOICE["iban"]),
        "bic": "ABCDDEFFXXX",
        "reference": "PG-2026-0815",
        "amount": "184.50",
        "deadline": "2027-01-04",
    }
    assert shown["invoice_due"] == "2026-12-12" and shown["missing"] == []


def test_what_is_not_printed_is_named_as_missing():
    first = file(INVOICE, iban=None, reference=None, number=None, due=None)
    assert item(first)["missing"] == ["IBAN", "reference", "deadline", "invoice number"]
    assert item(first)["pay"]["iban"] is None


def test_totals_are_per_person_and_currency():
    for number, more in enumerate(
        [{"amount_demanded": "1.10"}, {"amount_demanded": "2.20"}, {"amount_demanded": "9.00", "currency": "USD"}, {"addressee": "christel", "amount_demanded": "5.00"}]
    ):
        file(output(category="bill", issuer=f"Laden {'ABCD'[number] * 4}", number=f"N-{number}", reference=f"N-{number}", iban=iban(number + 20)) | more)
    totals = queries.query_bills()["outstanding"]["totals_to_transfer"]
    assert totals == {"david": {"EUR": "3.30", "USD": "9.00"}, "christel": {"EUR": "5.00"}}


# --- PDFs that could not be updated ----------------------------------------------------------------------------


def test_a_pdf_failure_is_reported_and_repaired(monkeypatch):
    from christel import amend
    from tests.helpers import confirmed

    first = file(INVOICE)
    path = config.resolve_filed_path(first.letters[0].filed_path)
    real = atomic.os.replace

    def locked(source, target):
        if target == path:
            raise PermissionError("in use")
        real(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(atomic, "_DELAY_SECONDS", 0)
        patch.setattr(atomic.os, "replace", locked)
        done = confirmed(amend.correct_record, first.letters[0].id, {"due": "2026-12-13"}, "x")
    assert "PDF viewer" in done["pdf_failures"][0]["error"]
    assert bill(first).letters[0].due == date(2026, 12, 13) and "2026-12-13" not in pdf_sync.read_record(path)
    assert "pdf_failures" not in mutations.resync_pdf_metadata([first.letters[0].id])
    assert_consistent()


def test_an_unexpected_pdf_error_does_not_stop_the_other_files(monkeypatch):
    file(INVOICE)
    file(REMINDER)
    state = store.load()
    first, second = state.pdf_ids()
    for pdf_id in (first, second):
        path = config.resolve_filed_path(state.filed_path(pdf_id))
        stamp = filing.stamp(state, pdf_id)
        pdf_sync.sync_metadata(path, stamp._replace(record=json.dumps(json.loads(stamp.record) | {"outdated": True})))
    real = pdf_sync._set_metadata

    def write(pdf, stamp):
        if stamp.id == first:
            raise ValueError("bad xmp with Grünspecht")
        real(pdf, stamp)

    monkeypatch.setattr(pdf_sync, "_set_metadata", write)
    [failure] = mutations.resync_pdf_metadata([first, second])["pdf_failures"]
    assert failure["id"] == str(first) and "Grünspecht" not in failure["error"]
    assert pdf_sync.read_record(config.resolve_filed_path(state.filed_path(second))) == filing.stamp(state, second).record


def test_resync_is_repeatable_and_checks_ids():
    first = file(INVOICE)
    for _ in range(2):
        mutations.resync_pdf_metadata([first.letters[0].id])
    assert_consistent()
    for ids in ([], ["00000000-0000-4000-8000-000000000000"], ["x"], [str(first.id)]):
        with pytest.raises(MutationError):
            mutations.resync_pdf_metadata(ids)


# --- Changed bank details -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("Physiotherapie Grünspecht", "PHYSIOTHERAPIE GRUENSPECHT GmbH", True),
        ("Zahnarztpraxis Weiß", "Zahnarzt Weiss", True),
        ("Physiotherapie-Zentrum Köln", "PHYSIOTHERAPIEZENTRUM KOELN", True),
        ("Praxis Dr. Müller", "Dr. Muller", True),
        ("Klinikum Köln", "Stadtwerke Köln", False),
        ("Labor Müller & Partner", "Hautarztpraxis Dr. Müller", False),
        ("Dr. med.", "Prof. Dr.", False),
        ("Praxis", "Praxis", True),
    ],
)
def test_whose_account_it_is(a, b, same):
    assert naming.same_vendor(a, b) is naming.same_vendor(b, a) is same


def alarm(result) -> bool:
    return any("CHANGED PAYEE" in warning for warning in result["warnings"])


def test_a_changed_iban_is_an_alarm_within_a_bill_and_between_bills():
    file(INVOICE)
    result = scan(REMINDER | {"iban": iban(77)})
    assert alarm(result)
    [entry] = queries.query_bills()["outstanding"]["to_transfer"]
    assert entry["pay"]["iban"] == bank.grouped(iban(77))
    assert [other["iban"] for other in entry["other_accounts"]] == [bank.grouped(INVOICE["iban"])]
    later = INVOICE | {"number": "PG-2027-0001", "reference": "PG-2027-0001", "issued": "2027-01-12", "due": None, "amount_demanded": "61.00"}
    assert alarm(scan(later | {"iban": iban(78)}))


def test_a_changed_payee_without_an_iban_is_an_alarm_even_if_a_word_is_shared():
    file(INVOICE, issuer="Hautarzt Köln", iban=None)
    assert alarm(scan(REMINDER | {"issuer": "Hautarzt Köln", "payee": "Inkasso Köln", "iban": None}))


def test_another_creditor_of_the_same_town_is_no_alarm():
    file(INVOICE, issuer="Stadtwerke Köln")
    assert not alarm(scan(output(issuer="Klinikum Köln", iban=iban(50))))
