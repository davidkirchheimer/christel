"""Turning scans into filed letters and papers: single files, batches, and reviewed items."""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4, uuid5

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    model_validator,
)

from christel import (
    atomic,
    bank,
    charges,
    config,
    decisions,
    filing,
    matching,
    naming,
    pdf_sync,
    pending,
    status,
    store,
)
from christel.current import BillState, State
from christel.errors import (
    ChristelError,
    ConfigError,
    ExtractionServiceError,
    IngestError,
    MutationError,
    StoreError,
    describe,
    explain,
    trace,
)
from christel.extraction import (
    PAPER,
    Amount,
    ExtractedFields,
    Extractor,
    Fee,
    IngestState,
    build_graph,
    final_fields,
    hints,
    implausible,
    in_words,
    merge_corrections,
    minor_doubts,
    questions,
    read_source,
    several_bills,
    why_review,
)
from christel.models import (
    DEMANDING_ROLES,
    Addressee,
    Bill,
    Body,
    Cancelled,
    Category,
    Charge,
    Corrected,
    Letter,
    Paper,
    PaymentMethod,
    PayTo,
    Reclaim,
    ReclaimPart,
    Role,
    Transfer,
)

# Imported after christel.extraction, which switches LangSmith tracing off first.
from langgraph.checkpoint.sqlite import SqliteSaver  # isort: skip
from langgraph.types import Command  # isort: skip

logger = logging.getLogger(__name__)

ESTIMATED_PAYMENT = "Zahlungsdatum geschätzt (Rechnungsdatum)"
NO_TEXT = (
    "The text of this scan could not be read, so the filed PDF cannot be searched. What is recorded about it is complete."
)
PDF_NAMESPACE = UUID("6f1f6a53-1d0c-4c0e-9a43-6f2d5b1c7e10")  # one scan always gets the same id
ABANDONED_AFTER = timedelta(hours=2)  # longer than any single ingest can take


class BatchDefaults(BaseModel):
    """What David says about a whole folder, with the historical dates."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    assume_paid: bool = False
    paid_date: date | None = Field(
        None, description="Leave it out if David does not know it: each invoice's issue date is used, with a note"
    )
    assume_submitted_to: Body | None = None
    submitted_date: date | None = None

    @model_validator(mode="after")
    def _dates_match(self) -> BatchDefaults:
        if self.paid_date and not self.assume_paid:
            raise ValueError("paid_date needs assume_paid")
        if (self.assume_submitted_to is None) != (self.submitted_date is None):
            raise ValueError("assume_submitted_to and submitted_date must be given together")
        today = date.today()  # noqa: DTZ011 - David's calendar
        if any(on and on > today for on in (self.paid_date, self.submitted_date)):
            raise ValueError("dates must not be in the future")
        return self


class GivenCharge(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    type: Literal["principal", "late_fee", "collection_fee", "interest", "other"]
    amount: Amount = Field(gt=0)


def _none(value: Any) -> Any:
    """David may simply say "none"."""
    return None if isinstance(value, str) and value.strip().casefold() in ("none", "null", "keine") else value


OptionalIban = Annotated[str | None, BeforeValidator(_none)]


class Correction(BaseModel):
    """David's answer for one waiting scan: only the fields to change, plus the bill it belongs to."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    category: Literal["bill", "bill_medical", "paper"] | None = None
    addressee: Addressee | None = None
    role: Role | None = None
    issuer: str | None = None
    creditor: str | None = Field(None, description="Who issued the original invoice, if not the issuer")
    number: str | None = Field(None, description="This letter's own number; for an invoice, the invoice number")
    refers_to: str | None = Field(None, description="The invoice number that a later letter names")
    issued: date | None = None
    due: date | None = None
    currency: str | None = None
    amount_demanded: str | None = None
    fees: list[Fee] | None = Field(None, description="Every fee within amount_demanded; [] if there is none")
    payee: str | None = None
    iban: OptionalIban = Field(None, description="As printed; null if David says that there is none, or it cannot be read")
    bic: str | None = None
    reference: str | None = None
    payment_method: PaymentMethod | None = None
    discount_terms: str | None = None
    object_by: date | None = Field(None, description="Last day to object")
    delivered: date | None = Field(None, description="Court payment order only: the date on the envelope")
    title: str | None = Field(None, description="For a paper")
    tags: list[str] | None = None
    bill_id: UUID | None = Field(None, description="The filed bill that this letter belongs to")
    new_bill: StrictBool = Field(False, description="It belongs to none of the filed bills")
    duplicate_of: UUID | None = Field(None, description="Id of the letter or paper that this is a second copy of")
    another_one: StrictBool = Field(
        False, description="Only if asked whether it is a second copy: David says that it is a further letter or paper"
    )
    replacement_for: UUID | None = Field(
        None, description="Id of a letter or paper whose filed PDF is missing: this is a new scan of it. Nothing else with it"
    )
    david_pays: StrictBool | None = Field(
        None,
        description="Only if asked: true if David owes this himself, although it is a copy or addressed to somebody else; "
        "false if somebody else paid it and he only wants to keep it",
    )
    paid_to: str | None = Field(None, description="Only if asked, for a folder of paid letters: whom David paid")
    charges: list[GivenCharge] | None = Field(
        None, description="Only if asked: what this letter adds to the debt; [] if nothing"
    )
    new_transfer: StrictBool | None = Field(
        None, description="Receipt only: true if it proves a further payment, false if one that is already recorded"
    )
    dismiss: StrictBool = Field(
        False, description="Take it off the list without filing it; the scan stays. Give nothing else with it"
    )
    single_bill: StrictBool = Field(
        False, description="Only if David says that a PDF reported as several bills is really just one"
    )
    credit_note: StrictBool = Field(False, description="David confirms that it is a credit note, which lowers the debt")
    batch_defaults: BatchDefaults | None = Field(
        None, description="Replaces what was said about the whole folder; {} means neither paid nor submitted"
    )


# --- Checkpointed graph -----------------------------------------------------


