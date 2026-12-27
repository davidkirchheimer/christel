"""The server as Claude Desktop sees it, including one real stdio subprocess."""

import asyncio
import base64
import json
import os
import random
import sys

import pytest
from mcp import Client, StdioServerParameters, stdio_client
from PIL import Image

from christel import claude_client, config, ingest, insurer_email, mcp_server
from christel.errors import ExtractionServiceError
from tests.helpers import (
    COLLECTION,
    INVOICE,
    bill,
    extractor,
    fail,
    file,
    make_pdf,
    output,
    paper,
    scan,
    sums,
)

TOOLS = {
    "query_bills",
    "query_papers",
    "fetch_document",
    "list_pending_review",
    "resolve_ambiguous",
    "mark_paid",
    "mark_submitted_to_insurer",
    "mark_reclaimed",
    "mark_reclaim_challenged",
    "run_batch_ingest",
    "submit_to_insurer",
    "resync_pdf_metadata",
    "undo_event",
    "correct_record",
    "mark_third_party_payment",
    "resolve_unclear_mail",
    "mark_records_only",
    "roll_into",
    "put_on_hold",
    "release_hold",
    "confirm_database",
}


def talk(action):
    async def main():
        async with Client(mcp_server.server) as client:
            return await action(client)

    return asyncio.run(main())


def call(name, **arguments):
    return talk(lambda client: client.call_tool(name, arguments))


@pytest.fixture(scope="module")
def tools():
    return {tool.name: tool for tool in talk(lambda client: client.list_tools()).tools}


def told(tool) -> str:
    return " ".join(tool.description.split())


def test_tools_and_their_warnings(tools):
    assert set(tools) == TOOLS
    mail = tools["submit_to_insurer"]
    assert "explicitly approved" in told(mail) and mail.annotations.destructive_hint
    assert set(mail.input_schema["properties"]) == {"ids", "confirm", "preview_id", "send_again"}
    for name in ("undo_event", "correct_record"):
        words = told(tools[name])
        assert "Always call it first without confirm" in words and "Show David the complete preview" in words
        assert "explicitly approved this exact preview in his latest message" in words
        assert tools[name].annotations.destructive_hint and "reason" in tools[name].input_schema["required"]


def test_claude_is_told_what_david_must_see(tools):
    for word in ("payee", "IBAN", "payment reference", "deadline", "warnings", "missing", "deadlines_to_object", "whom_to_pay", "payments_unknown_do_not_transfer_yet"):
        assert word in told(tools["query_bills"])
    assert "never assume that everything was refunded" in told(tools["mark_reclaimed"])
    assert "Never split it yourself" in told(tools["mark_reclaimed"])
    assert "ask for the amount of each" in told(tools["mark_paid"])
    assert "proves nothing" in told(tools["fetch_document"])


def test_no_tool_uses_the_old_words(tools):
    everything = json.dumps([tool.model_dump(mode="json") for tool in tools.values()])
    for old in ("vendor", "query_documents", "group_with", "relation"):
        assert old not in everything


def test_the_argument_schemas_are_complete(tools):
    schemas = {name: json.dumps(tool.input_schema) for name, tool in tools.items()}
    for word in ("bill_medical", "christel", "final_reminder", "dismiss", "assume_paid", "delivered"):
        assert word in schemas["resolve_ambiguous"]
    assert "paid_date" in schemas["run_batch_ingest"] and "reclaim_status" in schemas["query_bills"]
    assert '"from"' in schemas["mark_reclaimed"] and '"from"' in schemas["mark_reclaim_challenged"]


def test_every_result_and_error_names_the_mode():
    for name in ("query_bills", "query_papers", "list_pending_review"):
        assert call(name).structured_content["mode"] == "test"
    failed = call("mark_paid", transfers=[{"bill": "x", "amount": "1.00"}], date="2026-01-01")
    assert failed.is_error and "[mode: test]" in failed.content[0].text


def test_an_invalid_mode_is_reported(monkeypatch):
    monkeypatch.setenv("CHRISTEL_MODE", "prod")
    failed = call("query_bills")
    assert failed.is_error and "CHRISTEL_MODE" in failed.content[0].text


