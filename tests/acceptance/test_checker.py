"""The checker must accept every right state and notice every deliberate mistake."""

import copy
import hashlib
import json
import shutil
import subprocess
import sys
from datetime import date

import pikepdf
import pytest

from tests.acceptance import checker
from tests.acceptance.world import LETTERS, TODAY, World, write_pdf
from tests.scenarios import generate

STEPS = [path.stem.removeprefix("step_") for path in sorted((LETTERS / "expected").glob("step_*.json"))]
LAST = "15b"  # two bills, five letters, a paper, a reclaim, a refund, and an undo that was undone


class Case:
    """A world right after step 15b, with everything the checker needs to judge it."""

    def __init__(self, world: World, start: dict, before: dict) -> None:
        self.world, self.start, self.before = world, start, before
        self.root, self.state, self.db = world.root, world.state, world.db
        self.steps = world.letters / "expected"
        self.expected = checker.load(self.steps / f"step_{LAST}.json")

    def check(self) -> list[str]:
        return checker.check(self.root, self.expected, self.steps, self.state, self.start, self.before)


@pytest.fixture
def tmp_path(tmp_path_factory):
    """Shorter than pytest's own: Windows allows only 260 characters, and the archive's paths are long."""
    return tmp_path_factory.mktemp("t")


@pytest.fixture(scope="module")
def letters(tmp_path_factory):
    folder = tmp_path_factory.mktemp("d")
    generate.test_day(folder, date.fromisoformat(TODAY))
    return folder


@pytest.fixture(scope="module")
def built(tmp_path_factory, letters):
    folder = tmp_path_factory.mktemp("b")
    world = World(folder, letters)
    for step in STEPS[: STEPS.index(LAST)]:
        world.step(step)
    return folder, world


@pytest.fixture
def case(built, tmp_path):
    folder, world = built
    shutil.copytree(folder, tmp_path / "c")
    mine = copy.deepcopy(world)
    mine.root, mine.state = tmp_path / "c/r", tmp_path / "c/s"
    start = before = checker.baseline(mine.root)
    mine.step(LAST)
    return Case(mine, start, before)


def test_every_step_of_the_acceptance_test_can_be_passed(tmp_path, letters):
    world = World(tmp_path, letters)
    start = checker.baseline(world.root)
    assert len(STEPS) == 25
    for step in STEPS:
        before = checker.baseline(world.root)
        world.step(step)
        expected = checker.load(letters / f"expected/step_{step}.json")
        assert checker.check(world.root, expected, letters / "expected", world.state, start, before) == [], step


def test_a_step_is_not_mistaken_for_the_next(tmp_path, letters):
    """If David's request had no effect, the checker says so."""
    world = World(tmp_path, letters)
    start = before = checker.baseline(world.root)
    for number, step in enumerate(STEPS):
        expected = checker.load(letters / f"expected/step_{step}.json")
        previous = checker.load(letters / f"expected/step_{STEPS[number - 1]}.json") if number else expected
        if expected["database"] == "changed" or expected["inbox"] != previous["inbox"]:
            assert checker.check(world.root, expected, letters / "expected", world.state, start, before), step
        world.step(step)
        before = checker.baseline(world.root)


@pytest.mark.parametrize("name", checker.REQUIRED)
def test_nothing_is_skipped_silently(case, name):
    del case.expected[name]
    assert case.check() == [f"the expected state does not say {name!r}, so it could not be checked"]


@pytest.mark.parametrize("name", checker.REQUIRED_IN_BILL)
def test_nothing_about_a_bill_is_skipped_silently(case, name):
    del case.expected["bills"][0][name]
    assert case.check() == [f"the expected state does not say '{name} of a bill', so it could not be checked"]


# --- A right state after corrections ---------------------------------------------------------------


def correct_reference(case):
    """The first reading of D's reference was wrong, and is corrected."""
    world, bill = case.world, case.world.bill("first")
    world.correct(bill, bill["letters"][2], "pay_to.reference", "PG-2026-0815 M")
    bill["references"].append(world.new(reference="PG-2026-0815 M", from_letter=bill["letters"][2]["id"]))
    world.save()
    entry = bill["letters"][2]
    hidden = world.hidden(entry, bill)
    world.pdf("scan_04")
    want = case.expected["bills"][0]
    want["letters"][2] = {"scan": "scan_04", "pay_to.reference": "PG-2026-0815 M"}
    want["references"].append("PG-2026-0815 M")
    want["history"].append({"type": "corrected", "target": "letters 3", "field": "pay_to.reference"})
    case.expected["may_change"] = [checker.place_of(entry, bill)]
    return hidden


def test_a_right_correction_passes(case):
    correct_reference(case)
    assert case.check() == []


