"""Special cases of a bill (PLAN.md): for the records only, rolled into another one, on hold. Scenarios 23 to 27."""

from datetime import date, timedelta

import pytest

from christel import amend, insurer_email, mutations, queries, special, status, store
from christel.errors import ChristelError, EmailError, IngestError, MutationError
from tests.helpers import (
    answer,
    assert_consistent,
    bill,
    confirmed,
    fee,
    file,
    iban,
    output,
    pdf_hashes,
    scan,
    send,
    sums,
)

DAY = date(2027, 2, 1)


def invoice(number, amount, **more):
    return output(number=number, reference=number, amount_demanded=amount, issued="2026-10-01", due="2026-11-01", **more)


COMBINED = output(
    role="reminder",
    number="S-9",
    refers_to="A-1, A-2",
    reference="S-9",
    issued="2027-01-10",
    due="2027-01-24",
    amount_demanded="190.00",
    fees=[fee("late_fee", "10.00")],
)


def two_bills():
    first = file(invoice("A-1", "100.00"))
    result = scan(invoice("A-2", "80.00") | {"issued": "2026-10-05"})
    if result["outcome"] == "pending_review":
        result = answer(result, new_bill=True)
    return first, bill(result["bill"]["bill_id"])


def third(**overrides):
    result = scan(COMBINED | overrides)
    assert "names several invoices" in result["reason"]
    return result, bill(answer(result, new_bill=True)["bill"]["bill_id"])


def rolled(**overrides):
    first, second = two_bills()
    _, new = third(**overrides)
    confirmed(special.roll_into, [first.id, second.id], new.id, "zusammengefasst")
    return first, second, new


def listed(name="to_transfer"):
    return {item["bill_id"]: item for item in queries.query_bills()["outstanding"].get(name, [])}


def pay(which, amount, **more):
    return mutations.mark_paid([{"bill": which.id, "amount": amount}], DAY, **more)


# --- 23, 24: for the records only ------------------------------------------------------------


COPY = output(number="H-1", reference="H-1", amount_demanded="850.00", recipient="Musterversicherung AG", third_party=True)


def test_a_copy_addressed_to_the_insurer_is_asked_about_and_then_kept_for_the_records(mail_settings):
    result = scan(COPY | {"copy_mark": "Rechnungskopie"})
    assert "Musterversicherung AG" in result["reason"] and "Rechnungskopie" in result["reason"]
    done = answer(result, david_pays=False)
    which = bill(done["bill"]["bill_id"])
    assert "mark_records_only" in done["next_step"] and sums(which)[2] == "850.00"  # not hidden before David's OK

    files = pdf_hashes()
    shown = confirmed(special.mark_records_only, which.id, "Musterversicherung AG", "direkt abgerechnet")
    assert shown["done"]["after"]["bills"][0]["open"] == "0.00"
    assert listed() == {} and sums(which) == ("0.00", "0.00", "0.00") and pdf_hashes() == files
    with pytest.raises(MutationError, match="Musterversicherung AG paid it"):
        pay(which, "850.00")
    with pytest.raises(MutationError, match="records only"):
        mutations.mark_submitted_to_insurer([which.id], DAY, "health_insurance")
    with pytest.raises(EmailError, match="records only"):
        insurer_email.submit_to_insurer([which.id])
    for where in ({"reference": "H-1"}, {"creditor": "Weiß"}, {"amount_min": "850"}, {"bill_id": which.id}):
        [row] = queries.query_bills(queries.BillFilter(**where))["bills"]
        assert row["records_only"] == {"paid_by": "Musterversicherung AG", "note": "direkt abgerechnet", "cost": "850.00"}
        assert row["paid_off_on"] is None and row["reclaim_status"] is None
    assert_consistent()


def test_an_unpaid_bill_stamped_kopie_stays_owed():
    result = scan(output(amount_demanded="60.00", copy_mark="Kopie", recipient="Max Mustermann"))
    assert "'Kopie'" in result["reason"] and "Max Mustermann" in result["reason"]
    with pytest.raises(IngestError):
        answer(result, david_pays="ja")
    done = answer(result, david_pays=True)
    assert "next_step" not in done and [item["open"] for item in listed().values()] == ["60.00"]


