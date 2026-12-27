"""Mails to the insurer: the approved text, a preview first, and no claim sent twice."""

import io
import json
import shutil
import smtplib
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pikepdf
import pytest

from christel import (
    amend,
    atomic,
    config,
    filing,
    insurer_email,
    mutations,
    pdf_sync,
    status,
    store,
)
from christel.errors import ConfigError, EmailError
from christel.insurer_email import NotSentError, submit_to_insurer
from tests.conftest import INSURERS, TEST_ADDRESS
from tests.helpers import (
    FINAL_REMINDER,
    INVOICE,
    REMINDER,
    answer,
    assert_consistent,
    bill,
    confirmed,
    fail,
    file,
    make_pdf,
    output,
    pdf_hashes,
    scan,
    send,
)
from tests.test_payments import lock_is_held

pytestmark = pytest.mark.usefixtures("mail_settings")
DAY = date(2027, 2, 1)


class Mailer:
    def __init__(self, error=None):
        self.sent, self.error = [], error

    def __call__(self, message, settings):
        if self.error:
            raise self.error
        self.sent.append(message)


ONCOLOGY = output(issuer="Onkologie Süd", number=None, reference=None, amount_demanded="1234.50", tags=["chemo"])


@pytest.fixture
def one():
    return file(ONCOLOGY)


def lab(person="david", amount="10.05", number="R-7", **more):
    fields = dict(issuer="Labor Ost", addressee=person, amount_demanded=amount, number=number, reference=number)
    return file(output(**fields | {"issued": "2026-05-09", "due": None} | more))


def mailed(*bills, **more):
    mail = Mailer()
    send([found.id for found in bills], mail, **more)
    [message] = mail.sent
    return message, message.get_body(("plain",)).get_content().replace("\r\n", "\n")


def reclaim_status(which):
    return status.reclaim_status(bill(which), store.load())


# --- Preview and text -----------------------------------------------------------------------


def test_a_preview_sends_and_records_nothing(one):
    mail, before = Mailer(), config.documents_json_path().read_bytes()
    result = submit_to_insurer([one.id], transport=mail)
    assert result["sent"] is False and mail.sent == []
    assert result["preview"]["recipient"] == TEST_ADDRESS and result["preview"]["subject"].startswith("[TEST] ")
    assert config.documents_json_path().read_bytes() == before


@pytest.mark.parametrize("confirm", ["true", 1, None])
def test_only_a_real_true_confirms(one, confirm):
    mail = Mailer()
    preview_id = submit_to_insurer([one.id])["preview_id"]
    assert submit_to_insurer([one.id], confirm, preview_id, mail)["sent"] is False and mail.sent == []


def test_a_confirmed_mail_in_test_mode_never_reaches_the_insurer(one):
    mail, files = Mailer(), pdf_hashes()
    assert send([one.id], mail)["sent"]
    [message] = mail.sent
    assert message["To"] == TEST_ADDRESS
    assert not [address for address in INSURERS.values() if address in message.as_string()]
    [attachment] = message.iter_attachments()
    assert attachment.get_content().startswith(b"%PDF")
    [reclaim] = store.load().reclaims
    assert (reclaim.now.sent_by, reclaim.now.to, len(reclaim.parts)) == ("email", "health_insurance", 1)
    assert json.loads(config.outbox_path().read_text()) == {} and pdf_hashes() == files
    assert_consistent()


# The text David approved; see PLAN.md.
ONE_BILL = """Sehr geehrte Damen und Herren,

anbei übersende ich Ihnen 1 Rechnung mit der Bitte um Prüfung und Erstattung.

Versicherte Person: Max Mustermann
Vertragsnummer: K-123

Eingereichte Rechnungen:
- Onkologie Süd, ohne Rechnungsnummer, Rechnungsdatum 03.04.2026, 1.234,50 EUR

Die Unterlagen finden Sie als PDF im Anhang. Bei Rückfragen stehe ich Ihnen gerne zur Verfügung.

Ich bedanke mich im Voraus und verbleibe
mit besten Grüßen,

Dr. Max Mustermann
"""


