"""Rehearses docs/acceptance_test.md through the real MCP server and the real models.

    python tests/acceptance/live_run.py RUN_FOLDER part1 [--from 07a] [--to 10b]
    python tests/acceptance/live_run.py RUN_FOLDER part2 [SCENARIO ...]      7.2 is a second run of 7
    python tests/acceptance/live_run.py RUN_FOLDER part3

    ... --fake      the same with a scripted model and scripted mail: free, offline, and no setting of .env is used

Started on purpose only: without --fake it uses the Claude allowance. RUN_FOLDER is any empty folder outside OneDrive; all
data and evidence go there, also the letters, with letter G dated today: finish part 1 on the day of its step 11. SMTP points to a closed port, so no bug can send mail, except in step 11, and only
with --send-mail: one real mail to CHRISTEL_TEST_EMAIL. Part 1 ends after step 15; steps 16 to 20 need --to, and
step 20 also --estate, because David put Christel's reclaims on hold. With --fake neither is needed.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import re
import shutil
import subprocess
import sys
from datetime import date
from decimal import Decimal
from email import message_from_bytes, policy
from pathlib import Path
from typing import Any

import pikepdf
from mcp import Client, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from tests.acceptance import checker  # noqa: E402
from tests.scenarios import generate  # noqa: E402

SCENARIOS = HERE.parent / "scenarios"
LETTERS = SCENARIOS / "letters"
GRUEN, INKASSO = "Physiotherapie Grünspecht", "Inkasso Rabenstein GmbH"
IBAN_GRUEN, IBAN_INKASSO = "DE89370400440532013000", "DE75512108001245126199"
MAX_CALLS, PER_LETTER = 35, 3
STEPS = [path.stem.removeprefix("step_") for path in sorted((LETTERS / "expected").glob("step_*.json"))]


# Settings for --fake. The real ones in .env are not read then.
MADE_UP = {
    "PYTHON_DOTENV_DISABLED": "1", "CHRISTEL_TEST_EMAIL": "david@test.invalid",
    "CHRISTEL_SMTP_USER": "sender@test.invalid", "CHRISTEL_SMTP_PASSWORD": "none", "EMAIL_SIGNATURE_NAME": "Dr. Max Mustermann",
    "INSURER_EMAIL_DAVID": "claims@d-insurer.invalid", "INSURER_CONTRACT_NUMBER_DAVID": "K-123", "DAVID_FULL_NAME": "Max Mustermann",
    "INSURER_EMAIL_CHRISTEL": "claims@c-insurer.invalid", "INSURER_CONTRACT_NUMBER_CHRISTEL": "K-456",
    "CHRISTEL_FULL_NAME": "Erna Mustermann",
}


class StepFailed(Exception):
    pass


def must(condition: Any, message: str) -> None:
    if not condition:
        raise StepFailed(message)


def redact(value: Any) -> str:
    """For evidence and output: no mail addresses, no contract number."""
    text = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)
    text = re.sub(r"[^\s@\"'<>():,;]+@[^\s@\"'<>():,;]+", "<email>", text)
    return re.sub(r"(Vertragsnummer:? )(?!\[)[^\s\"\\]+", r"\1<nr>", text)


def says(answer: Any, *needles: str) -> None:
    """David is told this. IBANs and amounts may be written in any usual way."""
    text = json.dumps(answer, ensure_ascii=False)
    plain = text.replace(" ", "").replace(",", ".")
    for needle in needles:
        must(needle in text or needle.replace(" ", "").replace(",", ".") in plain, f"the answer does not mention {needle}: {redact(answer)}")


# --- One root folder with its server ------------------------------------------------------------------


class Run:
    """The budget of Claude calls is shared by all runs in the same RUN_FOLDER."""

    options: tuple[str, ...] = ()  # for the checker
    code = HERE.parents[1] / "src"  # the folder with the christel to be tested

    def __init__(self, base: Path, name: str, fake: bool = False) -> None:
        must("onedrive" not in str(base).casefold(), "RUN_FOLDER must not be in OneDrive")
        self.base, self.here = base, base / name
        self.fake, self.safe = fake, False
        self.root, self.state = self.here / "christel", self.here / "state"
        self.inbox, self.trace = self.root / "inbox_test", self.here / "attempts.jsonl"
        if not self.root.exists():
            for folder in (self.inbox, self.root / "data", self.state):
                folder.mkdir(parents=True)
            # A made-up live database: test mode must leave it alone.
            (self.root / "data/documents.json").write_text("[]\n", encoding="utf-8")
            self.save("start", self.baseline())

    def save(self, name: str, content: Any) -> Path:
        path = self.here / f"{name}.json"
        path.write_text(json.dumps(content, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return path

    def env(self, real_smtp: bool = False) -> dict[str, str]:
        env = {"CHRISTEL_MODE": "test", "CHRISTEL_ONEDRIVE_ROOT": str(self.root), "CHRISTEL_STATE_DIR": str(self.state),
               "CHRISTEL_TRACE_FILE": str(self.trace), "PYTHONPATH": str(self.code)}
        if self.fake:
            return env | MADE_UP | {"CHRISTEL_FAKE_ANSWERS": str(self.here / "answers.json"), "CHRISTEL_FAKE_MAILS": str(self.here / "mails"),
                                    "CHRISTEL_SMTP_HOST": "127.0.0.1", "CHRISTEL_SMTP_PORT": "9"}
        env |= {"DAVID_FULL_NAME": "Dr. Franz David Mustermann", "CHRISTEL_FULL_NAME": "Christiane Mustermann",
                "JAKOB_FULL_NAME": "Dr. Ernst Jakob Mustermann"}  # as on the letters
        return env if real_smtp else env | {"CHRISTEL_SMTP_HOST": "127.0.0.1", "CHRISTEL_SMTP_PORT": "9"}

    def ask_config(self, question: str, given: str) -> bool:
        """A yes/no question about the settings as the server sees them. Nothing else comes out; any failure is a no."""
        run = subprocess.run([sys.executable, "-c", f"import os, sys\nfrom pathlib import Path\nfrom christel import config\nprint(bool({question}))"],
                             env=get_default_environment() | self.env(), input=given, capture_output=True, text=True)
        return run.stdout.strip() == "True"

    def is_test_address(self, address: str) -> bool:
        return self.ask_config("sys.stdin.read().strip() == os.environ['CHRISTEL_TEST_EMAIL'].strip()", address)

    def call(self, tool: str, arguments: dict[str, Any], real_smtp: bool = False) -> tuple[bool, Any]:
        """(worked, answer) from a freshly started server, as after a restart of Claude Desktop."""
        self.safe = self.safe and self.fake or self.ask_config(  # with --fake, nothing can change in between
            "[config.mode(), str(config.onedrive_root()), str(Path(config.__file__).resolve().parents[1])] == sys.stdin.read().split('|')",
            f"test|{self.root}|{self.code.resolve()}")
        must(self.safe, "the server would not use the temporary folder, test mode and the right code; nothing was started")
        server = "tests.acceptance.fake_server" if self.fake else "tests.acceptance.traced_server"

        async def go():
            parameters = StdioServerParameters(command=sys.executable, args=["-m", server], env=self.env(real_smtp),
                                               cwd=HERE.parents[1])
            with open(self.here / "server.log", "a", encoding="utf-8") as log:
                async with Client(stdio_client(parameters, errlog=log)) as client:
                    return await client.call_tool(tool, arguments)

        result = asyncio.run(go())
        text = "\n".join(getattr(part, "text", "") for part in result.content)
        try:
            answer = result.structured_content or json.loads(text)
        except ValueError:
            answer = text
        with open(self.here / "calls.log", "a", encoding="utf-8") as log:
            log.write(redact(f"### {tool} {json.dumps(arguments, ensure_ascii=False)} error={result.is_error}\n"))
            log.write(redact(answer) + "\n\n")
        return not result.is_error, answer

    def claude_calls(self) -> int:
        lines = self.trace.read_text(encoding="utf-8").splitlines() if self.trace.exists() else []
        return sum("started" in json.loads(line) for line in lines)

    def within_budget(self, new_letters: int) -> None:
        if self.fake:
            return
        used = sum(json.loads(path.read_text())["used"] for path in self.base.glob("*/claude_calls.json"))
        must(used + PER_LETTER * new_letters <= MAX_CALLS, f"budget: {used} of {MAX_CALLS} Claude calls used")

    def count_calls(self) -> None:
        self.save("claude_calls", {"used": self.claude_calls()})

    def reads(self, scan: Path, truth: dict[str, Any]) -> None:
        """With --fake: what the scripted model will read on this scan."""
        path = self.here / "answers.json"
        known = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        path.write_text(json.dumps(known | {checker.sha256(scan): model_answer(truth, scan)}, ensure_ascii=False), encoding="utf-8")

    def mails(self) -> list[Any]:
        """With --fake: the mails that would have been sent."""
        return [message_from_bytes(path.read_bytes(), policy=policy.default) for path in sorted((self.here / "mails").glob("*.eml"))]

    # Database and checker

    def database(self) -> dict[str, list[dict]]:
        path = self.root / "data/documents_test.json"
        return checker.current_database(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else {
            name: [] for name in checker.KINDS}

    def bill_of(self, scan: Path) -> dict[str, Any]:
        checksum = checker.sha256(scan)
        found = [bill for bill in self.database()["bills"] if any(x["checksum"] == checksum for x in bill["letters"])]
        must(len(found) == 1, f"{scan.name} is in {len(found)} bills")
        return found[0]

    def _checker(self, *arguments: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(HERE / "checker.py"), *map(str, arguments), "--state", str(self.state)],
                              capture_output=True, text=True, encoding="utf-8")

    def baseline(self) -> Any:
        return json.loads(self._checker("baseline", self.root).stdout)

    def before(self) -> None:
        self.save("before", self.baseline())

    def check(self, expected: Path) -> str:
        """The checker as its own process. "" if all is right."""
        run = self._checker("check", self.root, expected, "--start", self.here / "start.json", "--before", self.here / "before.json", *self.options)
        return "" if run.returncode == 0 and run.stdout.startswith("OK") else redact(run.stdout + run.stderr)


def model_answer(truth: dict[str, Any], scan: Path) -> dict[str, Any]:
    """What a good model returns for a scan: what is printed, and doubt about what can't be read."""
    with pikepdf.open(scan) as pdf:
        pages = len(pdf.pages)
    empty = dict.fromkeys(("category", "addressee", "issuer", "creditor", "number", "refers_to", "issued", "due", "amount_demanded",
                           "payee", "iban", "bic", "reference", "payment_method", "discount_terms", "object_by", "title"))
    answer = empty | {"role": "other", "currency": "EUR", "fees": [], "tags": [], "decisions": [], "bill_count": 1,
                      "confidence": 0.95, "uncertain_fields": [], "doubt_details": [], "pages": [scan.stem] * pages}
    if "bills" in truth:  # two bills in one PDF; the model describes the first
        first = truth["bills"][0]
        return answer | {"category": "bill", "addressee": "david", "role": "invoice", "issuer": "Musikschule Flötenkönig",
                         "issued": "2026-09-30", "bill_count": len(truth["bills"]), **first}
    printed, wanted = dict(truth["truth"]), truth["expected"]
    pay_to = printed.pop("pay_to", None) or {}
    answer |= {name: value for name, value in (printed | pay_to).items() if name in answer}
    if answer["creditor"] == answer["issuer"]:
        answer["creditor"] = None
    if "printed_iban" in truth:  # clearly legible, so the model has no doubt; its check digits are wrong
        answer["iban"] = truth["printed_iban"]
    if printed["category"] is None:  # the model must name one, and says that it isn't sure
        answer["category"] = "bill"
    if printed["category"] == "paper":
        answer |= {"issued": printed["date"], "title": truth.get("title", "Leistungsabrechnung")}
    unsure = [short_name(name) for name in truth["unknown"] if name != "pay_to.iban" or "printed_iban" not in truth]
    answer["uncertain_fields"] = unsure
    if "names_invoices" in truth:
        answer["refers_to"] = ", ".join(truth["names_invoices"])
    if truth.get("expected_question") == "copy":
        answer |= {"copy_mark": "Kopie", "recipient": truth.get("printed_addressee"), "third_party": "printed_addressee" in truth}
    elif "printed_addressee" in truth:
        answer |= {"recipient": truth["printed_addressee"], "third_party": True}
    answer["doubt_details"] = [{"field": name, "problem": "nicht lesbar oder nicht eindeutig", "values": []} for name in unsure]
    names = {bill["number"]: bill for bill in truth.get("expected_refund", {}).get("parts", [])}
    answer["decisions"] = [{"number": number, "issuer": None, "billed": str(Decimal(bill["amount"]) + Decimal(bill.get("refused") or 0)),
                            "accepted": bill["amount"], "refused": bill.get("refused"), "reason": bill.get("reason")}
                           for number, bill in names.items()]
    lines = list(dict.fromkeys([*wanted["text"], *wanted["text_once"]]))
    answer["pages"] = ["\n".join(lines)] + ["Seite"] * (pages - 1)
    return answer


