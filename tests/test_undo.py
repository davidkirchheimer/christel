"""Undoing, correcting and moving. Nothing is ever overwritten; everything goes through a preview."""

import ast
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

import christel
from christel import (
    amend,
    config,
    filing,
    ingest,
    insurer_email,
    mutations,
    status,
    store,
)
from christel.errors import EmailError, MutationError, StoreError
from christel.ingest import ESTIMATED_PAYMENT, BatchDefaults
from christel.models import Cancelled, Role
from tests.helpers import (
    COLLECTION,
    FINAL_REMINDER,
    INVOICE,
    PRACTICE,
    REMINDER,
    Desktop,
    answer,
    assert_consistent,
    bill,
    confirmed,
    extractor,
    fee,
    file,
    iban,
    make_pdf,
    output,
    paper,
    pdf_hashes,
    scan,
    send,
    sums,
    the_bill,
)

PAID = date(2026, 12, 20)
OTHER = output(issuer="Gärtnerei Beispiel", category="bill", number="G-1", reference="G-1", amount_demanded="60.00", iban=iban(9))


def pay(which, amount="100.00", on=PAID, **more):
    return mutations.mark_paid([{"bill": which.id, "amount": amount} | more], on)


def undo(entry, reason="falsch gebucht", **more):
    return confirmed(amend.undo_event, getattr(entry, "id", entry), reason, **more)


def correct(entry, reason="verlesen", **changes):
    return confirmed(amend.correct_record, getattr(entry, "id", entry), changes, reason)


def preview(entry, **changes):
    return amend.correct_record(getattr(entry, "id", entry), changes, "verlesen")["preview"]


def refused(match, entry, **changes):
    before = config.documents_json_path().read_bytes()
    with pytest.raises(MutationError, match=match):
        amend.correct_record(getattr(entry, "id", entry), changes, "verlesen")
    assert config.documents_json_path().read_bytes() == before


# --- Entries -------------------------------------------------------------------------------


def test_every_entry_has_an_id_and_a_time():
    first = file(INVOICE)
    file(FINAL_REMINDER)
    pay(first)
    undo(bill(first).transfers[0])
    stored = bill(first).stored
    entries = [*stored.entries(), *stored.history]
    assert len({entry.id for entry in entries}) == len(entries) == 7
    assert all(entry.recorded_at.tzinfo for entry in entries)


def test_a_cancellation_must_name_an_earlier_entry():
    first = file(INVOICE)
    draft = store.Draft(store.load())
    entry = draft.new(Cancelled, date=PAID, entry=uuid4(), reason="x")
    draft.bill(first.id).history.append(entry)
    with pytest.raises(MutationError, match="names something that is not there"):
        draft.finish()


def test_the_clock_being_set_back_does_not_change_the_order(monkeypatch):
    from christel import current

    first = file(INVOICE)

    class Past(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2020, 1, 1, tzinfo=UTC)

    monkeypatch.setattr(current, "datetime", Past)
    pay(first)
    undo(bill(first).transfers[0])
    stored = bill(first).stored
    assert stored.letters[0].recorded_at < stored.transfers[0].recorded_at < stored.history[0].recorded_at
    assert stored.transfers[0].recorded_at - stored.letters[0].recorded_at < timedelta(seconds=1)


def test_the_store_refuses_to_lose_anything():
    first = file(INVOICE)
    file(FINAL_REMINDER)
    pay(first)
    before = config.documents_json_path().read_bytes()

    def without(change):
        state = store.load()
        data = state.stored.model_copy(deep=True)
        change(data.bills[0])
        with pytest.raises(StoreError, match="would remove or overwrite"):
            store.save(type(state)(data))
        assert config.documents_json_path().read_bytes() == before

    without(lambda b: b.transfers.pop())
    without(lambda b: b.charges.pop())
    without(lambda b: b.letters.reverse())
    without(lambda b: b.references.pop())
    without(lambda b: setattr(b, "folder", "another"))
    without(lambda b: setattr(b.transfers[0], "note", "changed"))
    empty = store.load().stored.model_copy(update={"bills": []})
    with pytest.raises(StoreError, match="is missing"):
        store.save(type(store.load())(empty))


# --- Undoing ---------------------------------------------------------------------------------