def test_a_copy_that_also_raises_another_question_asks_both():
    file(output(amount_demanded="60.00"))
    result = scan(output(amount_demanded="60.00", copy_mark="Kopie", issued="2026-04-04"))
    assert "david_pays" in result["reason"] and "duplicate_of" in result["reason"]
    again = answer(result, david_pays=True)
    assert again["outcome"] == "pending_review" and "david_pays" not in again["reason"]


def test_a_later_demand_is_never_hidden_behind_the_mark():
    which = file(COPY | {"third_party": False})
    confirmed(special.mark_records_only, which.id, "Musterversicherung AG")
    result = scan(COMBINED | {"number": None, "refers_to": "H-1", "amount_demanded": "860.00"})
    assert "WARNING" in result["reason"] and "850.00" in result["reason"]
    with pytest.raises(IngestError, match="undo_event"):
        answer(result, david_pays=True)
    confirmed(amend.undo_event, bill(which).records_only.id, "David muss doch zahlen")
    assert answer(result, david_pays=True)["bill"]["open"] == "860.00"


def test_a_later_letter_can_be_kept_for_the_records_too():
    which = file(COPY | {"third_party": False})
    confirmed(special.mark_records_only, which.id, "Musterversicherung AG")
    result = scan(COMBINED | {"number": None, "refers_to": "H-1", "amount_demanded": "860.00"})
    assert answer(result, david_pays=False)["bill"]["open"] == "0.00" and listed() == {}


def test_a_receipt_of_somebody_else_is_no_transfer_of_david():
    result = scan(output(role="receipt", amount_demanded="75.00", copy_mark="Kopie", iban=None))
    which = bill(answer(result, david_pays=False)["bill"]["bill_id"])
    assert which.transfers == []
    confirmed(special.mark_records_only, which.id, "Haftpflicht Muster")


def test_records_only_is_refused_after_david_paid_or_claimed():
    which = file(COPY | {"third_party": False})
    pay(which, "50.00")
    with pytest.raises(MutationError, match="mark_third_party_payment"):
        special.mark_records_only(which.id, "X")
    other = file(output(number="Z-1", reference="Z-1", issuer="Labor Beispiel", amount_demanded="20.00"))
    mutations.mark_submitted_to_insurer([other.id], DAY, "health_insurance")
    with pytest.raises(MutationError, match="reclaim"):
        special.mark_records_only(other.id, "X")


def test_nothing_can_be_paid_by_restoring_a_transfer_under_the_mark():
    which = file(COPY | {"third_party": False})
    pay(which, "50.00")
    confirmed(amend.undo_event, bill(which).transfers[0].id, "falsch")
    confirmed(special.mark_records_only, which.id, "X")
    undone = bill(which).stored.history[0]
    with pytest.raises(MutationError, match="undo the mark first"):
        amend.undo_event(undone.id, "doch")


# --- 25, 26: rolled into -------------------------------------------------------------------------


def test_two_bills_are_rolled_into_a_third(mail_settings):
    first, second = two_bills()
    result, new = third()
    assert {c["invoice_number"] for c in result["candidates"]} == {"A-1", "A-2"}
    assert any("OWED TWICE" in text for text in listed()[str(new.id)]["warnings"])  # until David has confirmed

    files = pdf_hashes()
    shown = confirmed(special.roll_into, [first.id, second.id], new.id, "zusammengefasst")["done"]
    assert shown["to_pay_there"] == "190.00" and shown["can_be_claimed_with_it"]["amount"] == "180.00"
    assert pdf_hashes() == files
    assert {key: item["open"] for key, item in listed().items()} == {str(new.id): "190.00"}
    assert queries.query_bills()["outstanding"]["totals_to_transfer"] == {"david": {"EUR": "190.00"}}
    assert not any("OWED TWICE" in text for text in listed()[str(new.id)]["warnings"])
    kinds = sorted((c.type.value, str(c.amount), c.from_bill) for c in bill(new).charges if c.type.value == "rolled_in")
    assert [(kind, amount) for kind, amount, _ in kinds] == [("rolled_in", "100.00"), ("rolled_in", "80.00")]
    row = queries.query_bills(queries.BillFilter(bill_id=first.id))["bills"][0]
    assert row["rolled_into"] == {"bill": str(new.id), "amount": "100.00"} and row["paid_off_on"] is None

    with pytest.raises(MutationError, match=f"rolled into the bill {new.id}"):
        pay(first, "100.00")
    with pytest.raises(EmailError, match="claimed with that one"):
        insurer_email.submit_to_insurer([first.id])
    sent = []
    send([new.id], lambda message, settings: sent.append(message))
    text = sent[0].get_body(("plain",)).get_content()
    assert "2 Rechnungen" in text and "A-1" in text and "A-2" in text and "Gesamtbetrag: 180,00 EUR" in text
    assert "190" not in text and len(list(sent[0].iter_attachments())) == 3  # the combining letter and both invoices
    assert status.reclaim_amount(bill(new), "health_insurance", store.load()) == 180
    pay(new, "190.00")
    assert listed() == {} and bill(first).transfers == []
    assert_consistent()