def move_to_christel(case):
    """The person was wrong: the whole folder moves, and each PDF names the new person."""
    world, bill = case.world, case.world.bill("second")
    old = case.root / checker.place_of(bill["letters"][0], bill)
    world.correct(bill, bill, "addressee", "christel")
    world.save()
    now = checker.current(bill)
    shutil.rmtree(old.parent)
    target = case.root / checker.place_of(now["letters"][0], now)
    write_pdf(target, LETTERS / "scan_06.pdf", world.hidden(bill["letters"][0], bill), world.text("scan_06"))
    want = case.expected["bills"][1]
    want["letters"] = [{"scan": "scan_06", "addressee": "christel", "path": target.relative_to(case.root).as_posix()}]
    want["history"] = [{"type": "corrected", "target": "bill", "field": "addressee"}]
    case.expected["may_change"] = [old.relative_to(case.root).as_posix()]
    return old, target


def test_a_right_change_of_person_passes(case):
    move_to_christel(case)
    assert case.check() == []


def test_a_waived_rest_a_credit_and_a_replaced_principal_are_calculated(case):
    bill, new = case.world.bill("second"), case.world.new
    letter, first = bill["letters"][0]["id"], bill["charges"][0]["id"]
    case.world.pay("second", "50.00")
    bill["charges"] += [new(type="principal", amount="80.00", from_letter=letter, replaces=first, from_bill=None),
                        new(type="credit", amount="-10.00", from_letter=letter, replaces=None, from_bill=None)]
    bill["history"].append(new(type="rest_waived", amount="1.40", transfer=bill["transfers"][0]["id"],
                               date=TODAY, reason="Skonto"))
    found = checker.totals(checker.current(bill), checker.current_database(case.db))
    assert {name: str(value) for name, value in found.items()} == {
        "owed": "70.00", "paid": "50.00", "open": "18.60", "reclaimed": "90.00", "refunded": "70.00", "missing": "20.00"}


# --- Deliberate mistakes ----------------------------------------------------------------------------


def db(change):
    """Changes the database and saves it."""

    def apply(case):
        change(case.db)
        case.world.save()

    return apply


def bill(change, number=0):
    return db(lambda content: change(content["bills"][number]))


def pdf(name="scan_01", **how):
    return lambda case: case.world.pdf(name, **how)


def hidden(name="scan_01", without=(), **more):
    """Writes other hidden JSON than belongs there. A function gets the case."""

    def apply(case):
        entry, owner = case.world.entry(name)
        content = copy.deepcopy(case.world.hidden(entry, owner))
        for key, value in more.items():
            value = value(case) if callable(value) else value
            inner = content["letter" if owner else "paper"]
            (inner if key in inner and key != "addressee" else content)[key] = value
        for key in without:
            del content["letter"][key]
        case.world.pdf(name, hidden=content)

    return apply


def file(name, content="x"):
    def apply(case):
        path = case.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    return apply


def path_of(case, name="scan_01"):
    return case.root / checker.place_of(*case.world.entry(name))


def renamed(new, name="scan_02", folder=None):
    """Files a letter under a wrong name or in a wrong folder, consistently in database and archive."""

    def apply(case):
        entry, owner = case.world.entry(name)
        old = path_of(case, name)
        parts = entry["filed_path"].split("/")
        entry["filed_path"] = "/".join([*parts[:-1], new or parts[-1]])
        target = case.root / checker.place_of(entry, owner)
        if folder:
            target = target.parent.parent / folder / target.name
            target.parent.mkdir(exist_ok=True)
        old.rename(target)
        case.world.save()

    return apply


def expect(**changes):
    return lambda case: case.expected.update(changes)


def moved_wrongly(leave):
    def apply(case):
        old, target = move_to_christel(case)
        if leave == "copy":
            old.parent.mkdir(parents=True)
            shutil.copyfile(target, old)
        elif leave == "empty folder":
            old.parent.mkdir(parents=True)
        else:
            old.parent.mkdir(parents=True)
            target.rename(old)

    return apply


def scan_twice(case):
    letter = copy.deepcopy(case.db["bills"][0]["letters"][0]) | case.world.new()
    case.db["bills"][1]["letters"].append(letter)
    case.world.save()


def waiting(**changes):
    def apply(case):
        item = {"original_filename": "x.pdf", "status": "pending", "reason": "unklar", "questions": ["addressee"],
                "attempts": [{"model": model} for model in "hhs"]} | changes
        case.world.pending(item)
        case.expected["pending"] = [{"file": "x.pdf", "models": ["h", "h", "s"], "flagged": ["addressee"]}]

    return apply


def in_history(change):
    return bill(lambda b: change(b["history"][1]))


