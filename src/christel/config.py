"""All settings and paths. The only module that knows about test and live mode."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from christel.errors import ConfigError
from christel.models import Addressee

load_dotenv()

_MODES = ("test", "live")
_ADDRESS = re.compile(r"[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+")
_PLACEHOLDER_NAMES = {"Dr. Erika Mustermann"}  # from .env.example
_PLACEHOLDER_ADDRESSES = {"claims@insurer.example", "you@example.com"}  # from .env.example


# Private settings that were taken out of the environment; see hide_private_settings.
_hidden: dict[str, str] = {}
_PRIVATE = re.compile(
    r"CHRISTEL_SMTP_.*|CHRISTEL_ANTHROPIC_API_KEY|CHRISTEL_TEST_EMAIL|CHRISTEL_HEALTH_INSURER_EMAIL|EMAIL_SIGNATURE_NAME"
    r"|(INSURER_EMAIL|INSURER_CONTRACT_NUMBER)_.*|[A-Z]+_FULL_NAME"
)


def hide_private_settings() -> None:
    """Move private settings out of the environment, which every subprocess inherits."""
    for name in list(os.environ):
        if _PRIVATE.fullmatch(name):
            _hidden[name] = os.environ.pop(name)


def _optional_env(name: str) -> str | None:
    """Blank values (`NAME=` in .env) count as missing."""
    value = os.environ.get(name, _hidden.get(name, "")).strip()
    return value or None


def _require_env(name: str) -> str:
    value = _optional_env(name)
    if value is None:
        raise ConfigError(
            f"Required environment variable {name!r} is not set. "
            "Copy .env.example to .env and fill it in."
        )
    return value


def mode() -> str:
    value = _optional_env("CHRISTEL_MODE") or "test"
    if value not in _MODES:
        raise ConfigError(f"CHRISTEL_MODE must be 'test' or 'live', not {value!r}.")
    return value


def _suffix() -> str:
    return "" if mode() == "live" else "_test"


# --- OneDrive data ---------------------------------------------------------


def onedrive_root() -> Path:
    return Path(_require_env("CHRISTEL_ONEDRIVE_ROOT"))


def data_dir() -> Path:
    return onedrive_root() / "data"


def documents_json_path() -> Path:
    return data_dir() / f"documents{_suffix()}.json"


def pending_review_path() -> Path:
    return data_dir() / f"pending_review{_suffix()}.json"


def inbox_dir() -> Path:
    return onedrive_root() / f"inbox{_suffix()}"


def archive_dir() -> Path:
    return onedrive_root() / f"archive{_suffix()}"


def archive_dir_for(category: str) -> Path:
    """`bill`, `bill_medical` or `paper`."""
    return archive_dir() / category


def to_filed_path(path: Path) -> str:
    """The form stored as `filed_path`: relative to the root, with '/'."""
    return path.relative_to(onedrive_root()).as_posix()


def resolve_filed_path(filed_path: str) -> Path:
    """Absolute path of a filed PDF; refuses anything outside the current mode's archive."""
    path = (onedrive_root() / filed_path).resolve()
    if not path.is_relative_to(archive_dir().resolve()):
        raise ConfigError(f"{filed_path!r} is not inside the {mode()}-mode archive {archive_dir()}.")
    return path


def is_in_inbox(path: Path) -> bool:
    return path.resolve().is_relative_to(inbox_dir().resolve())


def check_source_allowed(path: Path) -> None:
    """Refuse to ingest from the data tree, except from the current mode's inbox."""
    if path.resolve().is_relative_to(onedrive_root().resolve()) and not is_in_inbox(path):
        raise ConfigError(
            f"Refusing to ingest {path}: inside the christel data folder, only {inbox_dir()} "
            f"may be ingested in {mode()} mode."
        )


# --- Local state -----------------------------------------------------------


def state_dir() -> Path:
    # Not under AppData: Claude Desktop may redirect that to a private copy.
    configured = _optional_env("CHRISTEL_STATE_DIR")
    path = Path(configured) if configured else Path.home() / ".christel"
    if path.resolve().is_relative_to(onedrive_root().resolve()):
        raise ConfigError(f"CHRISTEL_STATE_DIR ({path}) must not be inside the OneDrive data folder.")
    return path


def _for_this_root(name: str) -> str:
    """Review states belong to one data folder; another one must not see or clean them up."""
    root = os.path.normcase(onedrive_root().resolve())
    return f"{name}{_suffix()}_{hashlib.sha256(root.encode()).hexdigest()[:8]}"


def checkpoint_path() -> Path:
    return state_dir() / f"{_for_this_root('checkpoints')}.sqlite"


def first_ingest_path() -> Path:
    """Exists while the very first documents are filed, when PDFs without a database are normal."""
    return state_dir() / f"{_for_this_root('first_ingest')}.marker"


def fingerprint_path() -> Path:
    """What the database looked like when this PC saved it last: a checksum, no data."""
    return state_dir() / f"{_for_this_root('fingerprint')}.json"


def lock_path() -> Path:
    return state_dir() / f"documents{_suffix()}.lock"