def test_the_approved_text_for_one_bill(one):
    message, body = mailed(one)
    assert body == ONE_BILL
    assert message["Subject"] == "[TEST] Einreichung von Rechnungen zur Erstattung, Vertragsnummer K-123"


def test_several_bills_are_listed_and_added_up(one):
    _, body = mailed(one, lab())
    assert "anbei übersende ich Ihnen 2 Rechnungen mit der Bitte" in body
    assert "- Labor Ost, Rechnungsnummer R-7, Rechnungsdatum 09.05.2026, 10,05 EUR\n" in body
    assert "\n\nGesamtbetrag: 1.244,55 EUR\n\nDie Unterlagen" in body


@pytest.mark.parametrize("person", ["david", "christel", "jakob"])
def test_only_her_claims_are_written_for_the_estate(person):
    _, body = mailed(lab(person))
    estate = (
        "\n\nfür den Nachlass meiner verstorbenen Mutter, Erna Mustermann, übersende ich Ihnen anbei "
        "1 Rechnung mit der Bitte um Prüfung und Erstattung.\n\nVersicherte Person: Erna Mustermann\n"
    )
    assert (estate in body) is ("Nachlass" in body) is (person == "christel")
    assert "Gesamtbetrag" not in body
    _, body = mailed(lab(person, number="R-8", issued="2026-06-09"), lab(person, number="R-9", issued="2026-07-09"))
    assert "Gesamtbetrag: 20,10 EUR" in body


@pytest.mark.parametrize("setting", ["DAVID_FULL_NAME", "INSURER_CONTRACT_NUMBER_DAVID", "EMAIL_SIGNATURE_NAME"])
def test_missing_details_are_marked_in_test_mode_and_refused_in_live_mode(monkeypatch, setting):
    monkeypatch.setenv(setting, "")
    assert f"[{setting} fehlt]" in mailed(lab())[1]
    monkeypatch.setenv("CHRISTEL_MODE", "live")
    config.inbox_dir().mkdir()
    first = lab()
    with pytest.raises(ConfigError, match=setting):
        submit_to_insurer([first.id])


# --- What is claimed and attached ---------------------------------------------------------------


def test_only_the_bills_own_amount_is_claimed_and_reminders_are_not_attached():
    first = file(INVOICE)
    file(REMINDER)
    file(FINAL_REMINDER)
    preview = submit_to_insurer([first.id])["preview"]
    assert "184,50 EUR" in preview["body"] and "189,50" not in preview["body"]
    [attached] = preview["attachments"]
    assert attached["id"] == str(first.letters[0].id)
    assert any("fees of 5,00 EUR" in warning for warning in preview["warnings"])
    send([first.id], Mailer())
    assert str(store.load().reclaims[0].parts[0].amount) == "184.50"


def test_a_correction_is_claimed_and_attached_with_its_invoice():
    first = file(INVOICE)
    file(INVOICE, role="correction", refers_to="PG-2026-0815", number="K-1", issued="2026-12-01", amount_demanded="150.00")
    preview = submit_to_insurer([first.id])["preview"]
    assert "150,00 EUR" in preview["body"] and len(preview["attachments"]) == 2


def test_a_credit_note_is_mentioned_to_david():
    first = file(INVOICE)
    note = INVOICE | {"role": "credit_note", "number": "GS-1", "refers_to": "PG-2026-0815", "issued": "2026-12-01", "amount_demanded": "34.50"}
    answer(scan(note), bill_id=str(first.id), credit_note=True)
    assert any("credit note over 34,50 EUR" in w for w in submit_to_insurer([first.id])["preview"]["warnings"])


def test_attachments_carry_no_christel_metadata(one):
    path = config.resolve_filed_path(store.load().filed_path(one.letters[0].id))
    filed = path.read_bytes()
    [attachment] = mailed(one)[0].iter_attachments()
    data = attachment.get_content()
    with pikepdf.open(io.BytesIO(data)) as copy:
        assert "/Metadata" not in copy.Root and "/Info" not in copy.trailer
    for private in (b"christel.invalid", str(one.id).encode()):
        assert private in filed and private not in data
    assert path.read_bytes() == filed