@contextmanager
def _open_graph(extractor: Extractor | None, done: list[dict[str, Any]] | None = None) -> Iterator[Any]:
    """`done` gets the result as soon as the letter is filed, even if the graph cannot store that any more."""

    def commit_and_tell(state: IngestState) -> dict[str, Any]:
        update = commit(state)
        if done is not None and update.get("result"):
            done.append(update["result"])
        return update

    path = config.checkpoint_path()
    with store.writing(path):
        path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30, check_same_thread=False)) as connection:
        connection.execute("PRAGMA secure_delete = ON")  # medical text must not linger in the file
        saver = SqliteSaver(connection)
        with store.locked():  # SQLite fails at once if two processes set up the file together
            saver.setup()
            graph = build_graph(extractor or Extractor(), commit_and_tell, saver)
            _forget_abandoned(graph)
        yield graph


def _working_file_failed(exc: sqlite3.Error, done: list[dict[str, Any]]) -> dict[str, Any]:
    """The checkpoints could not be written, for example because the disk is full. Was the letter filed before that?"""
    about = f"christel's working file {config.checkpoint_path()} cannot be used ({exc}). Is the disk full, or is it open elsewhere?"
    if not done:
        raise StoreError(f"Nothing was recorded, and the scan is where it was. {about}") from exc
    return done[-1] | {"warnings": [*done[-1].get("warnings", []), f"It is filed, but {about}"]}


def _forget_abandoned(graph: Any) -> None:
    """Remove what an ingest that was killed left behind. It holds text from the scan.

    A state that waits for David is kept even if the pending index does not name it, since the index
    may have been reset or not be synced yet; unless its scan has been filed or queued again since.
    """
    saver = graph.checkpointer
    latest: dict[str, datetime] = {}
    for saved in list(saver.list(None)):
        thread = saved.config["configurable"]["thread_id"]
        written = datetime.fromisoformat(saved.checkpoint["ts"])
        latest[thread] = max(written, latest.get(thread, written))
    items = pending.load()
    waiting = {str(item.id) for item in items}
    old = [t for t, written in latest.items() if t not in waiting and datetime.now(UTC) - written >= ABANDONED_AFTER]
    if not old:
        return
    dealt_with = {item.checksum_sha256 for item in items} | {checksum for checksum, _ in store.load().checksums()}
    for thread in old:
        state = graph.get_state({"configurable": {"thread_id": thread}})
        if "human_review" not in state.next or state.values.get("checksum") in dealt_with:
            saver.delete_thread(thread)


def _thread(item_id: UUID) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(item_id)}}


def _forget(graph: Any, item_id: UUID) -> None:
    graph.checkpointer.delete_thread(str(item_id))


# --- Names and descriptions ---------------------------------------------------


def _place(fields: ExtractedFields, bill: BillState | None, filed: State, pdf_id: UUID) -> tuple[Path, str]:
    """The folder in which this PDF belongs, and its name there."""
    if fields.is_paper:
        folder = filing.person_folder(PAPER, fields.addressee)
        title = _paper_title(fields)
        return folder, filing.fitting(folder, lambda n: naming.paper_name(fields.issued, fields.issuer, title, n))

    def name(limit: int) -> str:
        return naming.letter_name(fields.issued, fields.issuer, fields.role.value, fields.number, limit)

    if bill:
        folder = filing.person_folder(bill.category.value, bill.addressee) / bill.stored.folder
        return folder, filing.fitting(folder, name)
    person = filing.person_folder(fields.category, fields.addressee)
    invoice_number = fields.number if fields.role is Role.INVOICE else naming.only_one(fields.refers_to)
    about = (fields.original_creditor, invoice_number or fields.number, fields.issued)
    wanted = filing.fitting_folder(person, lambda n: naming.folder_name(*about, n))
    folder = person / filing.free_folder(filed, person, wanted, pdf_id)
    return folder, filing.fitting(folder, name)


def _paper_title(fields: ExtractedFields) -> str:
    return fields.title or f"Letter from {fields.issuer}"


def describe_pdf(state: State, pdf_id: UUID) -> dict[str, Any]:
    holder, pdf = state.owner(pdf_id)
    about = {"id": str(pdf_id), "filed_path": state.filed_path(pdf_id)}
    if not isinstance(holder, BillState):
        return about | {"category": PAPER, "addressee": pdf.addressee.value, "title": pdf.title, "issuer": pdf.issuer}
    return about | {
        "bill_id": str(holder.id),
        "category": holder.category.value,
        "addressee": holder.addressee.value,
        "role": pdf.role.value,
        "issuer": pdf.issuer,
        "number": pdf.number,
        "refers_to": pdf.refers_to,
        "issued": pdf.issued.isoformat(),
        "amount_demanded": None if pdf.amount_demanded is None else str(pdf.amount_demanded),
        "currency": pdf.currency,
    }


def _describe_bill(bill: BillState) -> dict[str, Any]:
    sums = status.account(bill)
    marked = bill.records_only or bill.rolled_into
    return ({"mark": status.notes(bill, sums)[0]} if marked else {}) | {
        "bill_id": str(bill.id),
        "addressee": bill.addressee.value,
        "category": bill.category.value,
        "creditor": bill.creditor,
        "invoice_number": status.invoice_number(bill),
        "owed": str(sums.owed),
        "paid": str(sums.paid),
        "open": str(sums.open),
        "currency": bill.currency,
        "letters": [
            {"id": str(letter.id), "role": letter.role.value, "issued": letter.issued.isoformat()}
            for letter in bill.letters
        ],
    }


class AskDavid(Exception):
    """The letter is fine, but something about it only David can say."""

    def __init__(self, question: str, candidates: list[BillState] | None = None, **state: Any) -> None:
        super().__init__(question)
        self.answer = {
            "result": None,
            "review_reason": question,
            "candidates": [_describe_bill(bill) for bill in candidates or []],
        } | state


def _batch_defaults(state: IngestState) -> BatchDefaults:
    correction = state.get("correction") or {}
    holder = correction if "batch_defaults" in correction else state
    return BatchDefaults.model_validate(holder.get("batch_defaults") or {})


def _ask_second_copy(fields: ExtractedFields, correction: dict[str, Any], filed: State) -> tuple[str | None, list[BillState]]:
    """The same letter in another file would add its fee, or a whole debt, a second time (PLAN.md, decision 10)."""
    copies = [] if correction.get("another_one") else matching.second_copies(fields, filed)
    chosen = correction.get("bill_id") or correction.get("new_bill")
    if not copies or (chosen and fields.role in (Role.INVOICE, Role.RECEIPT)):  # there the question which bill includes it
        return None, []
    listed = [f"{pdf.id} ({'its PDF is missing' if filing.is_missing(filed, pdf.id) else 'filed'})" for _, pdf in copies]
    what = f"a paper with this title from {fields.issuer or 'the same sender'}" if fields.is_paper else (
        f"a {fields.role.value.replace('_', ' ')} from {fields.issuer} over {fields.amount_demanded} {fields.currency}"
    )
    question = (
        f"Is this a second copy? There is already {what} of {fields.issued}: {', '.join(listed)}. If it is the same one, answer "
        "duplicate_of; if it is a further one, another_one: true."
    )
    if any("missing" in text for text in listed):
        question += " If it is the same one and its PDF is missing, replacement_for puts this scan in its place."
    return question, [holder for holder, _ in copies if isinstance(holder, BillState)]


