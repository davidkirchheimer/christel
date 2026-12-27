"""A small stand-in for christel, written from PLAN.md and docs/stored_format.md: it files the made-up letters as they should be filed.

It exists only to test the checker. It knows the truth of every scan and reads nothing from christel, so the
checker, this stand-in and the expected states would all have to be wrong in the same way to agree by mistake.
"""

import io
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape

import pikepdf

from tests.acceptance import checker

LETTERS = Path(__file__).parents[1] / "scenarios/letters"  # without G, which is made for the day of a test
TODAY = "2026-12-26"


def write_pdf(target, scan, hidden, text, *, layers=1, mode=3, drawn=b"", others=(), attach=None):
    """A filed PDF as it should be; the arguments make it wrong."""
    body = "".join(f"<c:{name}>{escape(value)}</c:{name}>" for name, value in others)
    if hidden is not None:
        body += f"<c:anything>{escape(json.dumps(hidden))}</c:anything>"
    xmp = ('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
           f'<rdf:Description xmlns:c="urn:somebody">{body}</rdf:Description></rdf:RDF></x:xmpmeta>')
    lines = " ".join(f"1 0 0 1 9 {800 - 20 * n} Tm <{line.encode('cp1252').hex()}> Tj" for n, line in enumerate(text))
    layer = f"q BT {mode} Tr /Hidden 9 Tf {lines} ET Q\n".encode()
    target.parent.mkdir(parents=True, exist_ok=True)
    with pikepdf.open(scan) as pdf:
        pdf.Root.Metadata = pdf.make_stream(xmp.encode(), Type=pikepdf.Name.Metadata, Subtype=pikepdf.Name.XML)
        pdf.pages[0].Resources.Font = pikepdf.Dictionary(Hidden=pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica,
            Encoding=pikepdf.Name.WinAnsiEncoding))
        pdf.pages[0].contents_add(b"\n" + layer * layers + drawn)
        if attach:
            pdf.attachments["bill.json"] = attach
        content = io.BytesIO()  # saving to a file would first need a temporary one with an even longer name
        pdf.save(content, deterministic_id=True)
    target.write_bytes(content.getvalue())


