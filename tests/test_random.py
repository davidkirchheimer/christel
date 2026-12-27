"""Random sequences against an independent calculation.

Each invented debt has a true history: a principal, and fees that later letters add. Whatever the
order in which letters arrive and David pays, claims, undoes and moves things, what is owed must be
what the newest filed letter's day says, what is paid must be the sum of the transfers, and nothing
may ever disappear from the JSON. David answers questions truthfully.
"""

import json
import os
import random
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from christel import (
    amend,
    config,
    fingerprint,
    mutations,
    queries,
    special,
    status,
    store,
)
from christel.errors import ChristelError, MutationError
from tests.helpers import (
    answer,
    assert_consistent,
    bill,
    confirmed,
    fee,
    iban,
    output,
    pdf_hashes,
    scan,
)

SEQUENCES = int(os.environ.get("CHRISTEL_RANDOM_SEQUENCES", "25"))
STEPS = 22
ZERO = Decimal(0)
SENDERS = ("Physiotherapie Grünspecht", "Augenarztpraxis Dr. Mustermann", "Labor Beispiel")


def cents(count: int) -> Decimal:
    return Decimal(count).scaleb(-2)


class Debt:
    """What is really true of one bill."""

    def __init__(self, number: int, rng: random.Random):
        self.rng, self.number = rng, f"PG-2026-{number}00{number}"
        self.sender, self.account = SENDERS[number], iban(4000 + number)
        self.start = date(2026, 9, 1) + timedelta(days=rng.randrange(20))
        self.principal = cents(rng.randrange(3000, 90000))
        self.lists_all = rng.random() < 0.6  # each letter lists every fee so far, or only its own
        self.steps = [("invoice", [])]
        for role in ("reminder", "reminder", "final_reminder", "collection"):
            fees = []
            if role != "reminder" or rng.random() < 0.4:
                fees.append(("late_fee", cents(rng.choice([250, 500, 500, 750]))))
            if role == "collection":
                fees.append(("collection_fee", cents(rng.randrange(1000, 2900))))
            self.steps.append((role, fees))
        self.waiting = list(range(len(self.steps)))
        rng.shuffle(self.waiting)
        self.filed: list[tuple[int, str, dict]] = []  # step, letter id, what was read
        self.bill_id = None
        self.transfers: list[dict] = []
        self.reclaimed, self.refunded = ZERO, ZERO

    def day(self, step: int) -> date:
        return self.start + timedelta(days=30 * step)

    def fees(self, step: int) -> list:
        return [entry for _, fees in self.steps[: step + 1] for entry in fees]

    def total(self, step: int) -> Decimal:
        return self.principal + sum((amount for _, amount in self.fees(step)), ZERO)

    @property
    def owed(self) -> Decimal:
        return self.total(max(step for step, _, _ in self.filed))

    @property
    def paid(self) -> Decimal:
        return sum((t["amount"] for t in self.transfers if not t["undone"]), ZERO)

    def letter(self, step: int) -> dict:
        role, own = self.steps[step]
        knows = self.rng.random() < 0.6
        known = [t["amount"] for t in self.transfers if t["real"] and not t["undone"] and t["date"] <= self.day(step)]
        demanded = self.total(step) - (sum(known, ZERO) if knows else ZERO)
        if demanded <= 0:
            demanded = self.total(step)  # crossed
        collector = role == "collection"
        listed = self.fees(step) if self.lists_all else own
        return output(
            role=role,
            issuer="Inkasso Beispiel GmbH" if collector else self.sender,
            creditor=self.sender if collector else None,
            number=self.number if role == "invoice" else f"INK-{self.number[-1]}77" if collector else None,
            refers_to=None if role == "invoice" else self.number,
            issued=self.day(step).isoformat(),
            due=(self.day(step) + timedelta(days=14)).isoformat(),
            amount_demanded=str(demanded),
            fees=[fee(kind, str(amount)) for kind, amount in listed],
            iban=iban(99) if collector else self.account,
            reference=f"INK-{self.number[-1]}77" if collector else self.number,
        )


