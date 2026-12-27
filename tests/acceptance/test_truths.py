"""The made-up letters and their truths must be sound themselves, or the checker would check nonsense."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pikepdf
import pytest

from tests.acceptance import checker
from tests.acceptance.world import LETTERS, TODAY
from tests.scenarios import generate, steps

SCENARIOS = Path(generate.__file__).parent
TRUTHS = {path.relative_to(SCENARIOS).as_posix().removesuffix(".truth.json"): json.loads(path.read_text(encoding="utf-8"))
          for path in sorted(SCENARIOS.rglob("*.truth.json"))}
READ = {name: truth for name, truth in TRUTHS.items() if "truth" in truth}
BILLS = {name: truth for name, truth in READ.items() if truth["truth"]["category"] != "paper"}


def test_the_files_are_what_the_generators_say():
    written = {}
    for folder, name, _, _, content in generate.everything():
        where = folder.replace("folder_xy", "truth")
        written[f"{where}/{name}"] = {"file": f"{name}.pdf"} | json.loads(json.dumps(content))
    assert written == TRUTHS
    for name, content in steps.expected().items():
        assert checker.load(LETTERS / f"expected/step_{name}.json") == content, name


@pytest.mark.parametrize("name", READ)
def test_a_truth_is_sound(name):
    content, truth = READ[name], READ[name]["truth"]
    issued = truth.get("issued") or truth.get("date")
    assert issued is None or issued <= TODAY, "dated in the future"
    assert all(checker.value_of(truth, field) is None for field in content["unknown"]), "unknown, but a value is given"
    assert set(content["unknown"]) <= set(content["answer_if_asked"] or {}), "David has no answer to a question"
    if content["unknown"]:
        assert content["expected_route"] == "human_review"


@pytest.mark.parametrize("name", BILLS)
def test_a_letter_adds_up(name):
    content, truth = BILLS[name], BILLS[name]["truth"]
    final = truth | (content["answer_if_asked"] or {})
    iban = final.get("pay_to.iban") or truth["pay_to"]["iban"]
    assert iban is None or checker.valid_iban(iban)
    if "printed_iban" in content:
        assert not checker.valid_iban(content["printed_iban"])
        assert ("pay_to.iban" in content["unknown"]) == (truth["role"] != "receipt")  # nobody pays a receipt again
    new = content["expected"]["charges"]
    opening = ("principal", "rolled_in")  # with these, the letter's charges are the whole debt
    assert all(charge in truth["fees"] or charge["type"] in opening for charge in new)
    if any(charge["type"] in opening for charge in new):
        assert checker.total(new) == Decimal(final["amount_demanded"])


@pytest.mark.parametrize("folder, names, demanded", [
    ("letters", ["scan_01", "scan_02", "scan_04", "scan_05"], "221.90"), ("part2", ["scan_09a", "scan_09b"], "101.50"),
    ("part2", ["scan_16a", "scan_16b"], "357.00"), ("valid/part2", ["scan_10a", "scan_10b"], "67.80")])
def test_the_letters_of_a_bill_add_up_to_the_last_demand(folder, names, demanded):
    charges = [charge for name in names for charge in TRUTHS[f"{folder}/{name}"]["expected"]["charges"]]
    assert checker.total(charges) == Decimal(demanded)


def test_the_scans_give_nothing_away():
    """Pictures only: no text, no title, no author. Broken and multi-page scans are meant to be so."""
    paths = [path for path in SCENARIOS.rglob("scan_*.pdf") if not (path.parent.name == "folder_xy" and path.stem == "scan_07")]
    assert len(paths) > 50
    for path in paths:
        with pikepdf.open(path) as pdf:
            assert "/Info" not in pdf.trailer and "/Metadata" not in pdf.Root, path
            assert not any(checker.written(page, page.resources) for page in pdf.pages), path


def test_g_is_made_for_the_day_of_the_test(tmp_path):
    """Its date must not be in the future, and not before the submission of the same day."""
    assert not list(LETTERS.glob("scan_07*")), "a G with a fixed date would be refused on any later day"
    folder = tmp_path / "x"
    generate.test_day(folder, date(2027, 1, 5))
    first = (folder / "scan_07.pdf").read_bytes()
    assert checker.load(folder / "scan_07.truth.json")["truth"]["date"] == "2027-01-05"
    assert checker.Truths(checker.load(folder / "expected/step_14.json"), folder / "expected")("scan_07")["checksum"]
    generate.test_day(folder, date(2027, 1, 6))
    assert checker.load(folder / "scan_07.truth.json")["truth"]["date"] == "2027-01-06"
    assert (folder / "scan_07.pdf").read_bytes() != first
    assert (folder / "scan_01.pdf").read_bytes() == (LETTERS / "scan_01.pdf").read_bytes()
    for wrong in (LETTERS, tmp_path):
        with pytest.raises(SystemExit):
            generate.test_day(wrong, date(2027, 1, 6))


def test_c_is_an_exact_copy_of_a():
    assert (LETTERS / "scan_03.pdf").read_bytes() == (LETTERS / "scan_01.pdf").read_bytes()
