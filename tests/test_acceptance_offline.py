"""The steps of docs/acceptance_test.md, with a scripted model and a scripted mail server.

After every step the filed PDFs, and the database are checked, as the plan asks.
"""

import base64
import io
import json

import pytest
from PIL import Image

from christel import config, extraction, insurer_email, pdf_sync, status, store
from tests.helpers import (
    COLLECTION,
    COLLECTOR,
    COLLECTOR_IBAN,
    FINAL_REMINDER,
    INVOICE,
    PRACTICE,
    PRACTICE_IBAN,
    REMINDER,
    Desktop,
    FakeClient,
    assert_consistent,
    iban,
    make_pdf,
    output,
    paper,
    pdf_hashes,
)

TEXT = ["Physiotherapie Grünspecht\nÜberweisen Sie 184,50 €"]
UNSURE = INVOICE | {
    "addressee": None,
    "uncertain_fields": ["addressee"],
    "doubt_details": [{"field": "addressee", "problem": "only 'Familie Mustermann' is named", "values": []}],
    "pages": TEXT,
}
SECOND = INVOICE | {
    "issuer": "Augenarztpraxis Dr. Mustermann",
    "number": "AU-77",
    "reference": "AU-77",
    "issued": "2026-12-01",
    "due": "2026-12-31",
    "amount_demanded": "90.00",
    "iban": iban(77),
}


def decision(number: str, issuer: str, billed: str, accepted: str, refused: str) -> dict:
    amounts = {"billed": billed, "accepted": accepted, "refused": refused}
    return {"number": number, "issuer": issuer, "reason": "Höchstsatz"} | amounts


ANSWER = paper(
    issuer="Beispiel Krankenversicherung",
    title="Leistungsabrechnung",
    issued="2027-02-20",
    decisions=[
        decision("PG-2026-0815", PRACTICE, "184.50", "150.00", "34.50"),
        decision("AU-77", "Augenarztpraxis Dr. Mustermann", "90.00", "70.00", "20.00"),
    ],
)


class Walk:
    """One conversation in Claude Desktop."""

    def __init__(self, monkeypatch, inbox):
        self.tool, self.inbox, self.sent = Desktop(), inbox, []
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(insurer_email, "smtp_send", lambda message, settings: self.sent.append(message))

    def reads(self, *script):
        self.client = FakeClient(*script)
        self.monkeypatch.setattr(extraction, "default_client", lambda: self.client)

    def ingest(self, name: str, fields: dict) -> dict:
        make_pdf(self.inbox / f"{name}.pdf", seed=name)
        self.reads(fields)
        report = self.tool("run_batch_ingest", folder_path=str(self.inbox))
        [result] = report["results"]
        return result

    def outstanding(self, bill_id: str | None = None) -> dict:
        found = self.tool("query_bills", filter={"bill_id": bill_id})["outstanding"]["to_transfer"]
        return found[0] if found else {}

    def check(self):
        assert_consistent()
        live = [config.onedrive_root() / name for name in ("archive", "inbox", "data/documents.json")]
        assert not any(path.exists() for path in live)


@pytest.fixture
def walk(monkeypatch, inbox, mail_settings):
    return Walk(monkeypatch, inbox)


