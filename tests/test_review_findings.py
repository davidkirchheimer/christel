"""Errors that the review found (each of these tests failed before)."""

import errno
import sqlite3
from datetime import date
from uuid import UUID

import pytest

from christel import (
    amend,
    atomic,
    config,
    filing,
    ingest,
    mutations,
    pending,
    recovery,
    status,
    store,
)
from christel.errors import IngestError, MutationError, PdfError, StoreError
from christel.extraction import Extractor
from christel.models import Addressee
from tests.helpers import (
    COLLECTION,
    FINAL_REMINDER,
    INVOICE,
    REMINDER,
    Desktop,
    FakeClient,
    answer,
    assert_consistent,
    bill,
    confirmed,
    extractor,
    fail,
    fee,
    file,
    iban,
    make_pdf,
    output,
    paper,
    scan,
    sums,
    the_bill,
)

DAY = date(2027, 2, 20)


# --- 1: an IBAN is not proven by being printed ----------------------------------------------------


@pytest.mark.parametrize("paid", [False, True])
def test_a_changed_iban_always_warns(paid):
    """Another bill of the same sender shows the new IBAN too, which nobody ever paid."""
    file(output(issuer=INVOICE["issuer"], number="PG-1", reference="PG-1", amount_demanded="20.00", iban=iban(9)))
    which = file(INVOICE)
    if paid:
        mutations.mark_paid([{"bill": which.id, "amount": "10.00"}], date(2026, 12, 1))
    result = scan(REMINDER | {"iban": iban(9), "amount_demanded": "174.50" if paid else "184.50"})
    assert any("CHANGED PAYEE" in text for text in result["warnings"])


# --- 2: undoing half of a move ----------------------------------------------------------------------


def test_a_payment_never_counts_in_two_bills():
    first = file(REMINDER)
    other = file(output())
    mutations.mark_paid([{"bill": first.id, "amount": "100.00"}], DAY)
    confirmed(amend.correct_record, first.letters[0].id, {"bill_id": str(other.id), "charges": [], "move_transfers": True}, "x")
    cancelled = [entry for entry in store.load().stored.bills[0].history if entry.type == "cancelled"]
    assert cancelled
    for entry in cancelled:
        with pytest.raises(MutationError, match="Move that letter back"):
            amend.undo_event(entry.id, "x")
    assert sum(len(found.transfers) for found in store.load().bills) == 1


def test_a_fee_never_counts_in_two_bills():
    first, other = file(INVOICE), file(output())
    final = file(FINAL_REMINDER).letters[-1]
    confirmed(amend.correct_record, final.id, {"bill_id": str(other.id), "charges": [fee("late_fee", "5.00")]}, "x")
    assert sums(first)[0] == "184.50" and sums(other)[0] == "1239.56"
    confirmed(amend.correct_record, final.id, {"bill_id": str(first.id)}, "zurück")
    assert sums(first)[0] == "189.50" and sums(other)[0] == "1234.56"
    [cancelled] = [entry for entry in bill(first).stored.history if entry.type == "cancelled"]
    with pytest.raises(MutationError, match="Move that letter back"):
        amend.undo_event(cancelled.id, "x")


# --- 3: joining two bills that are the same one ---------------------------------------------------------


def test_duplicate_bills_can_be_joined():
    first = file(INVOICE)
    twin = bill(answer(scan(INVOICE), new_bill=True)["bill"]["bill_id"])
    mutations.mark_paid([{"bill": twin.id, "amount": "100.00"}], DAY)
    confirmed(amend.correct_record, twin.id, {"bill_id": str(first.id), "move_transfers": True}, "dieselbe")
    assert sums(first) == ("184.50", "100.00", "84.50")
    assert [letter.role.value for letter in bill(first).letters] == ["invoice", "other"]
    assert len(status.claim(bill(first), "health_insurance", store.load()).parts) == 1
    assert_consistent()


# --- 4: the list of waiting scans ---------------------------------------------------------------------------


