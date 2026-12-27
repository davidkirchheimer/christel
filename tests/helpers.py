"""Sample PDFs, a scripted model, David's two examples, and shortcuts for filing letters."""

import hashlib
import io
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pikepdf
import pytest
from pikepdf import Dictionary, Name

from christel import config, filing, ingest, pdf_sync, status, store
from christel.current import BillState, State
from christel.extraction import Extractor, ModelReply

WEAK, STRONG = "claude-haiku-5-5", "claude-sonnet-5-6"


def iban(account: int, bank_code: int = 12345678) -> str:
    """A made-up German IBAN with correct check digits."""
    bban = f"{bank_code:08}{account:010}"
    return f"DE{98 - int(bban + '131400') % 97:02}{bban}"


PRACTICE_IBAN, COLLECTOR_IBAN = iban(4711), iban(99321, 87654321)
PRACTICE, COLLECTOR = "Physiotherapie Grünspecht", "Inkasso Beispiel GmbH"


def make_pdf(path: Path, text: str | None = None, pages: int = 1, seed: str = "") -> Path:
    """A PDF without text (like a scan) unless `text` is given. `seed` varies the bytes."""
    pdf = pikepdf.new()
    for _ in range(pages):
        page = pdf.add_blank_page(page_size=(595, 842))
        page.contents_add(b"0.5 g 10 10 100 100 re f")
        if text:
            font = Dictionary(
                Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica, Encoding=Name.WinAnsiEncoding
            )
            page.add_resource(font, Name.Font, Name("/F1"))
            page.contents_add(f"BT /F1 12 Tf 50 700 Td <{text.encode('cp1252').hex()}> Tj ET".encode())
    pdf.docinfo["/Subject"] = seed or path.name
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    pdf.save(buffer, deterministic_id=True)
    path.write_bytes(buffer.getvalue())
    return path


def output(**overrides) -> dict:
    """What a model returns for an ordinary medical invoice."""
    return {
        "category": "bill_medical",
        "addressee": "david",
        "role": "invoice",
        "issuer": "Zahnarztpraxis Dr. Weiß",
        "creditor": None,
        "number": "ZX-4711",
        "refers_to": None,
        "issued": "2026-04-03",
        "due": "2026-05-03",
        "currency": "EUR",
        "amount_demanded": "1234.56",
        "fees": [],
        "payee": None,
        "iban": iban(1),
        "bic": None,
        "reference": "ZX-4711",
        "payment_method": "transfer",
        "discount_terms": None,
        "object_by": None,
        "title": None,
        "tags": [],
        "decisions": [],
        "recipient": None,
        "third_party": False,
        "copy_mark": None,
        "bill_count": 1,
        "confidence": 0.95,
        "uncertain_fields": [],
        "doubt_details": [],
        "pages": ["Rechnung über 1.234,56 €"],
    } | overrides


def paper(**overrides) -> dict:
    """What a model returns for a PDF that belongs to no bill."""
    nothing = dict.fromkeys(
        ("creditor", "number", "refers_to", "due", "amount_demanded", "payee", "iban", "bic", "reference", "payment_method")
    )
    about = {"category": "paper", "role": "other", "issuer": None, "title": "Testament", "issued": "2024-03-01"}
    return output(**nothing | about | overrides)


def fee(kind: str, amount: str) -> dict:
    return {"type": kind, "amount": amount}


# --- David's example (PLAN.md): one bill, five letters, then a collection company -----------

INVOICE = output(
    issuer=PRACTICE,
    number="PG-2026-0815",
    issued="2026-11-12",
    due="2026-12-12",
    amount_demanded="184.50",
    iban=PRACTICE_IBAN,
    reference="PG-2026-0815",
)
_LATER = INVOICE | {"number": None, "refers_to": "PG-2026-0815"}
REMINDER = _LATER | {"role": "reminder", "issued": "2026-12-18", "due": "2027-01-04"}
SECOND_REMINDER = _LATER | {"role": "reminder", "issued": "2027-01-08", "due": "2027-01-20"}
FINAL_REMINDER = _LATER | {
    "role": "final_reminder",
    "issued": "2027-01-22",
    "due": "2027-02-01",
    "amount_demanded": "189.50",
    "fees": [fee("late_fee", "5.00")],
}
COLLECTION = _LATER | {
    "role": "collection",
    "issuer": COLLECTOR,
    "creditor": PRACTICE,
    "number": "INK-99321",
    "issued": "2027-02-10",
    "due": "2027-02-24",
    "amount_demanded": "221.90",
    "fees": [fee("late_fee", "5.00"), fee("collection_fee", "32.40")],
    "iban": COLLECTOR_IBAN,
    "reference": "INK-99321",
}
EXAMPLE = {
    "invoice": INVOICE,
    "reminder": REMINDER,
    "second_reminder": SECOND_REMINDER,
    "final_reminder": FINAL_REMINDER,
    "collection": COLLECTION,
}


# --- A scripted model --------------------------------------------------------------------


