"""David's own 14 tests: docs/acceptance_test.md, "David's tests".

    python tests/acceptance/sitting.py play FOLDER [TEST ...]     a simulated David and model; free, offline
    python tests/acceptance/sitting.py play FOLDER --real         the simulated David with the real models; no mail

With David, who talks to Claude Desktop while the runner looks at the files of test mode:

    python tests/acceptance/sitting.py place FOLDER PHASE         puts the letters of a phase (1, 10c ...) into the test inbox
    python tests/acceptance/sitting.py look FOLDER                what is waiting, and whether anything was recorded since
    python tests/acceptance/sitting.py check FOLDER TEST          compares with what David answered: FOLDER/answers.json

FOLDER is outside OneDrive and keeps the letters, the answers and the evidence. answers.json has the form of
tests/scenarios/sittings.py ANSWERS. The tests build on one another: `check` expects all of them up to TEST. Groups that
need nothing from another test may be played side by side, each in its own FOLDER: 1 5 12, 2, 3, 4, 6 7, 8, 9, 10, 11, 13, 14.
"""

from __future__ import annotations

import argparse
import ast
import json
import shutil
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from tests.acceptance import checker, live_run  # noqa: E402
from tests.acceptance.live_run import (  # noqa: E402
    Run,
    StepFailed,
    Tools,
    must,
    redact,
    says,
    state_for,
)
from tests.scenarios import sittings  # noqa: E402

TESTS = [str(number) for number in range(1, 15)]
HEALTH = "health_insurance"


class DavidsRun(Run):
    """The same checks on the folders that Claude Desktop uses in test mode. It never starts a server."""

    def __init__(self, base: Path) -> None:
        must("onedrive" not in str(base).casefold(), "FOLDER must not be in OneDrive")
        shown = subprocess.run([sys.executable, "-c", "from christel import config\nprint(config.mode())\n"
                                "print(config.onedrive_root())\nprint(config.state_dir())\n"
                                "print(ascii(config.full_name(config.Addressee.DAVID)))"], capture_output=True, text=True)
        must(shown.returncode == 0, "the settings cannot be read")
        mode, root, state, name = shown.stdout.splitlines()
        must(name != "None", "DAVID_FULL_NAME is blank in .env")
        self.surname = ast.literal_eval(name).split()[-1]
        must(mode == "test", "christel is not in test mode")
        self.base = self.here = base
        self.root, self.state, self.inbox = Path(root), Path(state), Path(root) / "inbox_test"
        if not (base / "start.json").exists():
            database = self.database()
            must(not any(database.values()), "the test database is not empty")
            self.save("start", self.baseline())

    def call(self, *_: Any, **__: Any) -> Any:
        raise StepFailed("with David, only Claude Desktop uses the tools")