def _ask_combined(fields: ExtractedFields, filed: State) -> tuple[str | None, list[BillState]]:
    named = matching.combined(fields, filed)
    if not named:
        return None, []
    listed = [
        f"{number} ({status.money(status.account(bill).open, bill.currency)} open, bill {bill.id})" if bill else f"{number} (not filed)"
        for number, bill in named
    ]
    question = (
        f"It names several invoices: {', '.join(listed)}. Ask David whether it combines them into one new sum. If so, file it with "
        "new_bill: true and then use roll_into, so that nothing is owed twice. If it is about only one of them, give its bill_id."
    )
    return question, [bill for _, bill in named if bill]


def _ask_who_pays(state: IngestState, fields: ExtractedFields, correction: dict[str, Any]) -> str | None:
    found = hints(state) if "david_pays" not in correction else []
    if not found:
        return None
    return (
        f"Does David owe this himself? As a hint, {' and '.join(found)} (filed for {fields.addressee.value}). That is no proof, "
        "since unpaid bills carry it too. Answer david_pays: true if he has to pay it, or false if somebody else paid it and he "
        "only wants to keep it."
    )


def _choose_bill(state: IngestState, fields: ExtractedFields, filed: State) -> BillState | None:
    """The bill this letter joins; None if it opens one."""
    correction = state.get("correction") or {}
    asked, candidates = [_ask_who_pays(state, fields, correction)], []
    question, copies = _ask_second_copy(fields, correction, filed)
    asked.append(question)
    candidates += copies
    bill = None
    if correction.get("bill_id"):
        bill = filed.bill(UUID(correction["bill_id"]))
        if bill is None:
            raise IngestError(f"bill_id: there is no bill {correction['bill_id']}.")
    elif not correction.get("new_bill"):
        question, others = _ask_combined(fields, filed)
        if not question:
            found = matching.match(fields, filed)
            question, others = found.question, found.candidates if found.question else []
            bill = filed.bill(found.bill_id) if found.bill_id else None
        asked.append(question)
        candidates += others
    if any(asked):
        candidates = list({candidate.id: candidate for candidate in candidates}.values())
        asked += [status.notes(b, status.account(b))[0] for b in candidates if b.records_only or b.rolled_into]
        raise AskDavid(" ".join(text for text in asked if text), candidates)
    if bill is None:
        if asked := questions(state | {"opens_bill": True}):  # so far its bill could have answered this
            words = " ".join(in_words(question) for question in asked)
            raise AskDavid(f"No filed bill was found that it belongs to, so this has to be answered. {words}", opens_bill=True)
        return None
    _check_marks(fields, correction, bill, filed)
    _check_joining(fields, correction, bill)
    return bill


def _check_marks(fields: ExtractedFields, correction: dict[str, Any], bill: BillState, filed: State) -> None:
    """A new letter about a bill that is settled in a special way must not disappear behind that."""
    note = next(iter(status.notes(bill, status.account(bill))), "")
    if bill.rolled_into and not correction.get("bill_id"):
        raise AskDavid(
            f"It is about {matching.brief(bill)}. {note} Does this letter belong to that new bill, or only to the earlier one? Give "
            "its bill_id. If the creditor demands the earlier one separately again, David should ask him why.",
            [filed.bill(bill.rolled_into.bill), bill],
        )
    if bill.records_only and fields.role in DEMANDING_ROLES and correction.get("david_pays") is not False:
        if correction.get("david_pays"):
            raise IngestError(
                f"Nothing was changed. {note} If David has to pay it after all, undo that mark first (undo_event "
                f"{bill.records_only.id}), then answer again."
            )
        raise AskDavid(
            f"WARNING: it demands money for a bill that somebody else was to pay: {matching.brief(bill)}. {note} Show David the "
            "page. Does he have to pay it himself now (david_pays: true; the mark has to be undone first), or is this too only for "
            "his records (david_pays: false)?",
            [bill],
        )


def _check_joining(fields: ExtractedFields, correction: dict[str, Any], bill: BillState) -> None:
    if fields.addressee is not bill.addressee:
        raise IngestError(
            f"Nothing was changed. This letter is for {fields.addressee.value}, but the bill is for "
            f"{bill.addressee.value}. Correct the addressee, or choose another bill."
        )
    if bill.letters and fields.currency != bill.currency:
        raise IngestError(
            f"Nothing was changed. This letter is in {fields.currency}, but the bill is in {bill.currency}. A bill "
            "has only one currency."
        )
    if fields.role is Role.INVOICE and bill.invoice:
        raise IngestError(
            "Nothing was changed. That bill already has its invoice, and two would hide a debt. If this is another copy, "
            "use duplicate_of; if it asks again, give its role (reminder, correction, ...); if it is another debt, new_bill."
        )
    if status.debited(bill) and fields.role in status.LATER_DEMANDS and "payment_method" not in correction:
        raise AskDavid(
            f"The bill is collected by direct debit, but this {fields.role.value.replace('_', ' ')} demands money. "
            "Perhaps the debit failed or was returned. Ask David to look at his account, then answer with "
            "payment_method: transfer if he has to pay it himself now, or direct_debit if it will be debited again.",
            [bill],
        )


# --- Commit ------------------------------------------------------------------


def _add_letter(
    draft: store.Draft, letter: Letter, fields: ExtractedFields, bill: BillState | None, answer: dict[str, Any]
) -> tuple[UUID, list[str]]:
    """The letter and the charges that are new with it. Returns the bill's id."""
    found = charges.given(answer["charges"], bill) if answer.get("charges") is not None else charges.for_letter(fields, bill)
    if found.question:
        raise AskDavid(found.question, [bill] if bill else [])
    if bill:
        target = draft.bill(bill.id)
        draft.add_letter(target, letter)
    else:
        target = draft.new_bill(
            letter,
            addressee=fields.addressee,
            category=Category(fields.category),
            creditor=fields.original_creditor,
            tags=fields.tags,
            folder=PurePosixPath(letter.filed_path).parent.name,
        )
    add_charges(draft, target, letter.id, found)
    return target.id, found.notes