def short_name(name: str) -> str:
    """The tools know pay_to.iban as iban."""
    return name.removeprefix("pay_to.")


def long_name(name: str) -> str:
    return f"pay_to.{name}" if name in checker.PAY_TO else name


class Tools:
    """What David asks Claude Desktop to do, with the arguments and answers of src/christel/mcp_server.py."""

    def __init__(self, run: Run) -> None:
        self.run = run

    def do(self, tool: str, **arguments: Any) -> dict[str, Any]:
        worked, answer = self.run.call(tool, arguments)
        must(worked, f"{tool} failed: {redact(answer)}")
        must(answer["mode"] == "test", f"{tool} does not say that this is test mode")
        return answer

    def refused(self, tool: str, **arguments: Any) -> str:
        worked, answer = self.run.call(tool, arguments)
        must(not worked, f"{tool} was not refused: {redact(answer)}")
        must("[mode: test]" in str(answer), f"{tool} was refused without naming the mode")
        return str(answer)

    def outstanding(self) -> dict[str, Any]:
        return self.do("query_bills")

    def to_transfer(self, bill: str) -> dict[str, Any]:
        """One bill in the list David pays from; {} if it isn't there."""
        rows = self.do("query_bills", filter={"bill_id": bill})["outstanding"]["to_transfer"]
        return rows[0] if rows else {}

    def ingest(self, folder: Path, new_letters: int, **defaults: Any) -> dict[str, Any]:
        self.run.within_budget(new_letters)
        try:
            return self.do("run_batch_ingest", folder_path=str(folder), **({"batch_defaults": defaults} if defaults else {}))
        finally:
            self.run.count_calls()

    def waiting(self) -> list[dict[str, Any]]:
        """The list is short on purpose, so each item is fetched by its id, as Claude is told to do."""
        return [self.do("list_pending_review", id=item["id"])["item"] for item in self.do("list_pending_review")["items"]]

    def answer(self, item: dict[str, Any], truth: dict[str, Any], bill: str | None = None) -> dict[str, Any]:
        """David answers what he is asked with the truth, and nothing else. `bill`: the filed one it belongs to."""
        given = truth["answer_if_asked"] or {}
        known = {short_name(name): value for name, value in (truth["truth"] | (truth["truth"].get("pay_to") or {}) | given).items()}
        fields = {short_name(name): value for name, value in given.items()}
        for question in item["questions"]:
            name = question["field"]
            if name == "charges":
                fields[name] = truth["expected"]["charges"]
            elif name not in ("bill", "bill_id", "new_bill"):
                must(name in known, f"David is asked about {name}, for which the truth has no answer: {redact(question)}")
                fields[name] = known[name]
        if bill or any(question["field"] in ("bill", "bill_id", "new_bill") for question in item["questions"]):
            fields |= {"bill_id": bill} if bill else {"new_bill": True}
        pays = {"david_pays": "mark_records_only" not in truth.get("then", {})}
        copy_asked = "david_pays" in item["reason"]
        if copy_asked:
            fields |= pays
        if "names_invoices" in truth:
            says(item["reason"], *truth["names_invoices"])
            fields["new_bill"] = True
        answer = self.do("resolve_ambiguous", id=item["id"], corrected_fields=fields)
        if truth.get("expected_question") == "copy" and not copy_asked:  # first who it is for, then who pays
            must(answer["outcome"] == "pending_review", "David is not asked whether he has to pay the copy himself")
            says(answer["reason"], "david_pays")
            answer = self.do("resolve_ambiguous", id=item["id"], corrected_fields=pays)
        return answer

    def pay(self, bill: str, amount: str | None, **confirmed: bool) -> None:
        """`amount` None: everything that is open."""
        what = {"amount": amount} if amount else {"everything_open": True}
        self.do("mark_paid", transfers=[{"bill": bill} | what], date=date.today().isoformat(), **confirmed)

    def confirmed(self, tool: str, **arguments: Any) -> None:
        preview = self.do(tool, **arguments)
        must(preview["changed"] is False, f"{tool} changed something before David confirmed")
        must(self.do(tool, **arguments, confirm=True, preview_id=preview["preview_id"])["changed"], f"{tool} changed nothing")