MISTAKES = {
    # Earlier entries
    "transfer changed": (bill(lambda b: b["transfers"][0].update(amount="99.00")), "transfers 1 was changed or removed"),
    "transfer removed": (bill(lambda b: b["transfers"].pop(0)), "transfers 1 was changed or removed"),
    "undone transfer removed": (bill(lambda b: b["transfers"].pop()), "transfers 3 was changed or removed"),
    "letter changed in place": (bill(lambda b: b["letters"][1].update(due="2026-11-04")), "letters 2 was changed or removed"),
    "charge changed": (bill(lambda b: b["charges"][0].update(amount="221.90")), "charges 1 was changed or removed"),
    "reference dropped": (bill(lambda b: b["references"].pop(0)), "references 1 was changed or removed"),
    "history removed": (bill(lambda b: b["history"].clear()), "bill first: 0 history entries, expected 2"),
    "person changed in place": (bill(lambda b: b.update(addressee="jakob")), "addressee was changed in place"),
    "bill removed": (db(lambda d: d["bills"].pop()), "append-only: bill 2 is gone"),
    "refund changed": (db(lambda d: d["refunds"][0].update(amount="221.00")), "refund 1: amount was changed in place"),
    "refund share not in the history": (
        db(lambda d: d["refunds"][0]["history"].pop(0)), "refund 1, part 1: its time and the history disagree"),
    "refund share changed": (
        lambda c: (c.before["database"].update(copy.deepcopy(c.db)), c.db["refunds"][0]["parts"][0].update(amount="1.00"), c.world.save()),
        "refund 1: parts 1 was changed or removed"),
    "reclaim share changed": (db(lambda d: d["reclaims"][0]["parts"][0].update(amount="90.00")), "reclaim 1: parts was changed"),
    "paper removed": (db(lambda d: (d["papers"].clear(), d["refunds"][0]["history"].pop())), "append-only: paper 1 is gone"),
    # Sums
    "fee counted twice": (
        lambda c: (c.db["bills"][0]["charges"].append(c.world.new(
            type="late_fee", amount="5.00", from_letter=c.db["bills"][0]["letters"][3]["id"], replaces=None, from_bill=None)), c.world.save()),
        "bill first: owed is 226.90, expected 221.90"),
    "transfer recorded twice": (
        lambda c: (c.db["bills"][0]["transfers"].append(copy.deepcopy(c.db["bills"][0]["transfers"][2]) | c.world.new()), c.world.save()),
        "bill first: open is -21.90, expected 0.00"),
    "undo of the undo has no effect": (bill(lambda b: b["history"].pop()), "bill first: open is 21.90, expected 0.00"),
    "wrong share": (
        db(lambda d: d["refunds"][0]["parts"][0].update(amount="140.00")), "bill first: refunded is 140.00, expected 150.00"),
    "share missing": (
        db(lambda d: (d["refunds"][0]["parts"].pop(), d["refunds"][0]["history"].pop(2))), "refund 1: 70.00 is not yet assigned, expected 0.00"),
    "expected sum is wrong": (lambda c: c.expected["bills"][0]["totals"].update(owed="221.89"), "owed is 221.90, expected 221.89"),
    "newest demand is wrong": (lambda c: c.expected["bills"][0].update(newest_demand="scan_04"), "the newest demand is scan_05"),
    # Structure
    "not the four lists": (db(lambda d: d.update(version=1)), "the database is not {bills"),
    "unknown key": (bill(lambda b: b.update(open="0.00")), "bill 1 has the unknown key(s) open"),
    "missing key": (bill(lambda b: b["charges"][0].pop("from_letter")), "charge 1 has no from_letter"),
    "entry without a time": (bill(lambda b: b["transfers"][0].pop("recorded_at")), "transfer 1 has no recorded_at"),
    "amount as a number": (bill(lambda b: b["charges"][0].update(amount=184.5)), "not an exact amount as text"),
    "amount with a comma": (bill(lambda b: b["charges"][0].update(amount="184,50")), "not an exact amount as text"),
    "half a cent": (bill(lambda b: b["charges"][0].update(amount="184.505")), "not an exact amount as text"),
    "amount without cents": (bill(lambda b: b["charges"][0].update(amount="184.5")), "not an exact amount as text"),
    "credit as a positive amount": (bill(lambda b: b["charges"][1].update(type="credit")), "a credit is stored as a negative amount"),
    "negative charge": (bill(lambda b: b["charges"][1].update(amount="-5.00")), "amount is negative"),
    "empty field left out": (bill(lambda b: b["letters"][0].pop("delivered")), "letter 1 has no delivered"),
    "reference without an id": (bill(lambda b: b["references"][0].pop("id")), "reference 1 has no id"),
    "bill with a time": (bill(lambda b: b.update(recorded_at="2026-12-26T09:00:00+01:00")), "bill 1 has the unknown key(s) recorded_at"),
    "history entry in the old form": (in_history(lambda e: e.update(target=e.pop("entry"))), "history 2 has no entry"),
    "paper without its sender": (db(lambda d: d["papers"][0].update(issuer=None)), "issuer is None, expected 'Krankenversicherung"),
    "whom to pay is a stranger": (
        lambda c: (c.world.correct(c.db["bills"][0], c.db["bills"][0], "whom_to_pay", "x"), c.world.save()),
        "whom_to_pay names no letter of its bill"),
    "impossible date": (bill(lambda b: b["letters"][0].update(due="2026-02-31")), "not an exact date"),
    "unknown person": (bill(lambda b: b.update(addressee="erna")), "which PLAN.md does not know"),
    "unknown role": (bill(lambda b: b["letters"][0].update(role="original")), "which PLAN.md does not know"),
    "unknown charge": (bill(lambda b: b["charges"][0].update(type="fee")), "which PLAN.md does not know"),
    "one id twice": (
        bill(lambda b: b["charges"][1].update(id=b["charges"][0]["id"])), "has an id that is used more than once"),
    "charge from nowhere": (bill(lambda b: b["charges"][0].update(from_letter="x")), "from_letter in charges names nothing"),
    "receipt from nowhere": (bill(lambda b: b["transfers"][0].update(receipt_letter="x")), "receipt_letter in transfers names nothing"),
    "share of no bill": (
        db(lambda d: d["refunds"][0]["parts"][0].update(bill="x")), "a part names a bill that does not exist"),
    "refund names no paper": (db(lambda d: d["refunds"][0]["history"][-1].update(new="x")), "its paper does not exist"),
    "share exceeds the refund": (
        db(lambda d: d["refunds"][0]["parts"][0].update(amount="150.01")), "its parts are more than the sum received"),
    "bill twice in a refund": (
        db(lambda d: d["refunds"][0]["parts"][1].update(bill=d["bills"][0]["id"])), "has the same bill twice"),
    "reclaim with fees": (
        db(lambda d: d["reclaims"][0]["parts"][0].update(amount="221.90")), "asks for more than a bill's principal"),
    "reclaim of an ordinary bill": (bill(lambda b: b.update(category="bill")), "covers a bill that is not medical"),
    "two principals": (bill(lambda b: b["charges"][1].update(type="principal")), "more than one principal that counts"),
    "two invoices": (bill(lambda b: b["letters"][1].update(role="invoice")), "more than one invoice that counts"),
    "two currencies": (bill(lambda b: b["letters"][1].update(currency="CHF")), "letters in several currencies"),
    "same PDF in two bills": (scan_twice, "the same PDF counts more than once"),
    "undo of nothing": (in_history(lambda e: e.update(entry="x")), "names nothing that existed before it"),
    "undone twice": (
        lambda c: (c.world.cancel(c.db["bills"][0], c.db["bills"][0]["history"][0])), "cancels something that no longer counted"),
    "undo without a reason": (in_history(lambda e: e.update(reason=" ")), "gives no reason"),
    "history out of order": (in_history(lambda e: e.update(recorded_at="2026-12-01T09:00:00+01:00")), "recorded before the entry"),
    "correction with a wrong old value": (
        db(lambda d: d["refunds"][0]["history"][-1].update(old="x")), "says that paper was 'x', but it was None"),
    # What was read
    "wrong amount demanded": (bill(lambda b: b["letters"][3].update(amount_demanded="221.09")), "scan_05: amount_demanded is '221.09'"),
    "wrong IBAN": (
        bill(lambda b: b["letters"][3]["pay_to"].update(iban="DE12500105170648489890")), "scan_05: pay_to.iban is"),
    "IBAN with wrong check digits": (
        bill(lambda b: b["letters"][3]["pay_to"].update(iban="DE75512108001245126198")), "IBAN with wrong check digits"),
    "invented deadline": (db(lambda d: d["papers"][0].update(object_by="2027-01-26")), "object_by is '2027-01-26', expected None"),
    "collector as creditor": (bill(lambda b: b.update(creditor="Inkasso Rabenstein GmbH")), "creditor is 'Inkasso"),
    "letter in the wrong bill": (
        db(lambda d: d["bills"][1]["letters"].append(d["bills"][0]["letters"].pop())), "bill first: scan_05 is missing"),
    # References
    "reference not collected": (bill(lambda b: b["references"].pop()), "the payment reference INK-99321 of a letter is not in"),
    "reference invented": (
        bill(lambda b: b["references"].append(b["references"][0] | {"id": "new", "reference": "X"})), "X was never on the letter"),
    "transfer without its reference": (
        bill(lambda b: b["transfers"][2].update(reference=None)), "transfers 3: reference is None, expected 'INK-99321'"),
    "transfer with the old reference": (
        bill(lambda b: b["transfers"][2].update(reference="PG-2026-0815")), "transfers 3: reference is 'PG-2026-0815'"),
    "transfer with an unknown reference": (
        bill(lambda b: b["transfers"][2].update(reference="X")), "transfers 3: reference is 'X'"),
    "transfer to the old payee": (
        bill(lambda b: b["transfers"][2].update(paid_to="Physiotherapie Grünspecht")), "transfers 3: paid_to is"),
    # Hidden JSON
    "PDF contains the whole bill's history": (hidden(history=lambda c: c.db["bills"][0]["history"]), "does not belong there: history"),
    "PDF contains the bill's transfers": (hidden(transfers=lambda c: c.db["bills"][0]["transfers"]), "does not belong there: transfers"),
    "PDF names the bill's transfers": (hidden(tags=lambda c: [c.db["bills"][0]["transfers"][0]["id"]]), "names another entry of the database"),
    "PDF contains charges": (hidden(charges=[]), "does not belong there: charges"),
    "PDF contains the open amount": (hidden(open="0.00"), "does not belong there: open"),
    "PDF contains the refund": (hidden("scan_07", refund="220.00"), "does not belong there: refund"),
    "PDF carries the bill as an attachment": (
        lambda c: c.world.pdf("scan_01", attach=json.dumps(c.db["bills"][0]).encode()), "names another entry of the database"),
    "PDF has other hidden properties": (pdf(others=[("paid_date", "2026-12-26")]), "other hidden properties: paid_date"),
    "PDF without hidden JSON": (pdf(hidden=None), "0 hidden JSON entries, expected 1"),
    "PDF with two hidden JSONs": (pdf(others=[("old", "{}")]), "2 hidden JSON entries, expected 1"),
    "PDF of another letter": (hidden(role="reminder"), "hidden JSON: role is 'reminder'"),
    "PDF without the IBAN": (
        lambda c: hidden(pay_to=lambda c: c.db["bills"][0]["letters"][0]["pay_to"] | {"iban": None})(c), "hidden JSON: pay_to is"),
    "PDF without the reference": (hidden("scan_05", without=["pay_to"]), "hidden JSON: pay_to is"),
    "PDF names another bill": (hidden(bill=lambda c: c.db["bills"][1]["id"]), "hidden JSON: bill is"),
    "PDF names another person": (hidden(addressee="christel"), "hidden JSON: addressee is 'christel'"),
    "PDF lists a correction that never was": (
        hidden(corrections=[{"field": "due", "old": "x", "new": "y"}]), "its 1 correction(s) are not the 0"),
    "correction missing in the PDF": (
        lambda c: c.world.pdf("scan_04", hidden=correct_reference(c) | {"corrections": []}),
        "its 0 correction(s) are not the 1"),
    "first reading replaced in the PDF": (
        lambda c: (correct_reference(c), hidden("scan_04", pay_to=lambda c: checker.current(c.db["bills"][0])["letters"][2]["pay_to"])(c)),
        "hidden JSON: pay_to is"),
    # Page and hidden text
    "no hidden text": (pdf(layers=0), "page 1 has no hidden text"),
    "hidden text twice": (pdf(layers=2), "the hidden text is there twice"),
    "hidden text twice, next to each other": (
        pdf(text=["Physiotherapie Grünspecht", "184,50", "Grüßen", "Krankengymnastik", "Wärmepackung"] * 2), "there twice"),
    "part of the text twice": (pdf(text=["Physiotherapie Grünspecht", "184,50", "Grüßen", "Krankengymnastik", "Wärmepackung", "Wärmepackung"]),
                               "contains 'Wärmepackung' 2 times"),
    "umlauts lost": (pdf(text=["Physiotherapie Grunspecht", "184,50", "Grussen", "Krankengymnastik", "Warmepackung"]),
                     "does not contain 'Physiotherapie Grünspecht'"),
    "text visible": (pdf(mode=0), "does not look like the scan"),
    "something drawn on the page": (pdf(drawn=b"0 0 200 200 re f\n"), "does not look like the scan"),
    "picture of another scan": (pdf(scan=LETTERS / "scan_02.pdf"), "not made of the scan's own pictures"),
    "damaged PDF": (lambda c: path_of(c).write_bytes(b"%PDF-1.7 broken"), "cannot be checked"),
    # Byte-identical
    "PDF rewritten without need": (lambda c: path_of(c).write_bytes(path_of(c).read_bytes() + b"\n"), "was changed, moved or deleted by this step"),
    # Folders and names
    "wrong bill's folder": (renamed(None, folder="augenarztpraxis-dr-loeffelholz_al-4471"), "is recorded, but not in the archive"),
    "old file name pattern": (renamed("2026-10-20_reminder.pdf"), "expected archive_test/bill_medical/david/physio"),
    "legal form in the file name": (
        renamed("2026-12-14_inkasso-rabenstein-gmbh_collection_ink-99321.pdf", "scan_05"), "scan_05: its place is"),
    "another letter's number in the name": (
        renamed("2026-10-20_physiotherapie-gruenspecht_reminder_pg-2026-0815.pdf"), "scan_02: its place is"),
    "folder named after the collector": (
        bill(lambda b: b.update(folder="inkasso-rabenstein_ink-99321")), "filed_path is not in the bill's own folder"),
    "PDF missing": (lambda c: path_of(c).unlink(), "is recorded, but not in the archive"),
    "stray file in the bill's folder": (
        file("archive_test/bill_medical/david/physiotherapie-gruenspecht_pg-2026-0815/x.pdf"), "in the archive, but in no record"),
    "temp file left in the archive": (file("archive_test/paper/david/x.tmp"), "in the archive, but in no record"),
    "folder not moved with the person": (moved_wrongly("everything"), "is recorded, but not in the archive"),
    "old copy left after a move": (moved_wrongly("copy"), "in the archive, but in no record"),
    "empty folder left after a move": (moved_wrongly("empty folder"), "is an empty folder"),
    "legal form in the folder name": (
        renamed(None, "scan_01", "physiotherapie-gruenspecht-gmbh_pg-2026-0815"), "is recorded, but not in the archive"),
    "paper named after another title": (db(lambda d: d["papers"][0].update(title="Bescheid")), "but its title is 'Bescheid'"),
    "paper without its sender in the name": (renamed("2026-12-26_leistungsabrechnung.pdf", "scan_07"), "scan_07: its place is"),
    # Backups: David wants none
    "backup in OneDrive": (file("data/backups_test/1.json", "{}"), "there are backups in OneDrive: 1 file(s) in backups_test"),
    "backup on this PC": (lambda c: ((c.state / "backups_test").mkdir(), (c.state / "backups_test/1.json").write_text("{}")),
                          "there are backups on this PC: 1 file(s) in backups_test"),
    "live backup in OneDrive": (file("data/backups/x.json", "[]"), "there are backups in OneDrive: 1 file(s) in backups"),
    "copy beside the database": (file("data/documents_test.bak", "{}"), "unexpected file data/documents_test.bak"),
    "database changed without need": (expect(database="unchanged"), "the database was changed, expected unchanged"),
    # Inbox, waiting scans, outbox, leftovers
    "scan left in the inbox": (file("inbox_test/scan_07.pdf"), "the inbox holds"),
    "scan lost from the inbox": (expect(inbox=["scan_07.pdf"]), "the inbox holds"),
    "scan waits unexpectedly": (lambda c: (waiting()(c), c.expected.update(pending=[])), "waiting for David: [('x.pdf', 'pending')], expected []"),
    "nothing waits": (lambda c: (waiting()(c), c.world.pending()), "waiting for David: [], expected [('x.pdf', 'pending')]"),
    "too few attempts": (waiting(attempts=[]), "x.pdf was read by []"),
    "doubt not asked about": (waiting(questions=[]), "addressee is not flagged"),
    "waiting scan with an unknown key": (waiting(note="x"), "unknown or missing key(s) note"),
    "insurer's letter still waits for David": (
        lambda c: c.world.pending({"original_filename": "scan_07.pdf", "status": "decision", "attempts": [], "questions": []}),
        "waiting for David: [('scan_07.pdf', 'decision')], expected []"),
    "no reason given": (waiting(reason=""), "no reason is given"),
    "mail outcome unknown": (file("data/outbox_test.json", '{"a": 1}'), "outcome was never recorded"),
    "mail sent in secret": (expect(outbox="absent"), "so a mail was started"),
    "no trace of the mail": (lambda c: (c.root / "data/outbox_test.json").unlink(), "although a mail was sent"),
    "temp file beside the database": (file("data/documents_test.json.tmp"), "unexpected file data/documents_test.json.tmp"),
    "database half written": (file("data/documents_test.json", '{"bills": ['), "not valid JSON"),
    # Live data
    "live database changed": (file("data/documents.json", "[1]"), "live: data/documents.json"),
    "live database deleted": (lambda c: (c.root / "data/documents.json").unlink(), "live: data/documents.json"),
    "live review list created": (file("data/pending_review.json", "[]"), "live: data/pending_review.json"),
    "live outbox created": (file("data/outbox.json", "{}"), "live: data/outbox.json"),
    "live archive created": (file("archive/bill/x.pdf"), "live: archive"),
    "baseline incomplete": (lambda c: c.start["live"].pop("data/outbox.json"), "live: data/outbox.json"),
}


