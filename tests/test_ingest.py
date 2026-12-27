"""Filing scans: places, modes, interrupted runs, batches and David's answers."""

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import pikepdf
import pytest

from christel import (
    atomic,
    config,
    filing,
    ingest,
    mutations,
    naming,
    pdf_sync,
    pending,
    queries,
    status,
    store,
)
from christel.errors import (
    ConfigError,
    DocumentRejectedError,
    ExtractionServiceError,
    IngestError,
    PdfError,
)
from christel.extraction import ExtractedFields, Extractor
from christel.ingest import (
    BatchDefaults,
    Correction,
    ingest_file,
    resolve_ambiguous,
    run_batch_ingest,
)
from tests.helpers import (
    COLLECTION,
    INVOICE,
    STRONG,
    WEAK,
    FakeClient,
    assert_consistent,
    bill,
    extractor,
    fail,
    fee,
    file,
    make_pdf,
    output,
    paper,
    sums,
    the_bill,
)

UNSURE = output(confidence=0.3, uncertain_fields=["amount_demanded"])
CONFIRMED = {"amount_demanded": "1234.56"}  # the answer that UNSURE needs
FOLDER = "archive_test/bill_medical/david/zahnarztpraxis-dr-weiss_zx-4711"
NAME = "2026-04-03_zahnarztpraxis-dr-weiss_invoice_zx-4711.pdf"


def B(**overrides) -> dict:  # noqa: N802 - another, unrelated bill
    return output(**{"number": "B", "reference": "B", "amount_demanded": "2.00", "issuer": "Labor Ost"} | overrides)


# --- Filing -------------------------------------------------------------------


def test_a_confident_letter_is_filed_and_leaves_the_inbox(inbox):
    path = make_pdf(inbox / "scan.pdf")
    result = ingest_file(path, extractor=extractor())
    [letter] = the_bill().letters
    assert result["outcome"] == "filed" and result["read_by"] == [WEAK]
    assert result["document"]["filed_path"] == letter.filed_path == f"{FOLDER}/{NAME}"
    assert not path.exists() and sums(the_bill()) == ("1234.56", "0.00", "1234.56")
    assert "1.234,56 €" in pdf_sync.read_text_layer(config.resolve_filed_path(letter.filed_path))
    assert_consistent()


def test_source_outside_the_inbox_is_kept(tmp_path):
    path = make_pdf(tmp_path / "elsewhere" / "scan.pdf")
    ingest_file(path, extractor=extractor())
    assert path.exists()


def test_a_paper_stays_searchable_by_its_sender_and_tags(inbox):
    about = paper(title="Medical assessment", issuer="Dr. Weiß", issued="2026-04-03", tags=["hip"])
    ingest_file(make_pdf(inbox / "a.pdf"), extractor=extractor(about))
    [found] = store.load().papers
    assert found.now.tags == ["hip"] and found.now.issuer == "Dr. Weiß" and not store.load().bills
    assert found.now.filed_path == "archive_test/paper/david/2026-04-03_dr-weiss_medical-assessment.pdf"
    assert queries.query_papers(queries.PaperFilter(text="weiß"))["count"] == 1


@pytest.mark.parametrize("name", ["../../../evil", "..\\..\\evil", "C:\\Windows\\x", "/etc/x", "a\0b", "...", "CON"])
def test_no_name_can_escape_the_archive(inbox, root, name):
    ingest_file(make_pdf(inbox / "a.pdf"), extractor=extractor(output(issuer=name, number="../../" + name)))
    ingest_file(make_pdf(inbox / "b.pdf"), extractor=extractor(paper(title=name)))
    archive = (root / "archive_test").resolve()
    for pdf_id in store.load().pdf_ids():
        assert config.resolve_filed_path(store.load().filed_path(pdf_id)).is_relative_to(archive)
    assert len(list(root.rglob("*.pdf"))) == 2 == len(list(archive.rglob("*.pdf")))


def test_long_names_are_cut_between_two_words():
    long, day = "Gemeinschaftspraxis für Radiologie am Klinikum Beispielhausen GmbH", date(2026, 12, 18)
    short = "gemeinschaftspraxis-fuer-radiologie-am"
    assert naming.letter_name(day, long, "reminder", None) == f"2026-12-18_{short}_reminder"
    assert naming.folder_name(long, "R-1", day) == f"{short}_r-1"
    assert naming.paper_name(day, long, long) == f"2026-12-18_{short}_{short}-klinikum"[: len(f"2026-12-18_{short}_{short}")]
    assert naming.slug("X" * 90, 40) == "x" * 40


@pytest.fixture(params=[0, 25, 45])
def deep(request, monkeypatch, tmp_path):
    root = tmp_path.parent.parent / ("d" * request.param) if request.param else tmp_path / "onedrive"
    monkeypatch.setenv("CHRISTEL_ONEDRIVE_ROOT", str(root))
    yield root
    shutil.rmtree(root)


