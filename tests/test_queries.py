import json
from datetime import date

import pytest

from christel import config, filing, mutations, queries, store
from christel.errors import QueryError
from christel.queries import (
    BillFilter,
    PaperFilter,
    find_pdf,
    query_bills,
    query_papers,
)
from tests.helpers import (
    COLLECTION,
    FINAL_REMINDER,
    INVOICE,
    assert_consistent,
    confirmed,
    fail,
    file,
    iban,
    output,
    paper,
    scan,
)

DAY = date(2027, 2, 20)


def test_filters():
    a = file(INVOICE, tags=["Inheritance"], addressee="christel")
    b = file()
    c = file(category="bill", issuer="Stadtwerke Köln", number="S-1", reference="S-1", amount_demanded="60.00", issued="2026-06-01", due=None, iban=iban(8))
    file(COLLECTION, addressee="christel")
    mutations.mark_paid([{"bill": b.id, "everything_open": True}], DAY)
    mutations.mark_submitted_to_insurer([b.id], DAY, "health_insurance")
    cases = [
        ({}, [a, b, c]),
        ({"category": "bill"}, [c]),
        ({"addressee": "christel"}, [a]),
        ({"tags": ["inheritance"]}, [a]),
        ({"creditor": "grünspecht"}, [a]),
        ({"creditor": "inkasso"}, [a]),
        ({"reference": "ink-99321"}, [a]),
        ({"reference": "PG 2026 0815"}, [a]),
        ({"reference": "0815"}, []),
        ({"reference": "S-1"}, [c]),
        ({"issued_from": "2027-01-01"}, [a]),
        ({"issued_to": "2026-04-30"}, [b]),
        ({"amount_min": "221.90"}, [a, b]),
        ({"amount_max": 100}, [c]),
        ({"paid": False}, [a, c]),
        ({"paid": True}, [b]),
        ({"reclaim_status": "submitted"}, [b]),
        ({"reclaim_status": "not_submitted"}, [a]),
        ({"bill_id": str(c.id)}, [c]),
        ({"category": "bill", "addressee": "christel"}, []),
    ]
    for where, expected in cases:
        found = {row["bill_id"] for row in query_bills(BillFilter(**where))["bills"]}
        assert found == {str(bill.id) for bill in expected}, where


def test_papers_are_searched_separately():
    scan(paper(tags=["inheritance"]))
    scan(paper(title="Medical assessment", issuer="Dr. Weiß", addressee="christel", issued="2026-04-03"))
    scan(paper(title="Reisepass", issued=None))
    for where, expected in (
        ({}, 3),
        ({"text": "weiß"}, 1),
        ({"text": "testa"}, 1),
        ({"tags": ["Inheritance"]}, 1),
        ({"addressee": "christel"}, 1),
        ({"date_from": "2026-01-01"}, 1),
    ):
        assert query_papers(PaperFilter(**where))["count"] == expected, where
    assert query_bills()["count"] == 0


def test_a_bill_appears_once_with_all_its_letters():
    first = file(INVOICE)
    file(FINAL_REMINDER)
    [row] = query_bills()["bills"]
    assert [letter["role"] for letter in row["letters"]] == ["invoice", "final_reminder"]
    assert row["bill_id"] == str(first.id) and row["owed"] == "189.50"
    assert [charge["type"] for charge in row["charges"]] == ["principal", "late_fee"]
    assert row["paid_off_on"] is None
    mutations.mark_paid([{"bill": first.id, "everything_open": True}], DAY)
    assert query_bills()["bills"][0]["paid_off_on"] == "2027-02-20"


def test_many_bills_are_shortened_and_stay_within_what_claude_desktop_shows():
    for number in range(8):
        file(output(issuer=f"Laden {chr(65 + number) * 5}", number=f"L-{number}00", reference=f"L-{number}00", iban=iban(number + 9), amount_demanded=f"{number + 1}0.00"))
    found = query_bills()
    assert "charges" not in found["bills"][0] and "Shortened" in found["note"]
    assert len(found["outstanding"]["to_transfer"]) == 8
    print("per bill", len(json.dumps(found, ensure_ascii=False)) / 8, "of which outstanding", len(json.dumps(found["outstanding"], ensure_ascii=False)) / 8)
    per_bill = len(json.dumps(found, ensure_ascii=False)) / 8
    assert per_bill * queries.MOST_BILLS < 300_000
    assert "charges" in query_bills(BillFilter(bill_id=found["bills"][0]["bill_id"]))["bills"][0]


def test_find_pdf():
    first = file(INVOICE)
    letter = first.letters[0].id
    about, path = find_pdf(str(letter))
    assert path.is_file() and about["record"]["amount_demanded"] == "184.50"
    for wrong in ("x", "00000000-0000-4000-8000-000000000000"):
        with pytest.raises(QueryError, match="There is no"):
            find_pdf(wrong)
    with pytest.raises(QueryError, match="It is a bill"):
        find_pdf(first.id)


def test_another_pdf_is_never_shown_as_this_letter():
    first, second = file(INVOICE), file()
    paths = [config.resolve_filed_path(store.load().filed_path(b.letters[0].id)) for b in (first, second)]
    paths[0].write_bytes(paths[1].read_bytes())
    with pytest.raises(QueryError, match="another PDF"):
        find_pdf(first.letters[0].id)
    paths[0].unlink()
    with pytest.raises(QueryError, match="missing"):
        find_pdf(first.letters[0].id)


# --- PDFs that are not where they belong ------------------------------------------------------------


@pytest.mark.parametrize("step", ["not moved", "old one left"])
def test_an_unfinished_move_is_listed_and_repaired(step, monkeypatch):
    from christel import amend

    first = file(INVOICE)
    letter = first.letters[0].id
    old = config.resolve_filed_path(first.letters[0].filed_path)
    content = old.read_bytes()
    with monkeypatch.context() as patch:
        if step == "not moved":
            patch.setattr(filing, "sync", fail(KeyboardInterrupt()))
            with pytest.raises(KeyboardInterrupt):
                confirmed(amend.correct_record, first.id, {"addressee": "christel"}, "x")
        else:
            confirmed(amend.correct_record, first.id, {"addressee": "christel"}, "x")
            old.parent.mkdir(parents=True)
            old.write_bytes(content)
    listed = query_bills()["unfinished_pdfs"]
    assert listed["ids"] == [str(letter)] and "resync_pdf_metadata" in listed["note"]
    mutations.resync_pdf_metadata(listed["ids"])
    assert "unfinished_pdfs" not in query_bills()
    assert_consistent()


def test_a_missing_pdf_is_listed_whatever_the_filter():
    lost = file(INVOICE).letters[0]
    file(output(category="bill"))
    config.resolve_filed_path(lost.filed_path).unlink()
    found = query_bills(BillFilter(category="bill"))
    assert found["count"] == 1 and found["unfinished_pdfs"]["ids"] == [str(lost.id)]


def test_a_query_opens_no_filed_pdf(monkeypatch):
    from christel import amend

    confirmed(amend.correct_record, file(INVOICE).id, {"addressee": "christel"}, "x")
    monkeypatch.setattr("christel.pdf_sync.pikepdf.open", fail(AssertionError("opened")))
    assert query_bills()["count"] == 1