def add_charges(draft: store.Draft, target: Bill, letter_id: UUID, found: charges.Found) -> None:
    for new in found.charges:
        values = {"type": new.type, "amount": new.amount, "replaces": new.replaces}
        target.charges.append(draft.new(Charge, from_letter=new.from_letter or letter_id, **values))


def add_proven_transfer(draft: store.Draft, bill: BillState, letter: Letter, answer: dict[str, Any]) -> list[str]:
    """What a receipt proves, unless that payment is already recorded."""
    amount, is_new = letter.amount_demanded, answer.get("new_transfer")
    same = [transfer for transfer in bill.transfers if transfer.amount == amount]
    left = status.account(bill).open
    if is_new is None and same:
        if any(t.date == letter.issued and t.receipt_letter is None for t in same):
            is_new = False
        else:
            raise AskDavid(
                f"It is a receipt over {amount}, and a transfer of {amount} on {same[0].date} is already recorded for this "
                "bill. Does it prove that one (new_transfer: false), or a further payment (new_transfer: true)?",
                [bill],
            )
    if is_new is None and amount > left:
        raise AskDavid(
            f"It is a receipt over {amount}, but only {left} is open on this bill. Was that paid as well "
            "(new_transfer: true), or is it already recorded (new_transfer: false)?",
            [bill],
        )
    if is_new is False:
        return [f"It proves a payment that is already recorded, so nothing was added; {left} is open."]
    transfer = draft.new(
        Transfer,
        date=letter.issued,
        amount=amount,
        paid_to=letter.issuer,
        reference=letter.pay_to.reference,
        receipt_letter=letter.id,
    )
    draft.bill(bill.id).transfers.append(transfer)
    return [f"The receipt was recorded as a payment of {amount} on {letter.issued}."]


def _whom_he_paid(
    draft: store.Draft, bill: BillState, letter: Letter, defaults: BatchDefaults, answer: str | None
) -> tuple[str | None, str | None, Decimal]:
    """Payee, reference and amount of the payment that is assumed for an old letter.

    If its letters name two payees for the same money, only David knows whom he paid. What was assumed before
    for the other one then moves to the one he names.
    """
    left, known = status.account(bill).open, draft.before.bill(bill.id)
    payee, reference = status.paid_to(bill, defaults.paid_date or letter.issued)
    assumed = [
        t for t in bill.transfers
        if t.note == ESTIMATED_PAYMENT or (t.receipt_letter is None and t.date == defaults.paid_date)
    ]  # fmt: skip
    payees = status.payees(bill)
    new_side = len(payees) > 1 and (known is None or len(status.payees(known)) < len(payees))
    settled = payee and all(naming.same_vendor(t.paid_to, payee) for t in assumed)
    if answer is None:
        if (left > 0 and payee is None) or (new_side and (left > 0 or assumed)) or (len(payees) > 1 and left > 0 and not settled):
            names = " or ".join(name or f"whoever the court order means (claimant {bill.creditor})" for name in payees)
            raise AskDavid(
                f"This folder is assumed to be paid, but the letters of this bill name more than one payee, or none: {names}. "
                "Whom did David pay? Answer with paid_to: the name.",
                [bill],
            )
        return payee, reference, left
    wrong = [t for t in assumed if not naming.same_vendor(t.paid_to, answer)]
    history = draft.bill(bill.id).history
    for transfer in wrong:
        reason = f"It was only assumed; David paid {answer}"
        history.append(draft.new(Cancelled, date=_today(), entry=transfer.id, reason=reason))
    his = [e for e in status.demands(bill) if naming.same_vendor(e.pay_to.payee or e.issuer, answer)]
    return answer, his[-1].pay_to.reference if his else None, left + status.total(t.amount for t in wrong)


def _add_defaults(
    draft: store.Draft, after: State, bill: BillState, letter: Letter, defaults: BatchDefaults, answer: dict[str, Any]
) -> None:
    """The payment and reclaim that David stated for the whole folder, unless the bill already has them."""

    def check(name: str, on: date) -> None:
        if on < letter.issued:
            raise AskDavid(
                f"The batch's {name} {on} is before this letter's issue date {letter.issued}. Which is wrong? "
                "Correct the date in issued, or replace batch_defaults ({} means neither paid nor submitted)."
            )

    if letter.role is Role.CREDIT_NOTE or bill.records_only or bill.rolled_into or answer.get("david_pays") is False:
        return
    if bill.hold and status.account(bill).open > 0 and (defaults.assume_paid or defaults.assume_submitted_to):
        raise AskDavid(
            f"This folder is assumed to be paid or submitted, but the bill is on hold: {bill.hold.note}. Ask David. If it is paid, "
            "use release_hold first and answer again; if not, answer batch_defaults: {}.",
            [bill],
        )
    if defaults.assume_paid and (status.account(bill).open > 0 or letter.role in DEMANDING_ROLES):
        payee, reference, amount = _whom_he_paid(draft, bill, letter, defaults, answer.get("paid_to"))
        if amount > 0:
            if defaults.paid_date:
                check("paid_date", defaults.paid_date)
            on = defaults.paid_date or letter.issued
            note = None if defaults.paid_date else ESTIMATED_PAYMENT
            draft.bill(bill.id).transfers.append(
                draft.new(Transfer, date=on, amount=amount, paid_to=payee, reference=reference, note=note)
            )
    body, on = defaults.assume_submitted_to, defaults.submitted_date
    amount = status.claim(bill, body, after).amount if body and bill.medical else status.ZERO
    if body and on and amount > 0 and status.reclaim_amount(bill, body, after) is None:
        check("submitted_date", on)
        part = draft.new(ReclaimPart, bill=bill.id, amount=amount)
        draft.data.reclaims.append(draft.new(Reclaim, to=body, submitted=on, sent_by="other", parts=[part]))


def why_not_delivered(on: date, issued: date, role: Role) -> str | None:
    if role is not Role.COURT_ORDER:
        return "delivered is only for a court payment order"
    if on < issued:
        return f"delivered: {on} is before the letter's own date, {issued}"
    if on > _today():
        return f"delivered: {on} is in the future"
    return None


