"""Rebuilding a lost database from the filed PDFs. There are no backups, by David's decision."""

import json
from datetime import date

import pytest

from christel import (
    amend,
    config,
    ingest,
    insurer_email,
    mutations,
    queries,
    recovery,
    status,
    store,
)
from christel.errors import EmailError, StoreError
from tests.helpers import (
    COLLECTION,
    EXAMPLE,
    FINAL_REMINDER,
    INVOICE,
    REMINDER,
    assert_consistent,
    bill,
    confirmed,
    fail,
    file,
    output,
    paper,
    scan,
    sums,
    the_bill,
)

PAID = date(2026, 12, 20)


def pay(which, amount="100.00"):
    return mutations.mark_paid([{"bill": which.id, "amount": amount}], PAID)


def lose_everything():
    config.documents_json_path().unlink()


# --- Recovery ------------------------------------------------------------------------------


def test_nothing_is_written_without_being_asked():
    file(INVOICE)
    lose_everything()
    assert recovery.rebuild()["written"] is False
    assert not config.documents_json_path().exists()
    with pytest.raises(StoreError, match="christel.recovery"):
        store.load()


def test_an_existing_database_is_never_replaced():
    file(INVOICE)
    with pytest.raises(StoreError, match="never replaced"):
        recovery.rebuild(write=True)


def test_no_copy_of_the_database_is_ever_made():
    pay(file(INVOICE))
    content = config.documents_json_path().read_bytes()
    everything = [*config.onedrive_root().rglob("*"), *config.state_dir().rglob("*")]
    assert [path for path in everything if path.is_file() and path.read_bytes() == content] == [config.documents_json_path()]
    assert not [path for path in everything if "backup" in path.name]


def test_a_restored_bill_is_never_simply_unpaid(mail_settings):
    first = file(INVOICE)
    pay(first, "184.50")
    lose_everything()
    recovery.rebuild(write=True)
    found = queries.query_bills()["outstanding"]
    assert found["to_transfer"] == [] and found["totals_to_transfer"] == {}
    [item] = found["payments_unknown_do_not_transfer_yet"]
    assert any(warning.startswith("PAYMENTS UNKNOWN") for warning in item["warnings"])
    with pytest.raises(EmailError, match="not known whether it was submitted"):
        insurer_email.submit_to_insurer([first.id])

    pay(first, "184.50")  # David found it in his bank's history
    assert "payments_unknown_do_not_transfer_yet" not in queries.query_bills()["outstanding"]
    assert status.PAYMENTS_UNKNOWN in bill(first).tags  # a later fee would still be doubtful
    confirmed(amend.correct_record, first.id, {"tags": []}, "alles nachgetragen")
    file(FINAL_REMINDER)
    [item] = queries.query_bills()["outstanding"]["to_transfer"]
    assert item["open"] == "5.00" and not any("PAYMENTS UNKNOWN" in warning for warning in item["warnings"])


def test_corrected_and_moved_letters_come_back_as_they_are_now():
    first, other = file(INVOICE), file(output())
    file(REMINDER)
    letter = bill(first).letters[1]
    confirmed(amend.correct_record, letter.id, {"bill_id": str(other.id), "charges": []}, "verwechselt")
    confirmed(amend.correct_record, first.id, {"addressee": "christel"}, "für sie")
    scan(paper(issuer="Notar Beispiel"))
    lose_everything()
    recovery.rebuild(write=True)
    assert [e.id for e in bill(other).letters] == [other.letters[0].id, letter.id]
    assert bill(first).addressee.value == "christel" and len(bill(first).letters) == 1
    assert store.load().papers[0].now.issuer == "Notar Beispiel"
    assert_consistent_after_resync()