def test_the_untouched_case_is_right(case):
    assert case.check() == []


@pytest.mark.parametrize("name", MISTAKES)
def test_a_mistake_is_noticed(case, name):
    apply, message = MISTAKES[name]
    case.start = copy.deepcopy(case.start)
    apply(case)
    problems = case.check()
    assert any(message in problem for problem in problems), problems


def test_a_waiting_scan_passes(case):
    waiting()(case)
    assert case.check() == []


def test_a_change_in_an_existing_live_folder_is_noticed(case):
    (case.root / "archive").mkdir()
    case.start = checker.baseline(case.root)
    assert case.check() == []
    (case.root / "archive/bill").mkdir()
    assert case.check() == ["live: archive was changed, created or deleted"]


# --- The commands -----------------------------------------------------------------------------------


def run(*arguments):
    """As a program of its own; also says whether christel was imported."""
    code = ("import runpy, sys; sys.argv = sys.argv[1:]\n"
            "try: runpy.run_path(sys.argv[0], run_name='__main__')\n"
            "finally: print('christel imported:', any(m.split('.')[0] == 'christel' for m in sys.modules), file=sys.stderr)")
    return subprocess.run([sys.executable, "-c", code, checker.__file__, *map(str, arguments)],
                          capture_output=True, text=True, encoding="utf-8")