def test_undo_redo_and_undo_again():
    first, files = file(INVOICE), pdf_hashes()
    pay(first, "184.50")
    undo(bill(first).transfers[0])
    assert sums(first) == ("184.50", "0.00", "184.50")
    undo(bill(first).stored.history[0])
    assert sums(first)[2] == "0.00"
    undo(bill(first).stored.history[1])
    assert sums(first)[2] == "184.50"
    assert len(bill(first).stored.transfers) == 1 and len(bill(first).stored.history) == 3
    assert pdf_hashes() == files


def test_an_entry_can_only_be_undone_once():
    first = file(INVOICE)
    pay(first)
    transfer = bill(first).transfers[0]
    undo(transfer)
    with pytest.raises(MutationError, match="already been undone"):
        amend.undo_event(transfer.id, "x")


def test_what_cannot_be_undone_says_what_to_do_instead():
    first = file(INVOICE)
    correct(first.letters[0], number="PG-1")
    now = bill(first)
    for entry, hint in (
        (now, "correct_record"),
        (now.letters[0], "correct_record"),
        (now.principal, "own amount"),
        (now.references[0], "never dropped"),
        (now.stored.history[0], "with the old value"),
    ):
        with pytest.raises(MutationError, match=hint):
            amend.undo_event(entry.id, "x")


def test_a_fee_can_be_undone():
    first = file(INVOICE)
    file(FINAL_REMINDER)
    late = bill(first).charges[1]
    done = undo(late, "aus Kulanz erlassen")
    assert sums(first)[0] == "184.50"
    assert any("not explained" in warning for warning in done["done"]["warnings"])  # the letter still demands it


def test_a_receipt_keeps_its_payment():
    first = file(INVOICE)
    result = scan(INVOICE | {"role": "receipt", "issued": "2026-12-01", "due": None})
    answer(result, bill_id=str(first.id))
    transfer = bill(first).transfers[0]
    assert transfer.receipt_letter == bill(first).letters[1].id
    with pytest.raises(MutationError, match="receipt proves"):
        amend.undo_event(transfer.id, "x")


def test_an_unknown_entry_and_a_missing_reason_are_refused():
    first = file(INVOICE)
    pay(first)
    for wrong in (uuid4(), "4711"):
        with pytest.raises(MutationError):
            amend.undo_event(wrong, "x")
    with pytest.raises(MutationError, match="reason is needed"):
        amend.undo_event(bill(first).transfers[0].id, "  ")


def test_a_stale_preview_is_refused():
    first = file(INVOICE)
    pay(first)
    transfer = bill(first).transfers[0].id
    shown = amend.undo_event(transfer, "x")
    pay(first, "1.00")
    with pytest.raises(MutationError, match="outdated"):
        amend.undo_event(transfer, "x", True, shown["preview_id"])
    shown = amend.undo_event(transfer, "x")
    with pytest.raises(MutationError, match="outdated"):
        amend.undo_event(transfer, "another reason", True, shown["preview_id"])


@pytest.mark.parametrize("word", ["yes", 1, "true", None])
def test_only_a_real_true_confirms(word):
    first = file(INVOICE)
    pay(first)
    entry = bill(first).transfers[0].id
    shown = amend.undo_event(entry, "x")["preview_id"]
    assert amend.undo_event(entry, "x", word, shown)["changed"] is False
    assert amend.correct_record(first.id, {"creditor": "Neu"}, "x", word, shown)["changed"] is False
    if word is not None:
        tool = Desktop()
        tool.refused("undo_event", entry_id=str(entry), reason="x", confirm=word, preview_id=shown)
        tool.refused("correct_record", id=str(first.id), changes={"creditor": "N"}, reason="x", confirm=word)
    assert sums(first)[1] == "100.00"


def test_everything_happens_under_the_lock(monkeypatch):
    first = file(INVOICE)
    pay(first)
    real, inside = store.locked, []

    def locked():
        inside.append(True)
        return real()

    monkeypatch.setattr(store, "locked", locked)
    amend.undo_event(bill(first).transfers[0].id, "x")
    amend.correct_record(first.id, {"creditor": "Neu"}, "x")
    assert len(inside) == 2


# --- Reclaims that were sent ---------------------------------------------------------------------