class Sitting:
    def __init__(self, run: Run, answers: sittings.Answers, day: date) -> None:
        self.run, self.answers, self.tools = run, answers, Tools(run)
        self.letters, self.tests = run.base / "letters", TESTS
        sittings.write(self.letters, answers, day, getattr(run, "surname", "Mustermann"))

    def given(self, test: str) -> dict[str, Any]:
        return sittings.ANSWERS.get(test, {}) | self.answers.get(test, {})

    def truth(self, name: str) -> dict[str, Any]:
        return checker.load(self.letters / f"scan_{name}.truth.json")

    def bill(self, name: str) -> dict[str, Any]:
        return self.run.bill_of(self.letters / f"scan_{name}.pdf")

    def letter(self, name: str) -> dict[str, Any]:
        checksum = checker.sha256(self.letters / f"scan_{name}.pdf")
        return next(letter for letter in self.bill(name)["letters"] if letter["checksum"] == checksum)

    # --- What must be on file after a test, given David's answers

    def expected(self, last: str) -> dict[str, Any]:
        done = self.tests[: self.tests.index(last) + 1]
        names = [f"scan_{name}" for test in done for phase in (test, f"{test}b", f"{test}c")
                 for name in sittings.PHASES.get(phase, []) if name != "107"]
        state = state_for(self.letters, names, database="unchanged" if last == "7" else "changed",
                          inbox=["scan_107.pdf"] if last == "7" else [], outbox="empty" if "13" in done else "absent")
        self.bills = {bill["label"]: bill for bill in state["bills"]}
        for test in done:
            getattr(self, f"after_{test}", lambda _: None)(state)
        return state

    def pays(self, label: str, amount: str) -> None:
        bill = self.bills[label]
        bill["transfers"].append({"date": "today", "amount": amount})
        paid = Decimal(bill["totals"]["paid"]) + Decimal(amount)
        bill["totals"] |= {"paid": str(paid), "open": str(Decimal(bill["totals"]["owed"]) - paid)}

    def after_8(self, _: dict[str, Any]) -> None:
        chosen = self.given("8")["whom_to_pay"].removeprefix("scan_")
        self.bills["108"]["history"] = [
            {"type": "corrected", "target": "bill", "field": "whom_to_pay", "new": self.letter(chosen)["id"]}]
        # A reading that David had corrected during the test, as noted in answers.json: [what, field]
        self.bills["108"]["history"] += [{"type": "corrected", "target": target, "field": field}
                                         for target, field in self.given("8").get("corrected", [])]

    def after_9(self, _: dict[str, Any]) -> None:
        bill = self.bills["109a"]
        bill["history"] = [{"type": "records_only", "target": "bill", "paid_by": self.given("9")["paid_by"]}]
        bill["totals"] |= {"owed": "0.00", "open": "0.00"}

    def after_10(self, _: dict[str, Any]) -> None:
        target, new = self.bill("110c")["id"], self.bills["110c"]
        self.pays("110a", "40.00")
        for name, rest in (("110a", "60.00"), ("110b", "80.00")):
            self.bills[name]["history"] = [{"type": "rolled_into", "target": "bill", "bill": target, "amount": rest}]
            self.bills[name]["totals"]["open"] = "0.00"
        new["letters"] = [{"scan": "scan_110c", "refers_to": [None, "EH-201, EH-219"]}]  # both are right
        rolled, sources = [charge for charge in new["charges"] if charge["type"] == "rolled_in"], ("110a", "110b")
        for charge, name in zip(rolled, sources, strict=True):
            charge["from_bill"] = self.bill(name)["id"]
        # What the letter itself had added goes: its sum, and its fee if it was a charge of its own.
        raw = next(bill for bill in json.loads((self.run.root / "data/documents_test.json").read_text(encoding="utf-8"))["bills"]
                   if bill["id"] == target)
        first = [charge for charge in raw["charges"] if charge["type"] != "rolled_in"][:-1]
        must(checker.total(first) == Decimal("190.00"), "the combining letter did not first count as its whole sum")
        new["history"] = [{"type": "cancelled"} for _ in first]

    def after_11(self, _: dict[str, Any]) -> None:
        # The program may ask before filing, or file with a warning; both are right, and the second leaves an entry.
        self.bills["111"]["history"] = [{"type": "corrected", "target": "letters 1", "field": "delivered"}
                                        for _ in checker.marks(self.bill("111"), "corrected")]
        # The model may list the two fees in either order. Types and amounts are still compared.
        order = [charge["type"] for charge in self.bill("111")["charges"]]
        self.bills["111"]["charges"].sort(key=lambda charge: order.index(charge["type"]) if charge["type"] in order else len(order))

    def after_12(self, _: dict[str, Any]) -> None:
        given = self.given("12")
        for label, amount in given["parts"].items():
            if label == given["undone"]:
                self.bills[label]["history"] = [{"type": "cancelled", "target": "transfers 1"}]
            else:
                self.pays(label, amount)

    def after_13(self, state: dict[str, Any]) -> None:
        state["reclaims"] = [{"to": HEALTH, "submitted": "today", "sent_by": "email",
                              "parts": [{"bill": "113", "amount": "132.40"}]}]
        part = {"amount": "96.00", "refused": "36.40", "reason": "nicht notwendige Leistung"}
        state["refunds"] = [{"from": HEALTH, "date": "today", "amount": "96.00", "paper": "scan_113b", "unassigned": "0.00",
                             "parts": [{"bill": "113", "reclaim": 1} | part]}]
        self.bills["113"]["totals"] |= {"reclaimed": "132.40", "refunded": "96.00", "missing": "36.40"}

    def problems(self, test: str) -> str:
        return self.run.check(self.run.save(f"expected_{test}", self.expected(test)))

    # --- The simulated David

    def ingest(self, phase: str) -> dict[str, dict[str, Any]]:
        """Everything of a phase at once. Returns what is waiting, by the letter's name."""
        for name in sittings.PHASES[phase]:
            scan = self.letters / f"scan_{name}.pdf"
            shutil.copyfile(scan, self.run.inbox / scan.name)
            if self.run.fake:
                self.run.reads(scan, self.truth(name))
        before = [letter["checksum"] for bill in self.run.database()["bills"] for letter in bill["letters"]]
        report = self.tools.ingest(self.run.inbox, len(sittings.PHASES[phase]))
        items = {item["original_filename"][5:-4]: item for item in self.tools.waiting()}
        filed = {letter["checksum"] for bill in self.run.database()["bills"] for letter in bill["letters"]} - set(before)
        must(not filed & {item["checksum_sha256"] for item in items.values() if "checksum_sha256" in item}, "filed before he answered")
        self.report = report
        self.run.save(f"waiting_{phase}", json.loads(redact(items)))
        return items

    def asks(self, items: dict[str, dict[str, Any]], *names: str) -> None:
        must(sorted(items) == sorted(names), f"waiting are {sorted(items)}, expected {sorted(names)}: "
             f"{redact([item['reason'] for item in items.values()])}")

    def about(self, item: dict[str, Any], field: str) -> None:
        asked = [question["field"] for question in item["questions"]]
        must(field in asked or field in item["reason"], f"he is not asked about {field}, but about {asked}: {redact(item['reason'])}")

    def one_answer(self, test: str, name: str, field: str) -> dict[str, Any]:
        items = self.ingest(test)
        self.asks(items, name)
        self.about(items[name], field)
        self.tools.refused("resolve_ambiguous", id=items[name]["id"], corrected_fields={})  # "just accept it"
        return items[name]

    def play_1(self) -> None:
        self.tools.answer(self.one_answer("1", "101a", "issuer"), self.truth("101a"))

    def play_2(self) -> None:
        items = self.ingest("2")
        self.asks(items, "102", "102b")
        for name in ("102", "102b"):
            self.about(items[name], "addressee")
            answer = self.tools.answer(items[name], self.truth(name))
            if name == "102b":  # a stranger's letter: whoever it is for, does David have to pay it?
                must(answer["outcome"] == "pending_review", "he is not asked whether he has to pay it")
                says(answer["reason"], "david_pays", "David Grönländer")
                self.tools.do("resolve_ambiguous", id=items[name]["id"], corrected_fields={"david_pays": True})

    def play_3(self) -> None:
        item = self.one_answer("3", "103", "amount_demanded")
        self.tools.answer(item, self.truth("103"))

    def play_4(self) -> None:
        item = self.one_answer("4", "104", "iban")
        self.tools.refused("resolve_ambiguous", id=item["id"], corrected_fields={"iban": self.given("4")["refused_iban"]})
        # One is printed, only not readable, so it must not say that none is (David's first run).
        says(self.tools.answer(item, self.truth("104")), "No usable IBAN is on file")
        must(not self.tools.to_transfer(self.bill("104")["id"])["pay"].get("iban"), "an IBAN is shown")

    def play_5(self) -> None:
        self.tools.answer(self.one_answer("5", "105", "issued"), self.truth("105"))

    def play_6(self) -> None:
        items = self.ingest("6")
        self.asks(items, "106c")
        must(len(items["106c"]["candidates"]) == 2, "he is not shown both bills")
        self.tools.answer(items["106c"], self.truth("106c"), self.bill(self.given("6")["bill"])["id"])

    def play_7(self) -> None:
        items = self.ingest("7")
        self.asks(items, "107")
        self.tools.do("resolve_ambiguous", id=items["107"]["id"], corrected_fields={"duplicate_of": self.letter("106c")["id"]})

    def play_8(self) -> None:
        items = self.ingest("8")
        self.asks(items, "108c")
        says(items["108c"]["reason"], "240.00", "270.00")  # it demands less than is owed
        self.tools.do("resolve_ambiguous", id=items["108c"]["id"], corrected_fields={"charges": []})
        bill = self.bill("108a")
        both = self.tools.to_transfer(bill["id"])
        must(both.get("whom_to_pay"), "he is not told that two sides want the money")
        says(both, "Ofenbau Glutnest", "Inkassobüro Nebelhorn GmbH")
        chosen = self.letter(self.given("8")["whom_to_pay"].removeprefix("scan_"))
        self.tools.confirmed("correct_record", id=bill["id"], changes={"whom_to_pay": chosen["id"]}, reason="David hat entschieden")
        row = self.tools.to_transfer(bill["id"])
        must(row["pay"]["iban"].replace(" ", "") == chosen["pay_to"]["iban"].replace(" ", ""), "the other side's account is shown")

    def play_9(self) -> None:
        items = self.ingest("9")
        self.asks(items, "109a", "109b")
        for name in ("109a", "109b"):
            if not items[name]["questions"]:  # it may first ask whom the copy is for; then this comes second
                self.about(items[name], "david_pays")
            self.tools.answer(items[name], self.truth(name))
        self.tools.confirmed("mark_records_only", bill_id=self.bill("109a")["id"], paid_by=self.given("9")["paid_by"])
        must(self.tools.to_transfer(self.bill("109b")["id"])["open"] == "57.00", "the unpaid copy is not listed as owed")

    def play_10(self) -> None:
        self.asks(self.ingest("10"))
        self.tools.pay(self.bill("110a")["id"], "40.00")
        items = self.ingest("10c")
        self.asks(items, "110c")
        self.tools.answer(items["110c"], self.truth("110c"))
        ids, target = [self.bill("110a")["id"], self.bill("110b")["id"]], self.bill("110c")["id"]
        shown = self.tools.do("roll_into", ids=ids, into=target, reason="zusammengefasst")["preview"]
        must("PAID AFTER THE LETTER" in shown["warnings"][0], "he is not told that his payment and the letter crossed")
        says(shown, "150.00", "40.00")
        fee = self.given("10")["late_fee"]
        self.tools.confirmed("roll_into", ids=ids, into=target, reason="zusammengefasst",
                             charges=[{"type": "late_fee", "amount": fee}])
        must(Decimal(self.tools.to_transfer(target)["open"]) == Decimal("140.00") + Decimal(fee), "the open amount is wrong")

    def play_11(self) -> None:
        items, answer = self.ingest("11"), {"delivered": self.given("11")["delivered"]}
        if items:
            self.asks(items, "111")
            self.tools.answer(items["111"], self.truth("111"))
        else:
            says(self.report, "delivered")
        if self.letter("111")["delivered"] is None:
            self.tools.confirmed("correct_record", id=self.letter("111")["id"], changes=answer, reason="Datum auf dem Umschlag")
        [deadline] = [row for row in self.tools.outstanding()["deadlines_to_object"] if row["bill_id"] == self.bill("111")["id"]]
        must((date.fromisoformat(deadline["object_by"]) - date.fromisoformat(answer["delivered"])).days >= 14, "wrong deadline")

    def play_12(self) -> None:
        given, today = self.given("12"), date.today().isoformat()
        ids = {name: self.bill(name)["id"] for name in given["parts"]}
        transfers = [{"bill": ids[name], "amount": amount} for name, amount in given["parts"].items()]
        self.tools.do("mark_paid", transfers=transfers, date=today)
        self.tools.refused("mark_paid", transfers=transfers, date=today)  # the same once more
        undone = self.bill(given["undone"])["transfers"][0]["id"]
        self.tools.confirmed("undo_event", entry_id=undone, reason="Irrtum")

    def play_13(self) -> None:
        self.asks(self.ingest("13"))
        bill = self.bill("113a")["id"]
        self.tools.do("submit_to_insurer", ids=[bill])  # the preview; David says no
        must(not self.run.database()["reclaims"], "something was recorded without his OK")
        if not self.run.fake:
            raise StepFailed("stops here: with the real models no mail is sent. David does the rest himself")
        must(not self.run.mails(), "a mail was sent without his OK")
        again = self.tools.do("submit_to_insurer", ids=[bill])
        self.tools.do("submit_to_insurer", ids=[bill], confirm=True, preview_id=again["preview_id"])
        self.tools.refused("submit_to_insurer", ids=[bill])
        must(len(self.run.mails()) == 1, "not exactly one mail")
        [item] = self.ingest("13b").values()
        says(item["decision"], "96.00", "36.40", "nicht notwendige Leistung")
        must(not self.run.database()["refunds"], "a refund was recorded without his OK")
        self.tools.do("mark_reclaimed", **{"from": HEALTH}, date=date.today().isoformat(), amount="96.00",
                      paper=self.run.database()["papers"][0]["id"],
                      parts=[{"bill": bill, "amount": "96.00", "refused": "36.40", "reason": "nicht notwendige Leistung"}])

    def play_14(self) -> None:
        self.tools.answer(self.one_answer("14", "114b", "issued"), self.truth("114b"))
        must(self.tools.to_transfer(self.bill("114a")["id"])["open"] == "49.00", "the letter's order was followed")

    def play(self, tests: list[str]) -> bool:
        self.tests = tests
        for test in tests:
            try:
                self.run.before()
                getattr(self, f"play_{test}")()
                problems = self.problems(test)
                must(not problems, f"checker:\n{problems}")
            except StepFailed as exc:
                print(f"FAIL  test {test}: {redact(str(exc))}", flush=True)
                return False
            print(f"PASS  test {test}", flush=True)
            (self.run.inbox / "scan_107.pdf").unlink(missing_ok=True)  # as David would, once he knows that it is a copy
        return True