def outbox_path() -> Path:
    """Insurer mails that were started but not yet recorded in the database."""
    # Beside the database, not in the state folder: losing it would allow a second mail.
    return data_dir() / f"outbox{_suffix()}.json"


# --- Claude ----------------------------------------------------------------


def claude_oauth_token() -> str | None:
    """David's subscription token; None means the machine's own Claude login is used."""
    return _optional_env("CLAUDE_CODE_OAUTH_TOKEN")


def anthropic_api_key() -> str | None:
    """Only this name counts: a key that lies about elsewhere must never cost money unnoticed."""
    return _optional_env("CHRISTEL_ANTHROPIC_API_KEY")


def weak_model() -> str:
    return _optional_env("CHRISTEL_WEAK_MODEL") or "claude-haiku-5-5"


def strong_model() -> str:
    return _optional_env("CHRISTEL_STRONG_MODEL") or "claude-sonnet-5-6"


# --- Mail ------------------------------------------------------------------


def _address(name: str) -> str:
    value = _require_env(name)
    if not _ADDRESS.fullmatch(value):
        raise ConfigError(f"{name} must be exactly one plain email address, without a name or brackets.")
    if value.casefold() in _PLACEHOLDER_ADDRESSES:
        raise ConfigError(f"{name} still has the placeholder value from .env.example.")
    return value


def insurer_setting(addressee: Addressee) -> str:
    return f"INSURER_EMAIL_{addressee.name}"


def _refuse_old_insurer_setting() -> None:
    if _optional_env("CHRISTEL_HEALTH_INSURER_EMAIL"):
        names = ", ".join(insurer_setting(addressee) for addressee in Addressee)
        raise ConfigError(
            "CHRISTEL_HEALTH_INSURER_EMAIL is no longer used, because insurers differ per person. "
            f"Remove it from .env and use {names} instead."
        )


def _mailbox(address: str) -> str:
    """For comparing: `Claims+x@Insurer.de.` and `claims@insurer.de` reach the same place."""
    local, _, domain = address.casefold().partition("@")
    return f"{local.partition('+')[0]}@{domain.rstrip('.')}"


def _configured_insurers() -> list[str]:
    """All insurer addresses that are set. A malformed one could not be compared: an error."""
    addresses = []
    for person in Addressee:
        name = insurer_setting(person)
        value = _optional_env(name)
        if value and not _ADDRESS.fullmatch(value):
            raise ConfigError(f"{name} must be exactly one plain email address, without a name or brackets.")
        addresses += [value] if value else []
    return addresses


def insurer_recipient(addressee: Addressee) -> str:
    """Where this person's claims go in the current mode. Never anyone else's insurer."""
    _refuse_old_insurer_setting()
    if mode() == "live":
        return _address(insurer_setting(addressee))
    recipient = _address("CHRISTEL_TEST_EMAIL")
    if _mailbox(recipient) in {_mailbox(address) for address in _configured_insurers()}:
        raise ConfigError("CHRISTEL_TEST_EMAIL is an insurer's address; test mail must not go there.")
    return recipient


def live_insurer(addressee: Addressee) -> str:
    """For the preview: whose insurer live mode uses, or that it is not configured."""
    name = insurer_setting(addressee)
    return f"{addressee.value}'s insurer: {_optional_env(name) or 'not configured'} ({name})"


def mail_subject_prefix() -> str:
    return "" if mode() == "live" else "[TEST] "


def _text_for_mail(name: str) -> str:
    """Needed in live mode; in test mode a blank one is visibly marked in the mail."""
    value = _optional_env(name)
    if value and value not in _PLACEHOLDER_NAMES:
        return " ".join(value.split())
    if mode() == "live":
        raise ConfigError(f"{name} is not set in .env, so no claim can be emailed for this person.")
    return f"[{name} fehlt]"


def full_name(addressee: Addressee) -> str | None:
    """As in .env; None if it is blank there. No surname stands anywhere else in the project."""
    value = _optional_env(f"{addressee.name}_FULL_NAME")
    return " ".join(value.split()) if value and value not in _PLACEHOLDER_NAMES else None


def insured_name(addressee: Addressee) -> str:
    return _text_for_mail(f"{addressee.name}_FULL_NAME")


def contract_number(addressee: Addressee) -> str:
    return _text_for_mail(f"INSURER_CONTRACT_NUMBER_{addressee.name}")


def mail_signature() -> str:
    return _text_for_mail("EMAIL_SIGNATURE_NAME")


@dataclass(frozen=True)
class SmtpSettings:
    host: str
    port: int
    user: str
    password: str = field(repr=False)


def smtp_settings() -> SmtpSettings:
    port = _optional_env("CHRISTEL_SMTP_PORT") or "587"
    if not port.isdigit():
        raise ConfigError(f"CHRISTEL_SMTP_PORT must be a number, not {port!r}.")
    return SmtpSettings(
        host=_require_env("CHRISTEL_SMTP_HOST"),
        port=int(port),
        user=_address("CHRISTEL_SMTP_USER"),
        password=_require_env("CHRISTEL_SMTP_PASSWORD"),
    )