def test_a_wrong_or_missing_pdf_is_never_attached(one):
    other = lab()
    path, wrong = (config.resolve_filed_path(store.load().filed_path(b.letters[0].id)) for b in (one, other))
    path.write_bytes(wrong.read_bytes())
    with pytest.raises(EmailError, match="does not carry"):
        submit_to_insurer([one.id])
    path.unlink()
    with pytest.raises(EmailError, match="missing"):
        submit_to_insurer([one.id])


def test_the_size_limit(one, monkeypatch):
    monkeypatch.setattr(insurer_email, "MAX_ATTACHMENT_BYTES", 10)
    with pytest.raises(EmailError, match="fewer at a time"):
        submit_to_insurer([one.id])


def test_one_ineligible_bill_refuses_the_batch(one):
    submitted = lab(number="R-1")
    mutations.mark_submitted_to_insurer([submitted.id], DAY, "health_insurance")
    ordinary = file(output(category="bill", issuer="Stadtwerke", number="S-1", reference="S-1"))
    orphan = file(REMINDER)
    mail = Mailer()
    for bad in (submitted, ordinary, orphan, one):
        with pytest.raises(EmailError, match="Nothing was sent"):
            send([one.id, bad.id], mail)
    with pytest.raises(EmailError, match="Nothing was sent"):
        send([], mail)
    assert mail.sent == [] and reclaim_status(one) == "not_submitted"


def test_a_reclaim_to_the_other_body_does_not_block_the_mail(one):
    mutations.mark_submitted_to_insurer([one.id], DAY, "state_care_provider")
    assert send([one.id], Mailer())["sent"]


# --- The preview id ---------------------------------------------------------------------------------


def test_sending_needs_the_matching_preview(one, monkeypatch):
    mail = Mailer()

    def confirm(preview_id):
        return submit_to_insurer([one.id], True, preview_id, mail)

    def preview():
        return submit_to_insurer([one.id])["preview_id"]

    first = preview()
    assert first == preview()
    for wrong in (None, "", "x", first[:-1]):
        with pytest.raises(EmailError, match="preview"):
            confirm(wrong)

    def other_pages():
        state, letter = store.load(), one.letters[0].id
        path = config.resolve_filed_path(state.filed_path(letter))
        path.unlink()
        pdf_sync.write_filed_pdf(make_pdf(config.inbox_dir() / "x.pdf", pages=2), path, filing.stamp(state, letter), None)

    changes = [
        lambda: monkeypatch.setenv("CHRISTEL_TEST_EMAIL", "someone.else@test.invalid"),
        lambda: monkeypatch.setenv("DAVID_FULL_NAME", "Another Name"),
        lambda: mutations.mark_paid([{"bill": one.id, "amount": "1.00"}], DAY),
        other_pages,
    ]
    for change in changes:
        old = preview()
        change()
        with pytest.raises(EmailError, match="preview"):
            confirm(old)
    assert mail.sent == [] and confirm(preview())["sent"] and len(mail.sent) == 1


def test_a_new_letter_outdates_the_preview():
    first, mail = file(INVOICE), Mailer()
    old = submit_to_insurer([first.id])["preview_id"]
    file(REMINDER)
    with pytest.raises(EmailError, match="preview"):
        submit_to_insurer([first.id], True, old, mail)
    assert mail.sent == []


def test_a_preview_for_other_bills_does_not_count(one):
    preview_id = submit_to_insurer([lab().id])["preview_id"]
    with pytest.raises(EmailError, match="preview"):
        submit_to_insurer([one.id], True, preview_id, fail(AssertionError("sent")))


# --- Never twice ----------------------------------------------------------------------------------------


def test_a_refused_claim_is_not_mailed_again(one):
    send([one.id], Mailer())
    mutations.mark_reclaim_challenged([{"bill": one.id, "refused": "34.50", "reason": "Satz"}], date(2027, 3, 1))
    with pytest.raises(EmailError, match="objection needs its own letter"):
        send([one.id], Mailer())


