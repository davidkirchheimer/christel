"""David's tests must notice if something else than his answer is recorded."""

import json
from datetime import date

import pytest

from tests.acceptance import sitting
from tests.acceptance.live_run import Run, StepFailed
from tests.scenarios import sittings

DAY = date(2026, 12, 27)


def test_every_test_and_letter_is_used_once():
    names = [name for phase in sittings.PHASES.values() for name in phase]
    assert sorted(names) == sorted(name for name, *_ in sittings.letters({}, DAY))
    assert all(hasattr(sitting.Sitting, f"play_{test}") for test in sitting.TESTS)
    assert {test for test in sitting.TESTS if test not in sittings.ANSWERS} == {"7", "13"}  # nothing to make up there


def test_his_answers_change_the_truth_but_never_the_letters():
    mine = {"1": {"issuer": "Zirkus Zappelphilipp"}, "3": {"amount_demanded": "1.23"}, "6": {"bill": "106a"}}
    first, second = ({name: rest for name, *rest in sittings.letters(answers, DAY)} for answers in ({}, mine))
    assert {name for name in first if first[name][2] != second[name][2]} == {"101a", "103", "106c", "107"}
    assert all(first[name][0].image.tobytes() == second[name][0].image.tobytes() for name in first)


def test_another_answer_than_his_is_noticed(tmp_path):
    played = sitting.Sitting(Run(tmp_path, "x", fake=True), {}, DAY)
    assert played.play(["1"])
    other = sitting.Sitting(played.run, {"1": {"issuer": "Zirkus Zappelphilipp"}}, DAY)
    problems = other.problems("1")
    assert "Zirkus Zappelphilipp" in problems and "Quastenflosser" in problems


def test_with_david_no_server_is_started_and_onedrive_holds_no_evidence(tmp_path):
    with pytest.raises(StepFailed, match="OneDrive"):
        sitting.DavidsRun(tmp_path / "OneDrive")
    with pytest.raises(StepFailed, match="Claude Desktop"):
        sitting.DavidsRun.call(object.__new__(sitting.DavidsRun), "query_bills", {})


def test_look_shows_what_waits_and_that_nothing_was_recorded(tmp_path):
    played = sitting.Sitting(Run(tmp_path, "x", fake=True), {}, DAY)
    played.run.before()
    played.ingest("2")
    seen = json.loads(json.dumps(sitting.look(played.run)))
    assert [(item["file"], "addressee" in item["asked"]) for item in seen["waiting"]] == [("scan_102.pdf", True), ("scan_102b.pdf", True)]
    assert seen["recorded since"] is False and seen["bills"] == []
