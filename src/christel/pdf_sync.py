"""Embedded PDF metadata and the invisible text layer. The JSON database is authoritative."""

from __future__ import annotations

import errno
import io
import json
import os
import re
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

import pikepdf
import pypdfium2
from pikepdf import Dictionary, Name

from christel import atomic
from christel.errors import PdfError, StoreError, describe

NAMESPACE = "https://christel.invalid/ns/1.0/"
IMAGE_PIXELS = 1568  # the longest side that Claude looks at without shrinking it
_FONT = Name("/ChristelText")
_MARKER = "/ChristelTextLayer"
_TEXT_OPERATORS = {"Tj", "TJ", "'", '"'}
_CONTROL = re.compile(r"[\x00-\x1f\x7f\ufffe\uffff]+")


Source = Path | bytes  # a file, or the content of one that was read and checked before


def _name(source: Source) -> str:
    return source.name if isinstance(source, Path) else "The PDF"


@contextmanager
def _open(source: Source) -> Iterator[pikepdf.Pdf]:
    name = _name(source)
    try:
        # No recovery: a "recovered" truncated scan can silently lack pages.
        pdf = pikepdf.open(
            source if isinstance(source, Path) else io.BytesIO(source), attempt_recovery=False
        )
    except pikepdf.PasswordError:
        raise PdfError(f"{name} is password-protected; remove the password and try again.") from None
    except pikepdf.PdfError as exc:
        raise PdfError(f"{name} is damaged or incomplete, or not a PDF at all. Scan it again.") from exc
    except OSError as exc:
        raise PdfError(f"{name} cannot be opened: {describe(exc)}") from exc
    with pdf:
        if pdf.is_encrypted:
            raise PdfError(f"{name} is encrypted; save an unprotected copy and try again.")
        yield pdf


def page_count(source: Source) -> int:
    """Number of pages; raises PdfError for an encrypted, damaged or empty file."""
    with _open(source) as pdf:
        try:
            count = len(pdf.pages)
        except pikepdf.PdfError as exc:
            raise PdfError(f"{_name(source)} is damaged: its pages cannot be read.") from exc
    if count == 0:
        raise PdfError(f"{_name(source)} has no pages.")
    return count


# --- Text ------------------------------------------------------------------


def _instructions(container) -> list:
    try:
        return list(pikepdf.parse_content_stream(container))
    except (pikepdf.PdfError, pikepdf.PdfParsingError, TypeError) as exc:
        raise PdfError("The PDF is damaged: a page's content cannot be read.") from exc


def _strings(operands) -> Iterator[bytes]:
    for operand in operands:
        if isinstance(operand, pikepdf.Array):
            yield from _strings(operand)
        elif isinstance(operand, pikepdf.String):
            yield bytes(operand)


def _shows_text(container, resources, seen: set) -> bool:
    for instruction in _instructions(container):
        if str(instruction.operator) in _TEXT_OPERATORS:
            if any(text.strip(b" \0") for text in _strings(instruction.operands)):
                return True
    for form in ((resources or {}).get("/XObject") or {}).values():
        if form.get("/Subtype") != "/Form" or form.objgen in seen:
            continue
        seen.add(form.objgen)
        if _shows_text(form, form.get("/Resources"), seen):
            return True
    return False


def _pdf_has_text(pdf: pikepdf.Pdf) -> bool:
    return any(_shows_text(page, page.resources, set()) for page in pdf.pages)


def has_text(source: Source) -> bool:
    with _open(source) as pdf:
        return _pdf_has_text(pdf)


def _encode(text: str) -> bytes:
    """cp1252 (umlauts, ß, €); other letters lose their accents, the rest become '?'."""
    out = bytearray()
    for char in unicodedata.normalize("NFC", text):
        try:
            out += char.encode("cp1252")
        except UnicodeEncodeError:
            base = unicodedata.normalize("NFKD", char).encode("ascii", "ignore")
            out += base or b"?"
    return bytes(out)