# --- Part 1 ------------------------------------------------------------------------------------------------


class Part1:
    def __init__(self, base: Path, send_mail: bool, estate: bool, fake: bool = False) -> None:
        self.run, self.send_mail, self.estate = Run(base, "part1", fake), send_mail, estate
        self.tools, self.letters = Tools(self.run), base / "letters"
        if not self.letters.exists():
            generate.test_day(self.letters, date.today())

    def bill(self, scan: str) -> dict[str, Any]:
        return self.run.bill_of(self.letters / f"{scan}.pdf")

    def ids(self, *scans: str) -> list[str]:
        return [self.bill(scan)["id"] for scan in scans]

    def truth(self, scan: str) -> dict[str, Any]:
        return checker.load(self.letters / f"{scan}.truth.json")

    def ingest(self, scan: str) -> dict[str, Any]:
        """The inbox's one result."""
        shutil.copyfile(self.letters / f"{scan}.pdf", self.run.inbox / f"{scan}.pdf")
        if self.run.fake and scan != "scan_03":  # an exact copy must not even reach the model
            self.run.reads(self.letters / f"{scan}.pdf", self.truth(scan))
        results = self.tools.ingest(self.run.inbox, 1)["results"]
        must(len(results) == 1, f"{len(results)} results for one scan")
        return results[0]

    def filed(self, scan: str) -> dict[str, Any]:
        result = self.ingest(scan)
        must(result["outcome"] == "filed", f"{scan} was not simply filed: {redact(result)}")
        return result

    def step_00(self):
        must(self.tools.outstanding()["count"] == 0, "the database is not empty")

    def step_01(self):
        must(self.ingest("scan_01")["outcome"] == "pending_review", "A does not wait")
        item = self.tools.waiting()[0]
        must([question["field"] for question in item["questions"]] == ["addressee"] or not self.run.fake, "not only the person is asked")
        worked, answer = self.run.call("fetch_document", {"id": item["id"]})
        must(worked, f"the page of a waiting scan can't be shown: {redact(answer)}")

    def step_02(self):
        item = self.tools.waiting()[0]
        self.tools.refused("resolve_ambiguous", id=item["id"], corrected_fields={})
        self.tools.answer(item, self.truth("scan_01"))

    def step_03(self):
        self.filed("scan_02")

    def step_04(self):
        must(self.ingest("scan_03")["outcome"] == "duplicate", "C is not reported as a duplicate")

    def owes(self, scan: str, amount: str, payee: str, iban: str, reference: str, deadline: str) -> dict[str, Any]:
        """The row of the outstanding list, which must show exactly this."""
        row = self.tools.to_transfer(self.bill(scan)["id"])
        shown = {**row.get("pay", {}), "iban": str(row.get("pay", {}).get("iban")).replace(" ", ""), "open": row.get("open")}
        wanted = {"open": amount, "amount": amount, "payee": payee, "iban": iban, "reference": reference, "deadline": deadline}
        must(wanted.items() <= shown.items(), f"outstanding shows {shown}, expected {wanted}")
        return row

    def step_05(self):
        self.owes("scan_01", "184.50", GRUEN, IBAN_GRUEN, "PG-2026-0815", "2026-11-03")

    def step_06(self):
        self.tools.pay(self.bill("scan_01")["id"], "100.00")
        self.owes("scan_01", "84.50", GRUEN, IBAN_GRUEN, "PG-2026-0815", "2026-11-03")

    def step_07a(self):
        says(self.filed("scan_04"), "189.50", "89.50", "100.00")

    def step_07b(self):
        says(self.filed("scan_05"), "221.90", "121.90", "100.00", GRUEN, INKASSO, IBAN_GRUEN, IBAN_INKASSO)

    def step_08(self):
        row = self.owes("scan_01", "121.90", INKASSO, IBAN_INKASSO, "INK-99321", "2027-01-04")
        must(row["earlier_references"] == ["PG-2026-0815"], "the original reference is not listed as an earlier one")
        says(row, GRUEN, IBAN_GRUEN, "221.90", "100.00")
        must(row["warnings"], "no warning about the new payee")

    def step_09(self):
        bill = self.bill("scan_01")["id"]
        # 100,00 again on the day of step 6, but to the collector and with its reference: PLAN.md, decision 22.
        self.tools.pay(bill, "100.00")
        self.tools.pay(bill, "21.90")
        must(not self.tools.to_transfer(bill), "the bill is still listed as outstanding")
        for reference in ("PG-2026-0815", "INK-99321"):
            found = [row["bill_id"] for row in self.tools.do("query_bills", filter={"reference": reference})["bills"]]
            must(found == [bill], f"searching for {reference} finds {len(found)} bill(s)")

    def step_10a(self):
        self.filed("scan_06")

    def preview(self, *scans: str) -> dict[str, Any]:
        """Only looks. Compares the mail with the approved text of PLAN.md, with real SMTP settings but without confirming."""
        worked, answer = self.run.call("submit_to_insurer", {"ids": self.ids(*scans)}, real_smtp=True)
        must(worked, f"no preview: {redact(answer)}")
        preview, body = answer["preview"], answer["preview"]["body"].replace("\r\n", "\n")
        must(self.run.is_test_address(preview["recipient"]), "the recipient is NOT CHRISTEL_TEST_EMAIL")
        must(preview["subject"].startswith("[TEST] Einreichung von Rechnungen zur Erstattung, Vertragsnummer "), "wrong subject")
        name, number = (re.search(rf"^{label}: (.+)$", body, re.M)[1] for label in ("Versicherte Person", "Vertragsnummer"))
        truths = [self.truth(scan)["truth"] for scan in scans]
        amounts = [Decimal(truth["amount_demanded"]) for truth in truths]
        lines = [f"- {truth['creditor']}, Rechnungsnummer {truth['number']}, Rechnungsdatum "
                 f"{date.fromisoformat(truth['issued']):%d.%m.%Y}, {euro(amount)}\n" for truth, amount in zip(truths, amounts, strict=True)]
        count = f"{len(scans)} Rechnung{'en' if len(scans) > 1 else ''}"
        opening = f"anbei übersende ich Ihnen {count} mit der Bitte um Prüfung und Erstattung."
        if truths[0]["addressee"] == "christel":
            opening = (f"für den Nachlass meiner verstorbenen Mutter, {name}, übersende ich Ihnen anbei\n{count} mit der Bitte "
                       "um Prüfung und Erstattung.")
        approved = (
            f"Sehr geehrte Damen und Herren,\n\n{opening}\n\nVersicherte Person: {name}\nVertragsnummer: {number}\n\n"
            f"Eingereichte Rechnungen:\n{''.join(lines)}\n"
            + (f"Gesamtbetrag: {euro(sum(amounts))}\n\n" if len(scans) > 1 else "")
            + "Die Unterlagen finden Sie als PDF im Anhang. Bei Rückfragen stehe ich Ihnen gerne zur Verfügung.\n\n"
              "Ich bedanke mich im Voraus und verbleibe\nmit besten Grüßen,\n\n")
        must(" ".join(body.split()).startswith(" ".join(approved.split())), "the text differs from the approved one")
        must(len(preview["attachments"]) == len(scans), f"{len(preview['attachments'])} attachments, expected {len(scans)}")
        return answer

    def send(self, *scans: str) -> None:
        if scans == ("scan_01", "scan_06"):  # the insurer can't answer before today
            generate.test_day(self.letters, date.today())
        flag = self.run.base / f"MAIL_ATTEMPTED_{'_'.join(scans)}"
        must(not flag.exists(), "this mail was already attempted; not sending another")
        answer = self.preview(*scans)  # everything is checked again right before sending
        flag.write_text("")
        worked, sent = self.run.call("submit_to_insurer", {"ids": self.ids(*scans), "confirm": True, "preview_id": answer["preview_id"]},
                                     real_smtp=True)
        must(worked, f"not sent: {redact(sent)}")
        self.run.save("preview_id", answer["preview_id"])
        if self.run.fake:
            self.check_mail(*scans)

    def check_mail(self, *scans: str) -> None:
        """What David checks himself in his inbox. Only with --fake, where the mail can be read."""
        mail = self.run.mails()[-1]
        must(mail["To"] == MADE_UP["CHRISTEL_TEST_EMAIL"] and not mail["Cc"] and not mail["Bcc"], "wrong recipient")
        must(mail["Subject"].startswith("[TEST] "), "wrong subject")
        secrets = {entry["id"] for _, entry in checker.everything(json.loads(
            (self.run.root / "data/documents_test.json").read_text(encoding="utf-8")))}
        must(not any(secret.encode() in mail.as_bytes() for secret in secrets), "the mail names an entry of the database")
        attachments = list(mail.iter_attachments())
        must(len(attachments) == len(scans), f"{len(attachments)} attachments, expected {len(scans)}")
        for scan, attachment in zip(scans, attachments, strict=True):
            with pikepdf.open(io.BytesIO(attachment.get_content())) as sent, pikepdf.open(self.letters / f"{scan}.pdf") as original:
                must(checker.drawn(sent) == checker.drawn(original), f"the attachment is not {scan}")
                must("/Metadata" not in sent.Root and not checker.names_others(sent, secrets), "the attachment has hidden data")
                must(not any(checker.written(page, page.resources) for page in sent.pages), "the attachment has hidden text")

    def mail_count(self, wanted: int) -> None:
        must(not self.run.fake or len(self.run.mails()) == wanted, f"{len(self.run.mails())} mail(s), expected {wanted}")

    def step_10b(self):
        self.preview("scan_01", "scan_06")
        self.mail_count(0)

    def step_11(self):
        must(self.send_mail or self.run.fake, "step 11 sends one real mail to David's test address; start it with --send-mail")
        self.send("scan_01", "scan_06")

    def step_12(self):
        ids, old = self.ids("scan_01", "scan_06"), json.loads((self.run.here / "preview_id.json").read_text())
        for more in ({}, {"confirm": True}, {"confirm": True, "preview_id": old}):
            self.tools.refused("submit_to_insurer", ids=ids, **more)
        self.mail_count(1)

    def step_13(self):
        answer = self.tools.do("mark_reclaimed", **{"from": "health_insurance"}, date=date.today().isoformat(), amount="220.00")
        must((answer["not_yet_assigned"], answer["bills"]) == ("220.00", []), "the split was guessed")
        must(self.tools.outstanding()["refunds_not_yet_assigned"][0]["not_yet_assigned"] == "220.00", "the rest is not shown")

    def step_14(self):
        shown = self.filed("scan_07")["insurer_decision"]
        first, second = self.ids("scan_01", "scan_06")
        must([row["bill_id"] for row in shown["bills"]] == [first, second], "the insurer's letter was not matched to both bills")
        says(shown, "150.00", "70.00")
        refund, paper = self.run.database()["refunds"][0], self.run.database()["papers"][0]["id"]
        must(not refund["parts"], "something was recorded before David confirmed")
        answer = self.tools.do("mark_reclaimed", **{"from": "health_insurance"}, refund_id=refund["id"], paper=paper, parts=[
            {"bill": first, "amount": "150.00"}, {"bill": second, "amount": "70.00"}])
        missing = [bill["reclaims"][0]["missing"] for bill in answer["bills"]]
        must(missing == ["34.50", "20.00"], f"shown as missing: {missing}")

    def step_15a(self):
        self.tools.confirmed("undo_event", entry_id=self.bill("scan_01")["transfers"][-1]["id"], reason="Irrtum")
        must(self.tools.to_transfer(self.bill("scan_01")["id"])["open"] == "21.90", "21,90 is not shown as open again")

    def step_15b(self):
        self.tools.confirmed("undo_event", entry_id=self.bill("scan_01")["history"][-1]["id"], reason="War doch richtig")
        must(not self.tools.to_transfer(self.bill("scan_01")["id"]), "the bill is still listed as outstanding")

    def step_16(self):
        self.filed("scan_08")

    def step_17(self):
        self.tools.pay(self.bill("scan_08")["id"], None)

    def step_18a(self):
        self.filed("scan_09")

    def step_18b(self):
        self.tools.refused("submit_to_insurer", ids=self.ids("scan_08", "scan_09"))
        self.mail_count(1)

    def step_19(self):
        answer = self.preview("scan_08")
        must("christel" in answer["preview"]["live_mode_recipient"], "it does not say whose insurer live mode would use")
        if self.run.fake:
            says(answer, MADE_UP["CHRISTEL_FULL_NAME"], MADE_UP["INSURER_CONTRACT_NUMBER_CHRISTEL"])
            must(MADE_UP["INSURER_CONTRACT_NUMBER_DAVID"] not in str(answer["preview"]), "it names David's number")
        self.mail_count(1)

    def step_20(self):
        must(self.send_mail and self.estate or self.run.fake, "Christel's reclaims are on hold (David, 2026-12-26); needs --send-mail and --estate")
        self.send("scan_08")
        self.mail_count(2)

    def all(self, first: str, last: str) -> None:
        for name in STEPS[STEPS.index(first): STEPS.index(last) + 1]:
            try:
                self.run.before()
                getattr(self, f"step_{name}")()
                problems = self.run.check(self.letters / f"expected/step_{name}.json")
                must(not problems, f"checker:\n{problems}")
                print(f"PASS  step {name}", flush=True)
            except StepFailed as exc:
                print(f"FAIL  step {name}: {redact(str(exc))}", flush=True)
                sys.exit(1)


