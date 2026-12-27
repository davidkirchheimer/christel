"""The Agent SDK client, driven by a scripted `query` instead of the real program."""

import asyncio
import base64
import os

import claude_agent_sdk as sdk
import pytest

from christel import claude_client, config
from christel.claude_client import AgentSdkClient
from christel.errors import DocumentRejectedError, ExtractionServiceError
from tests.helpers import WEAK

ERROR_EXIT = sdk.ProcessError("failed", exit_code=1)


def assistant(error=None, model=WEAK):
    return sdk.AssistantMessage(content=[], model=model, error=error)


def result(**overrides):
    values = dict(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=2, session_id="s"
    )
    return sdk.ResultMessage(**values | overrides)


class Script:
    def __init__(self, *events):
        self.events, self.sent, self.options = events, [], None

    async def __call__(self, *, prompt, options):
        self.options = options
        self.sent = [message async for message in prompt]
        for event in self.events:
            if isinstance(event, BaseException):
                raise event
            yield event


def ask(*events, pdf=b"%PDF-x"):
    script = Script(*events)
    reply = AgentSdkClient(query=script).complete(
        model=WEAK, system="SYS", prompt="PROMPT", pdf=pdf, schema={"type": "object"}
    )
    return reply, script


def test_success_and_request_shape():
    reply, script = ask(assistant(), result(structured_output={"a": 1}))
    assert (reply.data, reply.problem, reply.models) == ({"a": 1}, None, (WEAK,))
    document, text = script.sent[0]["message"]["content"]
    assert document["source"]["media_type"] == "application/pdf"
    assert base64.b64decode(document["source"]["data"]) == b"%PDF-x"
    assert text["text"] == "PROMPT"


def test_every_answering_model_is_reported():
    reply, _ = ask(assistant(), assistant(model="other"), result(structured_output={}))
    assert reply.models == (WEAK, "other")


def test_calls_are_isolated_and_name_their_model():
    _, script = ask(assistant(), result(structured_output={}))
    options = script.options
    assert options.model == WEAK and options.fallback_model is None
    assert options.system_prompt == "SYS"
    assert options.tools == [] and options.setting_sources == [] and options.mcp_servers == {}
    assert options.strict_mcp_config is True
    assert "no-session-persistence" in options.extra_args
    assert options.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert options.thinking is None and options.effort is None
    assert list(options.cwd.iterdir()) == [] and options.cwd.is_relative_to(config.state_dir())


def test_forbidden_variables_are_removed_from_the_environment(monkeypatch):
    names = [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
        "CLAUDE_EFFORT",
    ]
    for name in names:
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "token")
    ask(assistant(), result(structured_output={}))
    assert not [name for name in names if name in os.environ]
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "token"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", " ")
    claude_client.clean_environment()
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ


@pytest.mark.parametrize(
    "event",
    [
        result(stop_reason="refusal"),
        result(subtype="error_max_structured_output_retries", is_error=True),
    ],
)
def test_no_usable_answer_is_a_problem_not_a_crash(event):
    reply, _ = ask(assistant(), event)
    assert reply.data is None and reply.problem and reply.models == (WEAK,)


@pytest.mark.parametrize(
    ("token", "advice"), [(None, "claude auth login"), ("expired", "claude setup-token")]
)
def test_missing_or_expired_login_says_what_to_do(monkeypatch, token, advice):
    if token:
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
    failed = result(is_error=True, result="Not logged in · Please run /login")
    with pytest.raises(ExtractionServiceError, match=advice):
        ask(assistant("authentication_failed", "<synthetic>"), failed, ERROR_EXIT)
    with pytest.raises(ExtractionServiceError, match=advice):
        ask(result(is_error=True, result="API Error", api_error_status=401))


def test_token_is_passed_on_only_when_set(monkeypatch):
    done = assistant(), result(structured_output={})
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in ask(*done)[1].options.env
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", " fake-token ")
    assert ask(*done)[1].options.env["CLAUDE_CODE_OAUTH_TOKEN"] == "fake-token"


