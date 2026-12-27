"""Gaps closed by David, second and third round (PLAN.md, 8 to 21), each with the figures given there."""

import json
import shutil
from datetime import date
from uuid import UUID

import pytest

from christel import (
    amend,
    config,
    fingerprint,
    ingest,
    insurer_email,
    mutations,
    pdf_sync,
    queries,
    recovery,
    special,
    status,
    store,
)
from christel.errors import (
    ChristelError,
    EmailError,
    IngestError,
    MutationError,
    StoreError,
)
from christel.ingest import BatchDefaults
from tests.helpers import (
    COLLECTION,
    COLLECTOR,
    FINAL_REMINDER,
    INVOICE,
    PRACTICE,
    REMINDER,
    SECOND_REMINDER,
    Desktop,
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
    send,
    sums,
    the_bill,
)

DAY = date(2027, 2, 20)
PAID = BatchDefaults(assume_paid=True)


def item():
    [only] = queries.query_bills()["outstanding"]["to_transfer"]
    return only


def credit(amount="20.00"):
    result = scan(INVOICE | {"role": "credit_note", "number": "G-1", "refers_to": INVOICE["number"], "issued": "2027-01-05",
                             "due": None, "amount_demanded": amount, "iban": None})  # fmt: skip
    return answer(result, credit_note=True, bill_id=str(the_bill().id))


# --- 8: credit notes and reclaims -------------------------------------------------------------


def test_a_reclaim_is_the_principal_minus_credits(mail_settings):
    which = file(INVOICE)
    assert credit()["outcome"] == "filed"
    preview = insurer_email.submit_to_insurer([which.id])["preview"]
    assert preview["bills"][0]["amount"] == "164,50 EUR" and "164,50 EUR" in preview["body"]
    assert any("20,00 EUR" in text for text in preview["warnings"])
    mutations.mark_submitted_to_insurer([which.id], DAY, "health_insurance")
    assert str(status.reclaim_amount(the_bill(), "health_insurance", store.load())) == "164.50"


def test_a_credit_after_the_reclaim_warns_with_both_figures():
    which = file(INVOICE)
    mutations.mark_submitted_to_insurer([which.id], date(2027, 1, 2), "health_insurance")
    done = credit()
    assert any("184.50" in text and "164.50" in text for text in done["warnings"])
    [entry] = queries.query_bills()["bills"][0]["reclaims"]
    assert "164.50" in entry["amount_changed"]


# --- 9: moving a letter ----------------------------------------------------------------------------


def test_a_fee_stays_as_long_as_a_remaining_letter_lists_it():
    which = file(INVOICE)
    final = file(FINAL_REMINDER).letters[-1]
    file(COLLECTION)
    done = confirmed(amend.correct_record, final.id, {"new_bill": True}, "falsch abgelegt")["done"]
    assert any("late_fee 5.00" in str(change.get("stays")) for change in done["changes"])
    assert sums(which) == ("221.90", "0.00", "221.90")


def test_the_principal_stays_too():
    which = file(INVOICE)
    file(REMINDER)
    confirmed(amend.correct_record, which.letters[0].id, {"new_bill": True}, "x")
    assert sums(which) == ("184.50", "0.00", "184.50") and bill(which).principal


def test_a_fee_that_only_the_moved_letter_lists_goes_with_it():
    which = file(INVOICE)
    file(REMINDER)
    final = file(FINAL_REMINDER).letters[-1]
    confirmed(amend.correct_record, final.id, {"new_bill": True}, "x")
    assert sums(which)[0] == "184.50"


def test_david_is_asked_if_it_is_not_clear_what_stays():
    which = file(INVOICE)
    first = file(FINAL_REMINDER).letters[-1]
    odd = scan(SECOND_REMINDER | {"issued": "2027-02-05", "due": None, "amount_demanded": "187.00"})
    answer(odd, bill_id=str(which.id), charges=[])
    with pytest.raises(MutationError, match="charges_that_stay"):
        amend.correct_record(first.id, {"new_bill": True}, "x")
    confirmed(amend.correct_record, first.id, {"new_bill": True, "charges_that_stay": [fee("late_fee", "5.00")]}, "x")
    assert sums(which)[0] == "189.50"


# --- 10: second copies -------------------------------------------------------------------------------