def test_a_filter_and_a_payment():
    first = file(INVOICE)
    found = call("query_bills", filter={"creditor": "grünspecht", "paid": False}).structured_content
    assert found["outstanding"]["totals_to_transfer"] == {"david": {"EUR": "184.50"}}
    paid = call("mark_paid", transfers=[{"bill": str(first.id), "amount": "100.00"}], date="2026-12-20")
    assert not paid.is_error and sums(first)[2] == "84.50"


def test_a_refusal_names_who_refused():
    first = file(INVOICE)
    call("mark_submitted_to_insurer", ids=[str(first.id)], date="2026-12-20", submit_to="state_care_provider")
    parts = [{"bill": str(first.id), "refused": "34.50", "reason": "Satz"}]
    done = call("mark_reclaim_challenged", **{"from": "state_care_provider"}, parts=parts, date="2027-01-05")
    assert done.structured_content["bills"][0]["reclaims"][0]["status"] == "refused"


# --- Looking at a page --------------------------------------------------------------------------------------


def test_fetch_document_returns_a_page_image_and_never_the_pdf():
    first = file(COLLECTION)
    header, image = call("fetch_document", id=str(first.letters[0].id)).content
    about = json.loads(header.text)
    assert about["mode"] == "test" and about["record"]["pay_to"]["iban"] == COLLECTION["iban"]
    assert "Rechnung" in about["own_transcription"] and (about["page"], about["pages"]) == (1, 1)
    assert image.type == "image" and base64.b64decode(image.data).startswith(b"\xff\xd8")
    assert "Claude" in mcp_server.fetch_document.__doc__


def test_pages_are_fetched_one_at_a_time(inbox):
    path = make_pdf(inbox / "a.pdf", pages=3)
    waiting = ingest.ingest_file(path, extractor=extractor(output(confidence=0.2)))["pending_id"]
    header, _ = call("fetch_document", id=waiting, page=3).content
    assert json.loads(header.text)["pages"] == 3 and json.loads(header.text)["not_filed_yet"]
    assert call("fetch_document", id=waiting, page=4).is_error


def test_even_a_noisy_page_stays_within_what_claude_desktop_shows(inbox):
    noise = Image.frombytes("RGB", (900, 1300), random.Random(1).randbytes(900 * 1300 * 3))
    noise.resize((1800, 2600)).save(inbox / "a.pdf")
    long = output(confidence=0.2, pages=["Zeile\n" * 30_000])
    waiting = ingest.ingest_file(inbox / "a.pdf", extractor=extractor(long))["pending_id"]
    filed = ingest.resolve_ambiguous(waiting, {})["document"]["id"]
    contents = call("fetch_document", id=filed).content
    assert sum(len(part.model_dump_json()) for part in contents) < 150_000


def test_a_paper_can_be_looked_at():
    header, _ = call("fetch_document", id=scan(paper())["document"]["id"]).content
    assert json.loads(header.text)["record"]["title"] == "Testament"


# --- Errors ----------------------------------------------------------------------------------------------------


def test_ingest_without_a_login_is_an_error_and_keeps_the_scan(inbox, monkeypatch):
    path = make_pdf(inbox / "a.pdf")
    error = ExtractionServiceError("Run `claude auth login` in a terminal.")
    monkeypatch.setattr(claude_client.AgentSdkClient, "complete", fail(error))
    failed = call("run_batch_ingest", folder_path=str(inbox))
    assert failed.is_error and "claude auth login" in failed.content[0].text and path.exists()


@pytest.mark.usefixtures("mail_settings")
def test_a_mail_defaults_to_a_preview(monkeypatch):
    sent = []
    monkeypatch.setattr(insurer_email, "smtp_send", lambda message, settings: sent.append(message))
    first = file(INVOICE)
    preview = call("submit_to_insurer", ids=[str(first.id)]).structured_content
    assert preview["sent"] is False and sent == []
    arguments = dict(ids=[str(first.id)], preview_id=preview["preview_id"])
    for not_a_yes in ("true", "yes", 1, "1"):
        assert call("submit_to_insurer", **arguments, confirm=not_a_yes).is_error
    assert call("submit_to_insurer", ids=arguments["ids"], confirm=True).is_error and sent == []
    assert call("submit_to_insurer", **arguments, confirm=True).structured_content["sent"]
    assert len(sent) == 1