def test_what_was_already_paid_is_not_rolled_in_but_can_be_claimed():
    first, second = two_bills()
    pay(first, "40.00")
    _, new = third(amount_demanded="150.00")
    shown = special.roll_into([first.id, second.id], new.id, "x")
    assert any("40.00 EUR on 2027-02-01" in text and "60.00" in text for text in shown["preview"]["warnings"])
    assert shown["preview"]["can_be_claimed_with_it"]["amount"] == "180.00"
    special.roll_into([first.id, second.id], new.id, "x", None, True, shown["preview_id"])
    assert sorted(str(charge.amount) for charge in bill(new).rolled_in) == ["60.00", "80.00"]
    assert sums(new)[2] == "150.00" and sums(first) == ("100.00", "40.00", "0.00")


def test_a_bill_that_was_claimed_before_is_left_out(mail_settings):
    first, second = two_bills()
    mutations.mark_submitted_to_insurer([first.id], DAY, "health_insurance")
    _, new = third()
    shown = confirmed(special.roll_into, [first.id, second.id], new.id, "x")["done"]
    assert any("already reclaimed" in text for text in shown["warnings"])
    preview = insurer_email.submit_to_insurer([new.id])["preview"]
    assert preview["bills"][0]["amount"] == "80,00 EUR" and "A-1" not in preview["body"]
    assert any(text.startswith("LEFT OUT") and "A-1" in text for text in preview["warnings"])
    assert len(preview["attachments"]) == 2
    mutations.mark_reclaimed("health_insurance", DAY, "90.00", [{"bill": first.id, "amount": "90.00"}])


def test_an_undone_claim_of_an_earlier_bill_still_needs_a_second_yes(mail_settings):
    first, second = two_bills()
    done = mutations.mark_submitted_to_insurer([first.id], DAY, "health_insurance")
    confirmed(amend.undo_event, done["reclaim_id"], "x")
    _, new = third()
    confirmed(special.roll_into, [first.id, second.id], new.id, "x")
    with pytest.raises(EmailError, match="send_again"):
        insurer_email.submit_to_insurer([new.id])


def test_a_claim_with_the_new_bill_is_remembered_after_undoing(mail_settings):
    first, second, new = rolled()
    send([new.id], lambda message, settings: None)
    shown = confirmed(amend.undo_event, bill(first).rolled_into.id, "x")["done"]
    assert any("a reclaim of 180.00" in text for text in shown["warnings"])
    with pytest.raises(EmailError, match="send_again"):
        insurer_email.submit_to_insurer([second.id])


def test_figures_that_do_not_fit_are_asked_about_and_davids_answer_counts():
    first, second = two_bills()
    _, new = third(fees=[])
    with pytest.raises(MutationError, match=r"10\.00 EUR is not explained"):
        special.roll_into([first.id, second.id], new.id, "x")
    confirmed(special.roll_into, [first.id, second.id], new.id, "x", [{"type": "late_fee", "amount": "10.00"}])
    assert sums(new) == ("190.00", "0.00", "190.00")
    assert status.claim(bill(new), "health_insurance", store.load()).amount == 180


def test_a_sum_that_does_not_match_the_new_letter_is_refused():
    first, second = two_bills()
    new = answer(scan(COMBINED), new_bill=True, charges=[fee("principal", "180.00"), fee("late_fee", "5.00")])["bill"]["bill_id"]
    with pytest.raises(MutationError, match=r"185\.00 EUR would be owed .* demands 190\.00 EUR"):
        special.roll_into([first.id, second.id], new, "x")


