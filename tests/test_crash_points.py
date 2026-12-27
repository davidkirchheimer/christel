"""The computer stops at any single write, before or after it. Nothing is lost, doubled or half done."""

import itertools
import json
import os
import shutil
from datetime import date
from pathlib import Path

import pytest

from christel import (
    amend,
    config,
    ingest,
    insurer_email,
    mutations,
    queries,
    special,
    store,
)
from christel.errors import ChristelError
from tests.helpers import (
    INVOICE,
    REMINDER,
    answer,
    assert_consistent,
    bill,
    confirmed,
    extractor,
    fail,
    fee,
    file,
    make_pdf,
    output,
    scan,
    send,
    sums,
    the_bill,
)

DAY = date(2027, 2, 1)
WRITES = ("replace", "rename", "unlink", "rmdir")


class Crash(BaseException):
    pass


def crash_at(monkeypatch, number: int, after: bool, action) -> bool:
    """Run `action`, stopping at its n-th write. After that nothing more is written, as if the power failed."""
    seen, dead = 0, False
    with monkeypatch.context() as patch:
        for name in WRITES:
            real = getattr(os, name)

            def write(path, *args, _real=real, **kwargs):
                nonlocal seen, dead
                if dead:
                    raise Crash
                if not any(Path(path).is_relative_to(folder) for folder in (config.onedrive_root(), config.state_dir())):
                    return _real(path, *args, **kwargs)
                seen += 1
                if seen < number:
                    return _real(path, *args, **kwargs)
                dead = True
                if after:
                    _real(path, *args, **kwargs)
                raise Crash

            patch.setattr(os, name, write)
        try:
            action()
        except (Crash, ChristelError, OSError):
            assert dead
    return dead


def every_point(monkeypatch, prepare, action, check):
    """`prepare` builds a fresh situation; after each crash `check` repairs and compares."""
    points = 0
    for number, after in itertools.product(range(1, 100), (False, True)):
        for folder in (config.onedrive_root(), config.state_dir()):
            assert folder.parent == Path(os.environ["HOME"]).parent  # the folder of this test, see conftest
            shutil.rmtree(folder, ignore_errors=True)
        config.inbox_dir().mkdir(parents=True)
        situation = prepare()
        crashed = crash_at(monkeypatch, number, after, lambda now=situation: action(now))
        if not crashed:
            assert points >= 4, "fewer writes than expected"
            return
        points += 1
        store.load()  # the database is always readable
        assert store.why_doubtful() is None, "a false alarm about an older database"
        try:
            check(situation)
        except BaseException as error:
            error.add_note(f"write {number}, {'after' if after else 'before'} it")
            raise
    raise AssertionError("too many writes")


def test_filing_a_letter(monkeypatch):
    def prepare():
        file(INVOICE)
        return make_pdf(config.inbox_dir() / "scan.pdf")

    def ingest_it(path):
        return ingest.ingest_file(path, extractor=extractor(REMINDER))

    def check(path):
        letters = len(the_bill().letters)
        assert path.exists() or letters == 2 or list(config.inbox_dir().iterdir()), "the scan is lost"
        for left in list(config.inbox_dir().glob("*.pdf")):
            ingest_it(left)
        assert len(the_bill().letters) == 2 and sums(the_bill()) == ("184.50", "0.00", "184.50")
        assert not list(config.inbox_dir().glob("*.pdf"))
        assert_consistent(after_a_crash=True)

    every_point(monkeypatch, prepare, ingest_it, check)


def test_the_very_first_letter(monkeypatch):
    def check(path):
        if path.exists():
            ingest.ingest_file(path, extractor=extractor(INVOICE))
        assert len(the_bill().letters) == 1 and not path.exists()
        assert_consistent(after_a_crash=True)

    every_point(
        monkeypatch,
        lambda: make_pdf(config.inbox_dir() / "scan.pdf"),
        lambda path: ingest.ingest_file(path, extractor=extractor(INVOICE)),
        check,
    )


def test_answering_a_question(monkeypatch):
    def prepare():
        path = make_pdf(config.inbox_dir() / "scan.pdf")
        return ingest.ingest_file(path, extractor=extractor(INVOICE | {"confidence": 0.2}))["pending_id"]

    def check(pending_id):
        if ingest.list_pending_review():
            ingest.resolve_ambiguous(pending_id, {})
        assert len(the_bill().letters) == 1 and ingest.list_pending_review() == []
        for left in config.inbox_dir().glob("*.pdf"):
            ingest.ingest_file(left, extractor=extractor(INVOICE))
        assert_consistent(after_a_crash=True)

    every_point(monkeypatch, prepare, lambda pending_id: ingest.resolve_ambiguous(pending_id, {}), check)