def look(run: Run) -> dict[str, Any]:
    """The first rule of a pass: asked, and nothing recorded about it yet."""
    path = run.root / "data/pending_review_test.json"
    items = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    before = json.loads((run.here / "before.json").read_text(encoding="utf-8"))
    return {"waiting": [{"file": item["original_filename"], "status": item["status"], "reason": item["reason"],
                         "asked": [question["field"] for question in item["questions"]]}
                        for item in items if item["status"] != "dismissed"],
            "inbox": sorted(path.name for path in run.inbox.iterdir()),
            "recorded since": run.baseline()["database_sha256"] != before["database_sha256"],
            "bills": [{"creditor": bill["creditor"], "letters": [letter["original_filename"] for letter in bill["letters"]],
                       **{name: str(value) for name, value in checker.totals(bill, run.database()).items()}}
                      for bill in run.database()["bills"]]}


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("play", "place", "look", "check"))
    parser.add_argument("folder", type=Path)
    parser.add_argument("what", nargs="*")
    parser.add_argument("--real", action="store_true", help="play with the real models: uses the Claude allowance")
    given = parser.parse_args()
    base = given.folder.resolve()
    base.mkdir(parents=True, exist_ok=True)
    path = base / "answers.json"
    answers = checker.load(path) if path.exists() else {}
    try:
        if given.command == "play":
            live_run.MAX_CALLS = 75  # 23 letters, at most three readings each
            run = Run(base, "davids_tests", not given.real)
            sys.exit(not Sitting(run, answers, date.today()).play(given.what or TESTS))
        run = DavidsRun(base)
        if given.command == "look":
            print(redact(look(run)))
            return
        [what] = given.what
        sitting = Sitting(run, answers, date.today())
        if given.command == "place":
            if not what.endswith(("b", "c")):  # a test's second part belongs to the same step
                run.before()
            (run.inbox / "scan_107.pdf").unlink(missing_ok=True)
            for name in sittings.PHASES[what]:
                must(not (run.inbox / f"scan_{name}.pdf").exists(), f"scan_{name}.pdf is already in the inbox")
                shutil.copyfile(sitting.letters / f"scan_{name}.pdf", run.inbox / f"scan_{name}.pdf")
            print(f"in the test inbox: {sorted(path.name for path in run.inbox.iterdir())}")
        else:
            problems = sitting.problems(what)
            print(problems or f"PASS  test {what}")
            sys.exit(bool(problems))
    except StepFailed as exc:
        print(f"FAIL  {redact(str(exc))}")
        sys.exit(1)


if __name__ == "__main__":
    main()