def test_what_the_new_bill_cost_before_is_replaced_whichever_letter_it_came_from():
    """Its first letter only named a sum of 190.00; a later one says which invoices that is."""
    first, second = two_bills()
    alone = COMBINED | {"refers_to": None, "fees": []}
    new = answer(scan(alone), new_bill=True, charges=[fee("principal", "190.00")])["bill"]["bill_id"]
    later = COMBINED | {"number": "S-10", "refers_to": "A-1, A-2, S-9", "issued": "2027-01-20"}
    answer(scan(later), bill_id=new, charges=[])
    confirmed(special.roll_into, [first.id, second.id], new, "x", [fee("late_fee", "10.00")])
    assert sums(bill(new)) == ("190.00", "0.00", "190.00")
    confirmed(amend.undo_event, bill(first).rolled_into.id, "x")
    assert sums(bill(new))[0] == "190.00" and [sums(b)[2] for b in (first, second)] == ["100.00", "80.00"]


def test_a_rolled_bill_is_never_called_paid_in_the_preview():
    first, second = two_bills()
    _, new = third()
    warnings = special.roll_into([first.id, second.id], new.id, "x")["preview"]["warnings"]
    assert not any("really paid" in text for text in warnings)


def test_a_demand_that_is_too_low_is_asked_about():
    first, second = two_bills()
    _, new = third(amount_demanded="150.00")  # 40.00 were paid, but never recorded
    with pytest.raises(MutationError, match=r"40\.00 EUR less than is open"):
        special.roll_into([first.id, second.id], new.id, "x")
    shown = special.roll_into([first.id, second.id], new.id, "x", [{"type": "late_fee", "amount": "10.00"}])
    assert any("not explained" in text for text in shown["preview"]["warnings"])


def test_undoing_restores_everything_and_cannot_be_half_undone():
    first, second = two_bills()
    pay(first, "40.00")
    _, new = third(amount_demanded="150.00")
    before = [sums(which) for which in (first, second, new)]
    confirmed(special.roll_into, [first.id, second.id], new.id, "x")
    charge = bill(new).rolled_in[0]
    with pytest.raises(MutationError, match="Undo that"):
        amend.undo_event(charge.id, "x")
    with pytest.raises(MutationError, match="rolling"):
        amend.correct_record(charge.id, {"amount": "1.00"}, "x")
    cancelled = next(entry for entry in bill(new).stored.history if entry.type == "cancelled")
    with pytest.raises(MutationError, match="as a whole"):
        amend.undo_event(cancelled.id, "x")
    pay(new, "30.00")
    shown = confirmed(amend.undo_event, bill(second).rolled_into.id, "x")["done"]
    assert any("a transfer of 30.00" in text for text in shown["warnings"])
    after = [sums(which) for which in (first, second, new)]
    assert after[:2] == before[:2] and after[2] == ("150.00", "30.00", "120.00")
    confirmed(amend.undo_event, bill(new).transfers[0].id, "x")
    confirmed(special.roll_into, [first.id, second.id], new.id, "again")
    assert sums(new)[2] == "150.00"


def test_an_earlier_bill_cannot_change_while_it_is_rolled_in():
    first, _, new = rolled()
    with pytest.raises(MutationError, match="undo it first"):
        amend.correct_record(first.letters[0].id, {"amount_demanded": "90.00"}, "x")
    with pytest.raises(MutationError, match="Undo that first"):
        amend.correct_record(new.letters[0].id, {"new_bill": True}, "x")
    with pytest.raises(MutationError, match="undo it first"):
        amend.correct_record(new.id, {"addressee": "christel"}, "x")


def test_only_the_same_person_category_and_currency():
    first, second = two_bills()
    _, new = third()
    confirmed(amend.correct_record, second.id, {"category": "bill"}, "x")
    with pytest.raises(MutationError, match="category"):
        special.roll_into([first.id, second.id], new.id, "x")