def test_forty_waiting_scans_fit_into_one_answer():
    doubt = [{"field": "amount_demanded", "problem": "Two totals are printed, the first is crossed out", "values": ["100,00", "110,00"]}]
    for number in range(40):
        name = f"N-{number}"
        scan(output(number=name, issuer=f"Firma {number} Nord", reference=name, amount_demanded=f"{number + 10}.00", iban=iban(number + 1),
                    uncertain_fields=["amount_demanded", "issuer"], doubt_details=doubt))  # fmt: skip
    tools = Desktop()
    listed = tools("list_pending_review")
    assert listed["count"] == 40 and len(tools.contents[0].text) < 100_000
    row = listed["items"][3]
    assert row["issuer"] == "Firma 3 Nord" and {question["field"] for question in row["questions"]} == {"amount_demanded", "issuer"}
    item = tools("list_pending_review", id=row["id"])["item"]
    assert item["id"] == row["id"] and len(item["attempts"]) == 3 and item["proposed_fields"]
    assert "no waiting item" in tools.refused("list_pending_review", id="nonsense")


# --- 5: recovery -----------------------------------------------------------------------------------------------


def rebuild():
    config.documents_json_path().unlink()
    return recovery.rebuild(write=True)


def test_recovery_uses_corrected_values():
    first = file(INVOICE | {"issuer": "Physiotherapie Falsch"})
    confirmed(amend.correct_record, first.letters[0].id, {"issuer": "Physiotherapie Richtig"}, "verlesen")
    rebuild()
    assert the_bill().creditor == "Physiotherapie Richtig"


def test_recovery_reports_pdfs_that_disagree(monkeypatch):
    first = file(INVOICE)
    file(REMINDER)
    real = filing.sync
    with monkeypatch.context() as patch:  # the invoice was open in a viewer during the correction
        patch.setattr(filing, "sync", lambda state, pdf: fail(PdfError("open"))() if pdf == first.letters[0].id else real(state, pdf))
        confirmed(amend.correct_record, first.id, {"addressee": "christel"}, "x")
    report = rebuild()
    assert any("addressee" in text and "christel" in text and "david" in text for text in report["check_with_david"])
    assert the_bill().addressee is Addressee.DAVID


def test_recovery_reports_another_creditor():
    first = file(INVOICE)
    reminder = file(REMINDER).letters[-1]
    confirmed(amend.correct_record, reminder.id, {"issuer": "Labor Beispiel"}, "x")
    assert any("Labor Beispiel" in text for text in rebuild()["check_with_david"])
    assert bill(first).creditor == INVOICE["issuer"]


def test_recovery_is_silent_about_a_collector():
    file(INVOICE)
    file(COLLECTION)
    assert not any("Is that right?" in text for text in rebuild()["check_with_david"])


# --- 6: an insurer's letter while pending_review.json is locked ------------------------------------------------------


def test_an_insurers_letter_keeps_its_proposal(monkeypatch):
    file(INVOICE)
    decided = [{"number": INVOICE["number"], "issuer": None, "billed": None, "accepted": "150.00", "refused": "34.50", "reason": "x"}]
    make_pdf(config.inbox_dir() / "a.pdf")
    monkeypatch.setattr(pending, "put", fail(StoreError("locked")))
    [result] = ingest.run_batch_ingest(config.inbox_dir(), None, extractor(paper(title="Leistungsabrechnung", decisions=decided)))["results"]
    assert result["outcome"] == "filed" and result["insurer_decision"]["bills"][0]["accepted"] == "150.00"
    assert any("not be put on the list" in text for text in result["warnings"])
    assert len(store.load().papers) == 1


# --- 7: a letter out of a chain of corrections --------------------------------------------------------------------------


@pytest.mark.parametrize(("moved", "left"), [(1, "80.00"), (2, "90.00")])
def test_a_letter_can_leave_a_chain_of_corrections(moved, left):
    base = output(number="A-1", reference="A-1", amount_demanded="100.00")
    which = file(base)
    for amount, issued in (("90.00", "2026-04-10"), ("80.00", "2026-04-20")):
        about = {"role": "correction", "number": f"K-{amount}", "refers_to": "A-1", "amount_demanded": amount, "issued": issued}
        assert scan(base | about)["outcome"] == "filed"
    assert sums(which)[0] == "80.00"
    confirmed(amend.correct_record, bill(which).letters[moved].id, {"new_bill": True}, "gehört nicht dazu")
    assert sums(which)[0] == left
    assert_consistent()