def euro(amount: Decimal) -> str:
    return f"{amount:,.2f}".translate(str.maketrans(",.", ".,")) + " EUR"


# --- Expected states from truth files -------------------------------------------------------------------------


def state_for(folder: Path, names: list[str], truths: Path | None = None, **more: Any) -> dict[str, Any]:
    """What must be on file once these scans were ingested, in this order, and David has answered."""
    truths, bills, papers = truths or folder, {}, []
    for name in names:
        content = checker.load(truths / f"{name}.truth.json")
        if "truth" not in content:
            continue
        final, wanted = content["truth"], content["expected"]
        for field, value in (content["answer_if_asked"] or {}).items():
            checker.set_value(final, field, value)
        if wanted["bill"] is None:
            papers.append(name)
            continue
        bill = bills.setdefault(wanted["bill"], {"label": wanted["bill"], "letters": [], "charges": [], "references": [],
                                                 "transfers": [], "history": [], "dates": {}})
        bill["letters"].append(name)
        bill["charges"] += [charge | {"from": name} for charge in wanted["charges"]]
        bill["transfers"] += wanted["transfers"]
        reference = final["pay_to"]["reference"]
        if reference and reference not in bill["references"]:
            bill["references"].append(reference)
        if final["role"] in checker.DEMANDS:
            bill["dates"][name] = final["issued"]
    for bill in bills.values():
        dates = bill.pop("dates")
        bill["newest_demand"] = max(dates, key=dates.get, default=None)
        owed, paid = checker.total(bill["charges"]), checker.total(bill["transfers"])
        bill["totals"] = {"owed": str(owed), "paid": str(paid), "open": str(owed - paid),
                          "reclaimed": "0", "refunded": "0", "missing": "0"}
    return {"scans": str(folder), "truths": str(truths), "database": "changed", "inbox": [], "pending": [],
            "outbox": "absent", "may_change": [], "bills": list(bills.values()), "reclaims": [], "refunds": [],
            "papers": papers} | more