def _add_text_layer(pdf: pikepdf.Pdf, texts: list[str]) -> None:
    count = len(pdf.pages)
    texts = texts[: count - 1] + ["\n".join(texts[count - 1 :])]
    texts += [""] * (count - len(texts))  # pages the model left out get no text layer
    font = pdf.make_indirect(
        Dictionary(
            Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica, Encoding=Name.WinAnsiEncoding
        )
    )
    for page, text in zip(pdf.pages, texts, strict=True):
        lines = [_encode(_CONTROL.sub(" ", line).strip()) for line in text.splitlines()]
        lines = [line for line in lines if line]
        if not lines:
            continue
        x0, y0, x1, y1 = (float(value) for value in page.mediabox)
        width, height = abs(x1 - x0), abs(y1 - y0)
        left, top = min(x0, x1), max(y0, y1)
        step = min(12.0, height / (len(lines) + 1))
        parts = [f"{_MARKER} BMC q BT 3 Tr"]
        for number, line in enumerate(lines, start=1):
            size = min(step * 0.8, width / (0.6 * len(line)))
            parts.append(
                f"{_FONT} {size:.3f} Tf 1 0 0 1 {left:.3f} {top - number * step:.3f} Tm <{line.hex()}> Tj"
            )
        parts.append("ET Q EMC\n")
        page.add_resource(font, Name.Font, _FONT)
        page.contents_add("\n".join(parts).encode("ascii"), prepend=True)


def read_text_layer(path: Path) -> str:
    """The text written by `_add_text_layer`; empty for PDFs that came with their own text."""
    pages = []
    with _open(path) as pdf:
        for page in pdf.pages:
            lines, inside = [], False
            for instruction in _instructions(page):
                operator = str(instruction.operator)
                if operator == "BMC":
                    inside = inside or str(instruction.operands[0]) == _MARKER
                elif operator == "EMC":
                    inside = False
                elif inside and operator == "Tj":
                    lines.append(bytes(instruction.operands[0]).decode("cp1252"))
            pages.append("\n".join(lines))
    return "\n\n".join(pages).strip()


# --- Metadata --------------------------------------------------------------


class Stamp(NamedTuple):
    """What a filed PDF carries besides its text: one JSON record, and a title that viewers show."""

    id: UUID
    title: str
    record: str


_RECORD = f"{{{NAMESPACE}}}record"


def _set_metadata(pdf: pikepdf.Pdf, stamp: Stamp) -> None:
    with pdf.open_metadata(set_pikepdf_as_editor=False) as meta:
        meta.register_xml_namespace(NAMESPACE, "christel")
        meta["dc:title"] = _CONTROL.sub(" ", stamp.title)
        for key in [key for key in meta if key.startswith(f"{{{NAMESPACE}}}")]:
            del meta[key]
        meta[_RECORD] = _CONTROL.sub(" ", stamp.record)


class Embedded(NamedTuple):
    id: UUID
    checksum: str


def _properties(path: Path) -> dict[str, str]:
    with _open(path) as pdf, pdf.open_metadata() as meta:
        return {key: str(meta[key]) for key in meta if key.startswith(f"{{{NAMESPACE}}}")}


def read_id(path: Path) -> Embedded | None:
    """Which PDF this is, and the checksum of its scan; None if it does not say."""
    raw = read_record(path)
    if raw is None:
        return None
    try:
        record = json.loads(raw)
        entry = record.get("letter") or record["paper"]
        replaced = [change["new"] for change in record["corrections"] if change["field"] == "checksum"]
        return Embedded(UUID(entry["id"]), [entry["checksum"], *replaced][-1])
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PdfError(f"The record embedded in {path.name} is invalid.") from None


def read_record(path: Path) -> str | None:
    """The embedded JSON. Apart from the id, use it for recovery only: the database is authoritative."""
    return _properties(path).get(_RECORD)


def _is_up_to_date(path: Path, stamp: Stamp) -> bool:
    return _properties(path) == {_RECORD: _CONTROL.sub(" ", stamp.record)}


def _save_checked(pdf: pikepdf.Pdf, tmp: Path, stamp: Stamp) -> None:
    """Save and read back, so that a bad write never replaces or outlives a good file."""
    pages = len(pdf.pages)
    buffer = io.BytesIO()  # given a path, pikepdf would add a long temporary name of its own
    pdf.save(buffer)
    tmp.write_bytes(buffer.getvalue())
    if page_count(tmp) != pages or read_record(tmp) != _CONTROL.sub(" ", stamp.record):
        raise PdfError("Writing the PDF failed verification.")
    atomic.fsync(tmp)


@contextmanager
def _write_errors(path: Path) -> Iterator[None]:
    try:
        yield
    except FileExistsError:
        raise
    except PermissionError as exc:
        raise PdfError(f"{path.name} cannot be written; is it open in a PDF viewer? ({describe(exc)})") from exc
    except (OSError, pikepdf.PdfError) as exc:
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:  # would hit every other file too
            raise StoreError(f"The disk is full, so {path.name} cannot be written. Make room, then do it again.") from exc
        raise PdfError(f"{path.name} cannot be written: {describe(exc)}") from exc


