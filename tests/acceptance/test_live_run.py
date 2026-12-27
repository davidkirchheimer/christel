"""The parts of the rehearsal that work without christel's server and without Claude."""

from types import SimpleNamespace

import pytest

from tests.acceptance import checker, live_run
from tests.acceptance.live_run import (
    LETTERS,
    SCENARIOS,
    STEPS,
    Part1,
    StepFailed,
    scenarios,
    score,
    state_for,
)


def test_every_step_is_scripted():
    assert all(hasattr(Part1, f"step_{name}") for name in STEPS)


def test_a_state_made_from_truths_is_the_handwritten_one():
    made = state_for(LETTERS, ["scan_01", "scan_02", "scan_04", "scan_05"])["bills"][0]
    written = checker.load(LETTERS / "expected/step_07b.json")["bills"][0]
    for key in ("letters", "charges", "references", "newest_demand"):
        assert made[key] == written[key]
    assert made["totals"]["owed"] == written["totals"]["owed"] == "221.90"


def test_every_scenario_has_scans():
    assert list(scenarios()) == [str(number) for number in range(1, 28)]
    for folder, names in scenarios().values():
        assert names and all((folder / f"{name}.pdf").exists() for name in names)


def test_the_batch_folder_gives_four_paid_bills():
    folder = SCENARIOS / "valid/part3"
    names = sorted(path.name.removesuffix(".truth.json") for path in (folder / "truth").glob("*.json"))
    state = state_for(folder / "folder_xy", names, folder / "truth")
    assert [(len(bill["letters"]), len(bill["transfers"]), bill["totals"]["open"]) for bill in state["bills"]] == [
        (2, 1, "0.00"), (1, 1, "0.00"), (1, 1, "0.00"), (1, 1, "0.00")]


def test_a_confident_guess_is_wrong_even_if_right():
    truth = checker.load(SCENARIOS / "part2/scan_18a.truth.json")
    values = truth["truth"] | {"pay_to": truth["truth"]["pay_to"] | {"iban": truth["answer_if_asked"]["pay_to.iban"]}}
    assert score(truth, values, set())["pay_to.iban"].startswith("WRONG")
    assert score(truth, values, {"pay_to.iban"})["pay_to.iban"] == "asked"
    assert score(truth, values, set())["amount_demanded"] == "correct"


def test_it_never_runs_in_onedrive_or_sends_mail_unasked(tmp_path):
    with pytest.raises(StepFailed, match="OneDrive"):
        live_run.Run(tmp_path / "OneDrive", "part1")
    part = Part1.__new__(Part1)
    part.run = SimpleNamespace(fake=False)
    part.send_mail, part.estate = False, False
    with pytest.raises(StepFailed, match="--send-mail"):
        part.step_11()
    part.send_mail = True
    with pytest.raises(StepFailed, match="on hold"):
        part.step_20()


def test_no_server_starts_unless_it_uses_the_temporary_folder(tmp_path, monkeypatch):
    run = live_run.Run(tmp_path / "x", "part1")
    monkeypatch.setattr(live_run.Run, "ask_config", lambda *_: False)
    monkeypatch.setattr(live_run, "stdio_client", lambda *_, **__: pytest.fail("a server was started"))
    with pytest.raises(StepFailed, match="temporary folder"):
        run.call("query_bills", {})


def test_evidence_contains_no_address_or_contract_number():
    text = live_run.redact({"to": "a.b@example.org", "body": "Vertragsnummer: K-123 und mehr"})
    assert "example.org" not in text and "K-123" not in text


def test_amounts_as_in_the_mail():
    assert live_run.euro(checker.Decimal("1234.5")) == "1.234,50 EUR"