class FakeClient:
    """Answers from a script: dicts, ModelReply or exceptions; the last one repeats."""

    def __init__(self, *script):
        self.script = list(script) or [output()]
        self.calls: list[dict] = []

    @property
    def models(self) -> list[str]:
        return [call["model"] for call in self.calls]

    def complete(self, **call) -> ModelReply:
        self.calls.append(call)
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, Exception):
            raise step
        if isinstance(step, ModelReply):
            return step
        if not isinstance(step, dict):
            return ModelReply(step, models=(call["model"],))
        data = dict(step)
        if "pages" not in call["schema"]["properties"]:
            data.pop("pages", None)
        return ModelReply(data, models=(call["model"],))


def extractor(*script) -> Extractor:
    return Extractor(FakeClient(*script))


# --- Filing and looking -------------------------------------------------------------------


def scan(fields: dict, name: str | None = None, defaults=None) -> dict:
    """Put a new scan into the inbox and ingest it; the model reads `fields`."""
    path = config.inbox_dir() / (name or f"scan_{uuid4().hex[:8]}.pdf")
    make_pdf(path, seed=uuid4().hex)
    return ingest.ingest_file(path, defaults, extractor(fields))


def file(fields: dict | None = None, **overrides) -> BillState:
    """File one letter without questions; returns its bill."""
    result = scan((fields or output()) | overrides)
    assert result["outcome"] == "filed", result.get("reason")
    return bill(result["bill"]["bill_id"])


def answer(result: dict, **correction) -> dict:
    """David's answer to a pending scan."""
    assert result["outcome"] == "pending_review", result
    return ingest.resolve_ambiguous(result["pending_id"], correction, extractor(output()))


def bill(which: BillState | UUID | str) -> BillState:
    """As it is in the database now."""
    found = store.load().bill(which.id if isinstance(which, BillState) else UUID(str(which)))
    assert found is not None
    return found


def the_bill() -> BillState:
    [only] = store.load().bills
    return only


def sums(which: BillState) -> tuple[str, str, str]:
    """Owed, paid, open."""
    found = status.account(bill(which))
    return str(found.owed), str(found.paid), str(found.open)


def money(text: str) -> Decimal:
    return Decimal(text)


def day(text: str) -> date:
    return date.fromisoformat(text)


def pdf_hashes() -> dict[str, str]:
    """Every filed PDF, by its place."""
    archive = config.archive_dir()
    return {
        path.relative_to(archive).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in archive.rglob("*")
        if path.is_file()
    }


def send(ids, transport, **more) -> dict:
    """Preview and confirm, as David would."""
    from christel import insurer_email

    preview_id = insurer_email.submit_to_insurer(ids, **more)["preview_id"]
    return insurer_email.submit_to_insurer(ids, True, preview_id, transport, **more)


def confirmed(tool, *args, **kwargs) -> dict:
    """Preview and confirm an undo or a correction."""
    shown = tool(*args, **kwargs)
    assert shown["changed"] is False
    done = tool(*args, confirm=True, preview_id=shown["preview_id"], **kwargs)
    assert done["changed"] is True
    return done


def fail(error: BaseException):
    """A replacement function that raises `error`."""

    def failing(*args, **kwargs):
        raise error

    return failing


def assert_consistent(state: State | None = None, after_a_crash: bool = False) -> None:
    """Every PDF is in its place, carries exactly what the JSON says about it, and there are no others.

    A crash may leave a temporary file, which a later write removes, or an empty folder.
    """
    state = state or store.load()
    places = {state.filed_path(pdf_id): pdf_id for pdf_id in state.pdf_ids()}
    archive = config.archive_dir()
    there = {config.to_filed_path(path) for path in archive.rglob("*") if path.is_file()}
    if after_a_crash:
        there = {place for place in there if not place.endswith(".tmp")}
    assert there == set(places), f"only on disk: {there - set(places)}, missing: {set(places) - there}"
    for filed_path, pdf_id in places.items():
        path = config.resolve_filed_path(filed_path)
        assert pdf_sync.read_id(path).id == pdf_id
        assert pdf_sync.read_record(path) == filing.stamp(state, pdf_id).record
    assert after_a_crash or not [folder for folder in archive.rglob("*") if folder.is_dir() and not any(folder.iterdir())]


class Desktop:
    """Calls the tools as Claude Desktop does: by name, with JSON arguments."""

    def __call__(self, name: str, **arguments):
        import asyncio

        from christel.mcp_server import server

        result = asyncio.run(server.call_tool(name, json.loads(json.dumps(arguments))))
        contents = result if isinstance(result, list) else result.content
        self.contents = contents
        answered = json.loads(contents[0].text)
        assert answered["mode"] == "test"
        return answered

    def refused(self, name: str, **arguments) -> str:
        from mcp.server.mcpserver.exceptions import ToolError

        with pytest.raises(ToolError) as caught:
            self(name, **arguments)
        assert "[mode: test]" in str(caught.value)
        return str(caught.value)

    def confirmed(self, name: str, **arguments) -> dict:
        shown = self(name, **arguments)
        return self(name, confirm=True, preview_id=shown["preview_id"], **arguments)