def sync_metadata(path: Path, stamp: Stamp) -> None:
    """Replace the embedded metadata of a filed PDF, unless it is right. Page content is untouched."""
    if not path.exists():
        raise PdfError(f"The filed PDF {path} is missing.")
    if _is_up_to_date(path, stamp):
        return
    with _write_errors(path), atomic.temp_beside(path) as tmp:
        owner = read_id(path)
        if owner is not None and owner.id != stamp.id:
            raise PdfError(
                f"{path.name} belongs to another document ({owner.id}); it was not changed. "
                "Check which of the two records is right."
            )
        with _open(path) as pdf:
            _set_metadata(pdf, stamp)
            _save_checked(pdf, tmp, stamp)
        atomic.retry_locked(lambda: os.replace(tmp, path))


def write_filed_pdf(source: Source, target: Path, stamp: Stamp, texts: list[str] | None, replace: bool = False) -> None:
    """Create the archived copy of `source`. Raises FileExistsError rather than overwriting, unless
    `replace` says that the file there is our own copy of the same scan."""
    with _write_errors(target), atomic.temp_beside(target) as tmp:
        with _open(source) as pdf:
            if texts and not _pdf_has_text(pdf):
                _add_text_layer(pdf, texts)
            _set_metadata(pdf, stamp)
            _save_checked(pdf, tmp, stamp)
        if replace:
            atomic.retry_locked(lambda: os.replace(tmp, target))
        else:
            atomic.publish_new(tmp, target)


# --- Page images ---------------------------------------------------------------------


def render_page(source: Source, number: int, limit: int) -> bytes:
    """One page (from 1) as a JPEG of at most `limit` bytes, as sharp as that allows."""
    try:
        document = pypdfium2.PdfDocument(source if isinstance(source, bytes) else source.read_bytes())
    except (pypdfium2.PdfiumError, OSError) as exc:
        raise PdfError(f"{_name(source)} cannot be shown: {describe(exc)}") from exc
    try:
        page = document[number - 1]
        longest = max(page.get_size())
        image = page.render(scale=IMAGE_PIXELS / longest).to_pil().convert("RGB")
    except pypdfium2.PdfiumError as exc:
        raise PdfError(f"Page {number} of {_name(source)} cannot be shown.") from exc
    finally:
        document.close()
    for size in (1.0, 0.85, 0.7, 0.55, 0.4):
        smaller = image.resize((round(image.width * size), round(image.height * size))) if size < 1 else image
        for quality in (80, 60, 45):
            buffer = io.BytesIO()
            smaller.save(buffer, "JPEG", quality=quality, optimize=True)
            if buffer.tell() <= limit:
                return buffer.getvalue()
    raise PdfError(f"Page {number} of {_name(source)} is too large to be shown.")


# --- Copies for other people -------------------------------------------------


def _remove_text_layer(pdf: pikepdf.Pdf) -> None:
    """Undo `_add_text_layer`: our own content stream and font, nothing else."""
    for page in pdf.pages:
        contents = page.obj.get("/Contents")
        if isinstance(contents, pikepdf.Array):
            for number in reversed(range(len(contents))):
                if contents[number].read_bytes().startswith(f"{_MARKER} BMC".encode()):
                    del contents[number]
        fonts = page.resources.get("/Font")
        if fonts is not None and _FONT in fonts:
            del fonts[_FONT]


def _layer_left(pdf: pikepdf.Pdf) -> bool:
    return any(
        str(operand) == _MARKER
        for page in pdf.pages
        for instruction in _instructions(page)
        if str(instruction.operator) == "BMC"
        for operand in instruction.operands
    )


def _metadata_left(data: bytes) -> bool:
    with _open(data) as pdf:
        if _layer_left(pdf):
            return True
        if "/Metadata" in pdf.Root or "/Info" in pdf.trailer:
            return True
        streams = (obj for obj in pdf.objects if isinstance(obj, pikepdf.Stream))
        return any(
            obj.get("/Type") == "/Metadata" and NAMESPACE.encode() in obj.read_bytes() for obj in streams
        )


def copy_without_metadata(path: Path) -> bytes:
    """A copy of a filed PDF without tags, notes, status, title or our text layer. The file is only read.

    The same file always gives the same bytes, so a preview can be compared with what is sent.
    """
    with _open(path) as pdf:
        pages = len(pdf.pages)
        for holder, key in ((pdf.Root, "/Metadata"), (pdf.trailer, "/Info")):
            if key in holder:
                del holder[key]
        _remove_text_layer(pdf)
        buffer = io.BytesIO()
        pdf.save(buffer, deterministic_id=True)
    data = buffer.getvalue()
    if page_count(data) != pages or _metadata_left(data):
        raise PdfError(f"No clean copy of {path.name} could be made.")
    return data