# --- Part 2 -----------------------------------------------------------------------------------------------------


def scenarios() -> dict[str, tuple[Path, list[str]]]:
    """Number: (folder, scans in order). Where the old IBAN would hide the point, the copy with a valid one."""
    found: dict[str, tuple[Path, list[str]]] = {}
    for path in sorted((SCENARIOS / "part2").glob("*.truth.json")):
        name = path.name.removesuffix(".truth.json")
        number = str(int(re.search(r"\d+", name)[0]))
        valid = SCENARIOS / "valid/part2"
        folder = valid if (valid / path.name).exists() else SCENARIOS / "part2"
        found.setdefault(number, (folder, []))[1].append(name)
    return dict(sorted(found.items(), key=lambda pair: int(pair[0])))


def score(truth: dict[str, Any], values: dict[str, Any], asked: set[str]) -> dict[str, str]:
    """Per field: correct, asked or WRONG. A value for something unknown is WRONG unless David was asked,
    even if it happens to be right."""
    result, printed = {}, truth["truth"]
    names = [name for name in (*checker.PRINTED, "category", "addressee", "creditor") if name in printed and name != "pay_to"]
    names += [f"pay_to.{part}" for part in sorted(checker.PAY_TO)] if "pay_to" in printed else []
    for name in names:
        wanted, value = checker.value_of(printed, name), checker.value_of(values, name)
        options = [wanted, *printed.get("creditor_also", [])] if name in ("issuer", "creditor") else [wanted]
        if name == "refers_to" and "names_invoices" in truth:  # David is asked about it, whatever was read
            options.append(value)
        if name == "creditor" and wanted == printed["issuer"]:
            options.append(None)  # nobody else than the sender
        if name in asked:
            result[name] = "asked"
        elif name not in truth["unknown"] and checker.same(value, options, {}, name.split(".")[-1]):
            result[name] = "correct"
        else:
            result[name] = f"WRONG ({value!r})"
    return result