def test_every_path_fits_into_windows(deep):
    long = "Gemeinschaftspraxis für Radiologie am Klinikum Beispielhausen " * 3
    first = file(issuer=long, number="N" * 90, reference="R-1")
    reminder = {"role": "final_reminder", "issued": "2026-06-03", "due": None, "refers_to": "N" * 90}
    file(issuer=long, number="M" * 90, reference="R-1", **reminder)
    file(issuer=long, number="M" * 90, reference="R-1", **reminder | {"issued": "2026-06-04"})
    paths = [config.resolve_filed_path(letter.filed_path) for letter in bill(first).letters]
    assert len(paths) == 3 and all(path.is_file() and len(str(path)) < 260 for path in paths)


def test_an_existing_file_is_never_overwritten(inbox, root):
    foreign = make_pdf(root / FOLDER / NAME, seed="foreign")
    before = foreign.read_bytes()
    store.announce_first_ingest()
    ingest_file(make_pdf(inbox / "a.pdf"), extractor=extractor())
    assert foreign.read_bytes() == before
    assert store.load().filed_path(the_bill().letters[0].id) == f"{FOLDER}_2/{NAME}"


def test_the_names_of_david_s_example():
    file(INVOICE)
    file(COLLECTION)
    names = [Path(letter.filed_path).name for letter in the_bill().letters]
    assert names == [
        "2026-11-12_physiotherapie-gruenspecht_invoice_pg-2026-0815.pdf",
        "2027-02-10_inkasso-beispiel_collection_ink-99321.pdf",
    ]


def test_two_letters_of_one_name_do_not_collide():
    file(INVOICE)
    reminder = INVOICE | {"role": "reminder", "number": None, "refers_to": "PG-2026-0815", "issued": "2026-12-18", "due": None}
    file(reminder)
    file(reminder, amount_demanded="189.50", fees=[fee("late_fee", "5.00")])
    names = [Path(letter.filed_path).name for letter in the_bill().letters]
    assert names[1:] == ["2026-12-18_physiotherapie-gruenspecht_reminder.pdf", "2026-12-18_physiotherapie-gruenspecht_reminder_2.pdf"]
    assert_consistent()


@pytest.mark.parametrize(
    ("fields", "folder"),
    [
        (output(number=None, reference=None), "zahnarztpraxis-dr-weiss_2026-04-03"),
        (COLLECTION, "physiotherapie-gruenspecht_pg-2026-0815"),
        (COLLECTION | {"refers_to": None}, "physiotherapie-gruenspecht_ink-99321"),
    ],
)
def test_the_folder_is_named_by_the_first_letter(fields, folder):
    assert file(fields).stored.folder == folder


def test_a_recorded_place_is_never_given_away(inbox, root):
    first = ingest_file(make_pdf(inbox / "1.pdf"), extractor=extractor())["document"]
    (root / first["filed_path"]).unlink()
    waiting = ingest_file(make_pdf(inbox / "2.pdf"), extractor=extractor())
    second = resolve_ambiguous(waiting["pending_id"], {"new_bill": True})["document"]
    assert first["filed_path"] != second["filed_path"]


# --- Modes --------------------------------------------------------------------


def test_test_mode_never_touches_live_paths(inbox, root):
    make_pdf(root / "inbox" / "real.pdf")
    before = {p: p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}
    with pytest.raises(ConfigError):
        run_batch_ingest(root / "inbox", extractor=extractor())
    with pytest.raises(ConfigError):
        ingest_file(root / "inbox" / "real.pdf", extractor=extractor())
    ingest_file(make_pdf(inbox / "a.pdf"), extractor=extractor())
    ingest_file(make_pdf(inbox / "b.pdf"), extractor=extractor(UNSURE))
    for live in ("data/documents.json", "data/pending_review.json", "archive"):
        assert not (root / live).exists()
    assert {p: p.stat().st_mtime_ns for p in before} == before


# --- Interrupted runs -----------------------------------------------------------