def test_the_same_reminder_in_another_file_is_asked_about():
    file(INVOICE)
    file(FINAL_REMINDER)
    result = scan(FINAL_REMINDER)
    assert "Is this a second copy?" in result["reason"]
    letter = the_bill().letters[-1]
    assert "Is this a second copy?" in answer(result, bill_id=str(the_bill().id))["reason"]  # the bill is no answer to that
    assert answer(result, duplicate_of=str(letter.id))["outcome"] == "dismissed"
    assert sums(the_bill())[0] == "189.50"


def test_it_can_be_a_further_letter():
    file(INVOICE)
    file(REMINDER)
    assert answer(scan(REMINDER), another_one=True)["outcome"] == "filed"
    assert len(the_bill().letters) == 3 and sums(the_bill())[0] == "184.50"


def test_a_paper_scanned_again_is_asked_about():
    first = scan(paper(issuer="Notar Beispiel"))
    result = scan(paper(issuer="Notar Beispiel"))
    assert "Is this a second copy?" in result["reason"] and first["document"]["id"] in result["reason"]
    assert answer(result, another_one=True)["outcome"] == "filed"
    assert scan(paper(issuer="Notar Beispiel", title="Vollmacht"))["outcome"] == "filed"


# --- 11: refused or partly refunded ---------------------------------------------------------------------


@pytest.mark.parametrize("refused", [None, "34.50"])
def test_a_partly_refunded_reclaim_is_not_mailed_again(mail_settings, refused):
    which = file(INVOICE)
    mutations.mark_submitted_to_insurer([which.id], date(2027, 1, 2), "health_insurance")
    share = {"bill": which.id, "amount": "150.00"} | ({"refused": refused, "reason": "x"} if refused else {})
    mutations.mark_reclaimed("health_insurance", DAY, "150.00", [share])
    with pytest.raises(EmailError, match="himself|yourself"):
        insurer_email.submit_to_insurer([which.id])
    later = mutations.mark_reclaimed("health_insurance", DAY, "34.50", [{"bill": which.id, "amount": "34.50"}])
    assert later["bills"][0]["reclaims"][0]["status"] == "refunded"


# --- 12: two payees for the same money ---------------------------------------------------------------------


@pytest.mark.parametrize(("who", "expected"), [(COLLECTOR, [("221.90", COLLECTOR, "INK-99321")]), (PRACTICE, None)])
@pytest.mark.parametrize("order", [(INVOICE, COLLECTION), (COLLECTION, INVOICE)])
def test_david_is_asked_whom_he_paid(order, who, expected):
    assert scan(order[0], defaults=PAID)["outcome"] == "filed"
    result = scan(order[1], defaults=PAID)
    if "belong" in result["reason"]:
        result = answer(result, bill_id=str(the_bill().id))
    assert "Whom did David pay?" in result["reason"] and COLLECTOR in result["reason"] and PRACTICE in result["reason"]
    assert answer(result, paid_to=who)["outcome"] == "filed"
    found = the_bill()
    assert sums(found) == ("221.90", "221.90", "0.00") and {t.paid_to for t in found.transfers} == {who}
    if expected:
        assert [(str(t.amount), t.paid_to, t.reference) for t in found.transfers] == expected


def test_one_payee_is_not_asked_about():
    scan(INVOICE, defaults=PAID)
    assert scan(FINAL_REMINDER, defaults=PAID)["outcome"] == "filed"
    assert sums(the_bill())[2] == "0.00"


# --- 13: payments unknown ------------------------------------------------------------------------------------


def lose_the_database():
    config.documents_json_path().unlink()
    return recovery.rebuild(write=True)


def test_payments_stay_unknown_until_david_says_that_the_bill_is_complete():
    which = file(INVOICE)
    lose_the_database()
    mutations.mark_paid([{"bill": which.id, "amount": "100.00"}], DAY)
    assert status.PAYMENTS_UNKNOWN in bill(which).tags
    shown = amend.correct_record(which.id, {"tags": ["praxis"]}, "x")["preview"]
    assert any("Only if David has said" in text for text in shown["warnings"])


def test_a_letter_takes_that_doubt_to_its_new_bill():
    which = file(INVOICE)
    file(REMINDER)
    lose_the_database()
    other = file(output(issuer="Labor Beispiel", number="L-1", reference="L-1", amount_demanded="20.00", iban=iban(7)))
    reminder = bill(which).letters[1]
    confirmed(amend.correct_record, reminder.id, {"bill_id": str(other.id), "charges": []}, "x")
    assert status.PAYMENTS_UNKNOWN in bill(other).tags


