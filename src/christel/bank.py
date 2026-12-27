"""IBAN and BIC checks. A wrong digit must never reach a transfer."""

from __future__ import annotations

import re

_LENGTHS = {
    "AD": 24, "AT": 20, "BE": 16, "BG": 22, "CH": 21, "CY": 28, "CZ": 24, "DE": 22, "DK": 18, "EE": 20,
    "ES": 24, "FI": 18, "FR": 27, "GB": 22, "GR": 27, "HR": 21, "HU": 28, "IE": 22, "IS": 26, "IT": 27,
    "LI": 21, "LT": 20, "LU": 20, "LV": 21, "MC": 27, "MT": 31, "NL": 18, "NO": 15, "PL": 28, "PT": 25,
    "RO": 24, "SE": 24, "SI": 19, "SK": 24, "SM": 27,
}  # fmt: skip
_BIC = re.compile(r"[A-Z]{4}[A-Z]{2}[A-Z0-9]{2}([A-Z0-9]{3})?")


def normalize(text: str) -> str:
    """Without spaces, a leading label and lower case."""
    return re.sub(r"[\s\u00a0.-]", "", re.sub(r"^\s*(IBAN|BIC)\b[\s:.]*", "", text, flags=re.IGNORECASE)).upper()


def why_invalid_iban(text: str) -> str | None:
    iban = normalize(text)
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]+", iban):
        return "it does not have the form of an IBAN"
    length = _LENGTHS.get(iban[:2])
    if length is None:
        return f"{iban[:2]} is not a country that takes part in SEPA"
    if len(iban) != length:
        return f"it has {len(iban)} characters, but an IBAN from {iban[:2]} has {length}"
    if iban[:2] in ("DE", "AT") and not iban[2:].isdigit():
        return "it has a letter where only digits can be"
    digits = "".join(str(int(char, 36)) for char in iban[4:] + iban[:4])
    if int(digits) % 97 != 1 or not 2 <= int(iban[2:4]) <= 98:
        return "its check digits are wrong, so at least one character is"
    return None


def valid_bic(text: str) -> bool:
    return bool(_BIC.fullmatch(normalize(text)))


def grouped(iban: str) -> str:
    """In groups of four, as printed on bills."""
    return " ".join(iban[start : start + 4] for start in range(0, len(iban), 4))
