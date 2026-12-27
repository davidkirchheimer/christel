"""What is stored. PLAN.md, "Data model", explains the words and what belongs to what.

A bill is a debt; a letter is one PDF about it. Nothing here is changed or removed after it was
stored: `history` cancels or corrects entries by id, and `christel.current` derives what is valid
now. Only that module, `store` and the code that adds entries read these classes directly.
"""

from __future__ import annotations

import datetime as dt  # not `date`: several fields have that name
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from christel import bank


class Category(str, Enum):  # noqa: UP042 - StrEnum would change str() of the agreed schema
    BILL = "bill"
    BILL_MEDICAL = "bill_medical"


class Addressee(str, Enum):  # noqa: UP042 - StrEnum would change str() of the agreed schema
    DAVID = "david"
    CHRISTEL = "christel"
    JAKOB = "jakob"
    # extend here as new addressees appear


class Role(str, Enum):  # noqa: UP042 - as above
    INVOICE = "invoice"
    REMINDER = "reminder"
    FINAL_REMINDER = "final_reminder"
    COLLECTION = "collection"
    COURT_ORDER = "court_order"
    CORRECTION = "correction"
    CREDIT_NOTE = "credit_note"
    RECEIPT = "receipt"
    OTHER = "other"


DEMANDING_ROLES = (  # in the order in which they normally follow each other
    Role.INVOICE,
    Role.CORRECTION,
    Role.REMINDER,
    Role.FINAL_REMINDER,
    Role.COLLECTION,
    Role.COURT_ORDER,
)


class ChargeType(str, Enum):  # noqa: UP042 - as above
    PRINCIPAL = "principal"
    LATE_FEE = "late_fee"
    COLLECTION_FEE = "collection_fee"
    INTEREST = "interest"
    OTHER = "other"
    CREDIT = "credit"
    ROLLED_IN = "rolled_in"  # what was open on an earlier bill that a later letter combines with others


Body = Literal["health_insurance", "state_care_provider"]
PaymentMethod = Literal["transfer", "direct_debit"]


def _cents(value: Decimal) -> Decimal:
    if not value.is_finite() or value != round(value, 2):
        raise ValueError("an amount has two decimals")
    return value.quantize(Decimal("0.01"))


def _iban(value: str | None) -> str | None:
    if value is None:
        return None
    if problem := bank.why_invalid_iban(value):
        raise ValueError(f"the IBAN is not valid: {problem}")
    return bank.normalize(value)


def _currency(value: str) -> str:
    if len(value) != 3 or not (value.isascii() and value.isalpha() and value.isupper()):
        raise ValueError("use a three-letter currency code such as EUR")
    return value


