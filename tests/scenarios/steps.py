"""Writes the expected state after every step of docs/acceptance_test.md, for tests/acceptance/checker.py.

    python tests/scenarios/steps.py

Every amount here is written down by hand, not calculated. As with the truth files, an existing file is
never changed: if this script disagrees with it, it stops. Steps that do two things have a part a and b.
"""

import copy
import json
import sys
from pathlib import Path

TARGET = Path(__file__).parent / "letters/expected"
HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-6"
GRUEN, INKASSO = "Physiotherapie Grünspecht", "Inkasso Rabenstein GmbH"


def totals(owed, paid, open_, reclaimed="0.00", refunded="0.00", missing="0.00"):
    return {"owed": owed, "paid": paid, "open": open_, "reclaimed": reclaimed, "refunded": refunded, "missing": missing}


def bill(label, scan, amount, reference):
    return {"label": label, "letters": [scan], "charges": [{"type": "principal", "amount": amount, "from": scan}],
            "references": [reference], "transfers": [], "history": [], "totals": totals(amount, "0.00", amount),
            "newest_demand": scan}


def transfer(amount, paid_to, reference):
    return {"date": "today", "amount": amount, "paid_to": paid_to, "reference": reference}


def steps():
    """(name, what David does, state). The state is carried on from step to step."""
    state = {"scans": "..", "database": "unchanged", "inbox": [], "pending": [], "outbox": "absent", "may_change": [],
             "bills": [], "reclaims": [], "refunds": [], "papers": []}
    yield "00", "Asks for the current mode", state

    state |= {"inbox": ["scan_01.pdf"],
              "pending": [{"file": "scan_01.pdf", "models": [HAIKU, HAIKU, SONNET], "flagged": ["addressee"]}]}
    yield "01", "Ingests A: it waits, because the person is unclear", state

    first = bill("first", "scan_01", "184.50", "PG-2026-0815")
    state |= {"database": "changed", "inbox": [], "pending": [], "bills": [first]}
    yield "02", "Says that A is for David", state

    first["letters"].append("scan_02")
    first["newest_demand"] = "scan_02"
    yield "03", "Ingests B, a reminder without a fee", state

    state["database"] = "unchanged"
    yield "04", "Ingests C, a copy of A: reported, and taken out of the inbox", state
    yield "05", "Asks what is outstanding: 184,50", state

    state["database"] = "changed"
    first["transfers"].append(transfer("100.00", GRUEN, "PG-2026-0815"))
    first["totals"] = totals("184.50", "100.00", "84.50")
    yield "06", "Pays 100,00", state

    first["letters"].append("scan_04")
    first["charges"].append({"type": "late_fee", "amount": "5.00", "from": "scan_04"})
    first |= {"totals": totals("189.50", "100.00", "89.50"), "newest_demand": "scan_04"}
    yield "07a", "Ingests D, a final reminder with a fee of 5,00: filed without a question, the 100,00 explain the rest", state

    first["letters"].append("scan_05")
    first["charges"].append({"type": "collection_fee", "amount": "32.40", "from": "scan_05"})
    first["references"].append("INK-99321")
    first |= {"totals": totals("221.90", "100.00", "121.90"), "newest_demand": "scan_05"}
    yield "07b", "Ingests E, from the collection company, with fees of 32,40: filed with a warning", state

    state["database"] = "unchanged"
    yield "08", "Asks what is outstanding: 121,90, payable to the collection company", state

    state["database"] = "changed"
    first["transfers"] += [transfer("100.00", INKASSO, "INK-99321"), transfer("21.90", INKASSO, "INK-99321")]
    first["totals"] = totals("221.90", "221.90", "0.00")
    yield "09", "Pays 100,00 and then 21,90", state

    second = bill("second", "scan_06", "90.00", "AL-4471")
    state["bills"].append(second)
    yield "10a", "Ingests F, a second medical bill", state
    state["database"] = "unchanged"
    yield "10b", "Asks to send both bills to the insurer: preview only", state

    state |= {"database": "changed", "outbox": "empty", "reclaims": [
        {"to": "health_insurance", "submitted": "today", "sent_by": "email",
         "parts": [{"bill": "first", "amount": "184.50"}, {"bill": "second", "amount": "90.00"}]}]}
    first["totals"] = totals("221.90", "221.90", "0.00", "184.50", "0.00", "184.50")
    second["totals"] = totals("90.00", "0.00", "90.00", "90.00", "0.00", "90.00")
    yield "11", "Confirms: one mail, one reclaim", state
    state["database"] = "unchanged"
    yield "12", "Asks to send it again: refused", state

    refund = {"from": "health_insurance", "date": "today", "amount": "220.00", "unassigned": "220.00", "paper": None,
              "parts": []}
    state |= {"database": "changed", "refunds": [refund]}
    yield "13", "Says that 220,00 arrived; the split is unknown", state

    state["papers"] = ["scan_07"]
    refund |= {"unassigned": "0.00", "paper": "scan_07",
               "parts": [
                  {"bill": "first", "reclaim": 1, "amount": "150.00", "refused": None, "reason": None},
                  {"bill": "second", "reclaim": 1, "amount": "70.00", "refused": None, "reason": None}]}
    first["totals"] = totals("221.90", "221.90", "0.00", "184.50", "150.00", "34.50")
    second["totals"] = totals("90.00", "0.00", "90.00", "90.00", "70.00", "20.00")
    yield "14", "Ingests G and confirms the split 150,00 and 70,00", state

    last = first["transfers"].pop()
    first["history"].append({"type": "cancelled", "target": "transfers 3"})
    first["totals"] = totals("221.90", "200.00", "21.90", "184.50", "150.00", "34.50")
    yield "15a", "Undoes the last transfer", state
    first["transfers"].append(last)
    first["history"].append({"type": "cancelled", "target": "history 1"})
    first["totals"] = totals("221.90", "221.90", "0.00", "184.50", "150.00", "34.50")
    yield "15b", "Restores it", state

    hers = bill("christel", "scan_08", "118.60", "KM-2093")
    state["bills"].append(hers)
    yield "16", "Ingests H, a bill for Christel", state
    hers["transfers"].append(transfer("118.60", "Kardiologische Praxis Dr. Mühlbauer", "KM-2093"))
    hers["totals"] = totals("118.60", "118.60", "0.00")
    yield "17", "Says that it is paid", state

    state["bills"].append(bill("third", "scan_09", "47.30", "HS-1186"))
    yield "18a", "Ingests a new bill of his own", state
    state["database"] = "unchanged"
    yield "18b", "Asks to send it together with Christel's: refused", state
    yield "19", "Asks to send Christel's alone: preview only", state
    state["database"] = "changed"
    state["reclaims"].append({"to": "health_insurance", "submitted": "today", "sent_by": "email",
                              "parts": [{"bill": "christel", "amount": "118.60"}]})
    hers["totals"] = totals("118.60", "118.60", "0.00", "118.60", "0.00", "118.60")
    yield "20", "Confirms: one mail, one reclaim with Christel's bill only", state


def expected() -> dict[str, dict]:
    return {name: {"step": what} | copy.deepcopy(state) for name, what, state in steps()}


def main() -> None:
    TARGET.mkdir(exist_ok=True)
    for name, content in expected().items():
        path, text = TARGET / f"step_{name}.json", json.dumps(content, indent=2, ensure_ascii=False) + "\n"
        if not path.exists():
            path.write_text(text, encoding="utf-8", newline="\n")
        elif path.read_text(encoding="utf-8") != text:
            sys.exit(f"{path} differs from this script. The truth is never changed; nothing more was written.")


if __name__ == "__main__":
    main()