# --- 14: an older database was put back ------------------------------------------------------------------------


def database():
    return config.documents_json_path()


def test_an_older_database_stops_every_change_and_every_result_says_so():
    which = file(INVOICE)
    older = database().read_bytes()
    letter = file(REMINDER).letters[-1]
    unknown = store.load().filed_path(letter.id)
    mutations.mark_paid([{"bill": which.id, "amount": "184.50"}], DAY)
    newer = database().read_bytes()
    database().write_bytes(older)

    tools = Desktop()
    for name, arguments in (("query_bills", {}), ("query_papers", {}), ("list_pending_review", {})):
        found = tools(name, **arguments)["older_database"]
        assert found["archived_pdfs_it_does_not_know"] == [unknown] and unknown in found["warning"]
    tools("fetch_document", id=str(which.letters[0].id))
    assert "older_database" in json.loads(tools.contents[0].text)
    waiting = make_pdf(config.inbox_dir() / "neu.pdf")
    for name, arguments in (
        ("mark_paid", {"transfers": [{"bill": str(which.id), "amount": "184.50"}], "date": "2027-02-20"}),
        ("run_batch_ingest", {"folder_path": str(config.inbox_dir())}),
        ("undo_event", {"entry_id": str(which.charges[0].id), "reason": "x"}),
        ("put_on_hold", {"bill_id": str(which.id), "note": "x"}),
        ("resync_pdf_metadata", {"ids": [str(which.letters[0].id)]}),
    ):
        assert "OLDER DATABASE" in tools.refused(name, **arguments)
    assert "OLDER DATABASE" in tools.refused("fetch_document", id="unknown")
    assert waiting.exists() and database().read_bytes() == older

    database().write_bytes(newer)  # David restores the right version
    assert "older_database" not in tools("query_bills")
    assert "nothing to confirm" in tools.refused("confirm_database")


def test_david_can_say_that_the_present_one_is_right():
    file(INVOICE)
    older = database().read_bytes()
    file(REMINDER)
    database().write_bytes(older)
    tools = Desktop()
    shown = tools("confirm_database")
    assert shown["preview"]["it_contains"] == {"bills": 1, "papers": 0}
    assert "preview_id" in tools.refused("confirm_database", confirm=True)
    tools.confirmed("confirm_database")
    assert "older_database" not in tools("query_bills")
    mutations.mark_paid([{"bill": the_bill().id, "amount": "1.00"}], DAY)


def test_an_emptied_folder_is_noticed_too():
    file(INVOICE)
    database().unlink()
    shutil.rmtree(config.archive_dir())
    assert "OLDER DATABASE" in store.why_doubtful()["warning"]
    with pytest.raises(StoreError, match="Nothing was changed"):
        scan(REMINDER)


def test_the_first_time_on_a_new_pc_raises_no_alarm():
    which = file(INVOICE)
    shutil.rmtree(config.state_dir())
    assert store.why_doubtful() is None
    mutations.mark_paid([{"bill": which.id, "amount": "1.00"}], DAY)
    older = database().read_bytes()
    mutations.mark_paid([{"bill": which.id, "amount": "2.00"}], DAY)
    database().write_bytes(older)
    assert store.why_doubtful()


def test_on_a_new_pc_an_older_database_is_seen_by_the_archive():
    file(INVOICE)
    older = database().read_bytes()
    file(REMINDER)
    shutil.rmtree(config.state_dir())
    database().write_bytes(older)
    assert "first use" in store.why_doubtful()["warning"]


def test_changes_made_on_another_pc_are_no_alarm():
    which = file(INVOICE)
    other = file(output(issuer="Labor Beispiel", number="L-1", reference="L-1", amount_demanded="20.00", iban=iban(7)))
    reminder = file(REMINDER).letters[-1]
    here = config.fingerprint_path().read_bytes()
    mutations.mark_paid([{"bill": which.id, "amount": "10.00"}], DAY)
    confirmed(amend.correct_record, reminder.id, {"bill_id": str(other.id), "charges": []}, "x")  # keeps its old time
    confirmed(amend.correct_record, reminder.id, {"new_bill": True}, "x")
    scan(paper())
    config.fingerprint_path().write_bytes(here)
    assert store.why_doubtful() is None