def test_the_commands_are_independent_and_read_only(case, tmp_path):
    def snapshot():
        return {path: (path.stat().st_mtime_ns, checker.sha256(path)) for path in (tmp_path / "c").rglob("*")}

    for name, content in (("start", case.start), ("before", case.before)):
        (tmp_path / f"{name}.json").write_text(json.dumps(content), encoding="utf-16")  # as PowerShell's > may write it
    before = snapshot()
    options = ("--state", case.state, "--start", tmp_path / "start.json", "--before", tmp_path / "before.json")
    right = run("check", case.root, case.steps / f"step_{LAST}.json", *options)
    assert (right.returncode, right.stdout.splitlines()[0]) == (0, "OK"), right
    assert right.stdout.strip() == "OK"
    wrong = run("check", case.root, case.steps / "step_14.json", *options)
    assert wrong.returncode == 1 and wrong.stdout.startswith("WRONG  "), wrong
    printed = run("baseline", case.root, "--state", case.state)
    assert json.loads(printed.stdout) == checker.baseline(case.root)
    for result in (right, wrong, printed):
        assert "christel imported: False" in result.stderr
    assert snapshot() == before


def test_the_hidden_text_of_the_stand_in_is_really_there(case):
    """Guards against a checker that is satisfied by nothing: another reader finds the same text."""
    with pikepdf.open(path_of(case)) as filed:
        shown = b"".join(bytes(op) for entry in pikepdf.parse_content_stream(filed.pages[0]) for op in entry.operands
                         if isinstance(op, pikepdf.String))
    assert "Wärmepackung".encode("cp1252") in shown
    assert hashlib.sha256(path_of(case).read_bytes()).hexdigest() == checker.filed(case.root)[
        path_of(case).relative_to(case.root).as_posix()]