def test_undo_after_an_email_and_a_second_mail(mail_settings):
    first, sent = file(INVOICE), []

    def transport(message, settings):
        sent.append(message)

    send([first.id], transport)
    shown = amend.undo_event(store.load().reclaims[0].id, "falsch")["preview"]
    assert any("was emailed" in warning and "recalls nothing" in warning for warning in shown["warnings"])
    undo(store.load().reclaims[0])
    assert status.reclaim_status(bill(first), store.load()) == "not_submitted"
    with pytest.raises(EmailError, match="which was undone.*second time"):
        insurer_email.submit_to_insurer([first.id])
    with pytest.raises(EmailError):
        insurer_email.submit_to_insurer([first.id], send_again="yes")
    send([first.id], transport, send_again=True)
    assert len(sent) == 2
    with pytest.raises(MutationError, match="another reclaim by now"):
        amend.undo_event(store.load().reclaims[0].stored.history[0].id, "x")


def test_undoing_a_mail_affects_all_its_bills_but_one_part_only_itself():
    first, second = file(INVOICE), file(output())
    mutations.mark_submitted_to_insurer([first.id, second.id], PAID, "health_insurance")
    undo(store.load().reclaims[0].parts[0])
    assert [status.reclaim_status(b, store.load()) for b in store.load().bills] == ["not_submitted", "submitted"]
    undo(store.load().reclaims[0])
    assert status.reclaim_status(bill(second), store.load()) == "not_submitted"


def test_a_reclaim_corrected_afterwards_warns(mail_settings):
    first = file(INVOICE)
    send([first.id], lambda message, settings: None)
    shown = preview(first.letters[0], number="PG-2026-0816")
    assert any("does not reach the insurer" in warning for warning in shown["warnings"])
    shown = preview(first.letters[0], amount_demanded="148.50")
    assert any("184.50 was reclaimed" in warning and "it should be 148.50" in warning for warning in shown["warnings"])


def test_correcting_the_person_then_mailing_the_right_insurer(mail_settings):
    first, sent = file(INVOICE), []
    correct(first, addressee="christel")
    send([first.id], lambda message, settings: sent.append(message))
    assert "Erna Mustermann" in sent[0].get_body(("plain",)).get_content()


def test_correcting_the_person_of_a_claim_that_was_mailed(mail_settings):
    first = file(INVOICE)
    send([first.id], lambda message, settings: None)
    shown = preview(first, addressee="christel")
    assert any("david's insurer" in warning and "undo the part" in warning for warning in shown["warnings"])


def test_the_category_cannot_change_while_it_is_reclaimed():
    first = file(INVOICE)
    mutations.mark_submitted_to_insurer([first.id], PAID, "health_insurance")
    refused("only a medical bill can be reclaimed", first, category="bill")


# --- Correcting values ----------------------------------------------------------------------------

LETTER_CHANGES = {
    "role": "correction",
    "issuer": "Praxis Neu",
    "number": "N-1",
    "issued": "2026-11-13",
    "due": "2026-12-24",
    "currency": "CHF",
    "amount_demanded": "148.50",
    "payee": "Abrechnungsstelle Beispiel",
    "iban": iban(5),
    "bic": "ABCDDEFF",
    "reference": "N-1",
    "payment_method": None,
    "discount_terms": "2 % bis 20.11.2026",
    "object_by": "2026-12-01",
}


@pytest.mark.parametrize("name", LETTER_CHANGES)
def test_every_field_of_a_letter_can_be_corrected(name):
    first = file(INVOICE)
    letter = first.letters[0]
    correct(letter, **{name: LETTER_CHANGES[name]})
    now = amend._fields(bill(first).letters[0], bill(first))
    assert now[name] == LETTER_CHANGES[name]
    assert bill(first).stored.letters[0] == first.stored.letters[0]  # the first reading stays
    assert_consistent()
    old = amend._fields(letter, first)[name]
    correct(bill(first).letters[0], "doch richtig", **{name: old})  # and it is taken back with another correction
    assert amend._fields(bill(first).letters[0], bill(first))[name] == old
    assert_consistent()


