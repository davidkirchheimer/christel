"""David's required example: one bill from the invoice to the collection company (PLAN.md)."""

import json
from itertools import permutations

import pytest

from christel import bank, config, ingest, status, store
from christel.models import ChargeType
from tests.helpers import (
    COLLECTION,
    COLLECTOR,
    COLLECTOR_IBAN,
    EXAMPLE,
    FINAL_REMINDER,
    INVOICE,
    PRACTICE,
    PRACTICE_IBAN,
    REMINDER,
    answer,
    assert_consistent,
    bill,
    extractor,
    fee,
    file,
    make_pdf,
    scan,
    sums,
    the_bill,
)


def charges_of(which) -> list[tuple[str, str]]:
    return sorted((charge.type.value, str(charge.amount)) for charge in bill(which).charges)


THREE = [("collection_fee", "32.40"), ("late_fee", "5.00"), ("principal", "184.50")]


def assert_final(which) -> None:
    now = bill(which)
    assert len(now.letters) == 5
    assert charges_of(now) == THREE
    item = status.outstanding_item(now, store.load())
    assert item["open"] == "221.90"
    assert item["pay"]["iban"] == bank.grouped(COLLECTOR_IBAN)
    assert item["pay"]["payee"] == COLLECTOR
    assert item["pay"]["reference"] == "INK-99321"
    assert item["pay"]["deadline"] == "2027-02-24"
    assert item["earlier_references"] == ["PG-2026-0815"]
    assert status.CHANGED_PAYEE in item["warnings"]
    assert {other["iban"] for other in item["other_accounts"]} == {bank.grouped(PRACTICE_IBAN)}
    assert_consistent()


def test_the_example_in_its_natural_order():
    owed = []
    for fields in EXAMPLE.values():
        result = scan(fields)
        assert result["outcome"] == "filed"
        owed.append(sums(the_bill())[0])
    assert owed == ["184.50", "184.50", "184.50", "189.50", "221.90"]
    assert any(warning.startswith(status.CHANGED_PAYEE) for warning in result["warnings"])
    assert_final(the_bill())
    folder = config.archive_dir() / "bill_medical/david/physiotherapie-gruenspecht_pg-2026-0815"
    assert sorted(path.name for path in folder.iterdir()) == [
        "2026-11-12_physiotherapie-gruenspecht_invoice_pg-2026-0815.pdf",
        "2026-12-18_physiotherapie-gruenspecht_reminder.pdf",
        "2027-01-08_physiotherapie-gruenspecht_reminder.pdf",
        "2027-01-22_physiotherapie-gruenspecht_final-reminder.pdf",
        "2027-02-10_inkasso-beispiel_collection_ink-99321.pdf",
    ]


def ingest_in(order) -> list[str]:
    """Files the letters; answers with what David knows when he is asked. Returns the questions."""
    asked = []
    for name in order:
        result = scan(EXAMPLE[name])
        while result["outcome"] == "pending_review":
            asked.append(result["reason"])
            assert len(asked) < 12
            given = {"bill_id": str(the_bill().id)}
            if "Answer with `charges`" in result["reason"]:
                pytest.fail(f"{order}: {result['reason']}")
            result = answer(result, **given)
        assert result["outcome"] == "filed"
    return asked


@pytest.mark.parametrize("order", list(permutations(EXAMPLE)), ids=lambda order: "-".join(n[:3] for n in order))
def test_the_example_in_every_order(order):
    ingest_in(order)
    assert_final(the_bill())


@pytest.mark.parametrize("first", EXAMPLE)
def test_every_letter_scanned_twice_changes_nothing(first, inbox):
    for name in [first, *(name for name in EXAMPLE if name != first)]:
        path = make_pdf(inbox / f"{name}.pdf", seed=name)
        copy = path.read_bytes()
        result = ingest.ingest_file(path, None, extractor(EXAMPLE[name]))
        if result["outcome"] == "pending_review":
            result = answer(result, bill_id=str(the_bill().id))
        assert result["outcome"] == "filed"
        path.write_bytes(copy)
        before = config.documents_json_path().read_bytes()
        assert ingest.ingest_file(path, None, extractor(EXAMPLE[name]))["outcome"] == "duplicate"
        assert config.documents_json_path().read_bytes() == before
        assert not path.exists()
    assert_final(the_bill())


def test_one_sum_for_all_fees_of_the_collector_is_split():
    """It lists 37.40 in one figure, of which 5.00 is the reminder's fee: only David can say so."""
    for name in ("invoice", "final_reminder"):
        file(EXAMPLE[name])
    result = scan(COLLECTION | {"fees": [fee("collection_fee", "37.40")]})
    assert "`charges`" in result["reason"]
    answer(result, charges=[fee("collection_fee", "32.40")])
    assert charges_of(the_bill()) == THREE


def test_only_the_new_fees_listed():
    for fields in (INVOICE, REMINDER, FINAL_REMINDER, COLLECTION | {"fees": [fee("collection_fee", "32.40")]}):
        file(fields)
    assert charges_of(the_bill()) == THREE


def test_the_database_is_plain_json_in_the_agreed_structure():
    for fields in EXAMPLE.values():
        file(fields)
    raw = json.loads(config.documents_json_path().read_text(encoding="utf-8"))
    assert list(raw) == ["bills", "reclaims", "refunds", "papers"]
    [only] = raw["bills"]
    wanted = "id addressee category creditor tags folder letters charges references transfers third_party_payments history".split()
    assert sorted(only) == sorted(wanted)
    assert only["folder"] == "physiotherapie-gruenspecht_pg-2026-0815"
    assert [entry["reference"] for entry in only["references"]] == ["PG-2026-0815", "INK-99321"]
    assert only["creditor"] == PRACTICE
    assert the_bill().principal.type is ChargeType.PRINCIPAL