def test_long_names_are_cut_at_a_word():
    assert checker.cut("a" * 40) == "a" * 40 and checker.cut("a" * 41) == "a" * 40
    assert checker.cut(checker.slug("Gemeinschaftspraxis für Radiologie und Nuklearmedizin")) == "gemeinschaftspraxis-fuer-radiologie-und"
    for name in ("Gemeinschaftspraxis für Radiologie und Nuklearmedizin GmbH", "Inkasso Rabenstein GmbH", "Dr. Weiß"):
        assert generate.short(name) == checker.cut(checker.slug(name.removesuffix(" GmbH")))


# --- Letters filed in the wrong bill --------------------------------------------------------------------


def move(case, name, source, target):
    """As docs/stored_format.md says: listed in both bills, counting in the new one only."""
    world, (letter, _) = case.world, case.world.entry(name)
    old, new = world.bill(source), world.bill(target)
    before = case.root / checker.place_of(letter, old)
    moved = letter | {"filed_path": f"{checker.bill_folder(new)}/{letter['filed_path'].split('/')[-1]}"}
    new["letters"].append(moved)
    for owner, direction, other in ((old, "out", new), (new, "in", old)):
        owner["history"].append(world.new(type="letter_moved", letter=letter["id"], direction=direction, other=other["id"],
                                          date=TODAY, reason="verwechselt"))
    new["references"].append(world.new(reference=letter["pay_to"]["reference"], from_letter=letter["id"]))
    world.save()
    before.unlink()
    write_pdf(case.root / moved["filed_path"], LETTERS / f"{name}.pdf", world.hidden(moved, new), world.text(name))
    case.expected["may_change"] = [before.relative_to(case.root).as_posix()]