def test_the_other_entries_can_be_corrected():
    first = file(INVOICE)
    file(FINAL_REMINDER)
    scan(paper())
    pay(first)
    mutations.mark_submitted_to_insurer([first.id], PAID, "health_insurance")
    mutations.mark_reclaimed("health_insurance", PAID, "50.00", [{"bill": first.id, "amount": "40.00"}])
    state = store.load()
    reclaim, refund, letter = state.reclaims[0], state.refunds[0], state.papers[0]
    cases = [
        (first, {"creditor": "Neu"}, "creditor", "Neu"),
        (first, {"tags": ["a"]}, "tags", ["a"]),
        (bill(first).charges[1], {"amount": "7.50"}, "amount", "7.50"),
        (bill(first).charges[1], {"charge_type": "interest"}, "type", "interest"),
        (bill(first).transfers[0], {"date": "2026-12-21"}, "date", "2026-12-21"),
        (bill(first).transfers[0], {"amount": "99.00"}, "amount", "99.00"),
        (bill(first).transfers[0], {"paid_to": "X"}, "paid_to", "X"),
        (bill(first).transfers[0], {"reference": "R"}, "reference", "R"),
        (bill(first).transfers[0], {"note": "N"}, "note", "N"),
        (reclaim, {"submitted": "2026-12-19"}, "submitted", "2026-12-19"),
        (reclaim, {"sent_by": "email"}, "sent_by", "email"),
        (reclaim.parts[0], {"amount": "180.00"}, "amount", "180.00"),
        (refund, {"amount": "60.00"}, "amount", "60.00"),
        (refund, {"paper": str(letter.id)}, "paper", str(letter.id)),
        (refund.parts[0], {"amount": "45.00"}, "amount", "45.00"),
        (refund.parts[0], {"refused": "10.00"}, "refused", "10.00"),
        (refund.parts[0], {"refused_because": "Satz"}, "reason", "Satz"),
        (letter, {"title": "Neues Testament"}, "title", "Neues Testament"),
        (letter, {"date": "2024-03-02"}, "date", "2024-03-02"),
        (letter, {"addressee": "christel"}, "addressee", "christel"),
    ]
    for entry, changes, field, wanted in cases:
        correct(entry, **changes)
        state = store.load()
        holder, stored = amend._find(entry.id, state)
        now = state.paper(entry.id).now if entry is letter else amend._now(holder, stored, state)
        assert amend._json(now, field) == wanted, changes
        assert_consistent()


def test_matching_uses_corrected_values():
    first = file(INVOICE)
    correct(first.letters[0], number="PG-2026-0816")
    result = scan(REMINDER | {"refers_to": "PG-2026-0816"})
    assert result["outcome"] == "filed" and result["bill"]["bill_id"] == str(first.id)


def test_a_rescan_read_the_old_way_is_still_recognised():
    """V2: what was corrected here may be read the old way again. That is a question, never a link."""
    first = file(INVOICE)
    correct(first.letters[0], number="PG-2026-0816", amount_demanded="148.50")
    result = scan(INVOICE)
    assert result["outcome"] == "pending_review"
    assert result["candidates"][0]["bill_id"] == str(first.id)


def test_the_amount_of_the_invoice_is_the_debt_and_that_of_a_reminder_is_not():
    first = file(INVOICE)
    file(REMINDER)
    correct(first.letters[0], amount_demanded="148.50")
    assert sums(first)[0] == "148.50"
    correct(first.letters[0], amount_demanded="184.50")
    shown = preview(bill(first).letters[1], amount_demanded="190.00")
    assert shown["after"]["bills"][0]["owed"] == "184.50"
    assert any("190.00 EUR" in warning and "not explained" in warning for warning in shown["warnings"])


def test_correcting_a_payment_reference_keeps_the_old_one():
    first = file(INVOICE)
    pay(first)
    correct(first.letters[0], reference="PG-NEU")
    now = bill(first)
    assert [entry.reference for entry in now.references] == ["PG-2026-0815", "PG-NEU"]
    item = status.outstanding_item(now, store.load())
    assert item["pay"]["reference"] == "PG-NEU" and item["earlier_references"] == ["PG-2026-0815"]
    assert now.transfers[0].reference == "PG-2026-0815"


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"amount_demanded": "0.00"}, "not positive"),
        ({"amount_demanded": "1.234,56"}, "1234.56"),
        ({"issued": "2099-01-01"}, "future"),
        ({"due": "2026-01-01"}, "before the issue date"),
        ({"iban": iban(1)[:-1] + "9"}, "IBAN"),
        ({"issuer": None}, "issuer is missing"),
        ({"number": "PG-2026-0815"}, "already has these values"),
        ({"delivered": "2026-11-13"}, "only for a court"),
        ({"addressee": "christel"}, "belongs to the whole bill"),
        ({"paid_to": "X"}, "not a field of a letter"),
        ({"unknown": 1}, "not valid"),
        ({}, "No new value"),
        ({"deadline_done": True}, "no deadline"),
    ],
)
def test_implausible_corrections_are_refused(changes, match):
    first = file(INVOICE)
    refused(match, first.letters[0], **changes)