class World:
    def __init__(self, seed: int):
        self.rng = random.Random(seed)
        self.debts = [Debt(number, self.rng) for number in range(3)]
        self.log: list[str] = []
        self.asked = Counter()
        self.waiting_refunds: list[tuple[str, list]] = []

    # --- What happens ---------------------------------------------------------------

    def arrive(self, debt: Debt):
        if not debt.waiting:
            return
        step = debt.waiting.pop()
        fields = debt.letter(step)
        before = debt.owed if debt.filed else None
        result = scan(fields)
        self.log.append(f"{debt.number} {fields['role']} {fields['issued']} {fields['amount_demanded']} -> {result['outcome']}")
        if result["outcome"] == "pending_review":
            self.asked["letters"] += 1
            self.log.append(result["reason"])
            assert "could be used" not in result["reason"], result["reason"]
            where = {"bill_id": debt.bill_id} if debt.bill_id else {"new_bill": True}
            again = answer(result, **where)
            if again["outcome"] == "pending_review":
                new = max(ZERO, debt.total(step) - before) if debt.filed else None
                assert new is not None, again["reason"]
                again = answer(again, charges=[fee("other", str(new))] if new else [])
            result = again
        assert result["outcome"] == "filed", result
        self.log.append(" ".join(result["warnings"]))
        assert debt.bill_id in (None, result["bill"]["bill_id"])
        debt.bill_id = result["bill"]["bill_id"]
        debt.filed.append((step, result["document"]["id"], fields))

    def rescan(self, debt: Debt):
        _, letter_id, fields = self.rng.choice(debt.filed)
        result = scan(fields)
        self.log.append(f"{debt.number} rescan of {fields['role']} -> {result['outcome']}")
        assert result["outcome"] == "pending_review", "a second copy was filed without a question"
        assert answer(result, duplicate_of=letter_id)["outcome"] == "dismissed"

    def pay(self, debt: Debt):
        open_ = debt.owed - debt.paid
        if open_ <= 0:
            return
        amount = open_ if self.rng.random() < 0.3 else cents(self.rng.randrange(1, int(open_ * 100) + 1))
        on = debt.start + timedelta(days=self.rng.randrange(1, 140))
        self.log.append(f"{debt.number} pays {amount} on {on}")
        done = mutations.mark_paid(
            [{"bill": debt.bill_id, "amount": str(amount)}], on, prepaid=True, another_one=True
        )
        assert done["recorded"][0]["amount"] == str(amount)
        entry_id = bill(debt.bill_id).stored.transfers[-1].id
        debt.transfers.append({"id": entry_id, "amount": amount, "date": on, "real": self.rng.random() < 0.7, "undone": False})

    def undo(self, debt: Debt):
        wrong = [t for t in debt.transfers if not t["real"]]
        if not wrong:
            return
        transfer = self.rng.choice(wrong)
        stored = bill(debt.bill_id).stored
        last = [e for e in stored.history if e.type == "cancelled"]
        target = transfer["id"]
        if transfer["undone"]:  # undo the undoing
            chain = {transfer["id"]}
            for entry in last:
                if entry.entry in chain:
                    chain.add(entry.id)
                    target = entry.id
        confirmed(amend.undo_event, target, "falsch gebucht")
        transfer["undone"] = not transfer["undone"]
        self.log.append(f"{debt.number} transfer {transfer['amount']} undone: {transfer['undone']}")

    def reclaim(self, debt: Debt):
        fresh = [d for d in self.debts if d.filed and not d.reclaimed]
        chosen = self.rng.sample(fresh, self.rng.randint(1, len(fresh))) if fresh else []
        if not chosen:
            return
        mutations.mark_submitted_to_insurer([d.bill_id for d in chosen], date(2027, 2, 20), "health_insurance")
        for one in chosen:
            one.reclaimed = status.reclaim_amount(bill(one.bill_id), "health_insurance", store.load())
            assert ZERO < one.reclaimed <= one.owed

    def refund(self, debt: Debt):
        claimed = [d for d in self.debts if d.reclaimed > d.refunded]
        if self.waiting_refunds and self.rng.random() < 0.6:
            refund_id, shares = self.waiting_refunds.pop()
            parts = [{"bill": d.bill_id, "amount": str(amount)} for d, amount in shares]
            mutations.mark_reclaimed("health_insurance", None, None, parts, refund_id=refund_id)
            for one, amount in shares:
                one.refunded += amount
            return
        promised = {id(d) for _, shares in self.waiting_refunds for d, _ in shares}
        chosen = [d for d in claimed if id(d) not in promised]
        if not chosen:
            return
        shares = [(d, cents(self.rng.randrange(1, int((d.reclaimed - d.refunded) * 100) + 1))) for d in chosen]
        total = sum((amount for _, amount in shares), ZERO)
        done = mutations.mark_reclaimed("health_insurance", date(2027, 2, 21), str(total), another_one=True)
        self.waiting_refunds.append((done["refund_id"], shares))

    def misfile(self, debt: Debt):
        """A letter is moved to another bill by mistake, and back."""
        others = [d for d in self.debts if d is not debt and d.filed]
        later = [entry for entry in debt.filed if entry[0] > 0]  # a bill has only one invoice
        if len(debt.filed) < 2 or not others or not later:
            return
        entry = _, letter_id, fields = self.rng.choice(later)
        debt.filed.remove(entry)
        self.log.append(f"{debt.number} {fields['role']} moves away and back")
        other = self.rng.choice(others)
        try:
            self.move(letter_id, other.bill_id, [])
        except MutationError as question:
            assert "charges_that_stay" in str(question), question
            self.asked["what stays"] += 1
            now = bill(debt.bill_id)
            stays = debt.owed - sum((c.amount for c in now.charges if c.from_letter != UUID(letter_id)), ZERO)
            own = [fee("principal", str(debt.principal))] if now.principal.from_letter == UUID(letter_id) else []
            rest = stays - (debt.principal if own else ZERO)
            self.move(letter_id, other.bill_id, [], charges_that_stay=own + ([fee("other", str(rest))] if rest else []))
        self.check(left_behind=debt)
        debt.filed.append(entry)
        new = debt.owed - status.account(bill(debt.bill_id)).owed
        try:
            self.move(letter_id, debt.bill_id, None)
        except MutationError as question:
            self.asked["moves"] += 1
            self.log.append(str(question))
            self.move(letter_id, debt.bill_id, [fee("other", str(new))] if new else [])

    @staticmethod
    def move(letter_id, bill_id, charges, **more):
        changes = {"bill_id": bill_id} | ({"charges": charges} if charges is not None else {}) | more
        confirmed(amend.correct_record, letter_id, changes, "verwechselt")

    def roll(self):
        """At the end, one letter combines all bills that are still open. The same money is owed, once, and undoing restores it."""
        chosen = [debt for debt in self.debts if debt.filed and debt.owed > debt.paid]
        if len(chosen) < 2:
            return
        left = sum((debt.owed - debt.paid for debt in chosen), ZERO)
        claimable = sum((bill(debt.bill_id).principal.amount for debt in chosen if not debt.reclaimed), ZERO)
        letter = output(
            role="reminder", issuer=SENDERS[0], number="SAMMEL-1", refers_to=", ".join(debt.number for debt in chosen), reference="SAMMEL-1",
            issued="2027-02-25", due=None, amount_demanded=str(left + 5), fees=[fee("late_fee", "5.00")], iban=chosen[0].account,
        )  # fmt: skip
        before = [status.account(bill(debt.bill_id)) for debt in chosen]
        done = answer(scan(letter), new_bill=True)
        if done["outcome"] == "pending_review":  # if hardly anything is open, the fee looks like the bill's own amount
            assert left <= 5 and "at least as high as the bill itself" in done["reason"], done["reason"]
            self.asked["small rest"] += 1
            done = answer(done, new_bill=True, charges=[fee("principal", str(left)), fee("late_fee", "5.00")])
        new = done["bill"]["bill_id"]
        confirmed(special.roll_into, [debt.bill_id for debt in chosen], new, "zusammengefasst")
        state = store.load()
        others = sum((d.owed - d.paid for d in self.debts if d.filed and d not in chosen and d.owed > d.paid), ZERO)
        total = queries.query_bills()["outstanding"]["totals_to_transfer"]
        assert Decimal(total["david"]["EUR"]) == left + 5 + others
        assert status.claim(state.bill(UUID(new)), "health_insurance", state).amount == claimable
        confirmed(amend.undo_event, bill(chosen[0].bill_id).rolled_into.id, "doch nicht")
        assert [status.account(bill(debt.bill_id)) for debt in chosen] == before

    # --- What must be true ------------------------------------------------------------

    def check(self, left_behind: Debt | None = None):
        """`left_behind`: a letter has just been moved out of this bill, and by PLAN.md the fees that no other letter
        lists go with it. Then the difference must at least be pointed out."""
        opened = [debt for debt in self.debts if debt.filed]
        state = store.load()
        assert len(state.bills) == len(opened)
        for debt in opened:
            found = status.account(bill(debt.bill_id))
            if debt is left_behind and found.owed < debt.owed:
                assert not status.control(bill(debt.bill_id))[1], "a smaller debt without a warning"
                assert any("not explained" in note for note in status.notes(bill(debt.bill_id), found))
                return
            assert (found.owed, found.paid) == (debt.owed, debt.paid), debt.number
            refunded = sum((part.amount for part in status.refund_parts(bill(debt.bill_id), "health_insurance", state)), ZERO)
            assert refunded == debt.refunded
        report = queries.query_bills()["outstanding"]
        open_ = {debt.bill_id: debt.owed - debt.paid for debt in opened}
        listed = {item["bill_id"]: Decimal(item["open"]) for item in report["to_transfer"]}
        assert listed == {bill_id: amount for bill_id, amount in open_.items() if amount > 0}
        too_much = {item["bill_id"]: Decimal(item["open"]) for item in report.get("paid_too_much", [])}
        assert too_much == {bill_id: amount for bill_id, amount in open_.items() if amount < 0}
        total = Decimal(report["totals_to_transfer"].get("david", {}).get("EUR", "0"))
        assert total == sum((amount for amount in open_.values() if amount > 0), ZERO)