@pytest.mark.parametrize(
    "event",
    [
        result(is_error=True, result="401 for fake-token", api_error_status=401),
        result(is_error=True, result="odd: fake-token"),
        sdk.ProcessError("crashed", exit_code=1, stderr="fake-token"),
    ],
)
def test_token_never_appears_in_errors(monkeypatch, event):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake-token")
    with pytest.raises(ExtractionServiceError) as error:
        ask(event)
    assert "fake-token" not in str(error.value) and "[token]" in str(error.value)


@pytest.mark.parametrize(
    ("events", "message"),
    [
        ([assistant("rate_limit"), result(is_error=True, result="You've hit your limit")], "usage limit"),
        ([result(is_error=True, result="x", api_error_status=429)], "usage limit"),
        ([result(is_error=True, result="Overloaded", api_error_status=529)], "reported an error"),
        ([result(subtype="error_during_execution", is_error=True, errors=["boom"])], "boom"),
        ([sdk.CLINotFoundError()], "missing"),
        ([sdk.CLIConnectionError("no connection")], "could not be run"),
        ([ERROR_EXIT], "could not be run"),
        ([], "without giving a result"),
    ],
)
def test_service_problems_stop_with_a_clear_message(events, message):
    with pytest.raises(ExtractionServiceError, match=message):
        ask(*events)


def test_usage_limit_names_the_reset_time():
    info = sdk.RateLimitInfo(status="rejected", resets_at=1_800_000_000)
    event = sdk.RateLimitEvent(rate_limit_info=info, uuid="u", session_id="s")
    with pytest.raises(ExtractionServiceError, match=r"resets at \d\d\.\d\d\.2027"):
        ask(event, result(is_error=True, result="limit"))


def test_refused_document_is_not_a_service_problem():
    with pytest.raises(DocumentRejectedError):
        ask(assistant("invalid_request"), result(is_error=True, result="Prompt is too long"))
    with pytest.raises(DocumentRejectedError):
        ask(pdf=b"x" * (claude_client.MAX_PDF_BYTES + 1))


def test_timeout_is_a_service_problem(monkeypatch):
    monkeypatch.setattr(claude_client, "TIMEOUT_SECONDS", 0.05)

    async def slow(*, prompt, options):
        await asyncio.sleep(5)
        yield result()

    with pytest.raises(ExtractionServiceError, match="did not answer"):
        AgentSdkClient(query=slow).complete(model=WEAK, system="", prompt="", pdf=b"", schema={})


def test_works_inside_a_running_event_loop():
    async def main():
        return ask(assistant(), result(structured_output={"a": 1}))[0]

    assert asyncio.run(main()).data == {"a": 1}


def test_an_api_key_counts_only_under_christels_own_name(monkeypatch):
    """Found lying about it is ignored; entered on purpose it replaces the Claude plan (David, 2026-12-27)."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-stray")
    _, script = ask(assistant(), result(structured_output={}))
    assert "ANTHROPIC_API_KEY" not in script.options.env and script.options.env["CLAUDE_CODE_OAUTH_TOKEN"] == "token"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-stray")
    monkeypatch.setenv("CHRISTEL_ANTHROPIC_API_KEY", "sk-chosen")
    _, script = ask(assistant(), result(structured_output={}))
    assert script.options.env["ANTHROPIC_API_KEY"] == "sk-chosen" and "CLAUDE_CODE_OAUTH_TOKEN" not in script.options.env
    assert not {"ANTHROPIC_API_KEY", "CHRISTEL_ANTHROPIC_API_KEY"} & set(os.environ)  # no other program inherits it


def test_a_blank_api_key_means_the_claude_plan(monkeypatch):
    monkeypatch.setenv("CHRISTEL_ANTHROPIC_API_KEY", " ")
    _, script = ask(assistant(), result(structured_output={}))
    assert "ANTHROPIC_API_KEY" not in script.options.env


def test_a_wrong_api_key_is_named_but_never_shown(monkeypatch):
    monkeypatch.setenv("CHRISTEL_ANTHROPIC_API_KEY", "sk-chosen")
    with pytest.raises(ExtractionServiceError, match="CHRISTEL_ANTHROPIC_API_KEY") as caught:
        ask(result(is_error=True, result="Invalid API key sk-chosen", api_error_status=401))
    assert "sk-chosen" not in str(caught.value)