def test_a_correction_that_would_create_a_duplicate():
    first, second = file(INVOICE), file(INVOICE, issuer="Ganz Andere Praxis", number="A-1", issued="2026-11-20", reference="A-1")
    shown = preview(second.letters[0], issuer=PRACTICE, number="PG-2026-0815")
    assert any(f"POSSIBLE DUPLICATE: it would then look like the bill {first.id}" in w for w in shown["warnings"])


def test_correcting_the_amount_of_a_paid_bill_shows_the_rest():
    first = file(INVOICE)
    pay(first, "184.50")
    shown = preview(first.letters[0], amount_demanded="194.50")
    assert (shown["before"]["bills"][0]["open"], shown["after"]["bills"][0]["open"]) == ("0.00", "10.00")
    shown = preview(first.letters[0], amount_demanded="174.50")
    assert any("10.00 EUR more than owed" in warning for warning in shown["warnings"])


def test_a_receipt_that_was_a_bill_and_back():
    first = file(OTHER)
    letter = first.letters[0]
    correct(letter, role="receipt")
    assert sums(first) == ("60.00", "60.00", "0.00")
    correct(bill(first).letters[0], role="invoice")
    assert sums(first) == ("60.00", "0.00", "60.00")
    assert_consistent()


def test_proven_and_estimated_payments_follow_the_issue_date():
    receipt = file(OTHER, role="receipt")
    correct(receipt.letters[0], issued="2026-04-05")
    assert bill(receipt).transfers[0].date == date(2026, 4, 5)
    result = scan(INVOICE, defaults=BatchDefaults(assume_paid=True))
    first = bill(result["bill"]["bill_id"])
    assert first.transfers[0].note == ESTIMATED_PAYMENT
    correct(first.letters[0], issued="2026-11-10")
    assert bill(first).transfers[0].date == date(2026, 11, 10)


def test_a_credit_note_needs_davids_word():
    first = file(INVOICE)
    file_id = answer(scan(INVOICE | {"role": "other", "number": "GS-1", "amount_demanded": "20.00", "issued": "2026-12-01", "due": None}), bill_id=str(first.id), charges=[])
    letter = file_id["document"]["id"]
    refused("credit_note: true", letter, role="credit_note")
    correct(letter, role="credit_note", credit_note=True)
    assert sums(first) == ("164.50", "0.00", "164.50")


# --- Places ----------------------------------------------------------------------------------------------


def test_the_whole_folder_moves_and_the_empty_one_goes():
    first = file(INVOICE)
    file(FINAL_REMINDER)
    correct(first, addressee="christel")
    folder = config.archive_dir() / "bill_medical" / "christel" / "physiotherapie-gruenspecht_pg-2026-0815"
    assert len(list(folder.iterdir())) == 2
    assert not (config.archive_dir() / "bill_medical" / "david").exists()
    assert_consistent()
    correct(bill(first), category="bill")
    assert_consistent()
    correct(bill(first), category="bill_medical", addressee="david")
    assert_consistent()


def test_the_folder_keeps_its_name():
    first = file(INVOICE)
    correct(first, creditor="Praxis Grünspecht-Neu")
    correct(first.letters[0], number="PG-9")
    assert bill(first).stored.folder == "physiotherapie-gruenspecht_pg-2026-0815"
    assert_consistent()


def test_moving_never_overwrites():
    first = file(INVOICE)
    there = config.archive_dir() / "bill_medical/christel" / first.stored.folder / Path(store.load().filed_path(first.letters[0].id)).name
    make_pdf(there)
    foreign = there.read_bytes()
    refused("another file is already at", first, addressee="christel")
    assert there.read_bytes() == foreign