def test_the_fifteen_steps(walk):
    tool = walk.tool
    # 0
    assert tool("query_bills")["count"] == 0
    # 1
    make_pdf(walk.inbox / "scan_a.pdf", seed="A")
    walk.reads(UNSURE)
    [waiting] = tool("run_batch_ingest", folder_path=str(walk.inbox))["results"]
    assert waiting["outcome"] == "pending_review"
    [row] = tool("list_pending_review")["items"]
    item = tool("list_pending_review", id=row["id"])["item"]
    assert [attempt["tier"] for attempt in item["attempts"]] == ["weak", "weak", "strong"]
    assert [question["field"] for question in item["questions"]] == ["addressee"]
    shown = tool("fetch_document", id=item["id"])
    assert shown["not_filed_yet"] and tool.contents[1].mime_type == "image/jpeg"
    Image.open(io.BytesIO(base64.b64decode(tool.contents[1].data))).verify()
    assert (walk.inbox / "scan_a.pdf").exists()
    # 2
    tool("resolve_ambiguous", id=item["id"], corrected_fields={"addressee": "david"})
    [bill] = tool("query_bills")["bills"]
    assert (bill["category"], bill["addressee"], bill["transfers"]) == ("bill_medical", "david", [])
    assert [(charge["type"], charge["amount"]) for charge in bill["charges"]] == [("principal", "184.50")]
    folder = config.archive_dir() / "bill_medical/david/physiotherapie-gruenspecht_pg-2026-0815"
    [filed] = folder.iterdir()
    assert filed.name == "2026-11-12_physiotherapie-gruenspecht_invoice_pg-2026-0815.pdf"
    assert pdf_sync.read_text_layer(filed) == TEXT[0]
    assert not list(walk.inbox.iterdir())
    walk.check()
    # 3
    assert walk.ingest("B", REMINDER)["joined_existing_bill"] is True
    [bill] = tool("query_bills")["bills"]
    assert (len(bill["letters"]), len(bill["charges"])) == (2, 1)
    # 4
    before = config.documents_json_path().read_bytes()
    make_pdf(walk.inbox / "scan_c.pdf", seed="A")
    assert tool("run_batch_ingest", folder_path=str(walk.inbox))["counts"] == {"duplicate": 1}
    assert config.documents_json_path().read_bytes() == before
    # 5
    item = walk.outstanding()
    assert item["pay"] == {
        "payee": PRACTICE,
        "iban": " ".join(PRACTICE_IBAN[i : i + 4] for i in range(0, 22, 4)),
        "bic": None,
        "reference": "PG-2026-0815",
        "amount": "184.50",
        "deadline": "2027-01-04",
    }
    # 6
    files, bill_id = pdf_hashes(), bill["bill_id"]
    tool("mark_paid", transfers=[{"bill": bill_id, "amount": "100.00"}], date="2026-12-28")
    assert walk.outstanding()["open"] == "84.50"
    assert pdf_hashes() == files
    walk.check()
    # 7
    walk.ingest("D", FINAL_REMINDER)
    result = walk.ingest("E", COLLECTION)
    [bill] = tool("query_bills")["bills"]
    assert (len(bill["letters"]), len(bill["charges"]), bill["open"]) == (4, 3, "121.90")
    told = " ".join(result["warnings"])
    assert all(figure in told for figure in ("221.90 EUR", "121.90 EUR", "100.00 EUR"))
    assert status.CHANGED_PAYEE in told
    walk.check()
    # 8
    item = walk.outstanding()
    assert (item["open"], item["pay"]["payee"], item["pay"]["reference"]) == ("121.90", COLLECTOR, "INK-99321")
    assert item["pay"]["iban"].replace(" ", "") == COLLECTOR_IBAN
    assert item["earlier_references"] == ["PG-2026-0815"]
    assert {other["payee"] for other in item["other_accounts"]} == {PRACTICE}
    # 9
    files = pdf_hashes()
    tool("mark_paid", transfers=[{"bill": bill_id, "amount": "100.00"}], date="2027-02-15")
    paid = tool("mark_paid", transfers=[{"bill": bill_id, "amount": "21.90"}], date="2027-02-16")
    assert paid["bills"][0]["open"] == "0.00"
    [bill] = tool("query_bills")["bills"]
    assert [transfer["reference"] for transfer in bill["transfers"]] == ["PG-2026-0815", "INK-99321", "INK-99321"]
    for reference in ("PG-2026-0815", "ink 99321"):
        assert [b["bill_id"] for b in tool("query_bills", filter={"reference": reference})["bills"]] == [bill_id]
    assert walk.outstanding() == {}
    # 10
    second_id = walk.ingest("F", SECOND)["bill"]["bill_id"]
    files = pdf_hashes()
    ids = [bill_id, second_id]
    preview = tool("submit_to_insurer", ids=ids)
    mail = preview["preview"]
    assert preview["sent"] is False and not walk.sent
    assert mail["recipient"] == "david@test.invalid" and mail["subject"].startswith("[TEST] ")
    assert "184,50 EUR" in mail["body"] and "90,00 EUR" in mail["body"] and "Gesamtbetrag: 274,50 EUR" in mail["body"]
    assert "221,90" not in mail["body"] and len(mail["attachments"]) == 2
    assert not store.load().reclaims
    # 11
    tool("submit_to_insurer", ids=ids, confirm=True, preview_id=preview["preview_id"])
    [reclaim] = store.load().reclaims
    assert [str(part.amount) for part in reclaim.parts] == ["184.50", "90.00"]
    assert len(walk.sent) == 1 and pdf_hashes() == files
    # 12
    assert "already submitted" in tool.refused("submit_to_insurer", ids=ids)
    assert len(walk.sent) == 1
    # 13
    refund = tool("mark_reclaimed", **{"from": "health_insurance"}, date="2027-03-01", amount="220.00")
    assert refund["not_yet_assigned"] == "220.00"
    assert tool("query_bills")["refunds_not_yet_assigned"][0]["not_yet_assigned"] == "220.00"
    assert pdf_hashes() == files
    # 14
    result = walk.ingest("G", ANSWER)
    proposal = result["insurer_decision"]
    assert [row["bill_id"] for row in proposal["bills"]] == ids
    assert store.load().refunds[0].parts == []  # nothing before David confirms
    shares = [{"bill": bill_id, "amount": "150.00"}, {"bill": second_id, "amount": "70.00"}]
    arguments = {"from": "health_insurance", "refund_id": refund["refund_id"], "paper": proposal["paper"], "parts": shares}
    assert [b["reclaims"][0]["missing"] for b in tool("mark_reclaimed", **arguments)["bills"]] == ["34.50", "20.00"]
    assert tool("query_papers")["count"] == 1 and tool("list_pending_review")["count"] == 0
    walk.check()
    # 15
    raw = json.loads(config.documents_json_path().read_text(encoding="utf-8"))
    last = raw["bills"][0]["transfers"][-1]["id"]
    tool.confirmed("undo_event", entry_id=last, reason="falsch gebucht")
    assert walk.outstanding(bill_id)["open"] == "21.90"
    [entry] = tool("query_bills", filter={"bill_id": bill_id})["bills"][0]["history"]
    tool.confirmed("undo_event", entry_id=entry["id"], reason="war doch richtig")
    assert tool("query_bills", filter={"bill_id": bill_id})["bills"][0]["open"] == "0.00"
    now = json.loads(config.documents_json_path().read_text(encoding="utf-8"))
    for name in ("letters", "charges", "references", "transfers"):
        assert now["bills"][0][name] == raw["bills"][0][name]
    walk.check()