def test_a_failed_database_write_leaves_the_scan_and_no_orphan(inbox, monkeypatch):
    path = make_pdf(inbox / "a.pdf")
    with monkeypatch.context() as patch:
        patch.setattr(store, "save", fail(OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            ingest_file(path, extractor=extractor())
    assert path.exists() and not list(config.archive_dir().rglob("*"))
    assert ingest_file(path, extractor=extractor())["outcome"] == "filed"


def test_a_crash_after_archiving_keeps_the_scan(inbox, monkeypatch):
    """The process died between writing the PDF and writing the JSON: its copy is taken over."""
    path = make_pdf(inbox / "a.pdf")
    content = path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(store, "save", fail(KeyboardInterrupt()))
        patch.setattr(filing, "remove_empty_folders", lambda folder: None)
        real = type(path).unlink
        patch.setattr(type(path), "unlink", lambda self, **more: None if self.name == NAME else real(self, **more))
        with pytest.raises(KeyboardInterrupt):
            ingest_file(path, extractor=extractor())
    assert len(list(config.archive_dir().rglob("*.pdf"))) == 1 and path.read_bytes() == content
    assert ingest_file(path, extractor=extractor())["outcome"] == "filed"
    assert_consistent()


def test_a_crash_before_clearing_the_inbox_is_finished_without_a_model_call(inbox):
    path = make_pdf(inbox / "a.pdf")
    content = path.read_bytes()
    ingest_file(path, extractor=extractor())
    path.write_bytes(content)
    client = FakeClient()
    result = ingest_file(path, extractor=Extractor(client))
    assert result["outcome"] == "duplicate" and result["removed_from_inbox"]
    assert not client.calls and not path.exists() and len(the_bill().letters) == 1


def test_a_scan_is_kept_if_the_archived_copy_is_gone_and_cannot_be_restored(inbox, monkeypatch):
    path = make_pdf(inbox / "a.pdf")
    content = path.read_bytes()
    filed = ingest_file(path, extractor=extractor())["document"]["filed_path"]
    config.resolve_filed_path(filed).unlink()
    path.write_bytes(content)
    with monkeypatch.context() as patch:
        patch.setattr(ingest.pdf_sync, "write_filed_pdf", fail(PdfError("disk")))
        with pytest.raises(PdfError):
            ingest_file(path, extractor=extractor())
    assert path.exists()
    assert ingest_file(path, extractor=extractor())["outcome"] == "restored" and not path.exists()


# --- The scan itself ------------------------------------------------------------------


def test_a_new_scan_under_the_same_name_is_not_deleted(inbox, monkeypatch):
    path, real = make_pdf(inbox / "scan.pdf"), pdf_sync.write_filed_pdf

    def write(*args, **more):
        real(*args, **more)
        make_pdf(path, seed="NEW DOCUMENT")

    monkeypatch.setattr(pdf_sync, "write_filed_pdf", write)
    result = ingest_file(path, extractor=extractor())
    assert result["outcome"] == "filed" and any("scan.pdf" in warning for warning in result["warnings"])
    assert [entry.name for entry in inbox.iterdir()] == ["scan.pdf"]
    assert path.read_bytes() == make_pdf(inbox / "x" / "y.pdf", seed="NEW DOCUMENT").read_bytes()


def test_the_scan_is_rehashed_after_it_is_moved_aside(inbox, monkeypatch):
    """It changes at the last moment, and yet another scan takes its name."""
    path, real = make_pdf(inbox / "scan.pdf"), atomic.publish_new

    def move(source, target):
        if source == path:
            make_pdf(path, seed="SECOND")
            real(source, target)
            make_pdf(path, seed="THIRD")
        else:
            real(source, target)

    monkeypatch.setattr(atomic, "publish_new", move)
    assert ingest_file(path, extractor=extractor())["outcome"] == "filed"
    kept = {hashlib.sha256(entry.read_bytes()).hexdigest() for entry in inbox.glob("*.pdf")}
    wanted = [make_pdf(inbox / "x" / "y.pdf", seed=seed).read_bytes() for seed in ("SECOND", "THIRD")]
    assert kept == {hashlib.sha256(data).hexdigest() for data in wanted}


def test_the_archive_gets_the_bytes_that_were_checked(inbox, monkeypatch):
    path, real = make_pdf(inbox / "scan.pdf"), ingest._place

    def place(*args):
        make_pdf(path, seed="NEW DOCUMENT")
        return real(*args)

    monkeypatch.setattr(ingest, "_place", place)
    filed = ingest_file(path, extractor=extractor())["document"]["filed_path"]
    with pikepdf.open(config.resolve_filed_path(filed)) as pdf:
        assert pdf.docinfo["/Subject"] == "scan.pdf"
    assert path.exists()


class Meddler(FakeClient):
    """Does something to the files while the model is reading."""

    def __init__(self, action):
        super().__init__()
        self.action = action

    def complete(self, **call):
        self.action()
        return super().complete(**call)


def test_a_scan_changed_after_reading_is_not_filed(inbox):
    path = make_pdf(inbox / "scan.pdf")
    client = Meddler(lambda: make_pdf(path, seed="NEW DOCUMENT"))
    with pytest.raises(IngestError, match="has changed"):
        ingest_file(path, extractor=Extractor(client))
    assert store.load().empty and path.exists()


def test_a_copy_filed_in_the_meantime_is_a_duplicate(inbox):
    path = make_pdf(inbox / "scan.pdf")
    copy = inbox / "copy.pdf"
    copy.write_bytes(path.read_bytes())
    client = Meddler(lambda: ingest_file(copy, extractor=extractor(B())))
    assert ingest_file(path, extractor=Extractor(client))["outcome"] == "duplicate"
    assert len(store.load().pdf_ids()) == 1


@pytest.mark.parametrize("script", [[], [output(confidence=0.2)]])
def test_a_scan_filed_and_removed_in_the_meantime_is_a_duplicate(inbox, script):
    path = make_pdf(inbox / "scan.pdf")
    client = Meddler(lambda: path.exists() and ingest_file(path, extractor=extractor()))
    client.script = script or client.script
    assert ingest_file(path, extractor=Extractor(client))["outcome"] == "duplicate"


def test_the_review_state_is_set_up_by_one_process_at_a_time(inbox, monkeypatch):
    from tests.test_payments import lock_is_held

    held, real = [], ingest.SqliteSaver.setup
    monkeypatch.setattr(ingest.SqliteSaver, "setup", lambda saver: (held.append(lock_is_held()), real(saver)))
    ingest_file(make_pdf(inbox / "1.pdf"), extractor=extractor())
    assert held and held[0]


def test_one_scan_ingested_in_parallel_is_filed_once(inbox):
    path = make_pdf(inbox / "scan.pdf")
    everyone_read_it = threading.Barrier(4, timeout=20)
    client = Meddler(everyone_read_it.wait)
    with ThreadPoolExecutor(4) as pool:
        runs = [pool.submit(ingest_file, path, None, Extractor(client)) for _ in range(4)]
        outcomes = sorted(run.result()["outcome"] for run in runs)
    assert outcomes == ["duplicate"] * 3 + ["filed"]
    assert len(store.load().pdf_ids()) == 1


# --- Batches --------------------------------------------------------------------


def test_one_bad_file_does_not_abort_the_batch(inbox):
    make_pdf(inbox / "1.pdf")
    (inbox / "2.pdf").write_bytes(b"not a pdf")
    make_pdf(inbox / "3.pdf")
    (inbox / "photo.jpg").write_bytes(b"")
    result = run_batch_ingest(inbox, extractor=extractor(output(), B()))
    assert result["counts"] == {"filed": 2, "failed": 1}
    assert "2.pdf" not in result["ignored"] and "damaged" in result["results"][1]["error"]
    assert result["ignored"] == ["photo.jpg"] and (inbox / "2.pdf").exists()


def test_a_batch_reports_identical_files_once(inbox):
    (inbox / "2.pdf").write_bytes(make_pdf(inbox / "1.pdf").read_bytes())
    result = run_batch_ingest(inbox, extractor=extractor())
    assert [r["outcome"] for r in result["results"]] == ["filed", "duplicate"]
    assert len(store.load().pdf_ids()) == 1


def test_a_usage_limit_stops_the_batch_and_a_rerun_continues(inbox):
    for name in "123":
        make_pdf(inbox / f"{name}.pdf")
    result = run_batch_ingest(inbox, extractor=extractor(output(), ExtractionServiceError("limit reached")))
    assert result["stopped"] == "limit reached"
    assert result["counts"] == {"filed": 1} and result["not_processed"] == ["2.pdf", "3.pdf"]
    assert ingest.list_pending_review() == []
    rest = [B(), B(number="C", reference="C", amount_demanded="3.00")]
    again = run_batch_ingest(inbox, extractor=extractor(*rest))
    assert again["counts"] == {"filed": 2} and len(store.load().bills) == 3


def paid_folder(**values):
    return BatchDefaults(assume_paid=True, **values)


def test_batch_defaults_record_historical_dates(inbox):
    defaults = paid_folder(
        paid_date=date(2026, 4, 20), assume_submitted_to="state_care_provider", submitted_date=date(2026, 4, 25)
    )
    make_pdf(inbox / "1.pdf")
    run_batch_ingest(inbox, defaults, extractor())
    [transfer] = the_bill().transfers
    [reclaim] = store.load().reclaims
    assert (transfer.date, str(transfer.amount), transfer.reference) == (date(2026, 4, 20), "1234.56", "ZX-4711")
    assert (reclaim.now.to, reclaim.now.submitted, reclaim.now.sent_by) == ("state_care_provider", date(2026, 4, 25), "other")
    assert str(reclaim.parts[0].amount) == "1234.56"
    assert_consistent()


def test_batch_defaults_do_not_pay_or_reclaim_a_bill_twice(inbox):
    defaults = paid_folder(assume_submitted_to="health_insurance", submitted_date=date(2026, 7, 1))
    reminder = output(role="reminder", issued="2026-05-20", due=None)
    for name in "12":
        make_pdf(inbox / f"{name}.pdf")
    run_batch_ingest(inbox, defaults, extractor(output(), reminder))
    assert len(the_bill().letters) == 2 and sums(the_bill()) == ("1234.56", "1234.56", "0.00")
    assert len(store.load().reclaims) == 1


def test_old_paid_bills_without_a_date_use_the_issue_date(inbox):
    make_pdf(inbox / "1.pdf")
    run_batch_ingest(inbox, paid_folder(), extractor())
    [transfer] = the_bill().transfers
    assert (transfer.date, transfer.note) == (date(2026, 4, 3), "Zahlungsdatum geschätzt (Rechnungsdatum)")


@pytest.mark.parametrize(
    ("defaults", "name"),
    [
        (dict(assume_paid=True, paid_date=date(2026, 1, 1)), "paid_date"),
        (dict(assume_submitted_to="health_insurance", submitted_date=date(2026, 1, 1)), "submitted_date"),
    ],
)
def test_an_impossible_batch_date_is_asked_once(inbox, defaults, name):
    make_pdf(inbox / "1.pdf")
    client = FakeClient()
    for _ in range(3):
        result = run_batch_ingest(inbox, BatchDefaults(**defaults), Extractor(client))
        assert result["counts"] == {"pending_review": 1}
        assert name in result["results"][0]["reason"] and "2026-04-03" in result["results"][0]["reason"]
    assert len(client.calls) == 1 and store.load().empty
    [item] = ingest.list_pending_review()
    assert resolve_ambiguous(item["id"], {})["outcome"] == "pending_review"
    assert resolve_ambiguous(item["id"], {"batch_defaults": {}})["outcome"] == "filed"
    assert the_bill().transfers == [] and not store.load().reclaims


def test_an_answer_can_replace_the_batch_defaults(inbox):
    low = extractor(output(confidence=0.2))
    item = ingest_file(make_pdf(inbox / "1.pdf"), paid_folder(paid_date=date(2026, 1, 1)), low)["pending_id"]
    assert "batch_defaults" in resolve_ambiguous(item, {})["reason"]
    resolve_ambiguous(item, {"batch_defaults": {"assume_paid": True, "paid_date": "2026-04-30"}})
    assert the_bill().transfers[0].date == date(2026, 4, 30)


@pytest.mark.parametrize(
    "values",
    [
        {"paid_date": "2026-01-01"},
        {"assume_submitted_to": "health_insurance"},
        {"assume_paid": True, "paid_date": "2999-01-01"},
    ],
)
def test_incomplete_or_future_batch_defaults_are_refused(values):
    with pytest.raises(ValueError):
        BatchDefaults(**values)


@pytest.mark.parametrize("given", [date(2026, 6, 30), None])
def test_a_folder_of_paid_bills(tmp_path, given):
    """Part 3 of docs/acceptance_test.md, with scripted model answers."""
    folder = tmp_path / "paid bills"
    receipt = dict(role="receipt", issuer="Bäckerei", amount_demanded="5.00", number=None, reference=None, due=None)
    answers = {
        "1_bill": output(),
        "2_bill": B(issuer="Stadtwerke", category="bill", amount_demanded="80.00", number="S-1"),
        "3_unclear": B(addressee=None, amount_demanded="30.00", number="L-1"),
        "4_reminder": output(role="reminder", issued="2026-05-20", due=None),
        "6_receipt": output(category="bill", **receipt),
    }
    scans = {make_pdf(folder / f"{name}.pdf").read_bytes(): reply for name, reply in answers.items()}
    (folder / "5_copy.pdf").write_bytes((folder / "1_bill.pdf").read_bytes())
    (folder / "7_damaged.pdf").write_bytes(b"%PDF-1.4 cut off")
    (folder / "notes.txt").write_text("x")
    before = {path: path.read_bytes() for path in folder.iterdir()}

    class Reader(FakeClient):
        def complete(self, **call):
            self.script = [scans[call["pdf"]]]
            return super().complete(**call)

    first = run_batch_ingest(folder, paid_folder(paid_date=given), Extractor(Reader()))
    outcomes = ["filed", "filed", "pending_review", "filed", "duplicate", "filed", "failed"]
    assert [result["outcome"] for result in first["results"]] == outcomes and first["ignored"] == ["notes.txt"]
    [item] = ingest.list_pending_review()
    resolve_ambiguous(item["id"], {"addressee": "david"})

    note = None if given else ingest.ESTIMATED_PAYMENT
    bills = {bill.creditor: bill for bill in store.load().bills}
    assert len(bills) == 4 and all(status.account(bill).open == 0 for bill in bills.values())
    for creditor in ("Zahnarztpraxis Dr. Weiß", "Stadtwerke", "Labor Ost"):
        [transfer] = bills[creditor].transfers
        assert (transfer.date, transfer.note) == (given or date(2026, 4, 3), note)
    assert len(bills["Zahnarztpraxis Dr. Weiß"].letters) == 2
    [proven] = bills["Bäckerei"].transfers
    assert proven.receipt_letter and proven.date == date(2026, 4, 3)

    saved = config.documents_json_path().read_bytes()
    again = run_batch_ingest(folder, paid_folder(paid_date=given), Extractor(Reader()))
    assert again["counts"] == {"duplicate": 6, "failed": 1}
    assert config.documents_json_path().read_bytes() == saved
    assert {path: path.read_bytes() for path in folder.iterdir()} == before
    assert_consistent()


# --- Human review -----------------------------------------------------------------


@pytest.fixture
def waiting(inbox):
    """One scan neither model was sure about."""
    return ingest_file(make_pdf(inbox / "a.pdf"), extractor=extractor(UNSURE))["pending_id"]


def test_a_pending_item_shows_every_attempt_with_its_model(waiting, inbox):
    [item] = ingest.list_pending_review()
    assert [a["model"] for a in item["attempts"]] == [WEAK, WEAK, STRONG]
    assert all(a["uncertain_fields"] == ["amount_demanded"] and a["fields"]["issuer"] for a in item["attempts"])
    # The transcription is not copied into the JSON.
    assert "1.234,56 €" not in config.pending_review_path().read_text(encoding="utf-8")
    assert (inbox / "a.pdf").exists() and store.load().empty and len(pending.load()) == 1


def test_a_pending_file_is_not_read_again(waiting, inbox):
    client = FakeClient()
    assert run_batch_ingest(inbox, extractor=Extractor(client))["counts"] == {"pending_review": 1}
    assert not client.calls


def test_a_pending_scan_can_be_looked_at(waiting, inbox):
    about, content = queries.find_pdf(waiting)
    assert content == (inbox / "a.pdf").read_bytes() and about["questions"][0]["field"] == "amount_demanded"
    make_pdf(inbox / "a.pdf", seed="another")
    with pytest.raises(queries.QueryError, match="has changed"):
        queries.find_pdf(waiting)
    (inbox / "a.pdf").unlink()
    with pytest.raises(queries.QueryError, match="no longer be read"):
        queries.find_pdf(waiting)


def test_outstanding_mentions_what_awaits_review(waiting):
    report = queries.query_bills()["awaiting_review"]
    assert report["count"] == 1 and "not included" in report["note"]
    assert report["items"] == [
        {
            "pending_id": waiting,
            "file": "a.pdf",
            "issuer": "Zahnarztpraxis Dr. Weiß",
            "amount_demanded": "1234.56",
            "currency": "EUR",
        }
    ]


def test_resolving_continues_from_the_saved_state(waiting, inbox):
    client = FakeClient()
    result = resolve_ambiguous(waiting, {"amount_demanded": "99.90"}, Extractor(client))
    assert result["outcome"] == "filed" and not client.calls
    assert sums(the_bill())[0] == "99.90"
    assert ingest.list_pending_review() == [] and not (inbox / "a.pdf").exists()
    assert "1.234,56 €" in pdf_sync.read_text_layer(config.resolve_filed_path(result["document"]["filed_path"]))
    assert_consistent()


def test_resolving_after_a_restart(waiting):
    """In a new process, with nothing shared but the files."""
    code = (
        "import sys; from christel import ingest;"
        "print(ingest.resolve_ambiguous(sys.argv[1], {'amount_demanded': '99.90'})['outcome'])"
    )
    command = [sys.executable, "-c", code, waiting]
    done = subprocess.run(command, env=dict(os.environ), capture_output=True, text=True)
    assert done.stdout.strip() == "filed", done.stderr
    assert sums(the_bill())[0] == "99.90"


@pytest.mark.parametrize(
    "wrong", [{"amount_demanded": None}, {"amount_demanded": "1.234,56"}, {"nonsense": 1}, {"addressee": "x"}]
)
def test_an_unusable_answer_changes_nothing(waiting, wrong):
    with pytest.raises(IngestError, match="[Nn]othing was changed"):
        resolve_ambiguous(waiting, wrong)
    assert len(ingest.list_pending_review()) == 1
    assert resolve_ambiguous(waiting, CONFIRMED)["outcome"] == "filed"


def test_a_failed_commit_uses_the_next_answer_not_the_old_one(waiting, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(store, "save", fail(OSError("disk full")))
        with pytest.raises(OSError):
            resolve_ambiguous(waiting, {"amount_demanded": "1.00"})
    assert len(ingest.list_pending_review()) == 1
    resolve_ambiguous(waiting, {"amount_demanded": "2.00"})
    assert sums(the_bill())[0] == "2.00"


def test_a_crash_after_the_commit_does_not_file_twice(waiting, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(pending, "remove", fail(OSError("crash")))
        with pytest.raises(OSError):
            resolve_ambiguous(waiting, CONFIRMED)
    assert resolve_ambiguous(waiting, {})["outcome"] == "duplicate"
    assert len(store.load().pdf_ids()) == 1 and ingest.list_pending_review() == []


def test_a_lost_checkpoint_is_explained_and_can_be_ingested_again(waiting, inbox):
    config.checkpoint_path().unlink()
    with pytest.raises(IngestError, match="Ingest .* again"):
        resolve_ambiguous(waiting, {})
    assert ingest_file(inbox / "a.pdf", extractor=extractor())["outcome"] == "filed"


def test_a_changed_scan_is_refused(waiting, inbox):
    make_pdf(inbox / "a.pdf", seed="another document")
    with pytest.raises(IngestError, match="has changed"):
        resolve_ambiguous(waiting, CONFIRMED)
    assert store.load().empty


def test_a_moved_scan_can_still_be_resolved(waiting, inbox):
    moved = (inbox / "a.pdf").rename(inbox / "renamed.pdf")
    with pytest.raises(IngestError, match="ingest .* again"):
        resolve_ambiguous(waiting, CONFIRMED)
    client = FakeClient()
    assert ingest_file(moved, extractor=Extractor(client))["pending_id"] == waiting and not client.calls
    assert resolve_ambiguous(waiting, CONFIRMED)["outcome"] == "filed" and not moved.exists()


def test_a_second_copy_is_dismissed_but_the_scan_kept(waiting, inbox):
    letter = file(B()).letters[0]
    assert resolve_ambiguous(waiting, {"duplicate_of": str(letter.id)})["outcome"] == "dismissed"
    assert (inbox / "a.pdf").exists() and ingest.list_pending_review() == []
    client = FakeClient()
    assert run_batch_ingest(inbox, extractor=Extractor(client))["counts"] == {"dismissed": 1}
    assert not client.calls
    assert resolve_ambiguous(waiting, CONFIRMED)["outcome"] == "filed"  # a dismissal can be undone


def test_a_second_copy_must_name_a_filed_pdf(waiting):
    bill = file(B())
    for wrong in (str(bill.id), waiting):
        with pytest.raises(IngestError, match="there is no letter or paper"):
            resolve_ambiguous(waiting, {"duplicate_of": wrong})


@pytest.mark.parametrize("gone", [True, False])
def test_a_pending_item_can_be_dismissed(waiting, inbox, gone):
    path = inbox / "a.pdf"
    if gone:
        path.unlink()
    assert resolve_ambiguous(waiting, {"dismiss": True})["outcome"] == "dismissed"
    assert queries.query_bills()["awaiting_review"]["count"] == 0 and path.exists() is not gone
    if not gone:
        assert ingest_file(path, extractor=extractor())["outcome"] == "dismissed"
        assert resolve_ambiguous(waiting, CONFIRMED)["outcome"] == "filed"  # can be undone


@pytest.mark.parametrize("wrong", [{"dismiss": "yes"}, {"dismiss": 1}, {"dismiss": True, "amount_demanded": "1.00"}])
def test_dismissing_is_explicit(waiting, wrong):
    with pytest.raises(IngestError, match="dismiss"):
        resolve_ambiguous(waiting, wrong)
    assert queries.query_bills()["awaiting_review"]["count"] == 1


def test_an_answer_can_name_every_field():
    extra = {
        "delivered",
        "bill_id",
        "new_bill",
        "duplicate_of",
        "charges",
        "new_transfer",
        "dismiss",
        "single_bill",
        "credit_note",
        "batch_defaults",
        "another_one",
        "replacement_for",
        "david_pays",
        "paid_to",
    }
    hints = {"recipient", "third_party", "copy_mark"}
    assert set(Correction.model_fields) - extra == set(ExtractedFields.model_fields) - {"decisions"} - hints


# --- The saved review states ------------------------------------------------------------------


def threads() -> set[str]:
    with sqlite3.connect(config.checkpoint_path()) as connection:
        return {row[0] for row in connection.execute("select distinct thread_id from checkpoints")}


def test_nothing_is_left_in_the_checkpoint_file_after_filing(inbox):
    ingest_file(make_pdf(inbox / "a.pdf"), extractor=extractor())
    connection = sqlite3.connect(config.checkpoint_path())
    for table in ("checkpoints", "writes"):
        assert connection.execute(f"select count(*) from {table}").fetchone() == (0,)
    connection.close()
    for path in config.state_dir().glob("checkpoints*"):
        assert b"ZX-4711" not in path.read_bytes()


def test_an_abandoned_review_state_is_removed_but_not_a_running_or_pending_one(waiting, inbox, monkeypatch):
    with monkeypatch.context() as patch:  # the process dies in the middle of an ingest
        patch.setattr(ingest, "_forget", lambda graph, item_id: None)
        with pytest.raises(ExtractionServiceError):
            ingest_file(make_pdf(inbox / "2.pdf"), extractor=extractor(ExtractionServiceError("x")))
    assert len(threads()) == 2
    ingest_file(make_pdf(inbox / "3.pdf"), extractor=extractor(B()))
    assert len(threads()) == 2  # may still be running
    monkeypatch.setattr(ingest, "ABANDONED_AFTER", timedelta(0))
    ingest_file(make_pdf(inbox / "4.pdf"), extractor=extractor(B(number="D", reference="D", amount_demanded="4.00")))
    assert threads() == {waiting}
    assert resolve_ambiguous(waiting, CONFIRMED)["outcome"] == "filed"


@pytest.mark.parametrize("index", [None, "[]"])
def test_review_states_survive_a_reset_index(waiting, inbox, monkeypatch, index):
    monkeypatch.setattr(ingest, "ABANDONED_AFTER", timedelta(0))
    path = config.pending_review_path()
    saved = path.read_bytes()
    path.unlink() if index is None else path.write_text(index, encoding="utf-8")
    ingest_file(make_pdf(inbox / "2.pdf"), extractor=extractor(B()))
    path.write_bytes(saved)
    assert resolve_ambiguous(waiting, CONFIRMED)["outcome"] == "filed"


def test_review_states_survive_work_in_another_data_folder(waiting, monkeypatch, tmp_path):
    monkeypatch.setattr(ingest, "ABANDONED_AFTER", timedelta(0))
    with monkeypatch.context() as patch:
        other = tmp_path / "other"
        patch.setenv("CHRISTEL_ONEDRIVE_ROOT", str(other))
        ingest_file(make_pdf(other / "inbox_test/8.pdf"), extractor=extractor(UNSURE))  # so that an index exists there
        ingest_file(make_pdf(other / "inbox_test/9.pdf"), extractor=extractor(B()))
    assert resolve_ambiguous(waiting, CONFIRMED)["outcome"] == "filed"


def test_a_kept_review_state_goes_once_its_scan_is_filed(waiting, inbox, monkeypatch):
    config.pending_review_path().write_text("[]", encoding="utf-8")
    assert ingest_file(inbox / "a.pdf", extractor=extractor())["outcome"] == "filed"
    monkeypatch.setattr(ingest, "ABANDONED_AFTER", timedelta(0))
    assert threads() == {waiting}
    ingest_file(make_pdf(inbox / "2.pdf"), extractor=extractor(B()))
    assert threads() == set()


# --- Scans that Claude cannot read -------------------------------------------------------------


def test_a_rejected_scan_is_queued_once(inbox):
    make_pdf(inbox / "1.pdf")
    make_pdf(inbox / "2.pdf")
    client = FakeClient(DocumentRejectedError("The PDF is 23 MB"), output())
    for calls in (2, 2):
        result = run_batch_ingest(inbox, extractor=Extractor(client))
        assert result["counts"]["pending_review"] == 1 and result["stopped"] is None
        assert len(client.calls) == calls  # no escalation: another model has the same limits
    [item] = ingest.list_pending_review()
    assert "cannot read this PDF: The PDF is 23 MB" in item["reason"] and (inbox / "1.pdf").exists()


def test_a_rejected_scan_is_entered_by_hand_or_dismissed(inbox):
    def rejected(name):
        refuse = extractor(DocumentRejectedError("too big"))
        return ingest_file(make_pdf(inbox / f"{name}.pdf"), extractor=refuse)["pending_id"]

    item = rejected(1)
    [listed] = ingest.list_pending_review()
    asked = {question["field"] for question in listed["questions"]}
    assert asked == {"category", "addressee", "role", "issuer", "amount_demanded", "issued"}
    with pytest.raises(IngestError, match="amount_demanded"):
        resolve_ambiguous(item, {"category": "bill", "addressee": "david"})
    typed = dict(category="bill", addressee="david", role="invoice", issuer="X", amount_demanded="3.00", issued="2026-01-01")
    filed = resolve_ambiguous(item, typed)
    assert filed["outcome"] == "filed" and any("no invoice number" in warning for warning in filed["warnings"])
    assert resolve_ambiguous(rejected(2), {"category": "paper", "addressee": "david", "title": "Pass"})["outcome"] == "filed"
    assert resolve_ambiguous(rejected(3), {"dismiss": True})["outcome"] == "dismissed"


def test_a_rejected_second_reading_gives_a_readable_question(inbox):
    script = extractor(output(confidence=0.4), DocumentRejectedError("too big"))
    reason = ingest_file(make_pdf(inbox / "1.pdf"), extractor=script)["reason"]
    assert "(," not in reason and "too big" in reason


# --- Privacy -------------------------------------------------------------------------------------


def test_errors_and_logs_contain_no_document_values(inbox, caplog, monkeypatch):
    file(B())
    database = config.documents_json_path()
    good = database.read_text("utf-8")
    database.write_text(good.replace('"bill_medical"', '"Geheime Diagnose"', 1), "utf-8")
    with pytest.raises(store.StoreError) as error:
        store.load()
    assert "category" in str(error.value) and "Geheim" not in str(error.value)
    database.write_text(good, "utf-8")

    with pytest.raises(IngestError) as error:
        resolve_ambiguous("00000000-0000-4000-8000-000000000000", {"amount_demanded": ["Geheim"]})
    assert "Geheim" not in str(error.value)

    monkeypatch.setattr(ingest, "_place", fail(ValueError("Geheime Diagnose")))
    make_pdf(inbox / "1.pdf")
    with caplog.at_level("DEBUG", logger="christel"):
        result = run_batch_ingest(inbox, extractor=extractor())
    assert result["counts"] == {"failed": 1} and "ValueError" in caplog.text
    assert "Geheim" not in caplog.text + str(result)


def test_paying_afterwards_changes_no_filed_pdf():
    from tests.helpers import pdf_hashes

    first, files = file(), pdf_hashes()
    mutations.mark_paid([{"bill": first.id, "everything_open": True}], date(2026, 6, 1))
    assert pdf_hashes() == files