def test_a_crash_while_moving_is_repaired(monkeypatch):
    first = file(INVOICE)
    file(REMINDER)
    with monkeypatch.context() as patch:
        patch.setattr(filing, "sync", lambda state, pdf_id: (_ for _ in ()).throw(filing.PdfError("open")))
        done = correct(first, addressee="christel")
    assert len(done["pdf_failures"]) == 2
    from christel import queries

    ids = queries.query_bills()["unfinished_pdfs"]["ids"]
    assert len(ids) == 2
    assert queries.find_pdf(ids[0])[1].is_file()  # it is still found at its old place
    mutations.resync_pdf_metadata(ids)
    assert "unfinished_pdfs" not in queries.query_bills()
    assert_consistent()


def test_papers_of_one_name_get_different_places():
    ours = scan(paper())["document"]
    hers = answer(scan(paper(addressee="christel")), another_one=True)["document"]
    assert Path(ours["filed_path"]).name == Path(hers["filed_path"]).name == "2024-03-01_testament.pdf"
    correct(ours["id"], addressee="christel")
    assert_consistent()
    third = answer(scan(paper(addressee="christel")), another_one=True)["document"]["filed_path"]
    assert third.endswith("2024-03-01_testament_2.pdf")
    assert_consistent()


def test_a_new_scan_never_takes_a_former_place():
    ours = scan(paper())["document"]
    correct(ours["id"], addressee="christel")
    assert answer(scan(paper()), another_one=True)["document"]["filed_path"] != ours["filed_path"]
    first = file(INVOICE)
    correct(first, addressee="christel")
    again = answer(scan(INVOICE), new_bill=True)
    assert "pg-2026-0815_2/" in again["document"]["filed_path"]
    assert_consistent()


# --- Moving letters ---------------------------------------------------------------------------------------


def two_bills():
    return file(INVOICE), file(OTHER)


def test_a_letter_filed_in_the_wrong_bill():
    first, other = two_bills()
    file(FINAL_REMINDER)
    letter = bill(first).letters[1]
    done = correct(letter, "gehört zur Gärtnerei", bill_id=str(other.id), charges=[fee("late_fee", "5.00")])
    assert done["done"]["pdfs_that_move"][0]["to"].endswith("g-1/2027-01-22_physiotherapie-gruenspecht_final-reminder.pdf")
    assert sums(first) == ("184.50", "0.00", "184.50")
    assert sums(other) == ("65.00", "0.00", "65.00")
    assert [entry.id for entry in bill(other).letters][-1] == letter.id
    assert len(bill(first).stored.letters) == 2 and len(bill(first).letters) == 1
    assert_consistent()
    # and back again: its old charge must not count beside a new one
    correct(letter, "doch nicht", bill_id=str(first.id))
    assert (sums(first)[0], sums(other)[0]) == ("189.50", "60.00")
    assert_consistent()
    correct(letter, "doch", bill_id=str(other.id), charges=[fee("late_fee", "5.00")])
    assert (sums(first)[0], sums(other)[0]) == ("184.50", "65.00")
    assert_consistent()


def test_the_reference_goes_with_its_letter_unless_a_transfer_used_it():
    first, other = two_bills()
    file(COLLECTION)
    letter = bill(first).letters[1]
    correct(letter, "x", bill_id=str(other.id), charges=[])
    assert [entry.reference for entry in bill(first).references] == ["PG-2026-0815"]
    assert "INK-99321" in {entry.reference for entry in bill(other).references}
    correct(letter, "x", bill_id=str(first.id), charges=[fee("collection_fee", "37.40")])
    pay(first, "50.00", reference="INK-99321")
    correct(letter, "x", bill_id=str(other.id), charges=[])
    assert [entry.reference for entry in bill(first).references] == ["PG-2026-0815", "INK-99321"]


def test_moving_the_invoice_away_never_hides_the_debt():
    first = file(INVOICE)
    file(FINAL_REMINDER)
    correct(first.letters[0], "eigene Rechnung", new_bill=True)
    assert sums(first) == ("189.50", "0.00", "189.50")
    assert [found.id for found in store.load().bills][0] == first.id and len(store.load().bills) == 2
    assert_consistent()


def test_moving_the_first_letter_away_counts_no_fee_twice():
    """A reminder opened the bill; the final reminder's 5.00 is also within what David called the collector's."""
    first, other = file(REMINDER), file(OTHER)
    answer(scan(COLLECTION | {"fees": [fee("collection_fee", "32.40")]}), charges=[fee("collection_fee", "37.40")])
    answer(scan(FINAL_REMINDER), charges=[])
    assert sums(first)[0] == "221.90"
    correct(first.letters[0], "x", bill_id=str(other.id), charges=[])
    assert sums(first)[0] == "221.90"


