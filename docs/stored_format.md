# Stored format: exact names

Technical supplement to PLAN.md, "Data model". PLAN.md decides what belongs to what; this file only
fixes the names. If they ever contradict each other, PLAN.md wins.

- **Files:** `data/documents.json`, `data/pending_review.json`, `data/outbox.json`, `inbox/`,
  `archive/`. In test mode each name gets `_test`.
- **Every entry** (letter, charge, reference, transfer, part, history entry) has `id` and
  `recorded_at` with time zone; so do reclaims, refunds and papers. A bill has only `id`.
- **Amounts** are text with two decimals. A `credit` charge is stored negative, all others positive.
  A transfer is negative if the creditor paid money back.
- **`filed_path`** is relative to the OneDrive folder, with forward slashes, and keeps the first path.

| Object | Fields |
|---|---|
| bill | `id, history, addressee, category, creditor, tags, folder, letters, charges, references, transfers, third_party_payments` |
| letter | `role, issuer, number, refers_to, issued, due, currency, amount_demanded, pay_to{payee, iban, bic, reference}, payment_method, discount_terms, object_by, delivered, original_filename, filed_path, checksum, ingested_at` |
| charge | `type, amount, from_letter, replaces, from_bill` (`from_bill` for `rolled_in` only) |
| reference | `reference, from_letter` |
| transfer | `date, amount, paid_to, reference, receipt_letter, note` |
| third-party payment | `date, paid_by, amount, note` (`paid_by`: `health_insurance`, `state_care_provider` or a name) |
| reclaim | `history, to, submitted, sent_by, parts[{bill, amount}]` |
| refund | `history, from, date, amount, paper, parts[{bill, reclaim, amount, refused, reason}]` |
| paper | `history, title, issuer, addressee, tags, date, object_by, original_filename, filed_path, checksum, ingested_at` |

**History entries** have `type`, `date`, `reason`, and:

| type | further fields |
|---|---|
| `cancelled` | `entry` |
| `corrected` | `entry, field` (such as `due` or `pay_to.iban`), `old, new` |
| `letter_moved` | `letter, direction` (`in`/`out`), `other` (the other bill; null if it is or was a paper) |
| `rest_waived` | `amount, transfer` |
| `part_added` | `part` |
| `deadline_done` | `letter` |
| `records_only` | `paid_by, note` (no `reason`) |
| `rolled_into` | `bill` (the later bill), `amount` (what was still open) |
| `on_hold` | `note, until` (no `reason`) |
| `hold_released` | none |

- **Whom to pay,** when two sides demand the same money: a `corrected` entry on the bill with the
  field `whom_to_pay`; `new` is the id of a letter from the one David pays.
- **A moved letter** keeps its `id` and `recorded_at`. It is listed in both bills: in the old one with
  its first path and an `out` entry, in the new one with its new path and an `in` entry. It counts
  where its latest move isn't `out`.
- **A refund's later split** appends to `parts`, with one `part_added` each. A later insurer's letter
  leaves `paper` null and adds a `corrected` entry with the field `paper`.

**Hidden JSON in a PDF**
- Letter: `{bill, category, addressee, letter: {as first stored}, corrections: [corrected entries]}`
- Paper: `{category: "paper", addressee, paper: {as first stored, without history}, corrections: [...]}`

**Pending file:** list of `{id, created_at, status, source_path, original_filename, checksum_sha256,
reason, attempts, candidates, questions, proposed_fields, correction, batch_defaults, duplicate_of,
decision}`; `status` is `pending`, `dismissed` or `decision`. An attempt is `{tier, model, ok, error,
confidence, uncertain_fields, doubts, details, read, bill_count, fields, rejected}`, a question
`{field, problem, values}`.

**Fingerprint file** (state folder on this PC, not OneDrive): `{saved, saving, at}`. `saved` and
`saving` are `{digest, until}`: a SHA-256 checksum of the database and the time of its newest entry.
`saving` is null except while a save is under way. It contains no data from the database.

**Outbox file:** `{"<bill id>": {started, amount}}`; all bills of one mail have the same `started`.