def _with_letter(
    state: IngestState, fields: ExtractedFields, bill: BillState | None, filed: State, filed_path: str
) -> tuple[State, list[str]]:
    answer = state.get("correction") or {}
    draft = store.Draft(filed)
    delivered = date.fromisoformat(answer["delivered"]) if answer.get("delivered") else None
    if delivered and (problem := why_not_delivered(delivered, fields.issued, fields.role)):
        raise IngestError(f"Nothing was changed. {problem}.")
    letter = draft.new(
        Letter,
        id=_pdf_id(state),
        role=fields.role,
        issuer=fields.issuer,
        number=fields.number,
        refers_to=fields.refers_to,
        issued=fields.issued,
        due=fields.due,
        currency=fields.currency,
        amount_demanded=None if fields.amount_demanded is None else abs(fields.amount_demanded),
        pay_to=PayTo(payee=fields.payee, iban=fields.iban, bic=fields.bic, reference=fields.reference),
        payment_method=fields.payment_method,
        discount_terms=fields.discount_terms,
        object_by=fields.object_by,
        delivered=delivered,
        original_filename=Path(state["source_path"]).name,
        filed_path=filed_path,
        checksum=state["checksum"],
        ingested_at=draft.at,
    )
    bill_id, notes = _add_letter(draft, letter, fields, bill, answer)
    after = draft.finish()
    if fields.role is Role.RECEIPT and (after.bill(bill_id).records_only or answer.get("david_pays") is False):
        notes.append("The receipt proves a payment by somebody else, so no transfer of David's was recorded.")
    elif fields.role is Role.RECEIPT:
        notes += add_proven_transfer(draft, after.bill(bill_id), letter, answer)
        after = draft.finish()
    _add_defaults(draft, after, after.bill(bill_id), letter, _batch_defaults(state), answer)
    return draft.finish(), notes


def _with_paper(state: IngestState, fields: ExtractedFields, filed: State, filed_path: str) -> State:
    draft = store.Draft(filed)
    paper = draft.new(
        Paper,
        id=_pdf_id(state),
        title=_paper_title(fields),
        issuer=fields.issuer,
        addressee=fields.addressee,
        tags=fields.tags,
        date=fields.issued,
        object_by=fields.object_by,
        original_filename=Path(state["source_path"]).name,
        filed_path=filed_path,
        checksum=state["checksum"],
        ingested_at=draft.at,
    )
    draft.data.papers.append(paper)
    return draft.finish()


def _pdf_id(state: IngestState) -> UUID:
    return uuid5(PDF_NAMESPACE, state["checksum"])


def commit(state: IngestState) -> dict[str, Any]:
    """The graph's last step: find the bill, archive, record, and only then clear the inbox."""
    correction = state.get("correction") or {}
    if split := several_bills(state):
        raise IngestError(split)
    if questions(state):  # David has just said that it is a single bill
        reason = "It is treated as a single bill now. Show David the proposed fields; he has to confirm each."
        return {"result": None, "review_reason": reason, "candidates": []}
    fields = final_fields(state)
    problems = implausible(fields, bool(correction.get("credit_note")))
    if problems:
        raise IngestError(f"Not filed: {'; '.join(problems)}.")
    source = Path(state["source_path"])
    with store.locked():
        filed = store.load()
        known = filed.find_checksum(state["checksum"])
        if known:
            return {"result": {"outcome": "duplicate", "document": describe_pdf(filed, known)}}
        scan = read_source(state)  # from here on these bytes count, not the file
        if filed.empty:
            store.announce_first_ingest()
        try:
            after, bill_id, target, warnings = _archive(scan, state, fields, filed)
        except AskDavid as exc:
            return exc.answer
        except MutationError as exc:
            raise IngestError(str(exc)) from None
        try:
            store.save(after)
        except BaseException:
            target.unlink(missing_ok=True)  # the scan is still at its source
            filing.remove_empty_folders(target.parent)
            raise
        _clear_inbox(source, after, _pdf_id(state), warnings)
        result: dict[str, Any] = {
            "outcome": "filed",
            "document": describe_pdf(after, _pdf_id(state)),
            "read_by": [attempt["model"] for attempt in state.get("attempts", [])],
        }
        if bill_id:
            bill = after.bill(bill_id)
            result |= {"bill": _describe_bill(bill), "joined_existing_bill": filed.bill(bill_id) is not None}
            warnings += _letter_warnings(after, bill, fields)
            if correction.get("david_pays") is False and not bill.records_only:
                result["next_step"] = (
                    "David says that somebody else paid this. Until it is marked, it is listed as owed: ask him who paid it, and use "
                    "mark_records_only now."
                )
        else:
            proposal = decisions.propose(fields, after, _pdf_id(state))
            if proposal:
                result["insurer_decision"] = proposal
                try:
                    pending.put(decisions.reminder(proposal, state["source_path"], state["checksum"]))
                except (ChristelError, OSError) as exc:
                    warnings.append(
                        "The letter is filed, but what the insurer decided could not be put on the list of waiting decisions "
                        f"({describe(exc)}). Go through insurer_decision with David now; it will not be shown again."
                    )
        unsure = minor_doubts(state)
        if unsure:
            warnings.insert(0, f"Read with some doubt, so worth a look: {', '.join(unsure)}.")
        if state["want_text"] and not state.get("pages"):
            warnings.append(NO_TEXT)
        soon = [entry for entry in status.deadlines(after, _today()) if entry["id"] == str(_pdf_id(state))]
        if soon:
            result["deadline_to_object"] = soon[0]
    return {"result": result | {"warnings": warnings}}


def _today() -> date:
    return date.today()  # noqa: DTZ011 - David's calendar


