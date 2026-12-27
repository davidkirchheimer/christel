"""Not too many questions, and no false alarms: 31 ordinary, unrelated bills."""

import hashlib
from collections import Counter
from datetime import date
from decimal import Decimal

from christel import status, store
from christel.naming import vendor_key
from tests.helpers import answer, assert_consistent, iban, output, scan


def account_of(name: str) -> str:
    """Every creditor has one account."""
    return iban(int(hashlib.sha256(vendor_key(name).encode()).hexdigest()[:8], 16) % 10**9)


def a_quarter_of_ordinary_bills():
    """(what, model answer), in the order of their dates."""

    def one(what, issuer, amount, issued, number, category="bill", addressee="david", **more):
        values = dict(issuer=issuer, amount_demanded=amount, issued=issued, due=None, number=number, reference=number)
        return what, output(**values | dict(category=category, addressee=addressee, iban=account_of(issuer)) | more)

    bills = []
    for month in ("07", "08", "09", "10", "11"):
        n = int(month)
        bills += [
            one("phone, same amount, numbered", "Telekom Deutschland GmbH", "39.95", f"2026-{month}-05", f"T{n}81"),
            one("power, varying amount, numbered", "Stadtwerke Köln", f"8{n}.10", f"2026-{month}-12", f"SW-{n}"),
        ]
    for month in ("09", "10", "11"):
        bills.append(one("rent, same amount, no number", "Hausverwaltung Türkheim", "950.00", f"2026-{month}-01", None))
    medical = [
        ("Zahnarztpraxis Dr. Weiß", "184.50", "2026-09-03", "Z-101", "david"),
        ("Zahnarztpraxis Dr. Weiß", "62.10", "2026-10-14", "Z-140", "david"),
        ("Hautarztpraxis Dr. Müller", "96.50", "2026-09-10", "H-7", "david"),
        ("Labor Müller & Partner", "41.20", "2026-09-12", "L-55021", "david"),
        ("Physiotherapie-Zentrum Köln", "210.00", "2026-10-02", "P-12", "david"),
        ("Physiotherapie-Zentrum Köln", "210.00", "2026-11-02", "P-31", "david"),
        ("Klinikum Köln", "1240.00", "2026-07-21", "KK-9", "christel"),
        ("Pflegedienst Sonne", "640.00", "2026-07-31", "PS-7", "christel"),
        ("Pflegedienst Sonne", "640.00", "2026-08-31", "PS-8", "christel"),
        ("Augenklinik am Rhein", "96.50", "2026-10-20", "AR-3", "david"),
    ]
    for issuer, amount, issued, number, person in medical:
        bills.append(one("medical", issuer, amount, issued, number, "bill_medical", person))
    single = [
        ("Schreinerei Holzwürmle", "174.19", "2026-11-17", "4197-14"),
        ("Elektro Überall", "268.40", "2026-11-10", "E-10477"),
        ("Gärtnerei Blütenmeer", "149.00", "2026-10-02", "GB-771"),
        ("Kfz-Werkstatt Bauer", "412.80", "2026-08-19", "2026-0312"),
        ("Bestattungshaus Friede", "3890.00", "2026-08-05", "BF-26-88"),
        ("Notar Dr. Baur", "268.40", "2026-09-28", "UR-411"),
        ("Allianz Versicherung", "88.00", "2026-10-01", None),
    ]
    bills += [one("one-off", *values) for values in single]
    bills.append(one("shop receipt", "Baumarkt Obi", "39.95", "2026-10-09", None, role="receipt", payment_method=None))
    return sorted(bills, key=lambda bill: bill[1]["issued"])


def test_ordinary_bills_cause_few_questions_and_no_false_alarm():
    asked, alarms = Counter(), []
    bills = a_quarter_of_ordinary_bills()
    for what, fields in bills:
        result = scan(fields)
        if result["outcome"] == "pending_review":
            asked[what] += 1
            result = answer(result, new_bill=True)
        alarms += [(fields["issuer"], w) for w in result["warnings"] if "CHANGED PAYEE" in w]
    state = store.load()
    assert len(bills) == 31 == len(state.bills)
    # The one unavoidable case: without a number, next month's rent looks like a rescan.
    assert asked == {"rent, same amount, no number": 2}
    assert alarms == []
    report = status.outstanding(state.bills, state, date(2027, 3, 1))
    assert len(report["to_transfer"]) == 30  # the shop receipt is paid
    assert not [item["creditor"] for item in report["to_transfer"] if "other_accounts" in item]
    expected = {
        person: {"EUR": str(sum(Decimal(f["amount_demanded"]) for _, f in bills if f["addressee"] == person and f["role"] == "invoice"))}
        for person in ("david", "christel")
    }
    assert report["totals_to_transfer"] == expected
    assert_consistent()