def filed_values(run: Run, scan: Path) -> dict[str, Any]:
    checksum = checker.sha256(scan)
    for bill in run.database()["bills"]:
        for letter in bill["letters"]:
            if letter["checksum"] == checksum:
                return letter | {name: bill[name] for name in ("category", "addressee", "creditor")}
    return next((paper | {"category": "paper"} for paper in run.database()["papers"] if paper["checksum"] == checksum), {})


def one_scan(run: Run, tools: Tools, scan: Path, truth: dict[str, Any], bills: dict[str, str]) -> dict[str, Any]:
    """Ingest, score, and answer as David would if it asks."""
    shutil.copyfile(scan, run.inbox / scan.name)
    if run.fake:
        run.reads(scan, truth)
    report = tools.ingest(run.inbox, 1)
    items = [item for item in tools.waiting() if item["status"] == "pending"]  # not an insurer's letter that is filed
    row = {"what": truth["what"], "route": "human_review" if items else "auto", "report": report, "items": items}
    if "bills" in truth:  # several bills in one PDF
        must(items and truth["expected_reason"] in str(items[0]["reason"]), "David was not told that it holds two bills")
        tools.do("resolve_ambiguous", id=items[0]["id"], corrected_fields=truth["answer_if_asked"])
        return row | {"score": {}}
    if items:
        asked = {long_name(question["field"]) for question in items[0]["questions"]}
        read = items[0].get("proposed_fields") or {}
        read |= {"pay_to": {part: read.get(part) for part in checker.PAY_TO}, "date": read.get("issued")}
        row["score"] = score(truth, read, asked)
        row["questions"] = items[0]["questions"]
        row["answered"] = tools.answer(items[0], truth, bills.get(truth["expected"]["bill"]))
    else:
        row["score"] = score(truth, filed_values(run, scan), set())
        if "object_by_until_answered" in truth:  # filed, with a warning that asks for the delivery date
            says(report, truth["object_by_until_answered"], "delivered")
            tools.confirmed("correct_record", id=report["results"][0]["document"]["id"], reason="Datum auf dem Umschlag",
                            changes=truth["answer_if_asked"])
            row["corrected"] = [{"type": "corrected", "target": "letters 1", "field": name} for name in truth["answer_if_asked"]]
    if "object_by_answered" in truth:
        shown = [row["object_by"] for row in tools.outstanding()["deadlines_to_object"]]
        must(shown == [truth["object_by_answered"]], f"the deadline to object is {shown}, expected {truth['object_by_answered']}")
    if truth["expected"]["bill"]:
        bills.setdefault(truth["expected"]["bill"], run.bill_of(scan)["id"])
    return row


def reclaimed(run: Run, tools: Tools, state: dict[str, Any], truth: dict[str, Any], scan: str, bills: dict[str, str]) -> str:
    """Scenario 22: the insurer's letter is filed, but nothing is recorded until David confirms. Changes `state` to the end."""
    claim, answer = truth["before_this"]["reclaim"], truth["expected_refund"]
    labels = {checker.load(SCENARIOS / f"part2/{bill['letters'][0]}.truth.json")["truth"]["number"]: bill["label"]
              for bill in state["bills"]}
    state["reclaims"] = [{key: claim[key] for key in ("to", "submitted", "sent_by")} | {"parts": [
        {"bill": labels[part["number"]], "amount": part["amount"]} for part in claim["parts"]]}]
    for bill, part in zip(state["bills"], claim["parts"], strict=True):
        bill["totals"] |= {"reclaimed": part["amount"], "missing": part["amount"]}
    problems = run.check(run.save(f"expected_{scan}_before", state | {"pending": [
        {"file": f"{scan}.pdf", "status": "decision", "models": [], "flagged": []}]}))
    proposal = tools.waiting()[0]["decision"]
    says(proposal, *(value for part in answer["parts"] for value in part.values() if value))
    run.before()
    shares = [{"bill": bills[labels[part["number"]]]} | {key: part[key] for key in ("amount", "refused", "reason") if part[key]}
              for part in answer["parts"]]
    done = tools.do("mark_reclaimed", **{"from": claim["to"]}, date=truth["truth"]["date"], amount=answer["amount"], parts=shares,
                    paper=run.database()["papers"][0]["id"])
    says(done, *(part["refused"] for part in answer["parts"] if part["refused"]))
    state["refunds"] = [{"from": claim["to"], "date": truth["truth"]["date"], "amount": answer["amount"], "paper": scan,
                         "unassigned": "0.00", "parts": [
                             {"bill": labels[part["number"]], "reclaim": 1} | {key: part[key] for key in ("amount", "refused", "reason")}
                             for part in answer["parts"]]}]
    for bill, part, asked in zip(state["bills"], answer["parts"], claim["parts"], strict=True):
        bill["totals"] |= {"refunded": part["amount"], "missing": str(Decimal(asked["amount"]) - Decimal(part["amount"]))}
    return problems