class World:
    def __init__(self, folder: Path, letters: Path) -> None:
        """`letters`: made by `generate.test_day` for TODAY."""
        self.root, self.state, self.letters = folder / "r", folder / "s", letters  # short: Windows allows 260 characters
        for path in (self.root / "data", self.root / "inbox_test", self.state):
            path.mkdir(parents=True)
        (self.root / "data/documents.json").write_text("[]")  # made-up live data, which nobody may touch
        self.db = {"bills": [], "reclaims": [], "refunds": [], "papers": []}
        self.count, self.time, self.labels = 0, datetime(2026, 12, 26, 9, tzinfo=timezone(timedelta(hours=1))), {}
        self.truths = checker.Truths({"scans": "."}, letters)

    # Files

    @property
    def database(self) -> Path:
        return self.root / "data/documents_test.json"

    def save(self) -> None:
        self.database.write_text(json.dumps(self.db, ensure_ascii=False, indent=1), encoding="utf-8")

    def pending(self, *items: dict) -> None:
        """`items` name only what matters; the rest is filled in."""
        for item in items:
            item["attempts"] = [dict.fromkeys(checker.ATTEMPT) | attempt for attempt in item["attempts"]]
            item["questions"] = [{"field": name, "problem": "unklar", "values": []} for name in item["questions"]]
        items = [dict.fromkeys(checker.PENDING) | item for item in items]
        (self.root / "data/pending_review_test.json").write_text(json.dumps(items), encoding="utf-8")

    def text(self, name: str) -> list[str]:
        truth = self.truths(name)
        return list(dict.fromkeys([*truth["text"], *truth["text_once"]]))

    def hidden(self, entry: dict, bill: dict | None) -> dict:
        """What belongs into the PDF: as first stored, plus the corrections that count."""
        top = bill or entry
        gone = checker.not_counting(top)
        about = {"corrections": [item for item in top["history"] if item["type"] == "corrected" and
                                 item["entry"] == entry["id"] and item["id"] not in gone],
                 "addressee": checker.corrected(top)["addressee"]}
        first = {key: value for key, value in entry.items() if key != "history"}
        if bill is None:
            return about | {"category": "paper", "paper": first}
        return about | {"category": bill["category"], "bill": bill["id"], "letter": first}

    def pdf(self, name: str, **how) -> Path:
        """Writes the PDF of a scan that is on file. `hidden` and `text` replace what belongs there."""
        entry, bill = self.entry(name)
        path = self.root / checker.place_of(entry, bill and checker.corrected(bill))
        write_pdf(path, how.pop("scan", self.letters / f"{name}.pdf"), how.pop("hidden", self.hidden(entry, bill)),
                  how.pop("text", self.text(name)), **how)
        return path

    # The database

    def new(self, **values) -> dict:
        self.count += 1
        self.time += timedelta(seconds=1)
        return {"id": str(uuid.UUID(int=self.count, version=4)), "recorded_at": self.time.isoformat()} | values

    def bill(self, label: str) -> dict:
        return next(bill for bill in self.db["bills"] if bill["id"] == self.labels[label])

    def entry(self, name: str) -> tuple[dict, dict | None]:
        checksum = checker.sha256(self.letters / f"{name}.pdf")
        return next((entry, bill) for bill, entries in (
            *((bill, bill["letters"]) for bill in self.db["bills"]), (None, self.db["papers"]))
            for entry in entries if entry["checksum"] == checksum)

    def file(self, name: str, label: str | None) -> None:
        """`label`: the bill it joins or opens; None for a paper."""
        truth = self.truths(name)
        fields, path = truth["fields"], truth["path"][-1].replace("*", "leistungsabrechnung")
        common = {"original_filename": f"{name}.pdf", "filed_path": path, "checksum": truth["checksum"], "ingested_at": None}
        if label is None:
            self.db["papers"].append(self.new(
                title="Leistungsabrechnung", issuer=fields["issuer"], addressee=fields["addressee"], tags=["Versicherung"], date=fields["date"],
                object_by=fields["object_by"], history=[], **common))
            self.db["papers"][-1]["ingested_at"] = self.db["papers"][-1]["recorded_at"]
        else:
            if label not in self.labels:
                bill = self.new(addressee=fields["addressee"], category=fields["category"], creditor=truth["creditor"][0],
                                tags=[], folder=path.split("/")[-2], letters=[], charges=[], references=[], transfers=[], third_party_payments=[],
                                history=[])
                del bill["recorded_at"]
                self.db["bills"].append(bill)
                self.labels[label] = bill["id"]
            bill = self.bill(label)
            printed = {key: fields.get(key) for key in checker.PRINTED}
            if isinstance(printed["issuer"], list):
                printed["issuer"] = printed["issuer"][0]
            letter = self.new(**printed, **common)
            letter["ingested_at"] = letter["recorded_at"]
            bill["letters"].append(letter)
            content = json.loads((self.letters / f"{name}.truth.json").read_text(encoding="utf-8"))
            bill["charges"] += [self.new(**charge, from_letter=letter["id"], replaces=None, from_bill=None) for charge in content["expected"]["charges"]]
            reference = printed["pay_to"]["reference"]
            bill["references"].append(self.new(reference=reference, from_letter=letter["id"]))
        self.pdf(name)
        self.save()

    def pay(self, label: str, *amounts: str) -> None:
        bill = self.bill(label)
        pay_to = checker.newest_demand(bill)["pay_to"]
        for amount in amounts:
            bill["transfers"].append(self.new(date=TODAY, amount=amount, paid_to=pay_to["payee"],
                                              reference=pay_to["reference"], receipt_letter=None, note=None))
        self.save()

    def reclaim(self, **amounts: str) -> None:
        self.db["reclaims"].append(self.new(
            to="health_insurance", submitted=TODAY, sent_by="email", history=[],
            parts=[self.new(bill=self.labels[label], amount=amount) for label, amount in amounts.items()]))
        for part in self.db["reclaims"][-1]["parts"]:
            part["recorded_at"] = self.db["reclaims"][-1]["recorded_at"]
        (self.root / "data/outbox_test.json").write_text("{}")
        self.save()

    def split(self, refund: dict, **amounts: str) -> None:
        """The shares become known after the refund was recorded."""
        for label, amount in amounts.items():
            refund["parts"].append(self.new(bill=self.labels[label], reclaim=self.db["reclaims"][0]["id"], amount=amount,
                                            refused=None, reason=None))
            refund["history"].append(self.new(type="part_added", part=refund["parts"][-1]["id"], date=TODAY, reason="Aufteilung"))

    def correct(self, owner: dict, target: dict, field: str, new) -> None:
        old = checker.value_of(checker.find(checker.corrected(owner), target["id"]), field)
        owner["history"].append(self.new(type="corrected", entry=target["id"], field=field, old=old, new=new,
                                         date=TODAY, reason="Nachtrag"))

    def cancel(self, owner: dict, target: dict) -> None:
        owner["history"].append(self.new(type="cancelled", entry=target["id"], date=TODAY, reason="Irrtum"))
        self.save()

    # What David does in docs/acceptance_test.md

    def step(self, name: str) -> None:
        getattr(self, f"_{name}", lambda: None)()

    def _01(self):
        (self.root / "inbox_test/scan_01.pdf").write_bytes(b"x")
        self.pending({"original_filename": "scan_01.pdf", "status": "pending", "reason": "Person unklar", "questions": ["addressee"],
                      "attempts": [{"model": model} for model in (
                          "claude-haiku-5-5", "claude-haiku-5-5-20261001", "claude-sonnet-5-6")]})

    def _02(self):
        (self.root / "inbox_test/scan_01.pdf").unlink()
        self.pending()
        self.file("scan_01", "first")

    def _03(self):
        self.file("scan_02", "first")

    def _06(self):
        self.pay("first", "100.00")

    def _07a(self):
        self.file("scan_04", "first")

    def _07b(self):
        self.file("scan_05", "first")

    def _09(self):
        self.pay("first", "100.00", "21.90")

    def _10a(self):
        self.file("scan_06", "second")

    def _11(self):
        self.reclaim(first="184.50", second="90.00")

    def _13(self):
        self.db["refunds"].append(self.new(**{"from": "health_insurance"}, date=TODAY, amount="220.00", paper=None,
                                           parts=[], history=[]))
        self.save()

    def _14(self):
        self.file("scan_07", None)
        refund = self.db["refunds"][0]
        self.split(refund, first="150.00", second="70.00")
        self.correct(refund, refund, "paper", self.db["papers"][0]["id"])
        self.save()

    def _15a(self):
        self.cancel(self.bill("first"), self.bill("first")["transfers"][2])

    def _15b(self):
        self.cancel(self.bill("first"), self.bill("first")["history"][0])

    def _16(self):
        self.file("scan_08", "christel")

    def _17(self):
        self.pay("christel", "118.60")

    def _18a(self):
        self.file("scan_09", "third")

    def _20(self):
        self.reclaim(christel="118.60")