def test_recording_a_transfer(monkeypatch):
    def pay(which):
        mutations.mark_paid([{"bill": which.id, "amount": "100.00"}], DAY)

    def check(which):
        if not bill(which).transfers:
            pay(which)
        else:
            with pytest.raises(ChristelError, match="already recorded"):
                pay(which)
        assert sums(which) == ("184.50", "100.00", "84.50")
        assert_consistent(after_a_crash=True)

    every_point(monkeypatch, lambda: file(INVOICE), pay, check)


def test_correcting_the_person_moves_all_files(monkeypatch):
    def prepare():
        first = file(INVOICE)
        file(REMINDER)
        return first

    def correct(which):
        confirmed(amend.correct_record, which.id, {"addressee": "christel"}, "x")

    def check(which):
        assert len(bill(which).letters) == 2
        if bill(which).addressee.value == "david":
            correct(which)
        listed = queries.query_bills().get("unfinished_pdfs")
        if listed:
            assert "pdf_failures" not in mutations.resync_pdf_metadata(listed["ids"])
        assert "unfinished_pdfs" not in queries.query_bills()
        assert_consistent(after_a_crash=True)

    every_point(monkeypatch, prepare, correct, check)


def test_a_mail_is_never_sent_twice(monkeypatch, mail_settings):
    sent = []

    def mail(which):
        send([which.id], lambda message, settings: sent.append(message))

    def prepare():
        sent.clear()
        return file(INVOICE)

    def check(which):
        gone, recorded = len(sent), len(store.load().reclaims)
        assert recorded <= gone <= 1
        try:
            mail(which)
        except ChristelError as refusal:
            words = str(refusal)
            assert "already submitted" in words if recorded else "never recorded" in words
        else:
            assert gone == 0 and len(sent) == 1
        assert len(sent) <= 1
        assert json.loads(config.outbox_path().read_text()) is not None

    every_point(monkeypatch, prepare, mail, check)


def test_combining_two_bills(monkeypatch):
    def prepare():
        first = file(number="A-1", reference="A-1", amount_demanded="100.00")
        second = file(number="A-2", reference="A-2", amount_demanded="80.00", issued="2026-04-09")
        about = {"role": "reminder", "number": "S-9", "refers_to": "A-1, A-2", "reference": "S-9", "issued": "2026-06-10", "due": None}
        result = scan(output(**about, amount_demanded="190.00", fees=[fee("late_fee", "10.00")]))
        return first, second, bill(answer(result, new_bill=True)["bill"]["bill_id"])

    def roll(bills):
        first, second, new = bills
        confirmed(special.roll_into, [first.id, second.id], new.id, "x")

    def check(bills):
        if not bill(bills[0]).rolled_into:
            assert [sums(which)[2] for which in bills] == ["100.00", "80.00", "190.00"]  # nothing half done
            roll(bills)
        assert [sums(which)[2] for which in bills] == ["0.00", "0.00", "190.00"]
        assert_consistent(after_a_crash=True)

    every_point(monkeypatch, prepare, roll, check)


def test_replacing_a_missing_pdf(monkeypatch):
    def prepare():
        letter = file(INVOICE).letters[0]
        config.resolve_filed_path(store.load().filed_path(letter.id)).unlink()
        return letter.id, scan(INVOICE)["pending_id"]

    def replace(situation):
        letter_id, pending_id = situation
        ingest.resolve_ambiguous(pending_id, {"replacement_for": str(letter_id)})

    def check(situation):
        if ingest.list_pending_review():
            replace(situation)
        for left in config.inbox_dir().glob("*.pdf"):
            ingest.ingest_file(left, extractor=extractor(INVOICE))
        assert not list(config.inbox_dir().glob("*.pdf")) and ingest.list_pending_review() == []
        assert len(the_bill().letters) == 1
        assert_consistent(after_a_crash=True)

    every_point(monkeypatch, prepare, replace, check)


def test_recording_an_unclear_mail(monkeypatch, mail_settings):
    def prepare():
        which = file(INVOICE)
        with pytest.raises(ChristelError):
            send([which.id], fail(TimeoutError("?")))
        return which

    def record(which):
        confirmed(insurer_email.resolve_unclear_mail, [which.id], True)

    def check(which):
        if not store.load().reclaims:
            record(which)
        assert len(store.load().reclaims) == 1 and "mails_with_unclear_outcome" not in queries.query_bills()
        with pytest.raises(ChristelError, match="already submitted"):
            insurer_email.submit_to_insurer([which.id])

    every_point(monkeypatch, prepare, record, check)


def test_old_leftovers_are_removed_and_nothing_else():
    folder = config.documents_json_path().parent
    folder.mkdir(exist_ok=True)
    names = ("new_abcd1234.tmp", "new_abcd5678.tmp", "notes.tmp", "new_letter.pdf")
    for name in names:
        (folder / name).write_text("x")
        if name != "new_abcd5678.tmp":  # that one may be in use right now
            os.utime(folder / name, (1, 1))
    file(INVOICE)
    assert [name for name in names if (folder / name).exists()] == list(names[1:])