def test_transfers_stay_unless_david_moves_them():
    first, other = file(REMINDER), file(OTHER)
    pay(first, "50.00")
    refused("move_transfers: true", first.letters[0], bill_id=str(other.id), charges=[])
    correct(first.letters[0], "x", bill_id=str(other.id), charges=[], move_transfers=True)
    assert sums(other) == ("60.00", "50.00", "10.00")
    assert not bill(first).letters and not bill(first).transfers
    assert_consistent()


def test_two_bills_that_are_one_are_joined():
    """A reminder opened a bill of its own; later its invoice turns up and David says they are one."""
    orphan = file(REMINDER)
    first = bill(answer(scan(INVOICE), new_bill=True)["bill"]["bill_id"])
    pay(orphan, "84.50")
    correct(orphan, "ist dieselbe", bill_id=str(first.id), move_transfers=True)
    assert sums(first) == ("184.50", "84.50", "100.00")
    assert len(status.outstanding(store.load().bills, store.load(), PAID)["to_transfer"]) == 1
    assert_consistent()


def test_reclaims_are_moved_on_request():
    orphan = file(REMINDER)
    first = bill(answer(scan(INVOICE), new_bill=True)["bill"]["bill_id"])
    mutations.mark_submitted_to_insurer([orphan.id], PAID, "health_insurance")
    refused("move_reclaims: true", orphan, bill_id=str(first.id))
    correct(orphan, "ist dieselbe", bill_id=str(first.id), move_reclaims=True)
    assert status.reclaim_status(bill(first), store.load()) == "submitted"


def test_joining_two_bills_with_two_different_invoices_is_refused():
    first, other = two_bills()
    refused("Only one with the same amount can be a second copy", other, bill_id=str(first.id))


def test_from_paper_to_bill_and_back():
    first = file(INVOICE)
    found = scan(paper(title="Schreiben der Praxis", issued="2026-12-18"))["document"]
    correct(found["id"], "ist eine Mahnung", bill_id=str(first.id), role="reminder", issuer=PRACTICE, amount_demanded="184.50")
    assert [letter.role for letter in bill(first).letters] == [Role.INVOICE, Role.REMINDER]
    assert not any(entry.counts for entry in store.load().papers)
    assert_consistent()
    correct(found["id"], "doch nicht", to_paper=True, title="Schreiben der Praxis")
    assert len(bill(first).letters) == 1 and sums(first)[0] == "184.50"
    assert_consistent()
    correct(found["id"], "eigene", new_bill=True, category="bill", role="invoice", issuer="Neu", amount_demanded="12.00")
    assert sorted(sums(found_bill)[0] for found_bill in store.load().bills) == ["12.00", "184.50"]
    assert_consistent()


def test_a_moved_letter_is_a_duplicate_only_once():
    first, other = two_bills()
    path = make_pdf(config.inbox_dir() / "again.pdf", seed="same")
    content = path.read_bytes()
    ingest.ingest_file(path, None, extractor(FINAL_REMINDER))
    correct(bill(first).letters[1], "x", bill_id=str(other.id), charges=[])
    path.write_bytes(content)
    result = ingest.ingest_file(path, None, extractor(FINAL_REMINDER))
    assert result["outcome"] == "duplicate" and result["document"]["bill_id"] == str(other.id)


def test_a_separated_bill_is_not_mailed_twice(mail_settings):
    first = file(INVOICE)
    send([first.id], lambda message, settings: None)
    file(REMINDER)
    correct(first.letters[0], "eigene Rechnung", new_bill=True)
    new = store.load().bills[1]
    assert status.reclaim_status(new, store.load()) == "not_submitted"
    with pytest.raises(EmailError, match="once linked to it.*second time"):
        insurer_email.submit_to_insurer([new.id])


# --- Deadlines, waivers ---------------------------------------------------------------------------------------


