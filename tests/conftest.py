"""Isolation for every test: temp folders, test mode, no credentials, no outside world."""

import importlib
import os
import smtplib
import socket
from datetime import date

import pytest

# Before christel is imported: keep the real .env out of the process altogether.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from claude_agent_sdk._internal.transport import subprocess_cli  # noqa: E402

from christel import config  # noqa: E402

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
TEST_ADDRESS = "david@test.invalid"
INSURERS = {"david": "claims@d-insurer.invalid", "christel": "claims@c-insurer.invalid"}
_PRIVATE = ("CHRISTEL_", "INSURER_", "DAVID_", "JAKOB_", "EMAIL_SIGNATURE", "ANTHROPIC_", "CLAUDE_CODE_", "LANGSMITH_API", "LANGCHAIN_API")


class BlockedError(BaseException):
    """Not an Exception, so that no error handling under test can swallow it."""


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.upper().startswith(_PRIVATE):
            monkeypatch.delenv(name)
    root = tmp_path / "onedrive"
    (root / "inbox_test").mkdir(parents=True)
    monkeypatch.setenv("CHRISTEL_MODE", "test")
    monkeypatch.setenv("CHRISTEL_ONEDRIVE_ROOT", str(root))
    monkeypatch.setenv("CHRISTEL_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(config, "_hidden", {})
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-login"))

    real_connect = socket.socket.connect

    def connect(self, address):
        # Event loops on Windows talk to themselves over loopback.
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in LOOPBACK:
            raise BlockedError(f"network access to {address}")
        return real_connect(self, address)

    def blocked(*args, **kwargs):
        raise BlockedError("SMTP or Claude was used for real")

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(smtplib, "SMTP", blocked)
    monkeypatch.setattr(smtplib, "SMTP_SSL", blocked)
    monkeypatch.setattr(subprocess_cli.SubprocessCLITransport, "connect", blocked)
    return root


@pytest.fixture(autouse=True)
def today(monkeypatch):
    """One fixed day for the whole suite, after the last letter of David's example."""

    class Today(date):
        @classmethod
        def today(cls):
            return date(2027, 3, 1)

    for name in ("extraction", "ingest", "insurer_email"):
        monkeypatch.setattr(importlib.import_module(f"christel.{name}"), "date", Today)
    for name in ("mutations", "amend", "queries", "special"):
        monkeypatch.setattr(importlib.import_module(f"christel.{name}"), "today", Today.today)
    return Today.today()


@pytest.fixture
def root(isolated):
    return isolated


@pytest.fixture
def inbox(root):
    return root / "inbox_test"


@pytest.fixture
def mail_settings(monkeypatch):
    monkeypatch.setenv("CHRISTEL_TEST_EMAIL", TEST_ADDRESS)
    monkeypatch.setenv("INSURER_EMAIL_DAVID", INSURERS["david"])
    monkeypatch.setenv("INSURER_EMAIL_CHRISTEL", INSURERS["christel"])
    monkeypatch.setenv("INSURER_EMAIL_JAKOB", "")
    monkeypatch.setenv("DAVID_FULL_NAME", "Max Mustermann")
    monkeypatch.setenv("CHRISTEL_FULL_NAME", "Erna Mustermann")
    monkeypatch.setenv("INSURER_CONTRACT_NUMBER_DAVID", "K-123")
    monkeypatch.setenv("INSURER_CONTRACT_NUMBER_CHRISTEL", "K-456")
    monkeypatch.setenv("EMAIL_SIGNATURE_NAME", "Dr. Max Mustermann")
    monkeypatch.setenv("CHRISTEL_SMTP_HOST", "smtp.invalid")
    monkeypatch.setenv("CHRISTEL_SMTP_USER", "sender@test.invalid")
    monkeypatch.setenv("CHRISTEL_SMTP_PASSWORD", "secret")
