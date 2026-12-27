"""Atomic file publication: a reader sees the old file or the new one, never a partial one."""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

_ATTEMPTS = 6
_DELAY_SECONDS = 0.1


def retry_locked(action: Callable[[], None]) -> None:
    """Retry briefly: OneDrive and virus scanners hold files open for a moment."""
    for attempt in range(_ATTEMPTS):
        try:
            action()
            return
        except PermissionError:
            if attempt == _ATTEMPTS - 1:
                raise
            time.sleep(_DELAY_SECONDS)


def _remove_leftovers(folder: Path) -> None:
    """Our own temporary files that a power failure left behind more than an hour ago."""
    for path in folder.glob("new_????????.tmp"):
        with suppress(OSError):
            if time.time() - path.stat().st_mtime > 3600:
                path.unlink()


@contextmanager
def temp_beside(target: Path) -> Iterator[Path]:
    """A temporary file in the target's folder, removed on exit if it still exists.

    Its name is short: with the target's own name in it, a path could exceed what Windows allows.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    _remove_leftovers(target.parent)
    fd, name = tempfile.mkstemp(dir=target.parent, prefix="new_", suffix=".tmp")
    os.close(fd)
    path = Path(name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def fsync(path: Path) -> None:
    with open(path, "rb+") as handle:
        os.fsync(handle.fileno())


def write_text(target: Path, text: str) -> None:
    write_bytes(target, text.encode("utf-8"))


def write_bytes(target: Path, content: bytes) -> None:
    with temp_beside(target) as tmp:
        tmp.write_bytes(content)
        fsync(tmp)
        if tmp.read_bytes() != content:
            raise OSError(f"{target.name} could not be written correctly; the old one was kept")
        retry_locked(lambda: os.replace(tmp, target))


def publish_new(tmp: Path, target: Path) -> None:
    """Move `tmp` to `target`, raising FileExistsError instead of overwriting."""
    if os.name == "nt":
        retry_locked(lambda: os.rename(tmp, target))  # refuses an existing target on Windows
    else:
        os.link(tmp, target)
        tmp.unlink()