def test_the_new_bill_can_be_rolled_on_but_never_in_a_circle():
    first, second, new = rolled()
    result = scan(COMBINED | {"number": "S-10", "refers_to": "S-9, S-8", "issued": "2027-02-10", "due": None, "reference": "S-10",
                              "amount_demanded": "195.00", "fees": [fee("late_fee", "5.00")]})  # fmt: skip
    last = bill(answer(result, new_bill=True)["bill"]["bill_id"])
    confirmed(special.roll_into, [new.id], last.id, "x")
    assert {key: item["open"] for key, item in listed().items()} == {str(last.id): "195.00"}
    assert status.claim(bill(last), "health_insurance", store.load()).amount == 180
    with pytest.raises(MutationError):
        special.roll_into([last.id], first.id, "x")
    with pytest.raises(MutationError, match="Undo that first"):  # the later one first
        amend.undo_event(bill(first).rolled_into.id, "x")


def test_a_new_letter_about_an_earlier_bill_asks_and_names_the_new_one():
    first, _, new = rolled()
    late = COMBINED | {"number": None, "refers_to": "A-1", "issued": "2027-02-05", "amount_demanded": "105.00", "due": None}
    result = scan(late | {"fees": [fee("late_fee", "5.00")]})
    assert str(new.id) in result["reason"] and {c["bill_id"] for c in result["candidates"]} >= {str(new.id), str(first.id)}
    with pytest.raises(IngestError, match="undo it first"):
        answer(result, bill_id=str(first.id))
    assert store.load().bill(first.id).rolled_into


def test_a_letter_that_only_has_the_earlier_payment_reference_asks_and_names_the_new_bill():
    first, _, new = rolled()
    late = {"number": None, "refers_to": None, "reference": "A-1", "issued": "2027-02-05", "amount_demanded": "100.00"}
    result = scan(COMBINED | late | {"due": None, "fees": []})
    assert "Does this letter belong to that new bill" in result["reason"]
    assert {c["bill_id"] for c in result["candidates"]} == {str(new.id), str(first.id)}


def test_a_later_reminder_joins_the_new_bill():
    _, _, new = rolled()
    later = COMBINED | {"refers_to": "S-9", "number": None, "issued": "2027-02-10", "amount_demanded": "195.00", "due": None}
    result = scan(later | {"fees": [fee("late_fee", "10.00"), fee("late_fee", "5.00")]})
    assert result["outcome"] == "filed", result.get("reason")
    assert result["bill"]["bill_id"] == str(new.id) and sums(new)[2] == "195.00"


def test_a_transfer_on_the_new_bill_is_never_taken_for_the_earlier_ones():
    first, second, new = rolled()
    mutations.mark_submitted_to_insurer([new.id], DAY, "health_insurance")
    with pytest.raises(MutationError, match=str(new.id)):
        mutations.mark_reclaimed("health_insurance", DAY, "10.00", [{"bill": first.id, "amount": "10.00"}])
    mutations.mark_reclaimed("health_insurance", DAY, "180.00", [{"bill": new.id, "amount": "180.00"}])
    assert status.reclaim_status(bill(new), store.load()) == "refunded"


# --- 27: on hold -----------------------------------------------------------------------------------


def test_a_bill_on_hold_stays_open_but_is_listed_separately():
    which = file(invoice("A-1", "100.00"))
    other = file(output(issuer="Labor Beispiel", number="L-1", reference="L-1", amount_demanded="20.00", iban=iban(7)))
    files = pdf_hashes()
    confirmed(special.put_on_hold, which.id, "wrote to the practice on 12 January", date(2027, 3, 1))
    assert pdf_hashes() == files
    report = queries.query_bills()["outstanding"]
    assert [item["bill_id"] for item in report["to_transfer"]] == [str(other.id)]
    [item] = report["on_hold_do_not_pay_yet"]
    assert item["on_hold"] == {"note": "wrote to the practice on 12 January", "since": "2027-03-01", "until": "2027-03-01"}
    assert item["pay"]["deadline"] == "2026-11-01"
    assert report["totals_to_transfer"] == {"david": {"EUR": "120.00"}} and report["of_which_on_hold"] == {"david": {"EUR": "100.00"}}
    with pytest.raises(MutationError, match="although_on_hold"):
        pay(which, "100.00")
    pay(which, "100.00", although_on_hold=True)
    assert "on_hold_do_not_pay_yet" not in queries.query_bills()["outstanding"]