def test_a_court_order_counts_from_delivery():
    first = file(INVOICE)
    result = scan(INVOICE | {"role": "court_order", "issuer": "Amtsgericht Beispiel", "creditor": PRACTICE, "number": "26-B-1", "refers_to": "PG-2026-0815", "issued": "2026-12-20", "due": None})
    assert result["deadline_to_object"]["object_by"] == "2027-01-03"
    assert "envelope" in result["deadline_to_object"]["warning"]
    letter = bill(first).letters[1]
    correct(letter, "Umschlag", delivered="2026-12-23")
    [entry] = status.deadlines(store.load(), date(2026, 12, 26))
    assert (entry["object_by"], entry["days_left"]) == ("2027-01-06", 11) and "warning" not in entry
    correct(letter, "Widerspruch eingelegt", deadline_done=True)
    assert status.deadlines(store.load(), date(2026, 12, 26)) == []
    done = next(entry for entry in bill(first).stored.history if entry.type == "deadline_done")
    undo(done)
    assert len(status.deadlines(store.load(), date(2026, 12, 26))) == 1


def test_a_waived_rest_counts_only_with_its_transfer():
    first = file(INVOICE, discount_terms="2 % bis 20.11.2026")
    pay(first, "180.81", waive_rest=True)
    assert sums(first) == ("184.50", "180.81", "0.00")
    undo(bill(first).transfers[0])
    assert sums(first)[2] == "184.50"
    undo(bill(first).stored.history[-1])
    assert sums(first)[2] == "0.00"
    undo(bill(first).waivers[0])
    assert sums(first)[2] == "3.69"
    correct(bill(first).transfers[0], "Skonto", waive_rest=True)
    assert sums(first)[2] == "0.00"


# --- Rules for the code itself -------------------------------------------------------------------------------------


def test_nothing_else_reads_the_values_first_filed():
    """`.stored` is for the modules that derive or extend the database."""
    allowed = {"current.py", "store.py", "amend.py", "recovery.py", "status.py", "queries.py", "insurer_email.py", "filing.py", "ingest.py"}
    folder = Path(christel.__file__).parent
    readers = {
        path.name
        for path in folder.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr == "stored"
    }
    assert readers <= allowed
    # outside the first four, only ids, history, folder, bookkeeping and what was ever recorded
    harmless = {"history", "letters", "parts", "folder", "bills", "papers", "model_dump"}
    for name in allowed - {"current.py", "store.py", "amend.py", "recovery.py"}:
        for node in ast.walk(ast.parse((folder / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute) and node.value.attr == "stored":
                assert node.attr in harmless, f"{name}: .stored.{node.attr}"


def test_the_history_carries_what_the_plan_asks_for():
    first = file(INVOICE)
    pay(first)
    undo(bill(first).transfers[0], "doppelt gebucht")
    correct(first.letters[0], due="2026-12-13")
    raw = json.loads(config.documents_json_path().read_text(encoding="utf-8"))["bills"][0]["history"]
    assert set(raw[0]) == {"id", "recorded_at", "type", "date", "entry", "reason"}
    assert set(raw[1]) == {"id", "recorded_at", "type", "date", "entry", "field", "old", "new", "reason"}
    assert (raw[0]["reason"], raw[1]["old"], raw[1]["new"]) == ("doppelt gebucht", "2026-12-12", "2026-12-13")
    assert UUID(raw[0]["entry"]) == bill(first).stored.transfers[0].id


def test_the_bill_stays_one_debt_after_everything():
    first = file(INVOICE)
    for fields in (REMINDER, FINAL_REMINDER, COLLECTION):
        file(fields)
    assert the_bill().id == first.id
    assert sums(first)[0] == "221.90"


def test_joining_that_settles_a_bill_is_announced():
    orphan = file(REMINDER)
    first = bill(answer(scan(INVOICE), new_bill=True)["bill"]["bill_id"])
    pay(orphan, "184.50")
    shown = preview(orphan, bill_id=str(first.id), move_transfers=True)
    assert any(warning.startswith("SETTLED") and "184.50" in warning for warning in shown["warnings"])


def test_a_paper_that_became_a_bill_can_be_mailed(mail_settings):
    from tests.helpers import paper, send

    filed = scan(paper(issuer="Labor Ost"))["document"]["id"]
    values = dict(role="invoice", issuer="Labor Ost", number="L-1", issued="2026-11-02", amount_demanded="80.00")
    correct(filed, "ist eine Rechnung", new_bill=True, category="bill_medical", **values)
    [found] = store.load().bills
    sent = []
    assert send([found.id], lambda message, settings: sent.append(message))["sent"] and len(sent) == 1