def test_a_moved_letter_counts_only_in_its_new_bill(case):
    move(case, "scan_02", "first", "second")  # the reminder without a fee
    first, second = case.expected["bills"]
    first["letters"].remove("scan_02")
    first["history"].append({"type": "letter_moved", "direction": "out", "target": "letters 2"})
    second["letters"].append({"scan": "scan_02", "path": f"{checker.bill_folder(case.world.bill('second'))}/"
                                                         "2026-10-20_physiotherapie-gruenspecht_reminder.pdf"})
    second["references"].append("PG-2026-0815")
    second["history"].append({"type": "letter_moved", "direction": "in", "target": "letters 2"})
    assert case.check() == []


def test_a_letter_moved_out_and_back_counts_again():
    moves = [{"id": str(n), "type": "letter_moved", "letter": "a", "direction": way} for n, way in enumerate(("out", "in"))]
    assert checker.not_counting({"history": moves[:1]}) == {"a"}
    assert checker.not_counting({"history": moves}) == set()
    undone = {"id": "9", "type": "cancelled", "entry": "1"}
    assert checker.not_counting({"history": [*moves, undone]}) == {"1", "a"}


# --- Special cases of a bill ----------------------------------------------------------------------------


def of(bill, case):
    found = checker.totals(checker.current(bill), checker.current_database(case.db))
    return {name: str(found[name]) for name in ("owed", "paid", "open")}