def test_a_certain_failure_records_nothing_and_can_be_retried(one):
    with pytest.raises(EmailError, match="NOT sent"):
        send([one.id], Mailer(NotSentError("login refused")))
    assert reclaim_status(one) == "not_submitted" and send([one.id], Mailer())["sent"]


@pytest.mark.parametrize("lost", [False, True])
def test_an_unclear_outcome_blocks_sending_again(one, lost):
    with pytest.raises(EmailError, match="unclear"):
        send([one.id], Mailer(TimeoutError("timed out")))
    if lost:
        shutil.rmtree(config.state_dir())
    mail = Mailer()
    for options in ({}, {"send_again": True}):
        with pytest.raises(EmailError, match="never recorded"):
            send([one.id], mail, **options)
    assert mail.sent == []


def test_an_unclear_mail_stays_blocked_after_a_letter_moved():
    first = file(INVOICE)
    file(REMINDER)
    with pytest.raises(EmailError, match="unclear"):
        send([first.id], Mailer(TimeoutError()))
    shown = amend.correct_record(first.letters[0].id, {"new_bill": True}, "x")["preview"]
    assert any("never recorded" in warning for warning in shown["warnings"])
    confirmed(amend.correct_record, first.letters[0].id, {"new_bill": True}, "x")
    with pytest.raises(EmailError, match="never recorded"):
        submit_to_insurer([store.load().bills[1].id], send_again=True)


def test_sent_but_not_recorded_says_so_and_blocks_sending_again(one, monkeypatch):
    mail = Mailer()
    with monkeypatch.context() as patch:
        patch.setattr(store, "save", fail(OSError("disk full")))
        with pytest.raises(EmailError, match="WAS SENT, but recording it failed") as error:
            send([one.id], mail)
    assert str(one.id) in str(error.value)
    with pytest.raises(EmailError, match="never recorded"):
        send([one.id], mail)
    mutations.mark_submitted_to_insurer([one.id], date(2027, 3, 1), "health_insurance")
    assert len(mail.sent) == 1 and reclaim_status(one) == "submitted"
    assert json.loads(config.outbox_path().read_text()) == {}


def test_a_locked_outbox_is_a_clear_error(one, monkeypatch):
    mail = Mailer()
    monkeypatch.setattr(atomic, "write_text", fail(PermissionError(13, "in use")))
    with pytest.raises(EmailError, match="Nothing was sent.*outbox.*open in another program"):
        send([one.id], mail)
    assert mail.sent == []


def test_the_mail_is_sent_under_the_lock(one):
    held = []
    send([one.id], lambda message, settings: held.append(lock_is_held()))
    assert held == [True]


def test_parallel_confirmations_send_one_mail(one):
    mail = Mailer()
    preview_id = submit_to_insurer([one.id])["preview_id"]

    def confirm(_):
        try:
            return submit_to_insurer([one.id], True, preview_id, mail)
        except EmailError:
            return None

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(confirm, range(4)))
    assert len(mail.sent) == 1 and sum(bool(result) for result in results) == 1


# --- One insurer per person ---------------------------------------------------------------------------------


@pytest.fixture
def live(monkeypatch):
    """Live mode, on the temporary folders, with bills for David and Christel."""
    monkeypatch.setenv("CHRISTEL_MODE", "live")
    config.inbox_dir().mkdir()
    return {person: lab(person, f"{len(person)}.05", f"R-{person}") for person in ("david", "christel")}


def test_each_person_has_their_own_insurer(live):
    for person, name in (("david", "Max Mustermann"), ("christel", "Erna Mustermann")):
        message, body = mailed(live[person])
        assert message["To"] == INSURERS[person] and f"Versicherte Person: {name}" in body
        assert not message["Subject"].startswith("[TEST]")