def test_a_save_that_fails_or_stops_half_way_raises_no_alarm(monkeypatch):
    from christel import atomic

    which = file(INVOICE)
    real = atomic.write_text
    for number in (1, 2, 3):  # the fingerprint before, the database, the fingerprint after
        calls = []

        def write(target, text, _number=number, _calls=calls):
            _calls.append(target)
            if len(_calls) == _number:
                raise KeyboardInterrupt
            real(target, text)

        with monkeypatch.context() as patch:
            patch.setattr(atomic, "write_text", write)
            with pytest.raises(KeyboardInterrupt):
                mutations.mark_paid([{"bill": which.id, "amount": f"{number}.00"}], DAY)
        assert store.why_doubtful() is None, number
        mutations.mark_paid([{"bill": which.id, "amount": f"{number}0.00"}], DAY)
        assert store.why_doubtful() is None, number


def test_after_an_interrupted_save_only_the_present_state_is_right(monkeypatch):
    which = file(INVOICE)
    older = database().read_bytes()
    real = fingerprint.write
    with monkeypatch.context() as patch:  # the last of the three steps is missing
        patch.setattr(fingerprint, "write", lambda saved, saving=None: saving and real(saved, saving))
        mutations.mark_paid([{"bill": which.id, "amount": "1.00"}], DAY)
    assert json.loads(config.fingerprint_path().read_text())["saving"]
    mutations.mark_paid([{"bill": which.id, "amount": "2.00"}], DAY)
    database().write_bytes(older)
    assert store.why_doubtful()


def test_a_missing_database_does_not_make_an_older_one_look_right():
    """The save was interrupted before the last fingerprint; then the file vanished, and OneDrive put an older one back."""
    which, path = file(output(amount_demanded="100.00")), config.documents_json_path()
    old = path.read_bytes()
    mutations.mark_paid([{"bill": which.id, "amount": "10.00"}], date(2027, 2, 20))
    earlier, later = (fingerprint.of(json.loads(raw)) for raw in (old, path.read_bytes()))
    path.unlink()
    fingerprint.write(earlier, saving=later)
    for _ in range(2):
        with pytest.raises(ChristelError, match="is missing"):
            mutations.mark_paid([{"bill": which.id, "amount": "5.00"}], date(2027, 2, 20))
    assert fingerprint.load()["saving"] == later  # what is known of the lost one is kept


def test_the_fingerprint_contains_no_data():
    file(INVOICE)
    text = config.fingerprint_path().read_text(encoding="utf-8")
    assert set(json.loads(text)) == {"saved", "saving", "at"} and len(text) < 400
    assert not any(word in text for word in ("Grünspecht", "184.50", "184,50", "PG-2026"))


def test_a_recovered_database_is_the_right_one():
    file(INVOICE)
    lose_the_database()
    assert store.why_doubtful() is None


# --- 15: court orders --------------------------------------------------------------------------------------------


COURT = COLLECTION | {"role": "court_order", "issuer": "Amtsgericht Musterstadt", "number": "26-1", "issued": "2027-02-15",
                      "payee": None, "iban": None, "reference": "26-1"}  # fmt: skip


@pytest.mark.parametrize("payee", [None, "Amtsgericht Musterstadt"])
def test_the_court_is_never_the_payee(payee):
    file(INVOICE)
    result = scan(COURT | {"payee": payee, "iban": iban(5) if payee else None})
    assert result["outcome"] == "filed", result.get("reason")
    assert the_bill().letters[-1].pay_to.payee is None and any("PAYEE NOT PRINTED" in text for text in result["warnings"])
    pay = item()["pay"]
    assert (pay["payee"], pay["iban"], pay["payee_note"], pay["claimant"]) == (None, None, "payee not printed", PRACTICE)
    assert "payee" in item()["missing"]
    with pytest.raises(MutationError, match="Ask David whom he paid"):
        mutations.mark_paid([{"bill": the_bill().id, "amount": "10.00"}], DAY)
    done = mutations.mark_paid([{"bill": the_bill().id, "amount": "10.00", "paid_to": COLLECTOR}], DAY)
    assert done["recorded"][0]["paid_to"] == COLLECTOR
    confirmed(amend.correct_record, the_bill().letters[-1].id, {"payee": COLLECTOR}, "David hat gefragt")
    assert item()["pay"]["payee"] == COLLECTOR


# --- 16: whose IBAN ------------------------------------------------------------------------------------------------


