"""Emailing medical bills to the health insurer: preview first, then a confirmed send.

The text is a fixed template (see PLAN.md), never written by a model. The attachments are
copies without christel's metadata and text layer. Sending needs the id of the preview David approved.

One mail is one reclaim with one part per bill, over the bill's own amount and never its fees. The outbox
(see `outbox`) keeps a bill from being sent twice if a mail's outcome is not known.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import smtplib
import ssl
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import date, datetime
from decimal import Decimal
from email.message import EmailMessage
from typing import Any
from uuid import UUID

from christel import amend, config, filing, mutations, outbox, pdf_sync, status, store
from christel.current import BillState, State, cancelled_ids
from christel.errors import ChristelError, EmailError, describe
from christel.models import (
    Addressee,
    ChargeType,
    Letter,
    Reclaim,
    ReclaimPart,
    Role,
)

TARGET = "health_insurance"
MAX_ATTACHMENT_BYTES = 18 * 1024 * 1024  # Gmail's limit is 25 MB including encoding


class NotSentError(Exception):
    """The mail was certainly not accepted by the server."""


Transport = Callable[[EmailMessage, config.SmtpSettings], None]


def smtp_send(message: EmailMessage, settings: config.SmtpSettings) -> None:
    """Send over STARTTLS. NotSentError if it certainly failed; anything else is unclear."""
    try:
        server = smtplib.SMTP(settings.host, settings.port, timeout=60)
    except (OSError, smtplib.SMTPException) as exc:
        raise NotSentError(f"{settings.host} could not be reached: {exc}") from exc
    try:
        try:
            server.starttls(context=ssl.create_default_context())
            server.login(settings.user, settings.password)
        except smtplib.SMTPAuthenticationError as exc:
            raise NotSentError("The mail server refused the login (Gmail needs an app password).") from exc
        except (OSError, smtplib.SMTPException) as exc:
            raise NotSentError(f"The secure connection to {settings.host} failed: {exc}") from exc
        try:
            server.send_message(message)
        except (
            smtplib.SMTPRecipientsRefused,
            smtplib.SMTPSenderRefused,
            smtplib.SMTPDataError,
            smtplib.SMTPNotSupportedError,
        ) as exc:
            raise NotSentError(f"The mail server refused the mail: {exc}") from exc
    finally:
        with suppress(OSError, smtplib.SMTPException):
            server.quit()


# --- Composing ---------------------------------------------------------------

Attached = tuple[BillState, Letter, str, bytes]


def _check(bill: BillState, state: State) -> str | None:
    if status.PAYMENTS_UNKNOWN in bill.tags:
        return (
            "it was restored from its PDFs, so it is not known whether it was submitted or refunded before. Once David has "
            f"checked that, record it, and remove the tag '{status.PAYMENTS_UNKNOWN}' with correct_record"
        )
    if why := mutations.why_not_reclaimable(bill, TARGET, state, by_mail=True):
        return why
    for member, _ in _claim(bill, state).parts:
        if not _to_attach(member):
            which = "" if member.id == bill.id else f" of {mutations.say(member)}, which was rolled into it,"
            return f"neither the invoice{which} nor a receipt is filed, so there is nothing to attach"
    return None


def _claim(bill: BillState, state: State) -> status.Claim:
    """One line of the mail for each of its parts: the bill itself, or those rolled into it."""
    return status.claim(bill, TARGET, state)


def _combining(bill: BillState, state: State) -> list[Letter]:
    """The letters that combined earlier bills into this one."""
    found = [bill.letter(charge.from_letter) for charge in bill.rolled_in]
    for charge in bill.rolled_in:
        found += _combining(state.bill(charge.from_bill), state)
    return list({letter.id: letter for letter in found}.values())


def _to_attach(bill: BillState) -> list[Letter]:
    """The invoice and its corrections; a receipt only if there is no invoice. Never reminders."""
    wanted = (Role.INVOICE, Role.CORRECTION) if bill.invoice else (Role.RECEIPT, Role.CORRECTION)
    letters = [letter for letter in bill.letters if letter.role in wanted]
    return sorted(letters, key=lambda letter: (letter.issued, wanted.index(letter.role)))


def _earlier_submissions(bill: BillState, state: State) -> list[str]:
    """In words: reclaims of this bill, or of one that shared a letter with it, also undone ones."""
    found = []
    left_out = {other.id for other in _claim(bill, state).left_out}  # they are not in this mail
    for other in status.ever_together(bill, state):
        if other.id in left_out:
            continue
        for reclaim in state.reclaims:
            gone = cancelled_ids(reclaim.stored)
            for part in reclaim.stored.parts:
                named = {part.bill, *(p.bill for p in reclaim.parts if p.id == part.id)}
                if other.id in named and reclaim.now.to == TARGET:
                    undone = ", which was undone" if not reclaim.counts or part.id in gone else ""
                    which = "this bill" if other.id == bill.id else f"{other.id} ({other.creditor}), once linked to it,"
                    how = "emailed" if reclaim.now.sent_by == "email" else "submitted"
                    found.append(f"{which} was recorded as {how} on {reclaim.now.submitted}{undone}")
    return list(dict.fromkeys(found))


def _refuse_sending_twice(bills: list[BillState], state: State) -> None:
    """A reclaim that was undone, or recorded on a former part of the bill, may have reached the insurer."""
    for bill in bills:
        earlier = _earlier_submissions(bill, state)
        if earlier:
            raise EmailError(
                f"Nothing was sent. {mutations.say(bill)}: {'; '.join(earlier)}. A mail cannot be recalled, so the "
                "insurer may already have this claim. Ask David whether he wants to send it a second time. Only if "
                "he says so, repeat with send_again=true."
            )


def _refuse_unclear(bills: list[BillState], state: State, waiting: dict[str, str]) -> None:
    """Every selected bill is unsubmitted, so an outbox entry means an unknown outcome."""
    for bill in bills:
        if unclear := outbox.unclear(bill, state, waiting):
            raise EmailError(
                f"Nothing was sent. {unclear[0]}. Ask David to look in his mail account's Sent folder, then use "
                "resolve_unclear_mail: sent true if the mail is there, false if it is not."
            )


def _german_amount(amount: Decimal, currency: str) -> str:
    return f"{amount:,.2f}".translate(str.maketrans(",.", ".,")) + f" {currency}"


def _attachments(bills: list[BillState], state: State) -> list[Attached]:
    found: list[Attached] = []
    for bill in bills:
        members = [(member, letter) for member, _ in _claim(bill, state).parts for letter in _to_attach(member)]
        wanted = {letter.id: (member, letter) for member, letter in [*((bill, e) for e in _combining(bill, state)), *members]}
        for member, letter in wanted.values():
            path, filed_path = filing.locate(state, letter.id), state.filed_path(letter.id)
            if not path.is_file():
                raise EmailError(f"Nothing was sent. The filed PDF {filed_path} is missing.")
            if filing.id_in(path) != letter.id:
                raise EmailError(
                    f"Nothing was sent. {filed_path} does not carry this letter's id; check the file, then run "
                    "resync_pdf_metadata."
                )
            name = f"Rechnung_{len(found) + 1:02}_{letter.issued}.pdf"
            found.append((member, letter, name, pdf_sync.copy_without_metadata(path)))
    size = sum(len(data) for *_, data in found)
    if size > MAX_ATTACHMENT_BYTES:
        raise EmailError(f"Nothing was sent. The PDFs total {size / 1e6:.0f} MB; submit fewer at a time.")
    return found


def _bill_line(bill: BillState, claimed: Decimal) -> str:
    number = status.invoice_number(bill)
    issued = (bill.invoice or _to_attach(bill)[0]).issued
    named = f"Rechnungsnummer {number}" if number else "ohne Rechnungsnummer"
    amount = _german_amount(claimed, bill.currency)
    return f"- {bill.creditor}, {named}, Rechnungsdatum {issued:%d.%m.%Y}, {amount}"


def _total(lines: list[tuple[BillState, Decimal]]) -> str:
    totals: dict[str, Decimal] = {}
    for bill, amount in lines:
        totals[bill.currency] = totals.get(bill.currency, Decimal(0)) + amount
    return " und ".join(_german_amount(amount, currency) for currency, amount in totals.items())


def _warnings(bills: list[BillState], state: State) -> list[str]:
    warnings = []
    for bill in bills:
        claim = _claim(bill, state)
        for member, amount in claim.parts:
            less = [c.amount for c in member.charges if c.type is ChargeType.CREDIT]
            direct = [p.amount for p in member.third_party_payments if p.paid_by == TARGET]
            why = [f"the credit note over {_german_amount(-credit, member.currency)}" for credit in less]
            why += [f"{_german_amount(paid, member.currency)} that the insurer paid directly" for paid in direct]
            if why:
                warnings.append(
                    f"{mutations.say(member)}: {_german_amount(amount, member.currency)} is claimed, less than the invoice shows, because "
                    f"of {' and '.join(why)}. The mail does not explain that."
                )
        if bill.rolled_in:
            warnings.append(
                f"{mutations.say(bill)}: earlier bills were rolled into it. The mail claims {_german_amount(claim.amount, bill.currency)}, "
                f"with one line for each of: {'; '.join(mutations.say(member) for member, _ in claim.parts)}."
            )
        warnings += [f"LEFT OUT, because it was already reclaimed: {mutations.say(other)}." for other in claim.left_out]
        own = (ChargeType.PRINCIPAL, ChargeType.ROLLED_IN)
        fees = status.total(charge.amount for charge in bill.charges if charge.type not in own and charge.amount > 0)
        if fees:
            warnings.append(
                f"{mutations.say(bill)}: its fees of {_german_amount(fees, bill.currency)} are not claimed; insurers do "
                "not usually pay them."
            )
        warnings += [f"SECOND TIME: {mutations.say(bill)}: {earlier}." for earlier in _earlier_submissions(bill, state)]
    return warnings


def _body(lines: list[tuple[BillState, Decimal]], addressee: Addressee) -> str:
    name = config.insured_name(addressee)
    counted = f"{len(lines)} {'Rechnung' if len(lines) == 1 else 'Rechnungen'}"
    if addressee is Addressee.CHRISTEL:  # her estate, never anyone else's
        opening = f"für den Nachlass meiner verstorbenen Mutter, {name}, übersende ich Ihnen anbei {counted}"
    else:
        opening = f"anbei übersende ich Ihnen {counted}"
    return "\n".join(
        [
            "Sehr geehrte Damen und Herren,",
            "",
            f"{opening} mit der Bitte um Prüfung und Erstattung.",
            "",
            f"Versicherte Person: {name}",
            f"Vertragsnummer: {config.contract_number(addressee)}",
            "",
            "Eingereichte Rechnungen:",
            *(_bill_line(bill, amount) for bill, amount in lines),
            "",
            *([f"Gesamtbetrag: {_total(lines)}", ""] if len(lines) > 1 else []),
            "Die Unterlagen finden Sie als PDF im Anhang. Bei Rückfragen stehe ich Ihnen gerne zur Verfügung.",
            "",
            "Ich bedanke mich im Voraus und verbleibe",
            "mit besten Grüßen,",
            "",
            config.mail_signature(),
            "",
        ]
    )


def _compose(
    bills: list[BillState], attached: list[Attached], recipient: str, sender: str, state: State
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = (
        f"{config.mail_subject_prefix()}Einreichung von Rechnungen zur Erstattung, "
        f"Vertragsnummer {config.contract_number(bills[0].addressee)}"
    )
    lines = [part for bill in bills for part in _claim(bill, state).parts]
    message.set_content(_body(lines, bills[0].addressee))
    for _, _, name, data in attached:
        message.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    return message


def _preview(
    message: EmailMessage, bills: list[BillState], attached: list[Attached], warnings: list[str], state: State
) -> dict[str, Any]:
    return {
        "mode": config.mode(),
        "addressee": bills[0].addressee.value,
        "live_mode_recipient": config.live_insurer(bills[0].addressee),
        "recipient": message["To"],
        "sender": message["From"],
        "warnings": warnings,
        "subject": message["Subject"],
        "body": message.get_body(("plain",)).get_content(),
        "bills": [
            {
                "bill_id": str(bill.id),
                "creditor": bill.creditor,
                "invoice_number": status.invoice_number(bill),
                "amount": _german_amount(_claim(bill, state).amount, bill.currency),
            }
            for bill in bills
        ],
        "attachments": [
            {"attached_as": name, "id": str(letter.id), "bill_id": str(bill.id), "filed_path": state.filed_path(letter.id)}
            for bill, letter, name, _ in attached
        ],
    }


def _preview_id(preview: dict[str, Any], message: EmailMessage, bills: list[BillState], state: State) -> str:
    """Changes with anything David saw or that is sent, and with anything else on file for the bills."""
    content = {
        "preview": preview,
        "bills": [
            other.stored.model_dump(mode="json")
            for bill in bills
            for other in (bill, *(member for member, _ in _claim(bill, state).parts))
        ],
        "attachments": [hashlib.sha256(part.get_content()).hexdigest() for part in message.iter_attachments()],
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()[:32]


# --- The tool ------------------------------------------------------------------


def _select(ids: Sequence[UUID | str], state: State) -> list[BillState]:
    try:
        bills = mutations.find_bills(ids, state)
        problems = [f"{mutations.say(bill)} ({bill.id}): {why}" for bill in bills if (why := _check(bill, state))]
        if problems:
            raise mutations.refuse("; ".join(problems))
        mutations.one_person(bills)
    except ChristelError as exc:
        raise EmailError(f"Nothing was sent. {exc}") from exc
    return bills


def submit_to_insurer(
    ids: Sequence[UUID | str],
    confirm: bool = False,
    preview_id: str | None = None,
    transport: Transport | None = None,
    send_again: bool = False,
) -> dict[str, Any]:
    """Without `confirm`, a preview and its id; with it and that id, the same mail is sent.

    `send_again` is needed for a bill whose earlier reclaim was undone, or was recorded on a bill that
    shared a letter with it.
    """
    with store.locked():  # held throughout, so that two calls cannot send the same claim
        before = store.load()
        bills = _select(ids, before)
        waiting = outbox.load()
        _refuse_unclear(bills, before, waiting)
        if send_again is not True:
            _refuse_sending_twice(bills, before)
        recipient = config.insurer_recipient(bills[0].addressee)
        settings = config.smtp_settings()
        attached = _attachments(bills, before)
        message = _compose(bills, attached, recipient, settings.user, before)
        preview = _preview(message, bills, attached, _warnings(bills, before), before)
        current_id = _preview_id(preview, message, bills, before)
        if confirm is not True:
            return {"sent": False, "preview_id": current_id, "preview": preview}
        if not secrets.compare_digest(str(preview_id).encode(), current_id.encode()):
            raise EmailError(
                "Nothing was sent. The preview_id is missing or belongs to a different or outdated "
                "preview. Call it again without confirm, show David the new preview and ask him again."
            )

        keys = [str(bill.id) for bill in bills]
        outbox.start({str(bill.id): _claim(bill, before).amount for bill in bills}, waiting)
        try:
            (transport or smtp_send)(message, settings)
        except NotSentError as exc:
            outbox.save(waiting)
            raise EmailError(f"The mail was NOT sent; nothing was recorded. {exc}") from exc
        except Exception as exc:
            raise EmailError(
                f"It is unclear whether the mail to {recipient} was sent ({describe(exc)}). Nothing was recorded. "
                "Do NOT send it again. Ask David to look in his mail account's Sent folder, then use resolve_unclear_mail."
            ) from exc

        try:
            draft = store.Draft(before)
            reclaim = mutations.add_reclaim(draft, bills, TARGET, date.today(), "email")  # noqa: DTZ011 - David's calendar
            after = draft.finish()
            report = mutations.save(after, before)
        except Exception as exc:
            raise EmailError(
                f"The mail to {recipient} WAS SENT, but recording it failed ({describe(exc)}). Do NOT send it "
                f"again. Use resolve_unclear_mail with sent: true for: {', '.join(keys)}."
            ) from exc
        with suppress(EmailError):  # harmless if it stays: these are now refused as submitted
            outbox.save(waiting)
        return {"sent": True, "mail": preview, "reclaim_id": str(reclaim.id), **report}


def resolve_unclear_mail(
    ids: Sequence[UUID | str], sent: bool, confirm: bool = False, preview_id: str | None = None
) -> dict[str, Any]:
    """David has looked in his Sent folder: records the mail as the reclaim that it was, or as never sent.

    It is always about the whole mail, even if only one of its bills is named.
    """
    with store.locked():
        before, waiting = store.load(), outbox.load()
        named = [str(bill.id) for bill in mutations.find_bills(ids, before)]
        started = {waiting[key]["started"] if key in waiting else None for key in named}
        if None in started:
            raise mutations.refuse("There is no mail with an unclear outcome for this bill")
        if len(started) > 1:
            raise mutations.refuse("These bills were in different mails. Resolve one mail at a time")
        [when] = started
        mail = {key: Decimal(entry["amount"]) for key, entry in waiting.items() if entry["started"] == when}
        recorded = [key for key in mail if outbox.is_recorded(key, before)]
        if recorded and sent is not True:
            raise mutations.refuse(
                f"A reclaim is recorded for {', '.join(recorded)}. If nothing was sent, undo that reclaim first (undo_event)"
            )
        on = datetime.fromisoformat(when).date()
        about = {
            "mail": {"started": when, "bills": [{"bill_id": key, "amount": str(amount)} for key, amount in mail.items()]},
            "outcome": "sent" if sent is True else "not sent",
        }
        draft = store.Draft(before)
        missing = {key: amount for key, amount in mail.items() if key not in recorded}
        if sent is True and missing:
            parts = [draft.new(ReclaimPart, bill=UUID(key), amount=amount) for key, amount in missing.items()]
            draft.data.reclaims.append(draft.new(Reclaim, to=TARGET, submitted=on, sent_by="email", parts=parts))
            warnings = ["It is recorded as sent, and these bills are not mailed again. Is the mail really in the Sent folder?"]
            done = amend.preview_or_save("resolve_unclear_mail", about, warnings, before, draft.finish(), confirm, preview_id)
        else:
            warning = "These bills can be mailed again. If the insurer did get that mail, the claim would arrive twice."
            preview = {"mode": config.mode(), "action": "resolve_unclear_mail"} | about
            preview |= {"warnings": [warning] if sent is not True else ["Its reclaim is already recorded; only the note goes."]}
            done = amend.not_approved(preview, before, confirm, preview_id) or {"changed": True, "done": preview}
        if done["changed"] and sent is True:
            with suppress(EmailError):  # harmless if it stays: the reclaim is recorded
                outbox.forget(list(mail))
        elif done["changed"]:
            outbox.forget(list(mail))
        return done