def _letter_warnings(after: State, bill: BillState, fields: ExtractedFields) -> list[str]:
    """What David has to see at once, and will see again in the outstanding list."""
    warnings = []
    asks = [letter.id for letter in status.demands(bill)]
    letter = max(bill.letters, key=lambda e: e.recorded_at)
    if letter.id in asks and not status.debited(bill):
        if not letter.pay_to.iban:
            warnings.append("No usable IBAN is on file for this letter.")
        if asks[-1] == letter.id:
            warnings += status.about_the_payee(bill)
        others = status.changed_payee(bill, after) if asks[-1] == letter.id else []
        if others:
            now = status.bank_details(bill)[1]
            named = "; ".join(f"{other['payee']}, {other['iban'] or 'no IBAN'} ({other['letter']})" for other in others)
            shown = bank.grouped(now.iban) if now.iban else "no IBAN"
            warnings.append(f"{status.CHANGED_PAYEE} Now: {now.payee or (letter.issuer if letter.role is not Role.COURT_ORDER else 'payee not printed')}, {shown}. Before: {named}.")
    warnings += status.notes(bill, status.account(bill))
    if doubled := status.combines(bill, after):
        warnings.append(doubled)
    warnings += [entry["amount_changed"] for entry in status.reclaims(bill, after) if "amount_changed" in entry]
    if bill.category.value != fields.category:
        warnings.append(f"The bill is filed as {bill.category.value}; the letter alone looked like {fields.category}.")
    return warnings


def _archive(
    scan: bytes, state: IngestState, fields: ExtractedFields, filed: State
) -> tuple[State, UUID | None, Path, list[str]]:
    """Asks first, then writes the PDF at the first free place. Nothing is recorded yet."""
    correction = state.get("correction") or {}
    if fields.is_paper:
        question, _ = _ask_second_copy(fields, correction, filed)
        if question:
            raise AskDavid(question)
    bill = None if fields.is_paper else _choose_bill(state, fields, filed)
    if bill is None and fields.role is Role.OTHER and "role" not in correction and not fields.is_paper:
        fields = fields.model_copy(update={"role": Role.INVOICE})  # it refers to nothing that is filed
        if fields.amount_demanded is None:
            raise IngestError("Not filed: amount_demanded is missing.")
    pdf_id = _pdf_id(state)
    folder, name = _place(fields, bill, filed, pdf_id)
    for target, ours in filing.free_places(filing.recorded_places(filed), folder, name, pdf_id):
        filed_path = config.to_filed_path(target)
        config.resolve_filed_path(filed_path)  # must be inside the archive
        if fields.is_paper:
            after, notes = _with_paper(state, fields, filed, filed_path), []
        else:
            after, notes = _with_letter(state, fields, bill, filed, filed_path)
        try:
            pdf_sync.write_filed_pdf(scan, target, filing.stamp(after, pdf_id), state.get("pages"), replace=ours)
        except FileExistsError:
            continue
        return after, None if fields.is_paper else after.owner(pdf_id)[0].id, target, notes
    raise IngestError("No free file name was found in the archive.")


def _clear_inbox(source: Path, filed: State, pdf_id: UUID, warnings: list[str]) -> bool:
    """Remove an inbox original, but only if its archived copy is demonstrably there."""
    if not config.is_in_inbox(source) or not source.exists():
        return False
    # Moved aside first: a new scan can be saved under the old name at any moment, but nothing
    # else knows this one. It stays a .pdf, so a crash here leaves a scan that is seen again.
    aside = source.with_name(f"{source.stem}.{uuid4().hex[:8]}{source.suffix}")
    try:
        if filing.id_in(filing.locate(filed, pdf_id)) != pdf_id:
            warnings.append(f"{source.name} was kept in the inbox: its archived copy could not be verified.")
            return False
        atomic.publish_new(source, aside)
    except OSError as exc:
        warnings.append(f"{source.name} is filed but could not be removed from the inbox: {describe(exc)}")
        return False
    try:
        if hashlib.sha256(aside.read_bytes()).hexdigest() == filed.owner(pdf_id)[1].checksum:
            atomic.retry_locked(aside.unlink)
            return True
        warnings.append(f"{source.name} was kept in the inbox: it is a different scan now. Ingest it too.")
    except OSError as exc:
        warnings.append(f"{source.name} is filed but could not be removed from the inbox: {describe(exc)}")
    try:
        atomic.publish_new(aside, source)
    except OSError:
        warnings.append(f"It is now called {aside.name}, because its name is taken.")
    return False


# --- Single files and batches -------------------------------------------------


def ingest_file(
    path: Path | str,
    batch_defaults: BatchDefaults | None = None,
    extractor: Extractor | None = None,
) -> dict[str, Any]:
    """Outcome `filed`, `duplicate`, `restored`, `pending_review` or `dismissed`; raises on failure."""
    path = Path(path).resolve()
    config.check_source_allowed(path)
    if path.suffix.lower() != ".pdf":
        raise IngestError(f"{path.name} is not a PDF.")
    try:
        scan = path.read_bytes()
    except OSError as exc:
        raise IngestError(f"{path} cannot be read: {describe(exc)}") from exc
    checksum = hashlib.sha256(scan).hexdigest()

    if duplicate := _find_duplicate(path, checksum, scan, extractor):
        return duplicate
    waiting = pending.find_checksum(checksum)
    if waiting:
        _follow_move(waiting, path)
        return {
            "outcome": "pending_review" if waiting.status == "pending" else "dismissed",
            "pending_id": str(waiting.id),
            "reason": waiting.reason,
            "duplicate_of": str(waiting.duplicate_of) if waiting.duplicate_of else None,
        }

    pdf_sync.page_count(scan)
    item_id = uuid4()
    state: IngestState = {
        "source_path": str(path),
        "checksum": checksum,
        "batch_defaults": batch_defaults.model_dump(mode="json") if batch_defaults else None,
        "want_text": not pdf_sync.has_text(scan),
        "attempts": [],
    }
    done: list[dict[str, Any]] = []
    try:
        with _open_graph(extractor, done) as graph:
            try:
                values = graph.invoke(state, _thread(item_id))
                if not values.get("result"):
                    return _queue(graph, item_id, values)
            except BaseException as exc:
                _forget(graph, item_id)
                if isinstance(exc, IngestError):  # perhaps a parallel run has filed and removed it
                    if duplicate := _find_duplicate(path, checksum, scan, extractor):
                        return duplicate
                raise
            _forget(graph, item_id)
        result = values["result"]
    except sqlite3.Error as exc:
        result = _working_file_failed(exc, done)
    if result["outcome"] == "duplicate":
        return _find_duplicate(path, checksum, scan, extractor)
    return result


def _restore(pdf_id: UUID, scan: bytes, pages: list[str] | None) -> list[str]:
    """Puts a scan back in the place of a filed PDF that is missing. Returns warnings."""
    with store.locked():
        filed = store.load()
        if filing.is_missing(filed, pdf_id):
            target = config.resolve_filed_path(filed.filed_path(pdf_id))
            pdf_sync.write_filed_pdf(scan, target, filing.stamp(filed, pdf_id), pages)
    return [] if pages or pdf_sync.has_text(scan) else [NO_TEXT]


