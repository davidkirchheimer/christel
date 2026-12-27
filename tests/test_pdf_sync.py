import io
import json
import shutil
import subprocess
from uuid import uuid4

import pikepdf
import pytest
from PIL import Image

from christel import config, filing, mutations, pdf_sync, store
from christel.errors import PdfError
from tests.helpers import INVOICE, file, make_pdf, paper, scan

GERMAN = "Größe: Äpfel, Öl & Übermaß\n1.234,56 € – „Straße“"


@pytest.fixture
def stamp():
    bill = file(INVOICE, tags=["inheritance"])
    return filing.stamp(store.load(), bill.letters[0].id)


def write(tmp_path, stamp, texts, source=None):
    source = source or make_pdf(tmp_path / "scan.pdf", pages=2)
    target = tmp_path / "out" / "filed.pdf"
    pdf_sync.write_filed_pdf(source, target, stamp, texts)
    return target


def test_text_layer_is_extractable_and_invisible(tmp_path, stamp):
    target = write(tmp_path, stamp, [GERMAN, "Seite (zwei) \\ Ende"])
    text = pdf_sync.read_text_layer(target)
    assert GERMAN in text and "Seite (zwei) \\ Ende" in text
    with pikepdf.open(target) as pdf:
        assert b"3 Tr" in pdf.pages[0].Contents[0].read_bytes()


def test_the_page_looks_the_same_afterwards(tmp_path, stamp):
    source = make_pdf(tmp_path / "scan.pdf", pages=2)
    target = write(tmp_path, stamp, [GERMAN, GERMAN], source)
    for page in (1, 2):
        images = [Image.open(io.BytesIO(pdf_sync.render_page(path, page, 95_000))) for path in (source, target)]
        assert images[0].tobytes() == images[1].tobytes()


@pytest.mark.skipif(not shutil.which("pdftotext"), reason="pdftotext not installed")
def test_independent_tool_reads_the_text_layer(tmp_path, stamp):
    target = write(tmp_path, stamp, [GERMAN])
    done = subprocess.run(["pdftotext", "-enc", "UTF-8", str(target), "-"], capture_output=True, check=True)
    text = done.stdout.decode("utf-8")
    for word in ("Größe", "Äpfel", "Öl", "Übermaß", "1.234,56 €", "Straße"):
        assert word in text


def test_characters_outside_the_font_degrade_gracefully(tmp_path, stamp):
    assert pdf_sync.read_text_layer(write(tmp_path, stamp, ["ńódz 漢"])) == "nódz ?"


def test_syncing_again_never_stacks_text(tmp_path, stamp):
    target = write(tmp_path, stamp, [GERMAN])
    before = pdf_sync.read_text_layer(target)
    for number in range(3):
        pdf_sync.sync_metadata(target, stamp._replace(title=f"name {number}", record=stamp.record + " " * (number + 1)))
    assert pdf_sync.read_text_layer(target) == before
    again = tmp_path / "again.pdf"
    pdf_sync.write_filed_pdf(target, again, stamp, ["other text"])
    assert pdf_sync.read_text_layer(again) == before


def test_pdf_with_its_own_text_gets_metadata_only(tmp_path, stamp):
    source = make_pdf(tmp_path / "digital.pdf", text="Rechnung")
    assert pdf_sync.has_text(source)
    target = write(tmp_path, stamp, ["transcription"], source)
    assert pdf_sync.read_text_layer(target) == ""
    with pikepdf.open(source) as a, pikepdf.open(target) as b:
        assert len(a.pages[0].Contents) == len(b.pages[0].Contents)
    assert pdf_sync.read_record(target) == stamp.record