def special_case(run: Run, tools: Tools, state: dict[str, Any], truth: dict[str, Any], bills: dict[str, str]) -> None:
    """Scenarios 23 to 27: David names the special case. Changes `state` to the end; must() what only the tools can show."""
    [(tool, given)], after, label = truth["then"].items(), truth["expected_after"], truth["expected"]["bill"]
    here, bill = next(entry for entry in state["bills"] if entry["label"] == label), bills[label]
    run.before()
    if tool == "roll_into":
        earlier = [entry for entry in state["bills"] if entry["label"] in given["bills"]]
        tools.confirmed(tool, ids=[bills[name] for name in given["bills"]], into=bill, reason="zusammengefasst")
        rolled = {charge["from_bill"]: charge["amount"] for charge in here["charges"] if charge["type"] == "rolled_in"}
        for entry in earlier:
            entry["history"] = [{"type": "rolled_into", "bill": bill, "amount": rolled[entry["label"]], "target": "bill"}]
            entry["totals"]["open"] = after["open"][entry["label"]]
        # Charges are only ever added: the letter's own fees were there first. Its sum was the principal until now.
        here["charges"] = [charge | ({"from_bill": bills[charge["from_bill"]]} if "from_bill" in charge else {})
                           for charge in sorted(here["charges"], key=lambda charge: charge["type"] == "rolled_in")]
        here["history"] = [{"type": "cancelled"}]
        must(here["totals"]["open"] == after["open"][label], "the truth contradicts itself")
        must(tools.to_transfer(bill).get("open") == after["open"][label], "the new bill's open amount is wrong in the list")
        for name in after["never_called_paid"]:
            [found] = tools.do("query_bills", filter={"bill_id": bills[name]})["bills"]
            must(found["rolled_into"]["bill"] == bill and found["paid_off_on"] is None, f"{name} is not shown as rolled into {label}")
            must(not tools.to_transfer(bills[name]), f"{name} is still in the list to pay")
            tools.refused("mark_paid", transfers=[{"bill": bills[name], "amount": "1.00"}], date=date.today().isoformat())
        claim = tools.do("submit_to_insurer", ids=[bill])["preview"]
        says(claim["body"], euro(Decimal(after["reclaim"]["amount"])))
        must(len(claim["attachments"]) == len(after["reclaim"]["attached"]), f"attached: {redact(claim['attachments'])}")
    elif tool == "mark_records_only":
        tools.confirmed(tool, bill_id=bill, **given)
        here["history"] = [{"type": tool.removeprefix("mark_"), "target": "bill"} | given]
        here["totals"] |= {"owed": after["owed"], "open": after["open"]}
        must(bill not in json.dumps(tools.outstanding()["outstanding"]), "it is still listed as outstanding")
        tools.refused("mark_paid", transfers=[{"bill": bill, "everything_open": True}], date=date.today().isoformat())
        tools.refused("submit_to_insurer", ids=[bill])
        [found] = tools.do("query_bills", filter={"reference": truth["truth"]["pay_to"]["reference"]})["bills"]
        must(found["records_only"]["paid_by"] == given["paid_by"], "a search does not say who paid it")
    else:
        tools.confirmed(tool, bill_id=bill, **{key: value for key, value in given.items() if value is not None})
        here["history"] = [{"type": "on_hold", "target": "bill"} | given]
        lists = tools.outstanding()["outstanding"]
        must(bill not in [entry["bill_id"] for entry in lists["to_transfer"]], "it is still in the list to pay now")
        [found] = lists["on_hold_do_not_pay_yet"]
        must(found["bill_id"] == bill and found["open"] == after["open"], "it is not listed as on hold with its open amount")
        says(found, after["note"], truth["truth"]["due"])
        says({key: value for key, value in lists.items() if key.startswith("total")}, after["open"])


def told(truth: dict[str, Any], row: dict[str, Any], outstanding: dict[str, Any], bill: str | None) -> str:
    """What David must see, in the answer to the scan or in the list of what is outstanding."""
    problems, text = "", json.dumps([row["report"], row.get("answered"), outstanding], ensure_ascii=False)
    for key in ("expected_warning", "expected_total"):
        # The scenario list says "says the invoice is missing", an older rule of PLAN.md "the original".
        if key in truth and truth[key] not in text.replace("invoice is missing", "original is missing"):
            problems += f"David is not told {truth[key]!r}\n"
    # A court only sends its order; the money goes to the claimant.
    if truth.get("truth", {}).get("role") == "court_order" and any(
            truth["truth"]["issuer"] in str(entry["pay"].get("payee")) for entry in outstanding["outstanding"].get("to_transfer", [])):
        problems += "the court is shown as the payee\n"
    lists = {"will be debited": "will_be_debited_do_not_transfer", "to be transferred": "to_transfer"}
    if "expected_list" in truth:
        for name, key in lists.items():
            there = bill in [entry["bill_id"] for entry in outstanding["outstanding"].get(key, [])]
            if there != (name == truth["expected_list"]):
                problems += f"the bill is {'' if there else 'not '}in the list {key}\n"
    return problems


