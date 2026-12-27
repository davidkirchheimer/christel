"""Names and numbers: comparing those that are written differently each time, and naming files."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from datetime import date

_NOISE = set("ag co der die dr e ev fur gbr gmbh kg med mbh praxis prof se und v".split())


def _ascii(text: str) -> str:
    text = text.casefold().replace("ß", "ss")
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def normalize_identifier(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", _ascii(text or ""))


def only_one(text: str | None) -> str | None:
    """The invoice number that a letter names, unless it names several."""
    return text if len(several(text)) == 1 else None


_BETWEEN_NUMBERS = re.compile(r"\s*(?:[,;+&]|\bund\b)\s*|\s+/\s+")
_A_DATE = re.compile(r"(?:vom\s+)?\d{1,2}\.\s?\d{1,2}\.\s?\d{2,4}")


def several(text: str | None) -> list[str]:
    """The invoice numbers in one field, since a letter can combine several bills: "A-1, A-2"."""
    parts = [part.strip() for part in _BETWEEN_NUMBERS.split(text or "")]
    found = [part for part in parts if re.search(r"\d", part) and not _A_DATE.fullmatch(part)]
    return found if len(found) > 1 else [text] if text else []


def _words(name: str) -> list[str]:
    """Lower case, with Müller, Mueller and Muller all written the same."""
    return re.findall(r"[a-z0-9]+", re.sub(r"([aou])e", r"\1", _ascii(name)))


def vendor_key(vendor: str) -> str:
    return "".join(_words(vendor))


def _parts(vendor: str) -> set[str]:
    """Every run of neighbouring words written as one, so that spaces and hyphens don't matter."""
    words = _words(vendor)
    runs = (words[i:j] for i in range(len(words)) for j in range(i + 1, len(words) + 1))
    return {"".join(run) for run in runs if not _NOISE.issuperset(run)}


def similar_vendor(a: str, b: str) -> bool:
    """Could they be the same? One shared word is enough, so this may only lead to a question."""
    return bool(_parts(a) & _parts(b)) or vendor_key(a) == vendor_key(b)


def same_vendor(a: str, b: str) -> bool:
    """Are they the same, as far as names tell? Klinikum Köln and Stadtwerke Köln are not."""
    short, long = sorted(([w for w in _words(name) if w not in _NOISE] for name in (a, b)), key=len)
    if not short:
        return vendor_key(a) == vendor_key(b)
    if "".join(short) in _parts(a) & _parts(b):
        return True

    def alike(one: str, other: str) -> bool:  # Zahnarzt, Zahnarztpraxis
        return one == other or (min(len(one), len(other)) >= 5 and (one.startswith(other) or other.startswith(one)))

    return all(any(alike(word, other) for other in long) for word in short)


# --- Files and folders. `filing.fitting` keeps a path below the 260 characters that Windows allows. ---

_LEGAL_FORMS = re.compile(
    r"\b(?:gGmbH|GmbH|mbH|GbR|OHG|PartG|mbB|KGaA)\b"
    r"|(?:(?:\s*[&+]\s*|\s+)(?:Co\.?|KG|AG|UG|SE|eG|e\.\s?G\.|e\.?\s?V\.?|e\.?\s?K\.?|Ltd\.?|Inc\.?)"
    r"|\s*\(haftungsbeschränkt\))+\s*$",
    re.IGNORECASE,
)


def slug(text: str | None, limit: int = 60) -> str:
    """A safe file name part: only a-z, 0-9 and '-', so no path can be smuggled in."""
    text = (text or "").casefold()
    for umlaut, plain in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(umlaut, plain)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if len(text) > limit:
        cut = text[: limit + 1].rfind("-")
        text = text[: cut if cut >= limit // 2 else limit]  # between two words if possible
    return text.rstrip("-") or "unknown"


def _without_legal_form(name: str) -> str:
    shorter = _LEGAL_FORMS.sub(" ", _LEGAL_FORMS.sub(" ", name).strip())
    return shorter if re.search(r"\w", shorter) else name


LONGEST = 40  # of company names and titles


def letter_name(issued: date, issuer: str, role: str, number: str | None, limit: int = LONGEST) -> str:
    """`number` only if it is the letter's own."""
    parts = [issued.isoformat(), slug(_without_legal_form(issuer), limit), role.replace("_", "-")]
    return "_".join(parts + ([slug(number, 25)] if number else []))


def paper_name(on: date | None, issuer: str | None, title: str, limit: int = LONGEST) -> str:
    sender = [slug(_without_legal_form(issuer), limit)] if issuer else []
    return "_".join([on.isoformat() if on else "undated", *sender, slug(title, limit)])


def folder_name(creditor: str, number: str | None, issued: date, limit: int = LONGEST) -> str:
    """`number` is the invoice number if it is known, else the first letter's."""
    return f"{slug(_without_legal_form(creditor), limit)}_{slug(number, 25) if number else issued.isoformat()}"


def numbered(name: str) -> Iterator[str]:
    """The name itself, then name_2, name_3 ..."""
    yield name
    yield from (f"{name}_{attempt}" for attempt in range(2, 1000))