def test_a_new_payee_never_gets_an_earlier_iban():
    file(INVOICE)
    result = scan(REMINDER | {"payee": "Abrechnungsstelle Muster", "iban": None, "reference": None})
    pay = item()["pay"]
    assert (pay["payee"], pay["iban"], pay["reference"]) == ("Abrechnungsstelle Muster", None, None)
    assert "IBAN" in item()["missing"] and any("CHANGED PAYEE" in text for text in result["warnings"])


def test_an_earlier_iban_of_the_same_payee_is_named_as_such():
    file(INVOICE)
    result = scan(REMINDER | {"iban": None})
    assert item()["pay"]["iban"] and item()["pay"]["iban_from"] == "the invoice of 2026-11-12"
    for warnings in (item()["warnings"], result["warnings"]):
        assert any("from the invoice of 2026-11-12" in text and "unchanged" in text for text in warnings)


# --- 17: doubtful references ------------------------------------------------------------------------------------------


def test_a_doubtful_payment_reference_is_asked_about():
    result = scan(INVOICE | {"uncertain_fields": ["reference"]})
    assert "reference" in result["reason"]
    with pytest.raises(IngestError, match="reference"):
        answer(result)
    assert answer(result, reference="PG-2026-0815")["outcome"] == "filed"


def test_two_readings_of_the_reference_are_doubt():
    path = make_pdf(config.inbox_dir() / "a.pdf")
    script = (INVOICE | {"confidence": 0.3}, INVOICE | {"reference": "PG-2026-0816"})
    result = ingest.ingest_file(path, extractor=extractor(*script))
    assert result["outcome"] == "pending_review" and "PG-2026-0816" in result["reason"]


def test_a_receipt_is_not_asked_about_its_reference():
    assert scan(INVOICE | {"role": "receipt", "uncertain_fields": ["reference"]})["outcome"] == "filed"


# --- 18: somebody else pays a part ----------------------------------------------------------------------------------------


def hospital():
    return file(output(issuer="Klinikum Musterstadt", number="K-1", reference="K-1", amount_demanded="3500.00"))


def test_the_insurer_pays_3000_of_3500_directly(mail_settings):
    which = hospital()
    done = mutations.mark_third_party_payment(which.id, "health_insurance", DAY, "3000.00", note="direkt")
    assert done["bills"][0]["open"] == "500.00" and sums(which) == ("3500.00", "0.00", "500.00")
    assert item()["paid_directly_by_others"] == [{"date": "2027-02-20", "paid_by": "health_insurance", "amount": "3000.00"}]
    assert bill(which).transfers == []
    preview = insurer_email.submit_to_insurer([which.id])["preview"]
    assert preview["bills"][0]["amount"] == "500,00 EUR" and any("3.000,00 EUR" in text for text in preview["warnings"])
    mutations.mark_paid([{"bill": which.id, "everything_open": True}], DAY)
    assert sums(which) == ("3500.00", "500.00", "0.00")


def test_a_later_letter_that_deducts_it_fits():
    which = hospital()
    mutations.mark_third_party_payment(which.id, "health_insurance", date(2027, 1, 5), "3000.00")
    late = output(issuer="Klinikum Musterstadt", role="reminder", number=None, refers_to="K-1", reference="K-1",
                  issued="2027-01-20", due=None, amount_demanded="500.00")  # fmt: skip
    assert scan(late)["outcome"] == "filed" and sums(which)[2] == "500.00"


def test_what_a_liability_insurer_pays_is_still_part_of_the_cost():
    which = hospital()
    mutations.mark_third_party_payment(which.id, "someone_else", DAY, "3000.00", "Haftpflicht Muster")
    assert str(status.claim(bill(which), "health_insurance", store.load()).amount) == "3500.00"