def _text_of(scan: bytes, extractor: Extractor | None) -> list[str] | None:
    """The transcription was only in the PDF that is gone, so the scan is read again; nothing else of that is used."""
    if pdf_sync.has_text(scan):
        return None
    try:
        return (extractor or Extractor()).attempt(scan, "weak", True)["pages"]
    except ChristelError as exc:  # the PDF itself matters more than its text
        logger.warning("The text of a restored PDF could not be read: %s", describe(exc))
        return None


def _find_duplicate(path: Path, checksum: str, scan: bytes, extractor: Extractor | None) -> dict[str, Any] | None:
    """Also finishes a run that was interrupted just before clearing the inbox, and restores a missing PDF."""
    filed = store.load()
    known = filed.find_checksum(checksum)
    if known is None:
        return None
    warnings: list[str] = []
    missing = filing.is_missing(filed, known)
    if missing:
        warnings += _restore(known, scan, _text_of(scan, extractor))
        warnings.append("The filed PDF was missing. It was restored from this scan; nothing in the database changed.")
    removed = _clear_inbox(path, filed, known, warnings)
    return {
        "outcome": "restored" if missing else "duplicate",
        "document": describe_pdf(filed, known),
        "removed_from_inbox": removed,
        "warnings": warnings,
    }


def _follow_move(item: pending.PendingItem, path: Path) -> None:
    """Point a pending item to `path`, a file with the same content, if its own file is gone."""
    old = Path(item.source_path)
    try:
        in_place = hashlib.sha256(old.read_bytes()).hexdigest() == item.checksum_sha256
    except OSError:
        in_place = False
    if not in_place:
        with store.locked():
            pending.put(pending.get(item.id).model_copy(update={"source_path": str(path)}))


def _proposed(state: IngestState) -> dict[str, Any] | None:
    if several_bills(state):
        return None  # one of the bills would look like all of them
    try:
        return final_fields(state).model_dump(mode="json")
    except ValidationError:
        return None  # no attempt could be read


def _queue(graph: Any, item_id: UUID, values: IngestState) -> dict[str, Any]:
    """Add or refresh the pending-review entry of an interrupted graph."""
    path = Path(values["source_path"])
    reason = values.get("review_reason") or why_review(values)
    candidates = values.get("candidates") or []
    with store.locked():
        other = pending.find_checksum(values["checksum"])
        if other and other.id != item_id:
            _forget(graph, item_id)  # queued by a parallel run in the meantime
            return {"outcome": "pending_review", "pending_id": str(other.id), "reason": other.reason}
        pending.put(
            pending.PendingItem(
                id=item_id,
                created_at=other.created_at if other else datetime.now().astimezone(),
                source_path=str(path),
                original_filename=path.name,
                checksum_sha256=values["checksum"],
                reason=reason,
                attempts=values.get("attempts", []),
                candidates=candidates,
                questions=[] if several_bills(values) else questions(values),
                proposed_fields=_proposed(values),
                correction=values.get("correction"),
                batch_defaults=values.get("batch_defaults"),
            )
        )
    return {
        "outcome": "pending_review",
        "pending_id": str(item_id),
        "reason": reason,
        "candidates": candidates,
    }


def run_batch_ingest(
    folder: Path | str,
    batch_defaults: BatchDefaults | None = None,
    extractor: Extractor | None = None,
) -> dict[str, Any]:
    """Ingest every PDF directly inside `folder`. A bad file is reported, not fatal."""
    folder = Path(folder)
    config.check_source_allowed(folder)
    if not folder.is_dir():
        raise IngestError(f"{folder} is not a folder.")
    entries = sorted(folder.iterdir(), key=lambda entry: entry.name.casefold())
    pdfs = [entry for entry in entries if entry.is_file() and entry.suffix.lower() == ".pdf"]
    ignored = [entry.name for entry in entries if entry not in pdfs]

    results: list[dict[str, Any]] = []
    stopped: str | None = None
    for path in pdfs:
        try:
            outcome = ingest_file(path, batch_defaults, extractor)
        except (ExtractionServiceError, ConfigError, StoreError) as exc:
            stopped = str(exc)  # would hit every further file as well
            break
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the batch
            if not isinstance(exc, ChristelError):
                logger.error("Unexpected error while ingesting a file: %s", trace(exc))
            outcome = {"outcome": "failed", "error": describe(exc)}
        results.append({"file": path.name} | outcome)

    counts: dict[str, int] = {}
    for result in results:
        counts[result["outcome"]] = counts.get(result["outcome"], 0) + 1
    return {
        "folder": str(folder),
        "counts": counts,
        "results": results,
        "stopped": stopped,
        "not_processed": [path.name for path in pdfs[len(results) :]],
        "ignored": ignored,
    }


# --- Human review ------------------------------------------------------------


def list_pending_review() -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in pending.load() if item.status != "dismissed"]


_LONGEST_REASON = 300


def review_overview(item_id: UUID | str | None = None) -> dict[str, Any]:
    """What waits for David, in short, since the whole list would be too long for Claude Desktop; or one item in full."""
    items = list_pending_review()
    if item_id is not None:
        found = next((item for item in items if item["id"] == str(item_id).lower()), None)
        if found is None:
            raise IngestError(f"There is no waiting item {item_id}; list_pending_review without an id lists them.")
        return {"item": found}
    rows = []
    for item in items:
        read = item["proposed_fields"] or {}
        reason = item["reason"]
        rows.append(
            {"id": item["id"], "status": item["status"], "file": item["original_filename"]}
            | {name: read.get(name) for name in ("addressee", "role", "issuer", "issued", "amount_demanded", "currency")}
            | {"questions": item["questions"]}
            | {"reason": reason if len(reason) <= _LONGEST_REASON else f"{reason[:_LONGEST_REASON]} [shortened]"}
        )
    note = "In short. Before you ask David about one, call list_pending_review with its id for everything that was read."
    return {"count": len(rows), "items": rows} | ({"note": note} if rows else {})


