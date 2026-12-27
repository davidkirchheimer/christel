"""Rebuilding a lost database from the filed PDFs. There are no backups, by David's decision.

Deliberately not an MCP tool, and never done automatically: a missing database may just not
have been synced yet. David runs `python -m christel.recovery` to see what would be restored,
and adds `--write` to do it.

PDFs know nothing about transfers, reclaims, refunds or which fees are new. So every restored bill is
tagged "payments unknown" and is never listed as simply unpaid until David removes that tag.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from christel import config, pdf_sync, status, store
from christel.current import State, derive_bill, present
from christel.errors import (
    ChristelError,
    PdfError,
    StoreError,
    describe,
    invalid_fields,
)
from christel.models import (
    Addressee,
    Bill,
    Category,
    Charge,
    ChargeType,
    Corrected,
    Letter,
    Paper,
    Reference,
    Role,
    Transfer,
)
from christel.naming import same_vendor
from christel.status import LATER_DEMANDS, PAYMENTS_UNKNOWN

_CORRECTIONS = TypeAdapter(list[Corrected])


@dataclass
class _Found:
    """One PDF in the archive, by what it says about itself."""

    filed_path: str
    about: dict[str, Any]
    entry: Letter | Paper
    corrections: list[Corrected]

    @property
    def id(self) -> UUID:
        return self.entry.id

    @property
    def now(self) -> Letter | Paper:
        """With the corrections that were made to it."""
        return present(self.entry, self.corrections)


@dataclass
class _Report:
    unusable: list[str] = field(default_factory=list)
    extra_copies: list[str] = field(default_factory=list)
    check: list[str] = field(default_factory=list)


def _read(path: Path) -> _Found:
    raw = pdf_sync.read_record(path)
    if raw is None:
        raise PdfError("has no embedded record")
    try:
        about = json.loads(raw)
        kind = Paper if "paper" in about else Letter
        entry = kind.model_validate(about[kind.__name__.lower()])
        found = _Found(config.to_filed_path(path), about, entry, _CORRECTIONS.validate_python(about["corrections"]))
    except ValidationError as exc:
        raise PdfError(f"its embedded record is not valid: {invalid_fields(exc)}") from None
    except (ValueError, KeyError, TypeError) as exc:
        raise PdfError(f"its embedded record is not valid ({type(exc).__name__})") from None
    if pdf_sync.read_id(path).id != entry.id:
        raise PdfError("its embedded record belongs to another PDF")
    return found


def _archived(report: _Report) -> list[_Found]:
    found: dict[UUID, _Found] = {}
    for path in sorted(config.archive_dir().rglob("*.pdf")):
        try:
            pdf = _read(path)
        except PdfError as exc:
            report.unusable.append(f"{config.to_filed_path(path)}: {exc}")
            continue
        if pdf.id in found:
            _second_copy(found, pdf, report)
        else:
            found[pdf.id] = pdf
    return list(found.values())


def _second_copy(found: dict[UUID, _Found], pdf: _Found, report: _Report) -> None:
    """An interrupted move leaves two copies. The one with more corrections was written last."""
    known = found[pdf.id]
    kept, other = (pdf, known) if len(pdf.corrections) > len(known.corrections) else (known, pdf)
    found[pdf.id] = kept
    report.extra_copies.append(other.filed_path)
    if kept.about != other.about:
        report.check.append(f"{other.filed_path}: it differs from {kept.filed_path}, which is used. Is that right?")


def _add_paper(draft: store.Draft, pdf: _Found) -> None:
    pdf.entry.history = list(pdf.corrections)
    draft.data.papers.append(pdf.entry)


def _add_letters(draft: store.Draft, bill_id: UUID, pdfs: list[_Found], report: _Report) -> None:
    pdfs.sort(key=lambda pdf: (pdf.now.issued, pdf.entry.ingested_at))
    first = next((pdf for pdf in pdfs if pdf.now.role is Role.INVOICE), pdfs[0])
    _compare(bill_id, first, pdfs, report)
    bill = Bill.model_construct(
        id=bill_id,
        addressee=Addressee(first.about["addressee"]),
        category=Category(first.about["category"]),
        creditor=first.now.issuer,
        tags=[PAYMENTS_UNKNOWN],
        folder=PurePosixPath(first.filed_path).parent.name,
        letters=[],
        charges=[],
        references=[],
        transfers=[],
        history=[],
    )
    draft.data.bills.append(bill)
    if first.now.role in (Role.COLLECTION, Role.COURT_ORDER):
        report.check.append(f"The bill {bill_id}: its creditor is not known, only {first.now.issuer}")
    for pdf in pdfs:
        bill.letters.append(pdf.entry)
        bill.history += pdf.corrections
        now = derive_bill(bill).letter(pdf.id)
        printed = {pdf.entry.pay_to.reference, now.pay_to.reference}
        printed |= {change.new for change in pdf.corrections if change.field == "pay_to.reference"}
        for reference in sorted(printed - {None} - {entry.reference for entry in bill.references}):
            bill.references.append(draft.new(Reference, reference=reference, from_letter=pdf.id))
        _add_what_it_costs(draft, bill, now, report)


def _compare(bill_id: UUID, first: _Found, pdfs: list[_Found], report: _Report) -> None:
    """All PDFs of a bill should say the same about it. One that was open during a correction may not."""
    for pdf in pdfs:
        for name in ("addressee", "category"):
            if pdf.about[name] != first.about[name]:
                report.check.append(
                    f"The bill {bill_id}: {pdf.filed_path} says that its {name} is {pdf.about[name]}, but {first.filed_path} says "
                    f"{first.about[name]}, which is used. Is that right?"
                )
        other_side = pdf.now.role in (Role.COLLECTION, Role.COURT_ORDER)
        if not other_side and not same_vendor(pdf.now.issuer, first.now.issuer):
            report.check.append(
                f"The bill {bill_id}: {pdf.filed_path} is from {pdf.now.issuer}, but the creditor is taken to be "
                f"{first.now.issuer}. Is that right?"
            )


def _add_what_it_costs(draft: store.Draft, bill: Bill, letter: Letter, report: _Report) -> None:
    """Which fees a letter lists is not in its PDF. What it demands beyond the known debt is, so none of it is lost."""
    now, amount = derive_bill(bill), letter.amount_demanded
    what = f"the bill {bill.id}: the {letter.role.value.replace('_', ' ')} of {letter.issued} from {letter.issuer}"

    def charge(kind: ChargeType, value: Any, replaces: UUID | None = None) -> None:
        bill.charges.append(draft.new(Charge, type=kind, amount=value, from_letter=letter.id, replaces=replaces))

    owed, old = status.account(now).owed, now.principal
    if letter.role is Role.CREDIT_NOTE:
        charge(ChargeType.CREDIT, -amount)
    elif letter.role is Role.RECEIPT:
        if old is None:
            charge(ChargeType.PRINCIPAL, amount)
        transfer = {"date": letter.issued, "amount": amount, "paid_to": letter.issuer, "receipt_letter": letter.id}
        if any(known.amount == amount for known in now.transfers):
            report.check.append(f"{what} may prove a payment that is recorded already, so none was added")
        else:
            bill.transfers.append(draft.new(Transfer, **transfer))
    elif old is None and amount:
        charge(ChargeType.PRINCIPAL, amount - owed if amount > owed else amount)
        if letter.role in LATER_DEMANDS:
            report.check.append(f"{what} may include fees in its {amount}; the invoice is missing")
    elif letter.role is Role.CORRECTION and amount != old.amount:
        charge(ChargeType.PRINCIPAL, amount, old.id)
    elif letter.role in LATER_DEMANDS:
        explained = any(amount == owed - level for level in status.credited(now, letter.issued))
        if not explained and amount > owed:
            charge(ChargeType.OTHER, amount - owed)
            report.check.append(f"{what} demands {amount - owed} more, probably fees; what they are is not known")
        elif not explained:
            report.check.append(f"{what} demands {amount}, but {owed} is owed")


def _is_empty(target: Path) -> bool:
    try:
        return store.parse(store.read(target), target).empty
    except StoreError:
        return False


def rebuild(write: bool = False) -> dict[str, Any]:
    """Refuses to replace an existing database or to leave out a PDF it cannot use."""
    report = _Report()
    with store.locked():
        target = config.documents_json_path()
        if target.exists() and not _is_empty(target):
            raise StoreError(f"{target} exists; it is never replaced. Move it away first.")
        draft = store.Draft(State())
        by_bill: dict[UUID, list[_Found]] = defaultdict(list)
        for pdf in _archived(report):
            if isinstance(pdf.entry, Paper):
                _add_paper(draft, pdf)
            else:
                by_bill[UUID(pdf.about["bill"])].append(pdf)
        for bill_id, pdfs in by_bill.items():
            _add_letters(draft, bill_id, pdfs, report)
        try:
            after = draft.finish()
        except ChristelError as exc:
            raise StoreError(f"Nothing was written. The PDFs do not fit together: {exc}") from None
        report.check += [f"The bill {bill.id}: {text}" for bill in after.bills if (text := status.combines(bill, after))]
        if write and report.unusable:
            raise StoreError(
                "Nothing was written, because these PDFs would be left out: "
                f"{'; '.join(report.unusable)}. Repair them or move them out of the archive."
            )
        if write:
            store.save(after)
    return {
        "mode": config.mode(),
        "written": write,
        "bills": len(after.stored.bills),
        "papers": len(after.stored.papers),
        "check_with_david": report.check,
        "extra_copies": report.extra_copies,
        "unusable": report.unusable,
        "cannot_be_known": (
            "Transfers, reclaims, refunds and waived amounts are not in the PDFs. Until David has recorded them again, every "
            "bill says 'payments unknown'. Transfers are in his bank's history, by payment reference; refunds are in the "
            "insurer's letters. Lost as well: the tags of bills, what others paid directly, and the marks 'for the records only', "
            "'rolled into' and 'on hold'. If several bills had been rolled into one, they are listed under check_with_david."
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Rebuild a lost database from the filed PDFs.")
    parser.add_argument("--write", action="store_true", help="write it; without this, only report")
    arguments = parser.parse_args()
    try:
        print(json.dumps(rebuild(arguments.write), indent=2, ensure_ascii=False))
    except ChristelError as exc:
        sys.exit(describe(exc))


if __name__ == "__main__":
    main()