def kept(old, new) -> bool:
    """Everything stored before is still there, unchanged and in its place."""
    if isinstance(old, dict):
        return isinstance(new, dict) and all(kept(value, new.get(key)) for key, value in old.items())
    if isinstance(old, list) and (not old or isinstance(old[0], dict)):
        return len(new) >= len(old) and all(kept(a, b) for a, b in zip(old, new, strict=False))
    return old == new


def run(seed: int) -> World:
    world = World(seed)
    rng = world.rng
    actions = [world.arrive] * 6 + [world.pay] * 4 + [world.undo] * 2 + [world.rescan, world.reclaim, world.refund, world.misfile]
    before, before_known = {}, None
    for _ in range(STEPS):
        debt = rng.choice(world.debts)
        action = rng.choice(actions) if debt.filed else world.arrive
        files = pdf_hashes() if config.archive_dir().exists() else {}
        try:
            action(debt)
            world.check()
            after = json.loads(config.documents_json_path().read_text(encoding="utf-8"))
            assert kept(before, after), "something stored was changed or removed"
            known = fingerprint.load()
            assert fingerprint.matches(after, known), "a false alarm"
            if before:
                assert fingerprint.matches(after, before_known), "a false alarm on another PC"
                assert before == after or not fingerprint.matches(before, known), "an older database is not noticed"
            if action in (world.pay, world.undo, world.reclaim, world.refund):
                assert pdf_hashes() == files
        except (AssertionError, ChristelError) as error:
            error.add_note(f"seed {seed}\n" + "\n".join(world.log))
            raise
        before, before_known = after, known
    try:
        world.roll()
    except (AssertionError, ChristelError) as error:
        error.add_note(f"seed {seed}, combining\n" + "\n".join(world.log))
        raise
    assert_consistent()
    return world


@pytest.mark.parametrize("seed", range(SEQUENCES))
def test_random_sequences(seed):
    run(seed)