# --- 8: a full disk, a locked database --------------------------------------------------------------------------------------


@pytest.mark.parametrize("error", [OSError(errno.ENOSPC, "No space left on device"), PermissionError(13, "denied")])
def test_a_full_disk_says_so_and_stops_the_batch(monkeypatch, error):
    which = file(INVOICE)
    before = config.documents_json_path().read_bytes()
    for name in ("a", "b", "c"):
        make_pdf(config.inbox_dir() / f"{name}.pdf")
    client = FakeClient(output())
    reader = Extractor(client)
    with monkeypatch.context() as patch:
        patch.setattr(atomic.os, "replace", fail(error))
        patch.setattr(atomic, "_DELAY_SECONDS", 0)
        text = Desktop().refused("mark_paid", transfers=[{"bill": str(which.id), "amount": "1.00"}], date="2027-02-20")
        assert "Nothing was recorded" in text and "disk full" in text and "Internal error" not in text
        report = ingest.run_batch_ingest(config.inbox_dir(), None, reader)
    assert report["stopped"] and len(report["results"]) <= 1 and len(client.calls) <= 1
    assert config.documents_json_path().read_bytes() == before and len(list(config.inbox_dir().glob("*.pdf"))) == 3
    assert ingest.run_batch_ingest(config.inbox_dir(), None, extractor(output()))["results"][0]["outcome"] == "filed"
    assert_consistent()


def test_a_locked_working_file_is_named_too(monkeypatch):
    make_pdf(config.inbox_dir() / "a.pdf")
    monkeypatch.setattr(ingest, "SqliteSaver", fail(sqlite3.OperationalError("database is locked")))
    with pytest.raises(StoreError, match="Nothing was recorded"):
        ingest.ingest_file(config.inbox_dir() / "a.pdf", extractor=extractor(output()))
    report = ingest.run_batch_ingest(config.inbox_dir(), None, extractor(output()))
    assert "locked" in report["stopped"] and len(report["results"]) <= 1


def test_a_working_file_that_fails_after_filing_does_not_deny_it(monkeypatch):
    from langgraph.checkpoint.sqlite import SqliteSaver

    path, real = make_pdf(config.inbox_dir() / "a.pdf"), SqliteSaver.put

    def put(self, *args, **kwargs):
        if store.load().bills:
            raise sqlite3.OperationalError("database or disk is full")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(SqliteSaver, "put", put)
    result = ingest.ingest_file(path, extractor=extractor(output()))
    assert result["outcome"] == "filed" and any("disk is full" in text for text in result["warnings"])
    assert result["document"]["id"] == str(the_bill().letters[0].id)


def test_a_letter_that_had_split_the_amount_can_go_and_come_back():
    base = output(role="reminder", number=None, refers_to="A-1", reference="A-1", due=None)
    which = file(base | {"amount_demanded": "102.50", "issued": "2026-06-01"})
    split = scan(base | {"amount_demanded": "102.50", "issued": "2026-05-01", "fees": [fee("late_fee", "2.50")]})["document"]["id"]
    assert sorted(str(charge.amount) for charge in bill(which).charges) == ["100.00", "2.50"]
    stays = [fee("principal", "100.00"), fee("late_fee", "2.50")]
    confirmed(amend.correct_record, split, {"new_bill": True, "charges_that_stay": stays}, "x")
    confirmed(amend.correct_record, split, {"bill_id": str(which.id)}, "zurück")
    assert sums(which) == ("102.50", "0.00", "102.50")


# --- Found while building this round ------------------------------------------------------------------------------------------


def test_an_answer_never_replaces_two_things_at_once():
    file(INVOICE)
    result = scan(INVOICE)
    with pytest.raises(IngestError, match="cannot be combined"):
        answer(result, replacement_for=str(UUID(int=1)), new_bill=True)