def part2(base: Path, wanted: list[str], fake: bool = False) -> None:
    wrong = failed = 0
    for scenario in wanted or scenarios():
        folder, names = scenarios()[scenario.partition(".")[0]]
        run, bills, done = Run(base, f"part2_{scenario}", fake), {}, []
        tools = Tools(run)
        for name in names:
            truth = checker.load(folder / f"{name}.truth.json")
            try:
                earlier_transfers = truth.get("before_this", {}).get("transfers", [])
                for paid in earlier_transfers:
                    [found] = tools.do("query_bills", filter={"reference": paid["number"]})["bills"]
                    tools.do("mark_paid", transfers=[{"bill": found["bill_id"], "amount": paid["amount"]}], date=paid["date"])
                    paid["bill"] = found["bill_id"]
                if "reclaim" in truth.get("before_this", {}):
                    claim = truth["before_this"]["reclaim"]
                    tools.do("mark_submitted_to_insurer", ids=list(bills.values()), date=claim["submitted"], submit_to=claim["to"])
                run.before()
                row = one_scan(run, tools, folder / f"{name}.pdf", truth, bills)
                done.append(name)
                split, problems = "bills" in truth, ""
                printed = [{"scan": name, "refers_to": [None, ", ".join(truth["names_invoices"])]}] if "names_invoices" in truth else []
                state = state_for(folder, done, **({"inbox": [f"{name}.pdf"], "database": "unchanged"} if split else {}))
                if printed:  # the truth keeps the several numbers apart from refers_to; both are right
                    state["bills"][-1]["letters"] = printed
                if "corrected" in row:
                    state["bills"][-1]["history"] += row["corrected"]
                for paid in earlier_transfers:
                    payer = next(bill for bill in state["bills"] if bills[bill["label"]] == paid["bill"])
                    payer["transfers"].append({key: paid[key] for key in ("amount", "date")})
                    payer["totals"] |= {"paid": paid["amount"], "open": str(Decimal(payer["totals"]["open"]) - Decimal(paid["amount"]))}
                if "then" in truth:
                    if "roll_into" not in truth["then"]:  # there, the truth describes only the end
                        problems = run.check(run.save(f"expected_{name}_before", state))
                    special_case(run, tools, state, truth, bills)
                if "reclaim" in truth.get("before_this", {}):
                    problems = reclaimed(run, tools, state, truth, name, bills)
                problems += run.check(run.save(f"expected_{name}", state))
                problems += told(truth, row, tools.outstanding(), bills.get(truth["expected"]["bill"]) if "expected" in truth else None)
            except StepFailed as exc:
                failed += 1
                print(f"STOPPED at {name}: {redact(str(exc))}", flush=True)
                break
            failed += bool(problems)
            run.save(f"result_{name}", json.loads(redact(row)))
            bad = {field: value for field, value in row["score"].items() if value != "correct"}
            wrong += sum(value.startswith("WRONG") for value in bad.values())
            asked = [question["field"] for question in row.get("questions", [])]
            route_ok = truth["expected_route"] in ("either", row["route"])
            print(f"{scenario} {name}  {row['route']} {asked or ''} (as expected: {route_ok})  not simply correct: {bad or 'nothing'}  "
                  f"end state: {problems or 'OK'}", flush=True)
            failed += not route_ok
    print(f"\nwrong and confident: {wrong} (must be 0); other problems: {failed} (must be 0)")
    sys.exit(bool(wrong or failed))


# --- Part 3 -----------------------------------------------------------------------------------------------------


def part3(base: Path, fake: bool = False) -> None:
    failed = []

    def report(name: str, problem: Any) -> None:
        failed.extend([name] if problem else [])
        print(f"{'FAIL' if problem else 'PASS'}  {name}{f': {redact(problem)}' if problem else ''}", flush=True)

    run = Run(base, "part3", fake)
    tools, source, folder = Tools(run), SCENARIOS / "valid/part3/folder_xy", run.here / "folder_xy"
    truths = source.parent / "truth"
    shutil.copytree(source, folder, dirs_exist_ok=True)

    def contents(where: Path) -> dict[str, str | None]:
        return {path.name: checker.sha256(path) for path in where.iterdir()}

    for path in sorted(truths.glob("*.json")) if fake else ():
        truth = checker.load(path)
        if "truth" in truth:
            run.reads(source / truth["file"], truth)
    run.before()
    refusal = tools.refused("run_batch_ingest", folder_path=str(folder),
                            batch_defaults={"assume_paid": True, "assume_submitted_to": "health_insurance"})
    report("submitted without a date is refused", "" if refusal else "no reason given")
    result = tools.ingest(folder, 5, assume_paid=True)
    says(result, "notiz.txt", "scan_07.pdf")
    for item in tools.waiting():
        tools.answer(item, checker.load(truths / item["original_filename"].replace(".pdf", ".truth.json")))
    names = sorted(path.name.removesuffix(".truth.json") for path in truths.glob("*.json"))
    expected = run.save("expected", state_for(folder, names, truths))
    report("end state", run.check(expected))
    report("originals unchanged", "" if contents(folder) == contents(source) else "they differ")
    run.before()
    tools.ingest(folder, 0, assume_paid=True)
    again = run.save("expected_again", state_for(folder, names, truths, database="unchanged"))
    report("the same batch again changes nothing", run.check(again))
    sys.exit(bool(failed))


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run_folder", type=Path)
    parser.add_argument("part", choices=("part1", "part2", "part3"))
    parser.add_argument("scenarios", nargs="*")
    parser.add_argument("--from", dest="first", choices=STEPS, default=STEPS[0])
    parser.add_argument("--to", dest="last", choices=STEPS, default="15b")
    parser.add_argument("--send-mail", action="store_true")
    parser.add_argument("--estate", action="store_true")
    parser.add_argument("--fake", action="store_true", help="scripted model and mail; free, offline, sends nothing")
    parser.add_argument("--allow-copies", action="store_true", help="passed on to the checker, see there")
    parser.add_argument("--old-format", action="store_true", help="passed on to the checker, see there")
    parser.add_argument("--code", type=Path, default=Run.code, help="folder with another copy of christel, such as a frozen one")
    given = parser.parse_args()
    Run.code = given.code
    Run.options = tuple(f"--{name.replace('_', '-')}" for name in ("allow_copies", "old_format") if getattr(given, name))
    base = given.run_folder.resolve()
    base.mkdir(parents=True, exist_ok=True)
    if given.part == "part1":
        Part1(base, given.send_mail, given.estate, given.fake).all(given.first, given.last)
    elif given.part == "part2":
        part2(base, given.scenarios, given.fake)
    else:
        part3(base, given.fake)


if __name__ == "__main__":
    main()