def resolve_ambiguous(
    item_id: UUID | str, corrected_fields: dict[str, Any], extractor: Extractor | None = None
) -> dict[str, Any]:
    """Resume the graph of one pending item with David's correction."""
    try:
        item_id = UUID(str(item_id))
    except ValueError:
        raise IngestError("Nothing was changed. The id must be one from list_pending_review.") from None
    try:
        parsed = Correction.model_validate(corrected_fields)
    except ValidationError as exc:
        raise IngestError(f"Nothing was changed. The correction is not valid: {explain(exc)}.") from None
    correction = parsed.model_dump(mode="json", exclude_unset=True)
    if (parsed.dismiss or parsed.replacement_for) and len(correction) > 1:
        raise IngestError("Nothing was changed. dismiss and replacement_for cannot be combined with other fields.")
    item = pending.get(item_id)

    if item.status == "decision":
        return _answer_decision(item, parsed)

    filed = store.load()
    known = filed.find_checksum(item.checksum_sha256)
    if (parsed.duplicate_of or parsed.dismiss) and not known:
        if parsed.duplicate_of and filed.owner(parsed.duplicate_of) is None:
            raise IngestError(f"duplicate_of: there is no letter or paper {parsed.duplicate_of}.")
        with store.locked():
            pending.put(item.model_copy(update={"status": "dismissed", "duplicate_of": parsed.duplicate_of}))
        return {
            "outcome": "dismissed",
            "pending_id": str(item_id),
            "note": f"Not filed. The scan stays at {item.source_path}; delete it yourself if not needed.",
        }

    done: list[dict[str, Any]] = []
    try:
        result, waits = _resume(item, parsed, correction, known, extractor, done)
    except sqlite3.Error as exc:
        result, waits = _working_file_failed(exc, done), False
    if not waits:
        with store.locked():
            pending.remove(item_id)
    return result


def _resume(
    item: pending.PendingItem,
    parsed: Correction,
    correction: dict[str, Any],
    known: UUID | None,
    extractor: Extractor | None,
    done: list[dict[str, Any]],
) -> tuple[dict[str, Any], bool]:
    """The result, and whether the scan still waits for David."""
    item_id = item.id
    with _open_graph(extractor, done) as graph:
        thread = _thread(item_id)
        if known or parsed.replacement_for:  # known: an earlier answer was committed, but not cleaned up
            pages = graph.get_state(thread).values.get("pages")
            result = _same_letter(item, known, parsed.replacement_for, pages)
        else:
            snapshot = graph.get_state(thread)
            if not snapshot.next:
                with store.locked():
                    pending.remove(item_id)
                raise IngestError(
                    f"The saved review state of {item.original_filename} is gone, so it was taken off "
                    f"the list. Ingest {item.source_path} again."
                )
            merged = merge_corrections(snapshot.values.get("correction"), correction)
            place = {"source_path": item.source_path}
            just_shown = parsed.single_bill and not (snapshot.values.get("correction") or {}).get("single_bill")
            _check_answer(snapshot.values | {"correction": merged} | place, just_shown)
            if snapshot.next == ("human_review",):
                values = graph.invoke(Command(resume={"correction": correction} | place), thread)
            else:  # an earlier answer failed in `commit`: replace it and run that step again
                graph.update_state(thread, {"correction": merged} | place, as_node="human_review")
                values = graph.invoke(None, thread)
            if not values.get("result"):
                return _queue(graph, item_id, values), True
            result = values["result"]
        with store.locked():
            pending.remove(item_id)
        _forget(graph, item_id)
    return result, False


def _same_letter(
    item: pending.PendingItem, known: UUID | None, replaced: UUID | None, pages: list[str] | None
) -> dict[str, Any]:
    """This scan is on file already, or David says that it takes the place of a PDF that is missing."""
    source, warnings = Path(item.source_path), []
    if known is None:
        scan = read_source({"source_path": item.source_path, "checksum": item.checksum_sha256})
        with store.locked():
            before = store.load()
            owner = before.owner(replaced)
            if owner is None:
                raise IngestError(f"Nothing was changed. replacement_for: there is no letter or paper {replaced}.")
            if not filing.is_missing(before, replaced):
                raise IngestError("Nothing was changed. The PDF of that letter is there. If this is a second copy of it, use duplicate_of.")
            holder, pdf = owner
            draft = store.Draft(before)
            stored = draft.bill(holder.id) if isinstance(holder, BillState) else draft.paper(holder.id)
            values = {"entry": pdf.id, "field": "checksum", "old": pdf.checksum, "new": item.checksum_sha256}
            reason = "The filed PDF was missing; this is a new scan of it"
            stored.history.append(draft.new(Corrected, date=_today(), reason=reason, **values))
            store.save(draft.finish())  # first, so that after a crash the same scan restores the PDF
        known = replaced
    filed = store.load()
    missing = filing.is_missing(filed, known)
    if missing:
        scan = read_source({"source_path": item.source_path, "checksum": item.checksum_sha256})
        warnings += _restore(known, scan, pages)
        _clear_inbox(source, filed, known, warnings)
    return {"outcome": "restored" if missing else "duplicate", "document": describe_pdf(filed, known), "warnings": warnings}


def _answer_decision(item: pending.PendingItem, answer: Correction) -> dict[str, Any]:
    if not answer.dismiss:
        raise IngestError(
            "Nothing was changed. This letter is filed; only what the insurer decided is waiting. Once David has "
            "confirmed it, record it with mark_reclaimed or mark_reclaim_challenged and the letter's id as `paper`. "
            "If there is nothing to record, answer dismiss: true."
        )
    with store.locked():
        pending.remove(item.id)
    return {"outcome": "dismissed", "pending_id": str(item.id), "note": "Nothing was recorded. The letter stays filed."}


def _check_answer(state: IngestState, now_a_single_bill: bool) -> None:
    """Refuse an incomplete or implausible answer before the graph is resumed with it."""
    correction = state["correction"]
    if split := several_bills(state):
        raise IngestError(f"Nothing was changed. {split}")
    if now_a_single_bill and questions(state):  # `commit` asks them, now that there is something to show
        read_source(state)
        return
    try:
        problems = implausible(final_fields(state), bool(correction.get("credit_note")))
    except ValidationError as exc:
        problems = [explain(exc)]
    unanswered = questions(state)
    if unanswered:
        asked = " ".join(in_words(question) for question in unanswered)
        problems.append(f"these fields are in doubt and must be given explicitly, even if unchanged. {asked}")
    if problems:
        raise IngestError(
            f"Nothing was changed. David has to answer this first: {'; '.join(problems).rstrip('.')}."
        )
    read_source(state)