@pytest.mark.parametrize("confirm", [False, True])
def test_her_claim_is_refused_if_only_his_insurer_is_known(live, monkeypatch, confirm):
    monkeypatch.setenv("INSURER_EMAIL_CHRISTEL", "")
    mail = Mailer()
    with pytest.raises(ConfigError, match="INSURER_EMAIL_CHRISTEL"):
        submit_to_insurer([live["christel"].id], confirm, None, mail)
    assert mail.sent == [] and reclaim_status(live["christel"]) == "not_submitted"


def test_mixed_batches_are_refused_in_live_mode(live):
    with pytest.raises(EmailError, match="different people .christel, david."):
        send([found.id for found in live.values()], fail(AssertionError("sent")))


def test_mixed_batches_are_refused_in_test_mode(one):
    with pytest.raises(EmailError, match="different people"):
        send([one.id, lab("christel").id], fail(AssertionError("sent")))


def test_test_mode_names_the_live_insurer_without_needing_it():
    for person, expected in (("christel", INSURERS["christel"]), ("jakob", "not configured")):
        preview = submit_to_insurer([lab(person, f"{len(person)}.05", person).id])["preview"]
        assert preview["addressee"] == person and preview["recipient"] == TEST_ADDRESS
        assert expected in preview["live_mode_recipient"] and person in preview["live_mode_recipient"]


def test_recording_a_claim_made_otherwise_needs_no_address(live, monkeypatch):
    monkeypatch.setenv("INSURER_EMAIL_CHRISTEL", "")
    mutations.mark_submitted_to_insurer([live["christel"].id], DAY, "health_insurance")
    assert reclaim_status(live["christel"]) == "submitted"


def test_a_missing_address_sends_nothing(one, monkeypatch):
    monkeypatch.setenv("CHRISTEL_TEST_EMAIL", "")
    with pytest.raises(ConfigError, match="CHRISTEL_TEST_EMAIL"):
        send([one.id], fail(AssertionError("sent")))


@pytest.mark.parametrize("address", ["Claims@D-insurer.invalid", "claims+test@d-insurer.invalid"])
def test_test_mail_never_goes_to_an_insurer_however_written(one, monkeypatch, address):
    for test_address, insurer in ((address, "claims@d-insurer.invalid"), ("claims@d-insurer.invalid", address)):
        monkeypatch.setenv("CHRISTEL_TEST_EMAIL", test_address)
        monkeypatch.setenv("INSURER_EMAIL_DAVID", insurer)
        with pytest.raises(ConfigError, match="insurer's address"):
            submit_to_insurer([one.id])


# --- smtplib transport ------------------------------------------------------------------------------------------


class FakeServer:
    def __init__(self, fail_at=None, error=None):
        self.steps, self.fail_at, self.error = [], fail_at, error

    def __call__(self, host, port, timeout):
        return self

    def _step(self, name):
        self.steps.append(name)
        if name == self.fail_at:
            raise self.error

    def starttls(self, context):
        assert context.check_hostname
        self._step("starttls")

    def login(self, user, password):
        self._step("login")

    def send_message(self, message):
        self._step("send")

    def quit(self):
        self._step("quit")


def transmit(monkeypatch, server):
    monkeypatch.setattr(smtplib, "SMTP", server)
    insurer_email.smtp_send(None, config.smtp_settings())


def test_the_transport_encrypts_before_logging_in(monkeypatch):
    server = FakeServer("quit", smtplib.SMTPServerDisconnected())  # a failing goodbye is no failure
    transmit(monkeypatch, server)
    assert server.steps == ["starttls", "login", "send", "quit"]


@pytest.mark.parametrize(
    ("step", "error"),
    [
        ("starttls", smtplib.SMTPNotSupportedError()),
        ("login", smtplib.SMTPAuthenticationError(535, b"")),
        ("send", smtplib.SMTPRecipientsRefused({})),
    ],
)
def test_certain_failures(monkeypatch, step, error):
    with pytest.raises(NotSentError):
        transmit(monkeypatch, FakeServer(step, error))


def test_a_lost_connection_while_sending_is_unclear(monkeypatch):
    with pytest.raises(smtplib.SMTPServerDisconnected):
        transmit(monkeypatch, FakeServer("send", smtplib.SMTPServerDisconnected()))
