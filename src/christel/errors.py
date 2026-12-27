from __future__ import annotations

import traceback

from pydantic import ValidationError


class ChristelError(Exception):
    """An anticipated failure whose message is meant to be shown to David."""


class ConfigError(ChristelError, RuntimeError):
    """A setting is missing or invalid."""


class StoreError(ChristelError):
    """The JSON database cannot be read, locked or written."""


class PdfError(ChristelError):
    """A PDF is encrypted, damaged, or cannot be written."""


class ExtractionServiceError(ChristelError):
    """The Claude API is unusable (login, network, billing); says nothing about a document."""


class DocumentRejectedError(ChristelError):
    """The API refuses this particular document (for example, too many pages)."""


class IngestError(ChristelError):
    """One document cannot be ingested."""


class MutationError(ChristelError):
    """A requested change is invalid; nothing was changed."""


class EmailError(ChristelError):
    """The insurer email was refused or failed."""


class QueryError(ChristelError):
    """A requested document does not exist."""


# Error messages and logs name fields, never what is in them: these are medical records.


def invalid_fields(exc: ValidationError) -> str:
    """Which fields are invalid and why, without their values."""
    errors = exc.errors(include_input=False, include_context=False, include_url=False)
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'record'} ({e['type']})" for e in errors)


def explain(exc: ValidationError) -> str:
    """For someone who can correct the input: which fields, and what they should be, in words."""
    problems = []
    for error in exc.errors(include_input=False, include_context=False, include_url=False):
        place = ".".join(map(str, error["loc"]))
        problems.append(f"{place or 'input'}: {error['msg'].removeprefix('Value error, ')}")
    return "; ".join(problems)


def describe(exc: BaseException) -> str:
    """The message of an anticipated error; only the kind of any other one."""
    if isinstance(exc, ChristelError):
        return str(exc)
    if isinstance(exc, ValidationError):
        return invalid_fields(exc)
    if isinstance(exc, OSError) and exc.strerror:
        return f"{type(exc).__name__}: {exc.strerror}"
    return type(exc).__name__


def trace(exc: BaseException) -> str:
    """For the log: where it happened, without the message."""
    return f"{type(exc).__name__}\n{''.join(traceback.format_tb(exc.__traceback__))}"
