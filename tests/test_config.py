import smtplib
import socket

import pytest

from christel import config
from christel.errors import ConfigError
from christel.models import Addressee
from tests.conftest import INSURERS, TEST_ADDRESS, BlockedError
from tests.helpers import STRONG, WEAK

DAVID, CHRISTEL, JAKOB = Addressee.DAVID, Addressee.CHRISTEL, Addressee.JAKOB


def paths():
    return [
        config.documents_json_path(),
        config.pending_review_path(),
        config.inbox_dir(),
        config.archive_dir(),
        config.checkpoint_path(),
        config.lock_path(),
        config.outbox_path(),
    ]


@pytest.mark.parametrize("value", [None, "", "  ", "test"])
def test_missing_or_blank_mode_means_test(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("CHRISTEL_MODE")
    else:
        monkeypatch.setenv("CHRISTEL_MODE", value)
    assert config.mode() == "test"


@pytest.mark.parametrize("value", ["LIVE", "prod", "Test"])
def test_other_modes_are_errors(monkeypatch, value):
    monkeypatch.setenv("CHRISTEL_MODE", value)
    with pytest.raises(ConfigError):
        config.documents_json_path()


def test_modes_share_no_path(monkeypatch, root):
    test_paths = paths()
    monkeypatch.setenv("CHRISTEL_MODE", "live")
    live_paths = paths()
    assert not set(test_paths) & set(live_paths)
    assert live_paths[:4] == [
        root / "data/documents.json",
        root / "data/pending_review.json",
        root / "inbox",
        root / "archive",
    ]
    assert test_paths[0] == root / "data/documents_test.json"


def test_recipient_depends_on_mode(monkeypatch, mail_settings):
    assert {config.insurer_recipient(person) for person in Addressee} == {TEST_ADDRESS}
    assert config.mail_subject_prefix() == "[TEST] "
    monkeypatch.setenv("CHRISTEL_MODE", "live")
    assert config.insurer_recipient(DAVID) == INSURERS["david"]
    assert config.insurer_recipient(CHRISTEL) == INSURERS["christel"]
    assert config.mail_subject_prefix() == ""


@pytest.mark.parametrize(
    ("mode", "missing", "person"),
    [
        ("test", "CHRISTEL_TEST_EMAIL", DAVID),
        ("live", "INSURER_EMAIL_DAVID", DAVID),
        ("live", "INSURER_EMAIL_CHRISTEL", CHRISTEL),
        ("live", "INSURER_EMAIL_JAKOB", JAKOB),
    ],
)
def test_missing_address_is_an_error_not_a_fallback(monkeypatch, mail_settings, mode, missing, person):
    monkeypatch.setenv("CHRISTEL_MODE", mode)
    monkeypatch.setenv(missing, "")
    with pytest.raises(ConfigError, match=missing):
        config.insurer_recipient(person)


@pytest.mark.parametrize("mode", ["test", "live"])
def test_old_insurer_setting_is_an_error(monkeypatch, mail_settings, mode):
    monkeypatch.setenv("CHRISTEL_MODE", mode)
    monkeypatch.setenv("CHRISTEL_HEALTH_INSURER_EMAIL", INSURERS["david"])
    with pytest.raises(ConfigError, match="INSURER_EMAIL_DAVID, INSURER_EMAIL_CHRISTEL, INSURER_EMAIL_JAKOB"):
        config.insurer_recipient(DAVID)


@pytest.mark.parametrize("insurer", INSURERS.values())
def test_test_address_must_not_be_any_insurer(monkeypatch, mail_settings, insurer):
    for variant in (insurer.upper(), insurer.replace("@", "+christel@"), f" {insurer} "):
        monkeypatch.setenv("CHRISTEL_TEST_EMAIL", variant)
        with pytest.raises(ConfigError, match="is an insurer's address"):
            config.insurer_recipient(DAVID)


@pytest.mark.parametrize("value", ["<claims@d-insurer.invalid>", "Claims <a@b.de>", "a@b.de, c@d.de"])
def test_an_insurer_address_that_cannot_be_compared_blocks_test_mail(monkeypatch, mail_settings, value):
    monkeypatch.setenv("INSURER_EMAIL_CHRISTEL", value)
    with pytest.raises(ConfigError, match="INSURER_EMAIL_CHRISTEL") as error:
        config.insurer_recipient(DAVID)
    assert value not in str(error.value)


@pytest.mark.parametrize("value", ["you@example.com", "a@b.de, c@d.de", "nonsense"])
def test_placeholder_or_malformed_address_is_refused(monkeypatch, mail_settings, value):
    monkeypatch.setenv("CHRISTEL_TEST_EMAIL", value)
    with pytest.raises(ConfigError):
        config.insurer_recipient(DAVID)


def test_state_dir_default_and_not_inside_onedrive(monkeypatch, tmp_path, root):
    monkeypatch.setenv("CHRISTEL_STATE_DIR", "")
    assert config.state_dir() == tmp_path / "home" / ".christel"
    monkeypatch.setenv("CHRISTEL_STATE_DIR", str(root / "state"))
    with pytest.raises(ConfigError):
        config.state_dir()


def test_model_defaults_and_override(monkeypatch):
    monkeypatch.setenv("CHRISTEL_WEAK_MODEL", "")
    assert (config.weak_model(), config.strong_model()) == (WEAK, STRONG)
    monkeypatch.setenv("CHRISTEL_WEAK_MODEL", "other")
    assert config.weak_model() == "other"


@pytest.mark.parametrize("filed", ["../x.pdf", "archive/bill/david/x.pdf", "archive_test/../data/x.pdf"])
def test_filed_path_must_be_in_this_modes_archive(filed):
    with pytest.raises(ConfigError):
        config.resolve_filed_path(filed)


def test_password_is_not_in_the_repr(mail_settings):
    assert "secret" not in repr(config.smtp_settings())


def test_the_test_suite_itself_is_sealed():
    assert config.claude_oauth_token() is None  # the real one is never loaded
    with pytest.raises(BlockedError):
        socket.create_connection(("192.0.2.1", 80), timeout=1)
    with pytest.raises(BlockedError):
        smtplib.SMTP("localhost")
