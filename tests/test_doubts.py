"""Doubt about anything that decides who pays what goes to David, and only that."""

from datetime import date

import pytest

from christel import extraction, ingest, queries, status, store
from christel.errors import IngestError
from christel.extraction import DECIDING_FIELDS, ExtractedFields, Extractor
from tests.helpers import (
    INVOICE,
    REMINDER,
    STRONG,
    WEAK,
    FakeClient,
    answer,
    extractor,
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


def read(inbox, *script, **overrides):
    """One new scan, read by these answers in turn."""
    path = make_pdf(inbox / f"{len(list(inbox.iterdir()))}_{len(store.load().bills)}.pdf", seed=str(len(script)))
    return ingest.ingest_file(path, extractor=extractor(*(script or [output(**overrides)])))


def listed() -> dict:
    [item] = ingest.list_pending_review()
    return item


# --- Deciding fields ----------------------------------------------------------------------------


@pytest.mark.parametrize("name", DECIDING_FIELDS)
def test_doubt_about_a_deciding_field_is_asked_and_must_be_answered(name):
    fields = REMINDER if name == "refers_to" else output()
    result = scan(fields | {"uncertain_fields": [name], "confidence": 0.99})
    assert result["outcome"] == "pending_review" and name in result["reason"]
    assert [attempt["model"] for attempt in listed()["attempts"]] == [WEAK, WEAK, STRONG]
    with pytest.raises(IngestError, match=name):
        answer(result)
    assert answer(result, **{name: fields[name]})["outcome"] == "filed"


@pytest.mark.parametrize(
    ("name", "other"),
    [
        ("issuer", "Schreinerei Holz"),
        ("issued", "2026-04-13"),
        ("number", "ZX-4777"),
        ("category", "bill"),
        ("currency", "CHF"),
        ("amount_demanded", "1284.56"),
        ("addressee", "christel"),
        ("payment_method", "direct_debit"),
        ("iban", iban(2)),
    ],
)
def test_attempts_that_read_different_values_are_doubt(inbox, name, other):
    result = read(inbox, output(confidence=0.5, **{name: other}), output())
    assert result["outcome"] == "pending_review"
    question = next(q for q in listed()["questions"] if q["field"] == name)
    assert {other, output()[name]} <= set(question["values"])


def test_different_fees_are_doubt(inbox):
    first = output(confidence=0.5, fees=[fee("late_fee", "5.00")])
    assert "fees" in read(inbox, first, output())["reason"]


@pytest.mark.parametrize("number", ["ZX 4711", "Rechnungsnummer ZX-4711"])
def test_the_same_value_written_differently_is_no_doubt(inbox, number):
    first = output(confidence=0.5, issuer="ZAHNARZTPRAXIS DR WEISS", number=number, iban=iban(1).lower())
    assert read(inbox, first, output())["outcome"] == "filed"


def test_doubt_about_other_fields_is_only_a_warning(inbox):
    result = read(inbox, uncertain_fields=["due", "tags"])
    assert result["outcome"] == "filed" and result["read_by"] == [WEAK] and "due" in result["warnings"][0]


@pytest.mark.parametrize(
    "first",
    [
        output(amount_demanded="1.234,56", uncertain_fields=["addressee"]),
        output(addressee="franz"),
        output(addressee="franz", amount_demanded="1.234,56"),
        {k: v for k, v in output().items() if k != "addressee"},
        output(addressee=["david"]),
        ["not", "a", "dict"],
        output(amount_demanded="1.234,56", addressee="christel"),
    ],
)
def test_doubt_about_the_person_survives_a_failed_attempt(inbox, first):
    result = read(inbox, first, output())
    assert result["outcome"] == "pending_review" and "whom" in result["reason"]
    with pytest.raises(IngestError, match="addressee"):
        answer(result)
    assert answer(result, addressee="christel")["document"]["addressee"] == "christel"


def test_everyone_is_offered_as_the_person():
    result = scan(output(uncertain_fields=["addressee"]))
    [question] = listed()["questions"]
    assert question["values"] == ["david", "christel", "jakob"] and "jakob" in result["reason"]
    assert "read as david" in question["problem"]


@pytest.mark.parametrize(
    "script",
    [
        [output(uncertain_fields=["amount_demanded"]), output()],
        [output(uncertain_fields=["amount_demanded"], issuer=" "), output()],
        [output(amount_demanded="1284.56", confidence=0.3), output()],
    ],
)
def test_an_uncertain_amount_survives_a_better_attempt(inbox, script):
    result = read(inbox, *script)
    assert result["outcome"] == "pending_review" and "amount_demanded" in result["reason"]


def test_a_paper_is_not_asked_about_fields_it_does_not_store(inbox):
    doubt = {"uncertain_fields": ["amount_demanded", "currency", "iban"]}
    result = read(inbox, paper(**doubt, amount_demanded="100.00", confidence=0.5), paper(**doubt, amount_demanded="250.00"))
    assert result["outcome"] == "filed"


# --- The question itself --------------------------------------------------------------------------------


def test_the_question_shows_both_totals():
    detail = {"field": "amount_demanded", "problem": "Two totals are printed.", "values": ["268,40", "286,40"]}
    result = scan(output(amount_demanded="268.40", uncertain_fields=["amount_demanded"], doubt_details=[detail]))
    assert "268.40" in result["reason"] and "286.40" in result["reason"]
    assert result["reason"].count("Two totals") == 1  # though all three attempts said so
    [question] = listed()["questions"]
    assert set(question["values"]) == {"268.40", "286.40"}
    with pytest.raises(IngestError, match="286.40"):
        answer(result)
    answer(result, amount_demanded="268.40")
    assert sums(the_bill())[0] == "268.40"


def test_a_detail_without_the_field_name_is_doubt_too():
    detail = {"field": "amount_demanded", "problem": "smudged", "values": []}
    assert scan(output(doubt_details=[detail]))["outcome"] == "pending_review"


@pytest.mark.parametrize("details", ["x", [1], [{"field": 3}], [{"field": "due", "values": "x"}], None])
def test_malformed_details_do_not_break_the_attempt(details):
    assert Extractor(FakeClient(output(doubt_details=details))).attempt(b"%PDF", "weak", True)["ok"]


def test_an_impossible_date_is_named():
    result = scan(output(issued="2026-02-31", due=None))
    assert "issued" in result["reason"] and "31.02.2026 does not exist" in result["reason"]
    assert listed()["proposed_fields"]["issuer"]  # the rest of the reading is not lost
    assert answer(result, issued="2026-03-02")["document"]["issued"] == "2026-03-02"


REFUSED = [extraction.ModelReply(None, "refused", (name,)) for name in (WEAK, WEAK, STRONG)]


@pytest.mark.parametrize(
    ("script", "words"),
    [
        ([output(issued=None, due=None)], "issued"),
        ([output(confidence=0.4)], "40 %"),
        ([output(due="2026-01-01")], "due date"),
        ([output(role="collection")], "creditor is missing"),
        (REFUSED, "refused"),
    ],
)
def test_every_reason_is_specific(inbox, script, words):
    assert words in read(inbox, *script)["reason"]


def test_a_scan_every_model_refused_is_entered_by_hand(inbox):
    result = read(inbox, *REFUSED)
    with pytest.raises(IngestError, match="issuer"):
        answer(result)


@pytest.mark.parametrize(
    ("reading", "problem"),
    [
        ({"amount_demanded": "-50.00"}, "credit_note"),
        ({"amount_demanded": "0.00"}, "not positive"),
        ({"issued": "2027-03-09", "due": None}, "future"),
        ({"due": "2026-01-01"}, "due date"),
        ({"object_by": "2026-01-01"}, "last day to object"),
    ],
)
def test_accepting_an_implausible_reading_is_refused(reading, problem):
    with pytest.raises(IngestError, match=problem):
        answer(scan(output(**reading)))
    assert store.load().empty


def test_an_ordinary_bill_is_not_a_credit_note():
    answered = answer(scan(output(confidence=0.2)), credit_note=False)
    assert answered["outcome"] == "filed" and sums(the_bill())[0] == "1234.56"


def test_what_is_proposed_is_what_is_filed(inbox):
    low = output(amount_demanded="10.00", confidence=0.2)
    result = read(inbox, low, low, output(amount_demanded="1000.00", confidence=0.6))
    proposed = listed()["proposed_fields"]
    assert proposed["amount_demanded"] == "1000.00"
    answer(result, amount_demanded="1000.00")
    [letter] = the_bill().letters
    stored = letter.model_dump(mode="json")
    for name in ("role", "issuer", "number", "issued", "due", "currency", "amount_demanded"):
        assert stored[name] == proposed[name]


# --- Numbers and labels -------------------------------------------------------------------------------------


def test_an_absent_number_is_no_doubt_but_flagged():
    result = scan(output(number=None))
    assert result["outcome"] == "filed" and any("no invoice number" in warning for warning in result["warnings"])
    [entry] = queries.query_bills()["outstanding"]["to_transfer"]
    assert "invoice number" in entry["missing"] and any("no invoice number" in w for w in entry["warnings"])


@pytest.mark.parametrize("number", [None, "ZX-47?1"])
def test_an_unreadable_number_goes_to_review(inbox, number):
    result = read(inbox, output(number=number, uncertain_fields=["number"]), output(number=None))
    assert result["outcome"] == "pending_review" and "number" in result["reason"]


def test_no_number_can_be_the_explicit_answer():
    answer(scan(output(uncertain_fields=["number"])), number=None)
    assert the_bill().invoice.number is None


@pytest.mark.parametrize(
    ("printed", "wanted"),
    [
        ("Rechnungsnummer 4197-14", "4197-14"),
        ("Rechnungsnummer: 4197-14", "4197-14"),
        ("Rechnungs-Nr. 4197-14", "4197-14"),
        ("Rechnung Nr. 4197-14", "4197-14"),
        ("Verwendungszweck: RE-2026-7", "RE-2026-7"),
        ("Rg.-Nr.: 77", "77"),
        ("4197-14", "4197-14"),
        ("Rechnung 4711 Kunde 22", "Rechnung 4711 Kunde 22"),  # not clear what may go
        ("Kundennummer 22", "Kundennummer 22"),  # another number: the label matters
        ("Rechnung Mai", "Rechnung Mai"),
        ("RE4711", "RE4711"),
        ("Rechnungsnummer", "Rechnungsnummer"),
        # a label ends at a space, colon or full stop
        ("RG-NR-2024-17", "RG-NR-2024-17"),
        ("RG NR-2024-17", "RG NR-2024-17"),
        ("Rechnung-2024-9", "Rechnung-2024-9"),
        ("RE-NR.-2024-9", "RE-NR.-2024-9"),
        ("RENR5", "RENR5"),
        ("RG-NR 2024-17", "2024-17"),
        ("RG-NR:2024-17", "2024-17"),
        ("Rechnungs-Nr.2024-17", "2024-17"),
        ("Rechnung 4711", "4711"),
    ],
)
def test_leading_labels_are_removed_where_that_is_safe(printed, wanted):
    fields = ExtractedFields(category="bill", number=printed, reference=printed)
    assert (fields.number, fields.reference) == (wanted, wanted)


# --- IBAN --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("wrong", ["DE00 0000 0000 0000 0000 00", iban(1)[:-1] + "5", "DE12", iban(1)[:-1] + "O"])
def test_an_invalid_iban_is_never_shown_as_usable(wrong):
    result = scan(output(iban=wrong))
    assert result["outcome"] == "pending_review" and "IBAN as read is not valid" in result["reason"]
    assert listed()["proposed_fields"]["iban"] is None
    with pytest.raises(IngestError, match="iban"):
        answer(result)
    with pytest.raises(IngestError, match="IBAN is not valid"):
        answer(result, iban=wrong)
    answer(result, iban=None)
    [entry] = queries.query_bills()["outstanding"]["to_transfer"]
    assert entry["pay"]["iban"] is None and "IBAN" in entry["missing"]


def test_no_iban_is_filed_and_flagged():
    result = scan(output(iban=None))
    assert result["outcome"] == "filed" and any("No usable IBAN" in warning for warning in result["warnings"])


def test_an_invalid_bic_is_dropped_with_a_warning():
    result = scan(output(bic="XX"))
    assert result["outcome"] == "filed" and "bic" in result["warnings"][0]
    assert the_bill().letters[0].pay_to.bic is None


# --- What kind of letter it is ---------------------------------------------------------------------------------------


def test_an_unclear_medical_bill_is_always_asked_about(inbox):
    detail = {"field": "category", "problem": "A massage may be wellness.", "values": ["bill", "bill_medical"]}
    unclear = output(category="bill", uncertain_fields=["category"], doubt_details=[detail])
    result = read(inbox, unclear, output(category="bill"))
    assert result["outcome"] == "pending_review" and "bill or bill_medical" in result["reason"]
    with pytest.raises(IngestError, match="category"):
        answer(result)
    assert answer(result, category="bill_medical")["document"]["category"] == "bill_medical"


def test_a_later_letter_takes_the_category_of_its_bill():
    file(INVOICE)
    result = scan(REMINDER | {"category": "bill", "uncertain_fields": ["category"]})
    assert result["outcome"] == "filed" and result["bill"]["category"] == "bill_medical"
    assert any("filed as bill_medical" in warning for warning in result["warnings"])


def test_without_its_bill_the_same_doubt_is_asked_about():
    result = scan(REMINDER | {"category": "bill", "uncertain_fields": ["category"]})
    assert result["outcome"] == "pending_review" and "category" in result["reason"]
    assert answer(result, category="bill")["outcome"] == "filed"


def test_a_bill_called_other_without_any_related_bill_is_an_invoice():
    assert file(role="other").letters[0].role.value == "invoice"


def test_the_role_david_gives_is_kept():
    answer(scan(output(confidence=0.2)), role="other", charges=[fee("other", "1234.56")])
    assert the_bill().letters[0].role.value == "other"


def test_an_ordinary_letter_is_a_paper(inbox):
    file(output(category="bill", issuer="Hausverwaltung Türkheim"))
    result = scan(paper(issuer="Hausverwaltung Türkheim", title="Hausordnung"))
    assert result["outcome"] == "filed" and result["warnings"] == []
    assert len(the_bill().letters) == 1 and len(store.load().papers) == 1


# --- Several bills in one PDF ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("count", [2, 2.0, "2", "2.0", 3.0])
@pytest.mark.parametrize("amount", ["1234.56", "1.234,56"])  # the second makes the answer unusable
def test_any_way_of_saying_two_is_two(inbox, count, amount):
    result = read(inbox, output(bill_count=count, amount_demanded=amount), output())
    assert "separate bills" in result["reason"] and "Split it" in result["reason"] and store.load().empty


def test_several_bills_in_one_pdf_are_never_filed(inbox):
    result = scan(output(bill_count=2), name="1.pdf")
    assert listed()["proposed_fields"] is None and listed()["questions"] == []
    everything = {name: output()[name] for name in DECIDING_FIELDS} | {"new_bill": True}
    for wrong in ({}, everything, {"single_bill": False}, {"single_bill": "yes"}):
        with pytest.raises(IngestError, match="single_bill"):
            answer(result, **wrong)
    assert store.load().empty and (inbox / "1.pdf").exists()


def test_the_last_step_refuses_several_bills_by_itself(inbox):
    path = make_pdf(inbox / "1.pdf")
    attempt = Extractor(FakeClient(output(bill_count=2))).attempt(path.read_bytes(), "weak", True)
    with pytest.raises(IngestError, match="Split it"):
        ingest.commit({"source_path": str(path), "checksum": "x", "attempts": [attempt]})


def test_the_parts_of_a_split_pdf_are_filed_and_the_old_item_dismissed(inbox):
    both = scan(output(bill_count=2), name="both.pdf")
    (inbox / "both.pdf").unlink()
    file()
    file(issuer="Labor Ost", number="ZX-5000", reference="ZX-5000", amount_demanded="80.00")
    assert answer(both, dismiss=True)["outcome"] == "dismissed"
    assert status.outstanding(store.load().bills, store.load(), date(2027, 3, 1))["totals_to_transfer"] == {"david": {"EUR": "1314.56"}}
    assert queries.query_bills()["awaiting_review"]["count"] == 0


def test_a_single_bill_is_shown_before_it_is_filed():
    result = scan(output(bill_count=2))
    again = answer(result, single_bill=True)
    assert again["outcome"] == "pending_review" and store.load().empty
    assert listed()["proposed_fields"]["amount_demanded"] == "1234.56"
    names = {question["field"] for question in listed()["questions"]}
    assert names == set(DECIDING_FIELDS) - {"refers_to"}
    with pytest.raises(IngestError, match="amount_demanded"):
        answer(result)
    assert answer(result, **{name: output()[name] for name in names})["outcome"] == "filed"


@pytest.mark.parametrize("count", [0, 1])
def test_one_bill_or_none_is_filed(count):
    result = scan(output(bill_count=count))
    assert result["outcome"] == "filed" and result["read_by"] == [WEAK]


def test_the_count_is_not_optional(inbox):
    reply = output()
    del reply["bill_count"]
    assert read(inbox, reply)["outcome"] == "pending_review"
    assert "bill_count" in extraction.output_schema(extraction.ModelOutput)["required"]
    for word in ("payment slip", "attachments", "several pages", "copy of its bill"):
        assert word in " ".join(extraction.SYSTEM_PROMPT.split())


@pytest.mark.parametrize("recipient, addressee, asked", [
    ("David Mustermann", "david", False),  # Haiku once called this a third party (real run, 2026-12-27)
    ("Herrn David Mustermann", "david", False),
    ("Frau Christel Mustermann c/o David Mustermann", "christel", False),
    ("Herrn Dr. David Muster-Mann", "david", False),
    ("David Mustermann", "christel", True),  # the reading contradicts the name
    ("David Mustermann GmbH", "david", True),
    ("David Mustermann KG", "david", True),
    ("Musterversicherung AG", "david", True),
    ("Erika Mustermann", "david", True),
    ("Davidson Mustermann", "david", True),
    (None, "david", True),
])
def test_a_letter_to_one_of_us_is_not_one_to_somebody_else(recipient, addressee, asked, monkeypatch):
    monkeypatch.setenv("DAVID_FULL_NAME", "")  # then any surname will do
    reading = {"third_party": True, "recipient": recipient, "addressee": addressee, "copy_mark": None}
    assert bool(extraction.hints({"attempts": [{"fields": reading}]})) is asked
    assert extraction.hints({"attempts": [{"fields": reading | {"copy_mark": "Kopie"}}]}), "a stamp always counts"


@pytest.mark.parametrize("recipient, asked", [
    ("David Muster", False), ("Herrn Dr. David Emil MUSTER", False), ("Emil Muster", False), ("Dr. Emil D. Muster", False),
    ("David Grönländer", True), ("David Muster GmbH", True), ("Erika Muster", True), ("Muster", True)])
def test_with_the_surname_from_env_another_david_is_a_stranger(recipient, asked, monkeypatch):
    monkeypatch.setenv("DAVID_FULL_NAME", "Dr. David Emil Muster")
    reading = {"third_party": True, "recipient": recipient, "addressee": "david", "copy_mark": None}
    assert bool(extraction.hints({"attempts": [{"fields": reading}]})) is asked


def test_the_model_is_told_the_names_from_env(monkeypatch):
    monkeypatch.setenv("DAVID_FULL_NAME", "Dr. David Emil Muster")
    monkeypatch.setenv("CHRISTEL_FULL_NAME", "")
    told = extraction.system_prompt()
    assert '"david": Dr. David Emil Muster\n' in told and '"christel": Christel (no surname given)\n' in told
    monkeypatch.setenv("CHRISTEL_FULL_NAME", "Christiane Muster")
    assert '"christel": Christiane Muster, called Christel\n' in extraction.system_prompt()
    assert "<<" not in told and "Emil" not in extraction.SYSTEM_PROMPT


@pytest.mark.parametrize("page, payee", [
    ("Zahlungsempfänger: Ofenbau Muster\nIBAN: DE89", "Ofenbau Muster"),  # left out by Haiku in David's test 8
    ("Zahlungsempfängerin: Muster  GmbH IBAN: DE89", "Muster GmbH"),
    ("Zahlungsempfänger: ____________", None),
    ("Zahlungsempfänger:\nIBAN: DE89", None),
    ("Empfänger: David Mustermann", None),
    ("Zahlungsempfänger: A-Praxis\nZahlungsempfänger: B-Praxis", None),
    ("Bitte zahlen Sie bald.", None),
])
def test_a_payee_that_was_only_transcribed_is_not_lost(page, payee):
    data = {"payee": None, "payment_method": "transfer", "pages": [page]}
    assert extraction._prepare(data)["payee"] == payee
    assert extraction._prepare(data | {"payee": "Als Feld gelesen"})["payee"] == "Als Feld gelesen"
    assert extraction._prepare(data | {"payment_method": "direct_debit"})["payee"] is None