CHRISTEL = SECOND | {"addressee": "christel", "issuer": "Pflegedienst Beispiel", "number": "PD-5", "iban": iban(5)}


def test_the_steps_for_christel(walk):
    """Steps 16 to 20. On hold in reality, but they must keep working."""
    tool = walk.tool
    own = walk.ingest("own", INVOICE)["bill"]["bill_id"]
    before = store.load().bills[0].stored.model_dump()
    hers = walk.ingest("H", CHRISTEL)
    assert (hers["outcome"], hers["document"]["addressee"]) == ("filed", "christel")
    hers = hers["bill"]["bill_id"]
    tool("mark_paid", transfers=[{"bill": hers, "everything_open": True}], date="2027-01-02")
    assert store.load().bills[0].stored.model_dump() == before
    assert "different people" in tool.refused("submit_to_insurer", ids=[own, hers])
    preview = tool("submit_to_insurer", ids=[hers])
    mail = preview["preview"]
    assert "für den Nachlass meiner verstorbenen Mutter, Erna Mustermann," in mail["body"]
    assert "K-456" in mail["body"] and "K-123" not in mail["body"] + mail["subject"]
    assert mail["recipient"] == "david@test.invalid" and "christel's insurer" in mail["live_mode_recipient"]
    tool("submit_to_insurer", ids=[hers], confirm=True, preview_id=preview["preview_id"])
    [reclaim] = store.load().reclaims
    assert [str(part.bill) for part in reclaim.parts] == [hers] and len(walk.sent) == 1


def test_output_is_what_a_model_returns():
    assert set(output()) | {"pages"} == set(extraction.ModelOutputWithText.model_fields)
