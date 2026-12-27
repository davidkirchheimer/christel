"""Model calls through the Claude Agent SDK, on the user's Claude plan or, if they chose so in .env, an API key.

The SDK drives a Claude Code subprocess. It is locked down here to a single question
about a single document: no tools, settings, MCP servers, memory or saved transcript.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
from collections import deque
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from typing import Any

import claude_agent_sdk as sdk

from christel import config
from christel.errors import (
    ChristelError,
    DocumentRejectedError,
    ExtractionServiceError,
    trace,
)
from christel.extraction import ModelReply

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 15 * 60
MAX_PDF_BYTES = 22 * 1024 * 1024  # the API accepts 32 MB per request, after base64

# These would replace the subscription login (API billing, another session's login), redirect
# the scans elsewhere, or change which model runs (ANTHROPIC_MODEL, ANTHROPIC_DEFAULT_*_MODEL)
# and how.
_FORBIDDEN_ENV = re.compile(
    r"ANTHROPIC_.*|CLAUDE_CODE_USE_.*|CLAUDE_CODE_SKIP_.*_AUTH"
    r"|CLAUDE_CODE_API_KEY_.*|CLAUDE_CODE_OAUTH_(?!TOKEN$).*"
    r"|CLAUDE_EFFORT|CLAUDE_CODE_EFFORT_LEVEL|MAX_THINKING_TOKENS"
)

# Claude Code has no use for these, whatever program they belong to.
_SECRET_ENV = re.compile(r".*(PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|PRIVATE_KEY|CREDENTIAL).*|AWS_.*")

_ISOLATION_ENV = {
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
}


def clean_environment() -> None:
    """Remove forbidden and private variables from this process.

    The SDK merges its `env` option over the inherited environment and cannot unset
    anything, so this is the only way to keep them from the subprocess. `config` keeps
    christel's own private settings, such as the mail password, for its own later use.
    """
    config.hide_private_settings()
    for name in list(os.environ):
        blank_token = name == "CLAUDE_CODE_OAUTH_TOKEN" and config.claude_oauth_token() is None
        secret = _SECRET_ENV.fullmatch(name.upper()) and name.upper() != "CLAUDE_CODE_OAUTH_TOKEN"
        if _FORBIDDEN_ENV.fullmatch(name.upper()) or secret or blank_token:
            del os.environ[name]


def build_options(
    model: str, system: str, schema: dict[str, Any], stderr: Callable[[str], None]
) -> sdk.ClaudeAgentOptions:
    cwd = config.state_dir() / "claude-cwd"  # neutral: no project files, no CLAUDE.md
    cwd.mkdir(parents=True, exist_ok=True)
    env = dict(_ISOLATION_ENV)
    if key := config.anthropic_api_key():
        env["ANTHROPIC_API_KEY"] = key  # takes priority over the token and the machine's login
    elif token := config.claude_oauth_token():
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token  # takes priority over the machine's login
    return sdk.ClaudeAgentOptions(
        model=model,
        system_prompt=system,
        output_format={"type": "json_schema", "schema": schema},
        tools=[],
        setting_sources=[],
        mcp_servers={},
        strict_mcp_config=True,
        cwd=cwd,
        env=env,
        extra_args={"no-session-persistence": None, "disable-slash-commands": None},
        stderr=stderr,
    )


async def _user_message(prompt: str, pdf: bytes) -> AsyncIterator[dict[str, Any]]:
    source = {
        "type": "base64",
        "media_type": "application/pdf",
        "data": base64.standard_b64encode(pdf).decode("ascii"),
    }
    content = [{"type": "document", "source": source}, {"type": "text", "text": prompt}]
    yield {
        "type": "user",
        "session_id": "",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
    }


class AgentSdkClient:
    """Implements `extraction.ModelClient`. `query` is injectable for tests."""

    def __init__(self, query: Callable[..., AsyncIterator[Any]] = sdk.query) -> None:
        self._query = query

    def complete(
        self, *, model: str, system: str, prompt: str, pdf: bytes, schema: dict[str, Any]
    ) -> ModelReply:
        if len(pdf) > MAX_PDF_BYTES:
            raise DocumentRejectedError(
                f"The PDF is {len(pdf) / 1e6:.0f} MB; at most {MAX_PDF_BYTES / 1e6:.0f} MB can be read."
            )
        clean_environment()
        stderr: deque[str] = deque(maxlen=5)
        options = build_options(model, system, schema, stderr.append)

        async def run() -> ModelReply:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                return await self._ask(_user_message(prompt, pdf), options)

        # A thread of its own, because the MCP server already runs an event loop.
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                return pool.submit(asyncio.run, run()).result()
            except ChristelError:
                raise
            except asyncio.CancelledError:  # not an Exception, so it would pass every handler
                raise ExtractionServiceError(
                    "The call to Claude was cancelled. Run the ingest again; the scan was left where it is."
                ) from None
            except TimeoutError:
                raise ExtractionServiceError(
                    f"Claude did not answer within {TIMEOUT_SECONDS // 60} minutes. Try again later."
                ) from None
            except sdk.CLINotFoundError:
                raise ExtractionServiceError(
                    "The Claude program is missing; reinstall claude-agent-sdk."
                ) from None
            except Exception as exc:  # noqa: BLE001 - the SDK also raises plain exceptions
                if not isinstance(exc, (sdk.ClaudeSDKError, OSError)):
                    logger.error("Unexpected error from the Claude SDK: %s", trace(exc))
                details = _redact(f"{exc} {' | '.join(stderr)}".strip())
                raise ExtractionServiceError(f"Claude could not be run: {details}") from None

    async def _ask(self, message: AsyncIterator[dict[str, Any]], options: Any) -> ModelReply:
        result: sdk.ResultMessage | None = None
        api_error: str | None = None
        resets_at: int | None = None
        models: set[str] = set()
        try:
            async for event in self._query(prompt=message, options=options):
                if isinstance(event, sdk.AssistantMessage):
                    api_error = event.error
                    if event.model != "<synthetic>":  # the program's own error messages
                        models.add(event.model)
                elif isinstance(event, sdk.RateLimitEvent):
                    if event.rate_limit_info.status == "rejected":
                        resets_at = event.rate_limit_info.resets_at
                elif isinstance(event, sdk.ResultMessage):
                    result = event
        except sdk.ProcessError:
            if result is None:
                raise
            # Expected: the program exits with an error after reporting an error result.
        if result is None:
            raise ExtractionServiceError("Claude stopped without giving a result.")
        return replace(_interpret(result, api_error, resets_at), models=tuple(sorted(models)))


def _redact(text: str) -> str:
    for secret, shown in ((config.anthropic_api_key(), "[API key]"), (config.claude_oauth_token(), "[token]")):
        text = text.replace(secret, shown) if secret else text
    return text


def _login_advice() -> str:
    if config.anthropic_api_key():
        return "Check CHRISTEL_ANTHROPIC_API_KEY in .env, or empty it to use the Claude plan, then restart Claude Desktop."
    if config.claude_oauth_token():
        return "Renew CLAUDE_CODE_OAUTH_TOKEN in .env with `claude setup-token`, then restart Claude Desktop."
    return "Run `claude auth login` in a terminal."


def _interpret(result: sdk.ResultMessage, api_error: str | None, resets_at: int | None) -> ModelReply:
    if result.subtype == "error_max_structured_output_retries":
        return ModelReply(None, "the model did not produce the required structure")
    if result.subtype == "success" and not result.is_error and api_error is None:
        if result.structured_output is None:
            return ModelReply(None, f"no structured output (stop_reason: {result.stop_reason})")
        return ModelReply(result.structured_output)

    text = _redact("; ".join(result.errors or []) or result.result or result.subtype)
    status = result.api_error_status
    if api_error == "authentication_failed" or status in (401, 403) or re.search(
        r"not logged in|/login|oauth|authenticat|invalid api key", text, re.IGNORECASE
    ):
        raise ExtractionServiceError(
            f"Claude is not logged in, or the login has expired ({text}). {_login_advice()} "
            "Then run the ingest again; the scan was left where it is."
        )
    if (
        api_error in ("rate_limit", "billing_error")
        or status == 429
        or resets_at
        or re.search(r"\b(usage|session|weekly|rate) limit|hit your limit", text, re.IGNORECASE)
    ):
        when = f" It resets at {datetime.fromtimestamp(resets_at).astimezone():%d.%m.%Y %H:%M}." if resets_at else ""
        raise ExtractionServiceError(
            f"The Claude usage limit is reached ({text}).{when} Run the ingest again afterwards; "
            "documents already filed are skipped."
        )
    if status == 413 or re.search(r"\bpdf\b|too long|too large|too many pages", text, re.IGNORECASE):
        raise DocumentRejectedError(f"Claude refused this document: {text}")
    raise ExtractionServiceError(f"Claude reported an error: {text}")
