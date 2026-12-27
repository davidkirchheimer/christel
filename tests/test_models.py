"""What Pydantic itself refuses, whoever builds the data."""

import copy
import json
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from christel import config, mutations, store
from christel.models import Bill, Database
from tests.helpers import FINAL_REMINDER, INVOICE, file, iban, output, paper, scan

NOW = datetime(2026, 12, 1, 9, tzinfo=UTC).isoformat()
DAY = date(2026, 12, 20)


def new(**values) -> dict:
    return {"id": str(uuid4()), "recorded_at": NOW} | values


def a_letter(**values) -> dict:
    printed = {"role": "invoice", "issuer": "Stadtwerke", "issued": "2026-01-10", "amount_demanded": "42.50"}
    stored = {"original_filename": "a.pdf", "filed_path": "archive_test/bill/david/x/a.pdf", "checksum": "0", "ingested_at": NOW}
    return new(**printed | stored | values)


def a_bill(*letters, **values) -> dict:
    letters = list(letters) or [a_letter()]
    charges = [new(type="principal", amount="42.50", from_letter=letters[0]["id"])]
    about = {"id": str(uuid4()), "addressee": "david", "category": "bill", "creditor": "Stadtwerke", "folder": "x"}
    return about | {"letters": letters, "charges": charges} | values


def test_a_bill_can_be_built_and_read_back():
    bill = Bill.model_validate(a_bill())
    assert Bill.model_validate_json(bill.model_dump_json()) == bill


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"letters": []}, "at least 1"),
        ({"charges": [new(type="principal", amount="1.00", from_letter=str(uuid4()))]}, "not in this bill"),
        ({"transfers": [new(date="2026-02-01", amount="1.00", paid_to="X", receipt_letter=str(uuid4()))]}, "receipt"),
        ({"transfers": [new(date="2026-02-01", amount="0.00", paid_to="X")]}, "a transfer has an amount"),
        ({"references": [new(reference="R", from_letter=str(uuid4()))]}, "not in this bill"),
        ({"addressee": "somebody"}, "addressee"),
        ({"category": "receipt"}, "category"),
        ({"folder": "../elsewhere"}, "folder"),
        ({"paid": True}, "Extra inputs"),
        ({"history": [new(type="cancelled", date="2026-02-01", entry=str(uuid4()), reason="x")]}, "not there"),
    ],
)
def test_impossible_bills_are_refused(change, match):
    with pytest.raises(ValidationError, match=match):
        Bill.model_validate(a_bill() | change)


@pytest.mark.parametrize(
    ("letters", "match"),
    [
        ([a_letter(), a_letter()], "only one invoice"),
        ([a_letter(), a_letter(role="reminder", currency="USD")], "only one currency"),
        ([a_letter(amount_demanded=None)], "needs amount_demanded"),
        ([a_letter(amount_demanded="42.505")], "two decimals"),
        ([a_letter(currency="Euro")], "three-letter"),
        ([a_letter(role="bill")], "role"),
        ([a_letter(pay_to={"iban": iban(1)[:-1] + "x"})], "IBAN"),
        ([a_letter(pay_to={"reference": "R-1"})], "not in the bill's list"),
        ([a_letter(recorded_at="2026-12-01T09:00:00")], "timezone"),
    ],
)
def test_impossible_letters_are_refused(letters, match):
    with pytest.raises(ValidationError, match=match):
        Bill.model_validate(a_bill(*letters))


def test_two_principals_only_if_one_replaces_the_other():
    letter = a_letter()
    first = new(type="principal", amount="42.50", from_letter=letter["id"])
    second = new(type="principal", amount="40.00", from_letter=letter["id"])
    with pytest.raises(ValidationError, match="only one principal"):
        Bill.model_validate(a_bill(letter, charges=[first, second]))
    Bill.model_validate(a_bill(letter, charges=[first, second | {"replaces": first["id"]}]))
    with pytest.raises(ValidationError, match="replace an earlier one"):
        Bill.model_validate(a_bill(letter, charges=[first | {"replaces": second["id"]}, second]))


@pytest.mark.parametrize(("kind", "amount"), [("late_fee", "-1.00"), ("credit", "1.00"), ("principal", "0.00")])
def test_only_a_credit_is_negative(kind, amount):
    letter = a_letter()
    with pytest.raises(ValidationError, match="only a credit is negative"):
        Bill.model_validate(a_bill(letter, charges=[new(type=kind, amount=amount, from_letter=letter["id"])]))


@pytest.fixture
def raw() -> dict:
    """A small valid database: two medical bills, a reclaim, a refund and a paper."""
    first, second = file(INVOICE), file(output())
    file(FINAL_REMINDER)
    scan(paper())
    mutations.mark_submitted_to_insurer([first.id, second.id], DAY, "health_insurance")
    shares = [{"bill": first.id, "amount": "100.00"}, {"bill": second.id, "amount": "20.00"}]
    mutations.mark_reclaimed("health_insurance", DAY, "120.00", shares)
    return json.loads(config.documents_json_path().read_text(encoding="utf-8"))


def _change(path: str, value):
    def change(data):
        *steps, last = [int(step) if step.isdigit() else step for step in path.split(".")]
        for step in steps:
            data = data[step]
        data[last] = value(data[last]) if callable(value) else value

    return change


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (_change("bills.1.letters.0.id", lambda _: None), "id"),
        (_change("reclaims.0.parts.0.bill", str(uuid4())), "names a bill that is not there"),
        (_change("reclaims.0.parts", []), "at least 1"),
        (_change("reclaims.0.parts.0.amount", "0.00"), "greater than 0"),
        (_change("refunds.0.amount", "119.99"), "more than the refund"),
        (_change("refunds.0.parts.0.reclaim", str(uuid4())), "names a reclaim that is not there"),
        (_change("refunds.0.paper", str(uuid4())), "names a paper that is not there"),
        (_change("bills.0.category", "bill"), "only a medical bill can be reclaimed"),
        (lambda data: data["reclaims"][0]["parts"][1].update(bill=data["bills"][0]["id"]), "only one part"),
        (lambda data: data["bills"][1].update(folder=data["bills"][0]["folder"]), "same folder"),
        (lambda data: data["bills"].append(data["bills"][0]), "same id"),
        (lambda data: data["bills"][1]["letters"].append(data["bills"][0]["letters"][1] | {"pay_to": {}}), "more than one place"),
        (lambda data: data["papers"][0].update(id=data["bills"][0]["letters"][0]["id"]), "more than one place"),
    ],
)
def test_impossible_databases_are_refused(raw, change, match):
    Database.model_validate(raw)
    broken = copy.deepcopy(raw)
    change(broken)
    with pytest.raises(ValidationError, match=match):
        Database.model_validate(broken)


def test_nothing_calculated_is_stored(raw):
    """Owed, paid, open, refunded and missing are always worked out, so they cannot contradict the entries."""
    names = set()

    def collect(value):
        if isinstance(value, dict):
            names.update(value)
            value = list(value.values())
        for item in value if isinstance(value, list) else []:
            collect(item)

    collect(raw)
    assert not names & {"owed", "paid", "open", "refunded", "missing", "status", "is_paid", "outstanding"}
    assert store.load().bills