def test_a_second_copy_left_by_an_interrupted_move_is_named():
    first = file(INVOICE)
    old = config.resolve_filed_path(first.letters[0].filed_path)
    content = old.read_bytes()
    confirmed(amend.correct_record, first.letters[0].id, {"due": "2026-12-13"}, "x")
    (old.parent / "copy.pdf").write_bytes(content)
    lose_everything()
    report = recovery.rebuild(write=True)
    assert len(report["extra_copies"]) == 1 and len(report["check_with_david"]) == 1
    assert the_bill().letters[0].due == date(2026, 12, 13)


def test_unclear_charges_are_questions():
    """The PDFs do not say which fees a letter lists: 5.00 more is a charge, what it is for is asked."""
    first = file(INVOICE)
    file(FINAL_REMINDER)
    lose_everything()
    report = recovery.rebuild(write=True)
    assert sums(first) == ("189.50", "0.00", "189.50")
    assert [charge.type.value for charge in bill(first).charges] == ["principal", "other"]
    assert any("5.00 more" in line for line in report["check_with_david"])


def assert_consistent_after_resync():
    state = store.load()
    assert not mutations.resync_pdf_metadata(state.pdf_ids()).get("pdf_failures")
    assert_consistent()


@pytest.mark.parametrize("order", [list(EXAMPLE), list(reversed(EXAMPLE))])
def test_the_example_comes_back_from_its_pdfs(order):
    first = file(EXAMPLE["invoice"])
    for name in order:
        if name != "invoice":
            file(EXAMPLE[name])
    pay(first)
    lose_everything()
    report = recovery.rebuild(write=True)
    assert "bank's history" in report["cannot_be_known"]
    now = the_bill()
    assert now.id == first.id and len(now.letters) == 5
    assert sums(now) == ("221.90", "0.00", "221.90")
    assert {entry.reference for entry in now.references} == {"PG-2026-0815", "INK-99321"}
    assert now.creditor == INVOICE["issuer"] and now.stored.folder == first.stored.folder
    item = status.outstanding_item(now, store.load())
    assert any("PAYMENTS UNKNOWN" in warning for warning in item["warnings"])
    assert_consistent_after_resync()


def test_only_a_collection_letter_is_left():
    file(COLLECTION)
    lose_everything()
    report = recovery.rebuild(write=True)
    assert any("creditor is not known" in line for line in report["check_with_david"])
    assert sums(the_bill())[2] == "221.90"


def test_a_corrected_reference_survives_in_the_pdf():
    first = file(INVOICE)
    confirmed(amend.correct_record, first.letters[0].id, {"reference": "PG-2026-0816"}, "verlesen")
    lose_everything()
    recovery.rebuild(write=True)
    assert {entry.reference for entry in the_bill().references} == {"PG-2026-0815", "PG-2026-0816"}
    assert the_bill().letters[0].pay_to.reference == "PG-2026-0816"


def test_a_pdf_that_cannot_be_used_stops_the_rebuild():
    file(INVOICE)
    lose_everything()
    (config.archive_dir() / "bill" / "stray.pdf").parent.mkdir(parents=True, exist_ok=True)
    (config.archive_dir() / "bill" / "stray.pdf").write_bytes(b"%PDF-1.4 broken")
    assert len(recovery.rebuild()["unusable"]) == 1
    with pytest.raises(StoreError, match="would be left out.*stray.pdf"):
        recovery.rebuild(write=True)


def test_the_command_line(monkeypatch, capsys):
    file(INVOICE)
    lose_everything()
    monkeypatch.setattr("sys.argv", ["recovery", "--write"])
    recovery.main()
    assert json.loads(capsys.readouterr().out)["bills"] == 1
    with pytest.raises(SystemExit, match="never replaced"):
        recovery.main()


def test_a_failed_database_write_leaves_no_pdf_behind(monkeypatch):
    file(INVOICE)
    with monkeypatch.context() as patch, pytest.raises(OSError, match="full"):
        patch.setattr(ingest.store, "save", fail(OSError("full")))
        scan(output())
    assert_consistent()