def test_text_inside_a_form_counts_as_text(tmp_path):
    path = tmp_path / "form.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page()
    form = pdf.make_stream(b"BT (Hallo) Tj ET", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
    page.add_resource(form, pikepdf.Name.XObject, pikepdf.Name("/Fm0"))
    pdf.save(path)
    assert pdf_sync.has_text(path)


def test_metadata_follows_the_database(tmp_path, stamp):
    target = write(tmp_path, stamp, None)
    newer = stamp.record.replace("2026-12-12", "2026-12-24")
    assert newer != stamp.record
    pdf_sync.sync_metadata(target, stamp._replace(record=newer))
    assert pdf_sync.read_record(target) == newer


def test_the_hidden_json_is_only_about_this_pdf():
    """What David decided: no other letters, charges, transfers, reclaims or refunds."""
    from datetime import date

    first = file(INVOICE)
    mutations.mark_paid([{"bill": first.id, "amount": "100.00"}], date(2026, 12, 20))
    path = config.resolve_filed_path(store.load().filed_path(first.letters[0].id))
    hidden = json.loads(pdf_sync.read_record(path))
    assert set(hidden) == {"bill", "category", "addressee", "letter", "corrections"}
    assert hidden["bill"] == str(first.id)
    letter = hidden["letter"]
    assert letter["pay_to"] == {"payee": None, "iban": INVOICE["iban"], "bic": None, "reference": "PG-2026-0815"}
    assert (letter["role"], letter["amount_demanded"], letter["due"]) == ("invoice", "184.50", "2026-12-12")
    assert not {"charges", "transfers", "references", "folder", "paid"} & (set(hidden) | set(letter))


def test_a_paper_carries_its_own_values():
    found = scan(paper(object_by="2024-04-01"))["document"]
    hidden = json.loads(pdf_sync.read_record(config.resolve_filed_path(found["filed_path"])))
    assert set(hidden) == {"category", "addressee", "paper", "corrections"}
    assert (hidden["paper"]["title"], hidden["paper"]["object_by"]) == ("Testament", "2024-04-01")


def test_existing_target_is_never_overwritten(tmp_path, stamp):
    target = write(tmp_path, stamp, None)
    before = target.read_bytes()
    with pytest.raises(FileExistsError):
        write(tmp_path, stamp, None)
    assert target.read_bytes() == before
    assert list(target.parent.iterdir()) == [target]


def test_failed_save_leaves_the_old_file(tmp_path, stamp, monkeypatch):
    target = write(tmp_path, stamp, None)
    before = target.read_bytes()
    monkeypatch.setattr(pdf_sync, "read_record", lambda path: None)
    with pytest.raises(PdfError, match="verification"):
        pdf_sync.sync_metadata(target, stamp._replace(record=stamp.record + " "))
    assert target.read_bytes() == before
    assert list(target.parent.iterdir()) == [target]


def test_a_written_pdf_with_missing_pages_is_not_published(monkeypatch, tmp_path, stamp):
    data = make_pdf(tmp_path / "s.pdf", pages=2).read_bytes()
    monkeypatch.setattr(pdf_sync, "page_count", lambda path: 1)
    with pytest.raises(PdfError, match="verification"):
        pdf_sync.write_filed_pdf(data, tmp_path / "t.pdf", stamp, None)
    assert not (tmp_path / "t.pdf").exists()


@pytest.mark.parametrize("user", ["", "secret"])
def test_encrypted_pdf_is_reported(tmp_path, user):
    path = make_pdf(tmp_path / "a.pdf")
    with pikepdf.open(path) as pdf:
        pdf.save(tmp_path / "locked.pdf", encryption=pikepdf.Encryption(owner="o", user=user))
    with pytest.raises(PdfError, match="password-protected|encrypted"):
        pdf_sync.page_count(tmp_path / "locked.pdf")


def test_damaged_pdf_is_reported(tmp_path):
    good = make_pdf(tmp_path / "a.pdf").read_bytes()
    for name, data in {"cut.pdf": good[: len(good) // 2], "junk.pdf": b"hello", "empty.pdf": b""}.items():
        (tmp_path / name).write_bytes(data)
        with pytest.raises(PdfError, match=f"{name} is damaged") as error:
            pdf_sync.page_count(tmp_path / name)
        assert "BytesIO" not in str(error.value) and "0x" not in str(error.value)


def test_missing_filed_pdf_is_reported(tmp_path, stamp):
    with pytest.raises(PdfError, match="missing"):
        pdf_sync.sync_metadata(tmp_path / "gone.pdf", stamp)


def test_metadata_is_never_written_into_another_pdf(tmp_path, stamp):
    target = write(tmp_path, stamp, None)
    before = target.read_bytes()
    with pytest.raises(PdfError, match="another document"):
        other = uuid4()
        pdf_sync.sync_metadata(target, stamp._replace(id=other, record=stamp.record.replace(str(stamp.id), str(other))))
    assert target.read_bytes() == before


# --- Copies for the insurer ------------------------------------------------------------------


def test_copies_lose_our_text_layer_but_not_their_own(tmp_path, stamp):
    def contents(data):
        with pikepdf.open(data) as pdf:
            return [pikepdf.unparse_content_stream(pikepdf.parse_content_stream(page)) for page in pdf.pages]

    for number, text in enumerate((None, "Rechnung")):
        source = make_pdf(tmp_path / f"{number}.pdf", text=text, pages=2)
        filed = tmp_path / f"filed{number}.pdf"
        pdf_sync.write_filed_pdf(source.read_bytes(), filed, stamp, ["Geheime Abschrift", "Seite 2"])
        before = filed.read_bytes()
        copy = pdf_sync.copy_without_metadata(filed)
        assert filed.read_bytes() == before and contents(io.BytesIO(copy)) == contents(source)
        with pikepdf.open(io.BytesIO(copy)) as pdf:
            streams = b"".join(o.read_bytes() for o in pdf.objects if isinstance(o, pikepdf.Stream))
            assert b"hristel" not in streams + copy
            assert "/ChristelText" not in (pdf.pages[0].resources.get("/Font") or {})
        assert pdf_sync.has_text(copy) is bool(text)


@pytest.mark.parametrize("broken", ["_remove_text_layer", "_metadata_left"])
def test_a_copy_that_is_not_clean_is_not_used(tmp_path, stamp, monkeypatch, broken):
    filed = tmp_path / "filed.pdf"
    pdf_sync.write_filed_pdf(make_pdf(tmp_path / "scan.pdf"), filed, stamp, ["Geheime Abschrift"])
    monkeypatch.setattr(pdf_sync, broken, lambda _: True)
    with pytest.raises(PdfError, match="clean copy"):
        pdf_sync.copy_without_metadata(filed)


# --- Page images ------------------------------------------------------------------------------


def test_a_page_image_fits_the_limit(tmp_path):
    import random

    noise = Image.frombytes("RGB", (1200, 1700), random.Random(1).randbytes(1200 * 1700 * 3))
    noise.save(tmp_path / "noise.pdf")
    image = pdf_sync.render_page(tmp_path / "noise.pdf", 1, 200_000)
    assert len(image) <= 200_000 and image.startswith(b"\xff\xd8")
    with pytest.raises(PdfError, match="too large"):
        pdf_sync.render_page(tmp_path / "noise.pdf", 1, 1000)