def test_such_payments_are_checked_corrected_undone_and_moved():
    which = hospital()
    with pytest.raises(MutationError, match="more than the"):
        mutations.mark_third_party_payment(which.id, "health_insurance", DAY, "3600.00")
    with pytest.raises(MutationError, match="Who paid"):
        mutations.mark_third_party_payment(which.id, "someone_else", DAY, "10.00")
    mutations.mark_third_party_payment(which.id, "health_insurance", DAY, "3000.00")
    with pytest.raises(MutationError, match="another_one"):
        mutations.mark_third_party_payment(which.id, "health_insurance", DAY, "3000.00", more_than_owed=True)
    entry = bill(which).third_party_payments[0]
    confirmed(amend.correct_record, entry.id, {"amount": "2900.00"}, "x")
    assert sums(which)[2] == "600.00"
    letter = bill(which).letters[0]
    with pytest.raises(MutationError, match="move_transfers"):
        amend.correct_record(letter.id, {"new_bill": True}, "x")
    confirmed(amend.correct_record, letter.id, {"new_bill": True, "move_transfers": True}, "x")
    [new] = [found for found in store.load().bills if found.letters]
    assert sums(new)[2] == "600.00"
    confirmed(amend.undo_event, new.third_party_payments[0].id, "x")
    assert sums(new)[2] == "3500.00"


# --- 19: answers and recovery for bills that were rolled into one -------------------------------------------------------------


def combine():
    first = file(output(number="A-1", reference="A-1", amount_demanded="100.00"))
    second = file(output(number="A-2", reference="A-2", amount_demanded="80.00", issued="2026-04-09"))
    result = scan(output(role="reminder", number="S-9", refers_to="A-1, A-2", reference="S-9", issued="2026-06-10", due=None,
                         amount_demanded="190.00", fees=[fee("late_fee", "10.00")]))  # fmt: skip
    return first, second, bill(answer(result, new_bill=True)["bill"]["bill_id"])


def decision(number, accepted, refused=None, reason=None):
    return {"number": number, "issuer": None, "billed": None, "accepted": accepted, "refused": refused, "reason": reason}


def test_an_answer_by_the_old_numbers_is_proposed_for_the_new_bill():
    first, second, new = combine()
    confirmed(special.roll_into, [first.id, second.id], new.id, "x")
    mutations.mark_submitted_to_insurer([new.id], date(2026, 7, 1), "health_insurance")
    letter = paper(issuer="Musterversicherung", title="Leistungsabrechnung", issued="2026-08-01",
                   decisions=[decision("A-1", "100.00"), decision("A-2", "60.00", "20.00", "Höchstsatz")])  # fmt: skip
    proposal = scan(letter)["insurer_decision"]
    assert [(row["bill_id"], row["rolled_from"]) for row in proposal["bills"]] == [
        (str(new.id), str(first.id)), (str(new.id), str(second.id))
    ]  # fmt: skip
    [share] = proposal["one_share_per_bill"]
    assert (share["bill_id"], share["accepted"], share["refused"], share["reason"]) == (
        str(new.id), "160.00", "20.00", "A-2: Höchstsatz"
    )  # fmt: skip


def test_an_answer_about_a_bill_that_was_claimed_by_itself_stays_there():
    first, second, new = combine()
    mutations.mark_submitted_to_insurer([first.id], date(2026, 5, 1), "health_insurance")
    confirmed(special.roll_into, [first.id, second.id], new.id, "x")
    letter = paper(issuer="Musterversicherung", title="Leistungsabrechnung", decisions=[decision("A-1", "100.00")])
    assert scan(letter)["insurer_decision"]["bills"][0]["bill_id"] == str(first.id)


def test_recovery_reports_bills_that_may_be_owed_twice():
    first, second, new = combine()
    confirmed(special.roll_into, [first.id, second.id], new.id, "x")
    report = lose_the_database()
    [text] = [text for text in report["check_with_david"] if "OWED TWICE" in text]
    assert str(new.id) in text and "A-1" in text and "A-2" in text


# --- 20: a filed PDF is missing ----------------------------------------------------------------------------------------------


def filed(document_id):
    state = store.load()
    return config.resolve_filed_path(state.filed_path(UUID(str(document_id))))


@pytest.mark.parametrize("fields", [INVOICE, paper()])
def test_the_same_scan_restores_a_missing_pdf(fields):
    path = make_pdf(config.inbox_dir() / "a.pdf")
    content = path.read_bytes()
    document = ingest.ingest_file(path, extractor=extractor(fields))["document"]
    place, recorded = filed(document["id"]), database().read_bytes()
    place.unlink()
    path.write_bytes(content)
    again = ingest.ingest_file(path, extractor=extractor(fields))
    assert again["outcome"] == "restored" and not path.exists()
    assert "Rechnung" in pdf_sync.read_text_layer(place) and database().read_bytes() == recorded
    assert_consistent()


