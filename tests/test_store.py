import json

import pytest

from christel import atomic, config, ingest, mutations, queries, recovery, store
from christel.current import State
from christel.errors import StoreError
from tests.helpers import assert_consistent, extractor, fail, file, make_pdf, the_bill
from tests.test_recovery import PAID


def test_no_database_yet_is_an_empty_one():
    assert store.load().empty and not config.documents_json_path().exists()


def test_save_and_load_round_trip():
    file()
    state = store.load()
    store.save(state)
    assert store.load().stored == state.stored
    assert not list(config.data_dir().rglob("*.tmp"))


@pytest.mark.parametrize("content", ["", "[{", '{"bills": 1}', '"x"', '{"bills": [{"id": 1}]}'])
def test_unreadable_database_is_an_error_not_an_empty_one(content):
    path = config.documents_json_path()
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    with pytest.raises(StoreError, match="Cannot read"):
        store.load()
    with pytest.raises(StoreError):
        store.save(State())
    assert path.read_text(encoding="utf-8") == content


def test_the_old_format_is_refused_and_kept(inbox):
    path = config.documents_json_path()
    path.parent.mkdir(parents=True)
    old = json.dumps([{"id": "x", "transaction": {"vendor": "V"}}])
    path.write_text(old, encoding="utf-8")
    make_pdf(inbox / "a.pdf")
    stopped = ingest.run_batch_ingest(inbox, extractor=extractor())["stopped"]
    assert "earlier version" in stopped and "not converted" in stopped
    with pytest.raises(StoreError):
        queries.query_bills()
    with pytest.raises(StoreError):
        recovery.rebuild(write=True)
    assert path.read_text(encoding="utf-8") == old and (inbox / "a.pdf").exists()


def test_failed_write_keeps_the_old_file(monkeypatch):
    first = file()
    before = config.documents_json_path().read_bytes()
    real = atomic.os.replace

    def replace(source, target):
        if target == config.documents_json_path():
            raise OSError("crash")
        real(source, target)

    monkeypatch.setattr(atomic.os, "replace", replace)
    with pytest.raises(StoreError, match="Nothing was recorded"):
        mutations.mark_paid([{"bill": first.id, "amount": "1.00"}], PAID)
    assert config.documents_json_path().read_bytes() == before
    assert not list(config.onedrive_root().rglob("*.tmp"))


def test_briefly_locked_file_is_retried(monkeypatch):
    real, calls = atomic.os.replace, []

    def flaky(source, target):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("OneDrive is syncing")
        real(source, target)

    monkeypatch.setattr(atomic, "_DELAY_SECONDS", 0)
    monkeypatch.setattr(atomic.os, "replace", flaky)
    file()
    assert the_bill()


def test_lock_excludes_a_second_user(monkeypatch):
    monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 0.05)
    with store.locked():
        with pytest.raises(StoreError, match="busy"):
            with store.locked():
                pass
    with store.locked():
        pass


# --- A missing database is not an empty one ---------------------------------------------------


@pytest.mark.parametrize("left", [None, "[]", "{}"])
def test_a_lost_database_stops_everything(inbox, left):
    first = file()
    config.documents_json_path().unlink()
    if left:
        config.documents_json_path().write_text(left, encoding="utf-8")
    path = make_pdf(inbox / "a.pdf")
    assert "christel.recovery" in ingest.run_batch_ingest(inbox, extractor=extractor())["stopped"]
    for action in (queries.query_bills, lambda: mutations.mark_paid([{"bill": first.id, "amount": "1.00"}], PAID)):
        with pytest.raises(StoreError, match="christel.recovery"):
            action()
    assert path.exists() and config.documents_json_path().exists() is bool(left)
    assert recovery.rebuild(write=True)["bills"] == 1
    assert the_bill().id == first.id
    assert_consistent()


def test_the_first_ingest_marker_goes_when_a_database_is_there():
    file()
    store.announce_first_ingest()
    queries.query_bills()
    assert not config.first_ingest_path().exists()


def test_the_first_ingest_of_one_folder_excuses_no_other(monkeypatch, tmp_path):
    here = config.first_ingest_path(), config.checkpoint_path()
    store.announce_first_ingest()
    other = tmp_path / "other"
    monkeypatch.setenv("CHRISTEL_ONEDRIVE_ROOT", str(other))
    assert not {config.first_ingest_path(), config.checkpoint_path()} & set(here)
    make_pdf(other / "archive_test/bill/david/x/a.pdf")
    with pytest.raises(StoreError, match="missing"):
        store.load()


def test_a_crash_with_the_very_first_scan_does_not_look_like_a_lost_database(inbox, monkeypatch):
    path = make_pdf(inbox / "a.pdf")
    with monkeypatch.context() as patch:
        patch.setattr(store, "save", fail(KeyboardInterrupt()))
        patch.setattr(type(path), "unlink", lambda *args, **kwargs: None)  # no time to clean up
        with pytest.raises(KeyboardInterrupt):
            ingest.ingest_file(path, extractor=extractor())
    for left in config.archive_dir().rglob("*.tmp"):
        left.unlink()
    assert ingest.ingest_file(path, extractor=extractor())["outcome"] == "filed"
    assert_consistent()  # the copy that the crash left was taken over, not doubled


def test_files_reach_the_disk_before_they_are_published(monkeypatch):
    steps, sync, replace, rename = [], atomic.os.fsync, atomic.os.replace, atomic.os.rename

    def publish(real):
        def published(source, target):
            if str(source).endswith(".tmp"):
                steps.append("publish")
            return real(source, target)

        return published

    monkeypatch.setattr(atomic.os, "fsync", lambda fd: (steps.append("fsync"), sync(fd)))
    monkeypatch.setattr(atomic.os, "replace", publish(replace))
    monkeypatch.setattr(atomic.os, "rename", publish(rename))
    file()
    writes = [step for step in steps if step == "publish"]
    assert len(writes) >= 2  # the PDF and the database
    for number, step in enumerate(steps):
        if step == "publish":
            assert steps[number - 1] == "fsync"


def test_a_badly_written_file_never_replaces_the_database(monkeypatch):
    """There is no copy of the database, so what was written is read back first."""
    from pathlib import Path

    first = file()
    before = config.documents_json_path().read_bytes()
    folder = config.documents_json_path().parent
    real = Path.read_bytes
    with monkeypatch.context() as patch, pytest.raises(StoreError, match="Nothing was recorded"):
        patch.setattr(Path, "read_bytes", lambda self: real(self)[:-1] if self.suffix == ".tmp" and self.parent == folder else real(self))
        mutations.mark_paid([{"bill": first.id, "amount": "1.00"}], PAID)
    assert config.documents_json_path().read_bytes() == before