def judged(case):
    return list(checker.special_cases(case.db, checker.current_database(case.db)))


def roll(case, amount="90.00"):
    """The second bill is rolled into the first."""
    first, second, new = case.world.bill("first"), case.world.bill("second"), case.world.new
    second["history"].append(new(type="rolled_into", bill=first["id"], amount=amount, date=TODAY, reason="Sammelforderung"))
    first["charges"].append(new(type="rolled_in", amount=amount, from_letter=first["letters"][3]["id"], replaces=None, from_bill=second["id"]))
    return first, second


def test_someone_else_paid_a_part(case):
    second = case.world.bill("second")
    second["third_party_payments"].append(case.world.new(date=TODAY, paid_by="Krankenversicherung", amount="60.00", note=None))
    case.world.save()
    assert of(second, case) == {"owed": "90.00", "paid": "0", "open": "30.00"}
    assert "bill second: 1 payments by others, expected 0" in case.check()
    want = case.expected["bills"][1]
    want["third_party_payments"] = [{"paid_by": "Krankenversicherung", "amount": "60.00", "date": TODAY}]
    want["totals"]["open"] = "30.00"
    assert case.check() == []


def test_a_bill_for_the_records_only_owes_nothing(case):
    second, new = case.world.bill("second"), case.world.new
    second["history"].append(new(type="records_only", paid_by="Versicherung", note=None, date=TODAY))
    assert of(second, case) == {"owed": "0", "paid": "0", "open": "0"} and judged(case) == []
    case.world.pay("second", "90.00")
    assert judged(case) == ["bill 2: a transfer was recorded after it was marked records_only"]


def test_a_bill_rolled_into_another(case):
    first, second = roll(case)
    case.world.save()
    assert of(first, case) == {"owed": "311.90", "paid": "221.90", "open": "90.00"}
    assert of(second, case)["open"] == "0.00" and judged(case) == []
    assert not checker.structure(case.db) and not list(checker.references(case.db))
    bills = {bill["id"]: bill for bill in case.db["bills"]}
    assert checker.claimable(bills, first["id"], case.world.new()["recorded_at"]) == checker.Decimal("274.50")  # without fees
    second["history"][-1]["amount"] = "80.00"
    assert judged(case) == ["the bills that were rolled into another and the charges of the type rolled_in don't match"]


def test_bills_rolled_in_a_circle_or_to_another_person(case):
    first, second = roll(case)
    first["history"].append(case.world.new(type="rolled_into", bill=second["id"], amount="1.00", date=TODAY, reason="x"))
    second["charges"].append(case.world.new(type="rolled_in", amount="1.00", from_letter=second["letters"][0]["id"], replaces=None,
                                            from_bill=first["id"]))
    assert "bills were rolled into each other in a circle" in judged(case)
    second["addressee"] = "christel"
    assert "a bill was rolled into one of another person, category or currency" in judged(case)


def test_a_credit_lowers_the_reclaim_only_if_it_was_known(case):
    """184.50 minus 20.00 is 164.50. A credit that arrives after the reclaim is only a warning."""
    first, late = case.world.bill("first"), "asks for more than a bill's principal, minus credits"
    first["charges"].append(case.world.new(type="credit", amount="-20.00", from_letter=first["letters"][0]["id"], replaces=None, from_bill=None))
    now = checker.current_database(case.db)
    assert not [problem for problem in checker.rules(case.db, now) if late in problem]
    first["charges"][-1]["recorded_at"] = first["charges"][0]["recorded_at"]
    assert [problem for problem in checker.rules(case.db, checker.current_database(case.db)) if late in problem]


def test_a_court_is_never_the_payee(case):
    letter = case.world.bill("second")["letters"][0]
    letter |= {"role": "court_order", "issuer": "Amtsgericht Lüttenau"}
    assert judged(case) == []
    letter["pay_to"]["payee"] = "Amtsgericht Lüttenau"
    case.world.pay("second", "1.00")
    assert judged(case) == ["bill 2: a court is stored as the payee", "bill 2: a transfer went to a court"]


def test_a_fingerprint_on_this_pc_is_no_backup(case):
    (case.state / "documents_test.fingerprint").write_text("ab12", encoding="utf-8")
    assert case.check() == []


def test_the_old_format_is_accepted_only_on_request(case):
    for bill_ in case.db["bills"]:
        del bill_["third_party_payments"]
        for charge in bill_["charges"]:
            del charge["from_bill"]
    assert checker.structure(case.db, old_format=True) == []
    assert "bill 1 has no third_party_payments" in checker.structure(case.db)


def test_iban_check():
    assert checker.valid_iban("DE89 3704 0044 0532 0130 00")
    assert not checker.valid_iban("DE89 3704 0044 0532 0310 00")
    assert not checker.valid_iban("DE00 0000 0000 0000 0000 00")
