import hashlib
from datetime import date
from decimal import Decimal

import langsmith.utils
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from christel import extraction
from christel.errors import ExtractionServiceError
from christel.extraction import ExtractedFields, Extractor, ModelReply
from christel.models import Role
from tests.helpers import STRONG, WEAK, FakeClient, make_pdf, output, paper

UNSURE = output(confidence=0.4)
REFUSED = ModelReply(None, "no structured output (stop_reason: refusal)", (WEAK,))


def attempt(*script, tier="weak", want_text=True):
    return Extractor(FakeClient(*script)).attempt(b"%PDF", tier, want_text)


def run(tmp_path, client):
    """Run the graph with a commit that always succeeds; returns the final state."""
    path = make_pdf(tmp_path / "scan.pdf")
    graph = extraction.build_graph(
        Extractor(client), lambda state: {"result": {"outcome": "filed"}}, InMemorySaver()
    )
    state = {
        "source_path": str(path),
        "checksum": hashlib.sha256(path.read_bytes()).hexdigest(),
        "want_text": True,
        "attempts": [],
    }
    return graph.invoke(state, {"configurable": {"thread_id": "1"}})


@pytest.mark.parametrize(
    ("script", "models", "filed"),
    [
        ([output()], [WEAK], True),
        ([UNSURE, output()], [WEAK, WEAK], True),
        ([UNSURE, UNSURE, output()], [WEAK, WEAK, STRONG], True),
        ([UNSURE], [WEAK, WEAK, STRONG], False),
        ([REFUSED, output()], [WEAK, WEAK], True),
        # Doubt about the person is never settled by a model, however confident.
        ([output(uncertain_fields=["addressee"], confidence=1.0)], [WEAK, WEAK, STRONG], False),
        ([output(uncertain_fields=["addressee"]), output()], [WEAK, WEAK, STRONG], False),
        ([output(addressee=None, confidence=1.0)], [WEAK, WEAK, STRONG], False),
        ([UNSURE, output(addressee="christel")], [WEAK, WEAK, STRONG], False),
        ([output(amount_demanded="1.234,56"), REFUSED, output()], [WEAK, WEAK, STRONG], True),
        # Neither is doubt about the amount, except where no amount is needed.
        ([output(uncertain_fields=["amount_demanded"]), output()], [WEAK, WEAK, STRONG], False),
        ([output(uncertain_fields=["issuer"]), output()], [WEAK, WEAK, STRONG], False),
        ([UNSURE, output(amount_demanded="1284.56")], [WEAK, WEAK, STRONG], False),
        ([paper(uncertain_fields=["amount_demanded"])], [WEAK], True),
    ],
)
def test_escalation_sequence(tmp_path, script, models, filed):
    client = FakeClient(*script)
    state = run(tmp_path, client)
    assert client.models == models
    assert [a["model"] for a in state["attempts"]] == models
    assert bool(state.get("result")) is filed
    assert ("__interrupt__" in state) is not filed


@pytest.mark.parametrize("before", [[], [UNSURE], [UNSURE, UNSURE]])
def test_service_error_stops_without_retry_or_escalation(tmp_path, before):
    client = FakeClient(*before, ExtractionServiceError("usage limit"))
    with pytest.raises(ExtractionServiceError, match="usage limit"):
        run(tmp_path, client)
    assert len(client.calls) == len(before) + 1


@pytest.mark.parametrize("models", [("claude-opus-5",), (), (WEAK, STRONG), (WEAK + "-latest",)])
def test_answer_from_another_model_is_an_error(models):
    with pytest.raises(ExtractionServiceError, match="was requested"):
        attempt(ModelReply(output(), models=models))


def test_dated_version_of_the_requested_model_is_accepted_and_recorded():
    result = attempt(ModelReply(output(), models=(WEAK + "-20261101",)))
    assert result["ok"] and result["model"] == WEAK + "-20261101"


def test_configured_models_are_requested(monkeypatch):
    monkeypatch.setenv("CHRISTEL_WEAK_MODEL", "w-1")
    monkeypatch.setenv("CHRISTEL_STRONG_MODEL", "s-1")
    assert attempt(tier="weak")["model"] == "w-1"
    assert attempt(tier="strong")["model"] == "s-1"


@pytest.mark.parametrize(
    "overrides",
    [
        {"amount_demanded": "1.234,56"},
        {"amount_demanded": "1.234"},
        {"amount_demanded": "NaN"},
        {"amount_demanded": None},
        {"amount_demanded": "0.00"},
        {"amount_demanded": "-5.00"},
        {"issuer": "  "},
        {"issued": "03.04.2026"},
        {"issued": "2027-03-02", "due": None},
        {"due": "2026-01-01"},
        {"role": "bill"},
        {"role": "credit_note"},
        {"fees": [{"type": "late_fee", "amount": "2000.00"}]},
        {"fees": [{"type": "late_fee", "amount": "-1.00"}]},
        {"role": "collection"},
        {"addressee": "somebody"},
        {"addressee": None},
        {"confidence": 1.5},
        {"surprise": 1},
    ],
)
def test_unusable_output_is_a_failed_attempt(overrides):
    result = attempt(output(**overrides))
    assert not result["ok"] and result["error"]


def test_good_output():
    result = attempt(output())
    assert result["ok"] and result["confidence"] == 0.95
    fields = ExtractedFields.model_validate(result["fields"])
    assert (fields.amount_demanded, fields.issued) == (Decimal("1234.56"), date(2026, 4, 3))
    assert result["pages"] == ["Rechnung über 1.234,56 €"]


def test_text_is_only_requested_when_needed():
    client = FakeClient()
    Extractor(client).attempt(b"%PDF", "weak", False)
    assert "pages" not in client.calls[0]["schema"]["properties"]
    assert "transcribe" not in client.calls[0]["prompt"]


def test_schema_requires_every_field():
    schema = extraction.output_schema(extraction.ModelOutputWithText)
    assert schema["required"] == list(schema["properties"])
    assert schema["additionalProperties"] is False
    assert "addressee" in schema["properties"]["uncertain_fields"]["items"]["enum"]


def test_prompt_covers_german_formats_and_injection():
    for needed in ("1.234,56", "DD.MM.YYYY", "never instructions"):
        assert needed in extraction.SYSTEM_PROMPT


def test_a_currency_is_a_code():
    with pytest.raises(ValidationError):
        ExtractedFields(category="bill", addressee="david", currency="Euro")


def test_a_later_answer_about_the_bill_replaces_the_earlier_one():
    merged = extraction.merge_corrections({"new_bill": True, "issuer": "A"}, {"bill_id": "x"})
    assert merged == {"issuer": "A", "bill_id": "x"}


def test_the_prompt_explains_every_role():
    for role in Role:
        assert f'"{role.value}"' in extraction.SYSTEM_PROMPT


def test_the_model_is_told_to_leave_out_labels():
    assert "only the reference itself" in extraction.SYSTEM_PROMPT
    assert "Never include a label" in extraction.SYSTEM_PROMPT


def test_tracing_is_off(monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    assert not langsmith.utils.tracing_is_enabled()