def test_david_is_reminded_when_the_day_has_passed(monkeypatch):
    which = file(invoice("A-1", "100.00"))
    confirmed(special.put_on_hold, which.id, "warten", date(2027, 3, 1))
    monkeypatch.setattr(queries, "today", lambda: date(2027, 3, 2))
    assert "release_hold" in listed("on_hold_do_not_pay_yet")[str(which.id)]["on_hold"]["reminder"]


def test_hold_and_release_can_be_undone():
    which = file(invoice("A-1", "100.00"))
    with pytest.raises(MutationError, match="not on hold"):
        special.release_hold(which.id, "x")
    confirmed(special.put_on_hold, which.id, "first")
    confirmed(special.put_on_hold, which.id, "second")
    confirmed(special.release_hold, which.id, "geklärt")
    assert bill(which).hold is None
    confirmed(amend.undo_event, bill(which).stored.history[-1].id, "doch nicht")
    assert bill(which).hold.note == "second"
    confirmed(amend.undo_event, bill(which).hold.id, "x")
    assert bill(which).hold.note == "first"


def test_a_hold_needs_something_open_and_a_note():
    which = file(invoice("A-1", "100.00"))
    with pytest.raises(MutationError, match="Why"):
        special.put_on_hold(which.id, " ")
    with pytest.raises(MutationError, match="past"):
        special.put_on_hold(which.id, "x", date(2027, 2, 1))
    pay(which, "100.00")
    with pytest.raises(MutationError, match="nothing is open"):
        special.put_on_hold(which.id, "x")


def test_a_folder_of_paid_letters_does_not_pay_a_bill_on_hold():
    from christel.ingest import BatchDefaults

    which = file(invoice("A-1", "100.00"))
    confirmed(special.put_on_hold, which.id, "warten")
    late = COMBINED | {"number": None, "refers_to": "A-1", "amount_demanded": "100.00", "fees": []}
    result = scan(late, defaults=BatchDefaults(assume_paid=True))
    assert "on hold" in result["reason"] and bill(which).transfers == []


@pytest.mark.parametrize(
    "call",
    [
        lambda b: special.mark_records_only(b, "X"),
        lambda b: special.put_on_hold(b, "X"),
    ],
)
def test_nothing_happens_without_the_right_preview(call):
    which = file(invoice("A-1", "100.00"))
    assert call(which.id)["changed"] is False
    assert bill(which).stored.history == []
    with pytest.raises(ChristelError, match="preview_id"):
        special.put_on_hold(which.id, "X", None, True, "0" * 32)


def paid_on(which, amount, day):
    mutations.mark_paid([{"bill": which.id, "amount": amount}], day)


@pytest.mark.parametrize("days", [0, 5])
def test_a_payment_that_crossed_with_the_letter_is_taken_into_account(days):
    first, second = two_bills()
    _, new = third()  # demands 190.00
    written = bill(new).letters[0].issued
    paid_on(first, "40.00", written + timedelta(days=days))
    preview = special.roll_into([first.id, second.id], new.id, "x")["preview"]
    assert preview["warnings"][0].startswith("PAID AFTER THE LETTER WAS WRITTEN: 40.00 EUR")
    confirmed(special.roll_into, [first.id, second.id], new.id, "x")
    assert sums(bill(new)) == ("150.00", "0.00", "150.00")
    assert status.claim(bill(new), "health_insurance", store.load()).amount == 180


def test_a_payment_that_the_creditor_overlooked_is_asked_about():
    first, second = two_bills()
    _, new = third()
    paid_on(first, "40.00", bill(new).letters[0].issued - timedelta(days=1))
    with pytest.raises(MutationError, match=r"40\.00 EUR is too much: exactly what was paid before .* David should ask"):
        special.roll_into([first.id, second.id], new.id, "x")


def test_only_an_exact_gap_is_explained_by_a_crossed_payment():
    first, second = two_bills()
    _, new = third(amount_demanded="195.00")  # 45.00 too much, but only 40.00 was paid since
    paid_on(first, "40.00", bill(new).letters[0].issued)
    with pytest.raises(MutationError, match="do not fit"):
        special.roll_into([first.id, second.id], new.id, "x")