def test_the_pdf_is_restored_even_if_its_text_cannot_be_read():
    from christel.errors import ExtractionServiceError

    path = make_pdf(config.inbox_dir() / "a.pdf")
    content = path.read_bytes()
    document = ingest.ingest_file(path, extractor=extractor(INVOICE))["document"]
    filed(document["id"]).unlink()
    path.write_bytes(content)
    again = ingest.ingest_file(path, extractor=extractor(ExtractionServiceError("limit")))
    assert again["outcome"] == "restored" and any("cannot be searched" in text for text in again["warnings"])


def test_a_new_scan_can_replace_a_missing_pdf():
    file(INVOICE)
    letter = file(FINAL_REMINDER).letters[-1]
    result = scan(FINAL_REMINDER)
    with pytest.raises(IngestError, match="is there"):
        answer(result, replacement_for=str(letter.id))
    filed(letter.id).unlink()
    result = ingest.ingest_file(config.inbox_dir() / next(config.inbox_dir().glob("*.pdf")).name, extractor=extractor(FINAL_REMINDER))
    assert "Is this a second copy?" in result["reason"]
    [path] = config.inbox_dir().glob("*.pdf")
    content = path.read_bytes()
    done = answer(result, replacement_for=str(letter.id))
    assert done["outcome"] == "restored" and not path.exists() and ingest.list_pending_review() == []
    assert sums(the_bill())[0] == "189.50" and len(the_bill().letters) == 2
    assert_consistent()
    path.write_bytes(content)  # both scans are known now
    assert ingest.ingest_file(path)["outcome"] == "duplicate"


def test_the_question_says_that_the_filed_one_is_missing():
    file(INVOICE)
    letter = file(FINAL_REMINDER).letters[-1]
    filed(letter.id).unlink()
    assert "replacement_for" in scan(FINAL_REMINDER)["reason"]


# --- 21: unclear mails ------------------------------------------------------------------------------------------------------------


def unclear_mail(*ids):
    with pytest.raises(EmailError, match="resolve_unclear_mail"):
        send(list(ids), fail(TimeoutError("?")))


def test_david_found_the_mail(mail_settings):
    first = file(INVOICE)
    second = file(output(issuer="Labor Beispiel", number="L-1", reference="L-1", amount_demanded="20.00", iban=iban(7)))
    unclear_mail(first.id, second.id)
    [mail] = queries.query_bills()["mails_with_unclear_outcome"]
    assert [entry["amount"] for entry in mail["bills"]] == ["184.50", "20.00"]
    with pytest.raises(EmailError, match="resolve_unclear_mail"):
        insurer_email.submit_to_insurer([first.id])
    shown = confirmed(insurer_email.resolve_unclear_mail, [first.id], True)  # one bill stands for the whole mail
    assert len(shown["done"]["mail"]["bills"]) == 2
    [reclaim] = store.load().reclaims
    assert reclaim.now.sent_by == "email" and [str(part.amount) for part in reclaim.parts] == ["184.50", "20.00"]
    assert "mails_with_unclear_outcome" not in queries.query_bills()
    with pytest.raises(EmailError, match="already submitted"):
        insurer_email.submit_to_insurer([second.id])


def test_the_mail_was_never_sent(mail_settings):
    which = file(INVOICE)
    unclear_mail(which.id)
    before = database().read_bytes()
    assert insurer_email.resolve_unclear_mail([which.id], False)["changed"] is False
    assert json.loads(config.outbox_path().read_text()) != {}
    confirmed(insurer_email.resolve_unclear_mail, [which.id], False)
    assert database().read_bytes() == before and store.load().reclaims == []
    sent = []
    send([which.id], lambda message, settings: sent.append(message))
    assert len(sent) == 1


def test_there_must_be_such_a_mail(mail_settings):
    which = file(INVOICE)
    with pytest.raises(ChristelError, match="no mail with an unclear outcome"):
        insurer_email.resolve_unclear_mail([which.id], True)
    unclear_mail(which.id)
    with pytest.raises(ChristelError, match="preview_id"):
        insurer_email.resolve_unclear_mail([which.id], True, True, "x")


def test_the_amount_of_the_mail_counts_even_if_the_bill_changed_since(mail_settings):
    which = file(INVOICE)
    unclear_mail(which.id)
    credit()
    confirmed(insurer_email.resolve_unclear_mail, [which.id], True)
    [entry] = status.reclaims(the_bill(), store.load())
    assert entry["reclaimed"] == "184.50" and "164.50" in entry["amount_changed"]
