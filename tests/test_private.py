"""Surnames, addresses, numbers and passwords belong in .env only. First names are fine (David, 2026-12-27)."""

import re
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
FULL_NAME = re.compile(r".*_FULL_NAME|EMAIL_SIGNATURE_NAME")
PRIVATE = re.compile(r"INSURER_EMAIL_.*|INSURER_CONTRACT_NUMBER_.*|CHRISTEL_TEST_EMAIL|CHRISTEL_SMTP_USER|.*PASSWORD|.*TOKEN")
NOT_OURS = {".git", ".venv", ".idea", "__pycache__", ".pytest_cache", ".ruff_cache"}


def project_files() -> list[str]:
    if (ROOT / ".git").exists():
        listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT, capture_output=True, check=True)
        return [name for name in listed.stdout.decode().split("\0") if name and (ROOT / name).is_file()]
    found = [path.relative_to(ROOT) for path in ROOT.rglob("*") if path.is_file()]  # downloaded without git
    return [path.as_posix() for path in found if not NOT_OURS & set(path.parts) and path.name != ".env" and ".egg-info" not in str(path)]


def test_nothing_private_outside_env():
    examples = dotenv_values(ROOT / ".env.example")  # its made-up values are public
    settings = {name: value for name, value in dotenv_values(ROOT / ".env").items() if value and value != examples.get(name)}
    private = {name: value for name, value in settings.items() if PRIVATE.fullmatch(name)}
    private |= {f"the surname in {name}": value.split()[-1] for name, value in settings.items() if FULL_NAME.fullmatch(name)}
    if not private:
        pytest.skip("no .env on this computer, so there is nothing to compare with")
    names = project_files()
    assert ".env" not in names, ".env would be published"
    # Only the setting's name is shown, never its value. The made-up letters are pictures: their words are in the generator.
    found = [f"{key} is in {name}" for name in names for text in [name + (ROOT / name).read_bytes().decode("utf-8", "ignore").casefold()]
             for key, value in private.items() if value.casefold() in text.casefold()]
    assert not found