def test_an_internal_error_does_not_quote_documents(monkeypatch, caplog):
    monkeypatch.setattr(mcp_server.queries, "query_bills", fail(ValueError("Geheime Diagnose")))
    failed = call("query_bills")
    assert failed.is_error and "ValueError" in failed.content[0].text
    assert "Geheim" not in failed.content[0].text + caplog.text


@pytest.mark.parametrize(
    ("tool", "arguments", "words"),
    [
        ("run_batch_ingest", {"folder_path": "x", "batch_defaults": {"assume_submitted_to": "health_insurance"}}, "submitted_date"),
        ("run_batch_ingest", {"folder_path": "x", "batch_defaults": {"assume_paid": True, "paid_date": "31.12."}}, "paid_date"),
        ("resolve_ambiguous", {"id": "x", "corrected_fields": {"addressee": "Geheim"}}, "addressee"),
        ("query_bills", {"filter": {"addressee": "Geheim"}}, "addressee"),
        ("mark_paid", {"transfers": [{"bill": "Geheim", "amount": "1.00"}], "date": "2026-12-01"}, "bill"),
        ("mark_reclaimed", {"from": "Geheim"}, "from"),
    ],
)
def test_bad_arguments_are_explained_in_plain_words(tool, arguments, words):
    failed = call(tool, **arguments)
    text = failed.content[0].text
    assert failed.is_error and words in text and "[mode: test]" in text
    for noise in ("pydantic", "validation error", "type=", "input_value", "Geheim", "Value error"):
        assert noise not in text


def test_a_cancelled_call_stops_the_batch(inbox):
    async def query(*, prompt, options):
        raise asyncio.CancelledError
        yield

    for name in "12":
        make_pdf(inbox / f"{name}.pdf")
    client = claude_client.AgentSdkClient(query=query)
    result = ingest.run_batch_ingest(inbox, extractor=ingest.Extractor(client))
    assert "cancelled" in result["stopped"] and result["not_processed"] == ["1.pdf", "2.pdf"]


def test_a_plain_sdk_exception_stops_the_batch_without_the_token(inbox, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake-token")

    async def query(*, prompt, options):
        raise Exception("Command failed: fake-token")
        yield

    make_pdf(inbox / "1.pdf")
    client = claude_client.AgentSdkClient(query=query)
    result = ingest.run_batch_ingest(inbox, extractor=ingest.Extractor(client))
    assert result["stopped"] and "fake-token" not in json.dumps(result)


def test_private_settings_are_kept_from_the_claude_process(mail_settings, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "gh-secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake-token")
    before = config.smtp_settings()
    claude_client.clean_environment()
    values = " ".join(os.environ.values())
    for private in ("smtp.invalid", before.password, "gh-secret", "d-insurer", "K-123", "Mustermann"):
        assert private not in values
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "fake-token" and "PATH" in os.environ
    assert config.smtp_settings() == before
    assert config.contract_number(config.Addressee.DAVID) == "K-123"


def test_a_real_stdio_server_works_without_a_login(tmp_path):
    first = file()
    log = tmp_path / "stderr.txt"
    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", "christel.mcp_server"], env=dict(os.environ), cwd=str(tmp_path)
    )

    async def main():
        with open(log, "w") as errors:
            async with Client(stdio_client(parameters, errlog=errors)) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                arguments = {"transfers": [{"bill": str(first.id), "everything_open": True}], "date": "2026-05-01"}
                paid = await client.call_tool("mark_paid", arguments)
                return names, paid, await client.call_tool("query_bills", {})

    names, paid, answer = asyncio.run(main())
    assert names == TOOLS
    assert not paid.is_error and len(bill(first).transfers) == 1
    assert answer.structured_content["mode"] == "test"
    assert "mode: test" in log.read_text()