Money = Annotated[Decimal, AfterValidator(_cents)]
Iban = Annotated[str | None, AfterValidator(_iban)]
Currency = Annotated[str, AfterValidator(_currency)]
Reason = Annotated[str, Field(min_length=1)]
Folder = Annotated[str, Field(pattern=r"^[a-z0-9_-]+$")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Entry(_Model):
    id: UUID = Field(default_factory=uuid4)
    recorded_at: AwareDatetime


# --- History ------------------------------------------------------------------


class Cancelled(Entry):
    """An earlier entry no longer counts. That can be a cancellation too."""

    type: Literal["cancelled"] = "cancelled"
    date: dt.date
    entry: UUID
    reason: Reason


class Corrected(Entry):
    type: Literal["corrected"] = "corrected"
    date: dt.date
    entry: UUID  # the bill, reclaim, refund or paper itself, or one of its entries
    # pay_to.iban for a field inside pay_to. For a bill also whom_to_pay, which is stored only here: David's answer
    # if two demand the money, as the id of a letter from the one he pays.
    field: str
    old: str | list[str] | None
    new: str | list[str] | None
    reason: Reason


class LetterMoved(Entry):
    """Recorded on both sides. A PDF counts where its latest move is not `out`."""

    type: Literal["letter_moved"] = "letter_moved"
    date: dt.date
    letter: UUID
    direction: Literal["in", "out"]
    other: UUID | None = None  # the bill on the other side; None if the PDF is or was a paper there
    reason: Reason


class RestWaived(Entry):
    """The creditor asks for no more, for example because of a discount. Counts only with its transfer."""

    type: Literal["rest_waived"] = "rest_waived"
    date: dt.date
    amount: Money
    transfer: UUID
    reason: Reason


class PartAdded(Entry):
    """A share of a refund that was assigned to a bill later."""

    type: Literal["part_added"] = "part_added"
    date: dt.date
    part: UUID
    reason: Reason


class DeadlineDone(Entry):
    """David says that the deadline to object is dealt with."""

    type: Literal["deadline_done"] = "deadline_done"
    date: dt.date
    letter: UUID
    reason: Reason


class RecordsOnly(Entry):
    """Someone else paid: David owes nothing, and keeps the bill for his records."""

    type: Literal["records_only"] = "records_only"
    date: dt.date
    paid_by: str = Field(min_length=1)
    note: str | None = None


class RolledInto(Entry):
    """What was still open here is demanded with a later bill, which has a `rolled_in` charge for it."""

    type: Literal["rolled_into"] = "rolled_into"
    date: dt.date
    bill: UUID
    amount: Money = Field(gt=0)
    reason: Reason


class OnHold(Entry):
    """David does not want to pay yet. The bill stays open."""

    type: Literal["on_hold"] = "on_hold"
    date: dt.date
    note: Reason
    until: dt.date | None = None


class HoldReleased(Entry):
    type: Literal["hold_released"] = "hold_released"
    date: dt.date
    reason: Reason


HistoryEntry = Annotated[
    Cancelled
    | Corrected
    | LetterMoved
    | RestWaived
    | PartAdded
    | DeadlineDone
    | RecordsOnly
    | RolledInto
    | OnHold
    | HoldReleased,
    Field(discriminator="type"),
]


# --- Bills ----------------------------------------------------------------------


class PayTo(_Model):
    payee: str | None = None
    iban: Iban = None
    bic: str | None = None
    reference: str | None = None


class Letter(Entry):
    """One PDF, as printed."""

    role: Role
    issuer: str
    number: str | None = None  # this letter's own number
    refers_to: str | None = None  # the invoice number that a later letter names
    issued: dt.date
    due: dt.date | None = None
    currency: Currency = "EUR"
    amount_demanded: Money | None = None
    pay_to: PayTo = Field(default_factory=PayTo)
    payment_method: PaymentMethod | None = None
    discount_terms: str | None = None
    object_by: dt.date | None = None
    delivered: dt.date | None = None  # a court order's date on the envelope: its two weeks start there
    original_filename: str
    filed_path: str
    checksum: str
    ingested_at: AwareDatetime

    @model_validator(mode="after")
    def _amount_of_a_demand(self) -> Letter:
        if self.role in DEMANDING_ROLES and self.amount_demanded is None:
            raise ValueError(f"a letter with the role {self.role.value} needs amount_demanded")
        return self


class Charge(Entry):
    type: ChargeType
    amount: Money  # negative for a credit, so that the charges add up to what is owed
    from_letter: UUID
    replaces: UUID | None = None
    from_bill: UUID | None = None  # for rolled_in only

    @model_validator(mode="after")
    def _sign(self) -> Charge:
        if (self.type is ChargeType.ROLLED_IN) != (self.from_bill is not None):
            raise ValueError("a rolled_in charge, and no other, names the bill it comes from")
        if (self.amount < 0) != (self.type is ChargeType.CREDIT) or self.amount == 0:
            raise ValueError("a charge is positive, and only a credit is negative")
        return self


class Reference(Entry):
    """A payment reference that a letter printed. None is ever dropped: an old transfer may carry it."""

    reference: str = Field(min_length=1)
    from_letter: UUID


class Transfer(Entry):
    date: dt.date
    amount: Money  # negative if the creditor paid a credit back
    paid_to: str
    reference: str | None = None  # the one David used, to find it on a bank statement
    receipt_letter: UUID | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _not_zero(self) -> Transfer:
        if self.amount == 0:
            raise ValueError("a transfer has an amount")
        return self


class ThirdPartyPayment(Entry):
    """Part of a bill that someone else paid directly to the creditor. Never one of David's transfers."""

    date: dt.date
    paid_by: str = Field(min_length=1)  # health_insurance or state_care_provider if it was that body, else a name
    amount: Money = Field(gt=0)
    note: str | None = None


class _Holder(_Model):
    """Something with a history of its own."""

    id: UUID = Field(default_factory=uuid4)
    history: list[HistoryEntry] = Field(default_factory=list)

    def entries(self) -> list[Entry]:
        return []

    @model_validator(mode="after")
    def _check(self) -> Any:
        from christel import (
            current,  # derives with these classes, so it cannot be imported above
        )

        current.check(self)
        return self


class Bill(_Holder):
    addressee: Addressee
    category: Category
    creditor: str = Field(min_length=1)
    tags: list[str] = Field(default_factory=list)
    folder: Folder  # its name in the archive, given when the bill is opened, for good
    letters: list[Letter] = Field(min_length=1)
    charges: list[Charge] = Field(default_factory=list)
    references: list[Reference] = Field(default_factory=list)
    transfers: list[Transfer] = Field(default_factory=list)
    third_party_payments: list[ThirdPartyPayment] = Field(default_factory=list)

    def entries(self) -> list[Entry]:
        return [*self.letters, *self.charges, *self.references, *self.transfers, *self.third_party_payments]


# --- Shared by several bills, and by none -----------------------------------------


class ReclaimPart(Entry):
    bill: UUID
    amount: Money = Field(gt=0)


class Reclaim(_Holder):
    recorded_at: AwareDatetime
    to: Body
    submitted: dt.date
    sent_by: Literal["email", "other"]
    parts: list[ReclaimPart] = Field(min_length=1)

    def entries(self) -> list[Entry]:
        return list(self.parts)


class RefundPart(Entry):
    bill: UUID
    reclaim: UUID | None = None
    amount: Money = Field(ge=0)
    refused: Money | None = Field(None, ge=0)
    reason: str | None = None


class Refund(_Holder):
    model_config = ConfigDict(extra="forbid", validate_by_name=True, validate_by_alias=True, serialize_by_alias=True)

    recorded_at: AwareDatetime
    source: Body = Field(alias="from")
    date: dt.date
    amount: Money = Field(ge=0)  # the sum that arrived
    paper: UUID | None = None  # the insurer's letter
    parts: list[RefundPart] = Field(default_factory=list)

    def entries(self) -> list[Entry]:
        return list(self.parts)


class Paper(_Holder):
    recorded_at: AwareDatetime
    title: str = Field(min_length=1)
    issuer: str | None = None
    addressee: Addressee
    tags: list[str] = Field(default_factory=list)
    date: dt.date | None = None
    object_by: dt.date | None = None
    original_filename: str
    filed_path: str
    checksum: str
    ingested_at: AwareDatetime


class Database(_Model):
    bills: list[Bill] = Field(default_factory=list)
    reclaims: list[Reclaim] = Field(default_factory=list)
    refunds: list[Refund] = Field(default_factory=list)
    papers: list[Paper] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> Database:
        from christel import current

        current.check_together(self)
        return self
