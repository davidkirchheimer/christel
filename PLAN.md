# Christel — Personal Bill & Document Management Agent

## Purpose

David scans bills, receipts, and important documents — his own, and his late mother
Christel's estate — into a OneDrive inbox. This project extracts structured metadata from
each scan, files it deterministically, tracks payment/reclaim status over time, and
keeps what each PDF says about itself (hidden text and hidden JSON) in step with a JSON
"database".

## Workflows

1. **Ingest** — new scan lands in `inbox/` → extract structured fields via LLM →
   check for a duplicate, find the bill it belongs to → rename the PDF, add its
   hidden text and hidden JSON, and file it → add it to the database → only then remove
   the scan from the inbox.
2. **Query / mutate** — "what's outstanding", "mark these
   paid", "mark submitted to insurer", "mark reclaimed". Mutations are the only path
   that changes status. They change the database; a PDF only if its own content is affected.
3. **Arbitrary retrieval** — ad hoc queries across the
   document set (e.g. "all medical assessments for Dr. X").

## Data model (cardinalities decided by David, 2026-12-26)

**This section wins over any other rule in this plan.**

**Structure confirmed by David on 2026-12-26.** Don't change what belongs to what without asking him.
Show him structures as an indented tree with example figures, not as cardinalities.

**Words, used the same way in code, tool texts and everything Claude tells David:**

| Word | Meaning |
|---|---|
| **Bill** | a debt David has to pay, whoever is demanding it. Never a PDF. |
| **Letter** | one PDF about a bill: invoice, reminder, collection letter, receipt ... |
| **Invoice** | the first letter of a bill |
| **Charge** | one part of what the bill costs: principal, late fee, collection fee ... |
| **Transfer** | one payment by David |
| **Reclaim** | asking an insurer to reimburse a bill; **refund** is the money that comes back |
| **Paper** | a PDF that belongs to no bill: will, passport, insurer's letter |

- Every letter, charge and transfer belongs to **exactly one bill**; a bill can have several
  of each. It is paid off when its transfers add up to its charges.
- **One refund may belong to several bills** (David), and a bill may get several refunds: n : m,
  with an amount per bill. The same goes for reclaims, since one mail can contain several bills.

A question mark after a name means **optional**: the field may be empty. An empty field that
matters, such as a missing IBAN or invoice number, is always shown as missing.

```
Database
├── bills: list[Bill]
│     ├── id, addressee, category (bill | bill_medical), creditor, tags, folder
│     ├── letters: list[Letter]   1 bill : n PDFs, each as printed
│     │     id, role, issuer, number?, refers_to?, issued, due?, currency, amount_demanded?,
│     │     pay_to? {payee?, iban?, bic?, reference?}, payment_method?, discount_terms?, object_by?, delivered?,
│     │     original_filename, filed_path, checksum, ingested_at
│     │     role: invoice | reminder | final_reminder | collection | court_order
│     │           | correction | credit_note | receipt | other
│     ├── charges: list[Charge]           1 bill : n; what is owed
│     │     id, type (principal | late_fee | collection_fee | interest | other | credit | rolled_in),
│     │     amount, from_letter, replaces?, from_bill?
│     ├── references: list[Reference]     1 bill : n; every payment reference ever printed
│     │     reference, from_letter
│     ├── transfers: list[Transfer]         1 bill : n
│     │     id, date, amount, paid_to, reference?, receipt_letter?, note?
│     ├── third_party_payments: list[...] 1 bill : n; paid directly by someone else
│     │     id, date, paid_by, amount, note?
│     └── history: list[...]              cancelled | corrected | letter_moved | rest_waived | deadline_done
│                                     | records_only | rolled_into | on_hold | hold_released
├── reclaims: list[Reclaim]               n : m with bills
│     id, to (health_insurance | state_care_provider), submitted, sent_by (email | other),
│     parts: list[{bill, amount}], history
├── refunds: list[Refund]                 n : m with bills
│     id, from, date, amount (the sum received), paper? (insurer's letter),
│     parts: list[{bill, reclaim?, amount, refused?, reason?}], history
└── papers: list[Paper]                   PDFs outside any bill: wills, passports, insurer letters;
      id, title, issuer?, addressee, tags, date?, object_by?, filed_path, checksum, history
```

- **Never stored, always calculated in one place:** owed (counting charges), paid (counting
  transfers), open (owed minus paid), refunded, and what is missing from a reclaim.
- **`amount_demanded` is what a paper says, not a debt.** Only charges are owed. A reminder
  repeating the amount adds no charge; one with a fee adds only the fee; a collection letter
  adds only its own fees and interest.
- **Control sum:** open must equal the newest demand's `amount_demanded`. If not, ask or warn,
  naming both figures (a transfer may have crossed in the post). Never adjust silently, and a
  lower demand never lowers the debt.
- **Repeated or new fee?** Later letters usually repeat earlier fees. If it is unclear, ask.
- **Transfers are linked to the bill, never to a PDF.** Each has an exact amount. "Paid"
  without an amount means everything open; it is calculated, shown to David and stored.
- **One transfer never covers several bills.** Paying two bills means two transfers. If David
  names one sum for several bills, ask for the amount of each.
- **Collection companies:** a letter from another issuer joins the bill through the original
  invoice number or creditor it names; without a certain match, ask. If the original is not on
  file, the letter opens the bill and the original is reported missing.
- **Whom to pay** comes from the newest demand. If payee or IBAN differ from an earlier one,
  warn and show both; a collection letter is no exception.
- **Payment references (decided by David, 2026-12-26)** belong to the letter that prints them,
  because a collection company may use its own. The bill also collects all of them as letters
  arrive. None is ever dropped, not even one that was corrected, since an old transfer may carry it.
  - To pay, use the newest demand's reference; the others are shown as "earlier references".
  - Each transfer stores the reference David used, so it can be found on a bank statement.
  - Any reference finds its bill, in `query_bills` and when matching a new letter. The same
    reference on two bills is not a certain match: ask.
  - Pydantic checks that every counting letter's reference is in its bill's list.
- **A correction** adds a new principal that `replaces` the old one. **A credit note** adds a
  `credit` charge. **A receipt** proposes a transfer and never counts twice with a recorded one;
  a receipt without a bill opens one that is already paid.
- **Reclaims cover the principal only,** never fees or interest. Only medical bills have reclaims.
  One mail is one reclaim, with one part per bill.
- **Refunds:** `amount` is the sum that arrived, `parts` its share per bill. Parts may never add
  up to more than the sum. If the split is unknown, store the sum and show the rest as "not yet
  assigned to a bill"; never split by guesswork. Parts are added later through `history`.
- **Insurer letters** are filed once under `papers`, and the refund names the letter's id.
- **Per bill it shows** reclaimed, refunded and the difference, from the parts only; an
  unassigned rest is shown beside it, so a missing refund isn't mistaken for a refusal.
- **Append-only:** entries in letters, charges, transfers, reclaims and refunds are never changed
  or removed. `history` cancels or corrects them by id; the first values stay readable.
- **A PDF filed in the wrong bill** is moved by `letter_moved`: it and its charges stop
  counting in the old bill and are added to the right one. Transfers and reclaims stay unless
  David moves them too; the preview shows both bills before and after. Joining works the same way.
- **Each PDF describes only itself,** never the whole bill: see "What is stored inside each PDF".
- **Pydantic itself checks:** at least one letter per bill, at most one counting `invoice`
  and one counting principal, one currency per bill, ids unique, every reference exists, reclaims
  only for medical bills, parts within the refund's sum, each bill once per reclaim or refund. The database checks that a PDF counts in one bill only.
- `Addressee` stays a closed enum: `david`, `christel`, `jakob`. `tags` stay free-form.
- No full extracted text goes into the JSON, only into the PDF's own invisible text layer.
- **No migration:** no real data exists yet, so no compatibility code for the first design is
  kept. Its test data is discarded once David agrees.

**Required test, David's example:** original 184.50; two reminders for 184.50; a final reminder
with a 5.00 fee demanding 189.50; a collection company's letter with 32.40 in fees demanding
221.90, naming the original invoice number. One bill, five PDFs, three charges, open 221.90,
payable to the collection company, with a changed-payee warning. One transfer of 221.90 settles
all five. The reclaim is for 184.50. It must also hold for any order of arrival, for a transfer
of 184.50 made before the fee, and for each PDF scanned twice.

**Required test, refunds:** two bills (184.50 and 90.00) reclaimed in one mail; one refund of
220.00 arrives, first without a split, then assigned as 150.00 and 70.00; a second refund of
20.00 follows for the first bill only. Undo must work at every point.

## What is stored inside each PDF (decided by David, 2026-12-26)

Every filed PDF, letter or paper, gets two hidden additions. The visible page never changes.

```
PDF
├── Page image            as scanned, unchanged
├── Hidden text           the words on the page, invisible, so the PDF can be searched
└── Hidden JSON (XMP)     only what this one PDF says
      ├── id, bill id, type of letter, for whom
      ├── from whom, number, dates, currency, amount demanded
      ├── payee, IBAN, BIC, payment reference, payment method, discount terms
      ├── deadline to object
      └── corrections made to these values, with the first reading
```

- **Not in the PDF:** the bill's other letters, its charges, transfers, reclaims and refunds.
  They are only in the database. The bill id is a pointer, nothing more.
- **Hidden text** is written once, when the PDF is filed. A scan without text gets the model's
  transcription; text that is already there is kept and never duplicated.
- **Hidden JSON** is written when the PDF is filed and updated only when something about this
  PDF changes: a corrected value, its type, its person or category, or the bill it belongs to.
  Paying, reclaiming and refunds change **no** PDF.
- **Always in step:** when filing, the PDF is written first, then the database, and only then is
  the scan removed from the inbox. For later changes the database comes first, then the PDF. If the PDF can't be
  written (e.g. open in a viewer), say so; `resync_pdf_metadata` repairs it from the database.
- **Mail attachments** are copies without either addition.
- **No backups (decided by David, 2026-12-26).** christel makes no copies of the database. He
  knows that transfers, reclaims, refunds and waived amounts are then only in `documents.json`.
- **If the database is lost,** recovery restores letters, papers and bills from the PDFs, and works
  out the charges from the letters again, asking where that isn't certain. David restores transfers
  from his bank's history by payment reference, and refunds from the insurer's letters. That is
  why all references must survive in the PDFs. Until then every restored bill says "payments
  unknown", never simply "unpaid".

## Storage

- Single JSON file (`data/documents.json`) — volume is tiny (~10 docs/month, well
  under 5MB/decade even with full event history). No database engine needed.
- All writes are atomic: write to a temp file, then `os.replace()` onto the live
  file. Never leave the file in a partially-written state.
- No wholesale "deploy" of code is ever performed against the OneDrive tree — see
  Folder layout below; code and data are strictly separated.

## Folder layout

**Local** (git repo, `PycharmProjects/christel`) — all source code, tests, config:

```
christel/
├── pyproject.toml
├── .env.example          (committed; real .env is gitignored)
├── .gitignore
├── PLAN.md
├── src/christel/          (models.py, config.py, store.py, pdf_sync.py,
│                           extraction.py, ingest.py, ...)
├── tests/
└── .claude/agents/        (project-structure, coding, review, batch-processing)
```

**OneDrive** (`C:\Users\david\OneDrive\Documents\christel`) — data only, referenced
via config, never git-tracked:

```
christel/
├── data/documents.json
├── inbox/                                  (raw scans land here)
└── archive/
    ├── bill/
    ├── bill_medical/
    │   └── david/
    │       └── physiotherapie-gruenspecht_pg-2026-0815/      one folder per bill
    │           ├── 2026-11-12_physiotherapie-gruenspecht_invoice_pg-2026-0815.pdf
    │           ├── 2026-12-18_physiotherapie-gruenspecht_reminder.pdf
    │           └── 2027-02-10_inkasso-beispiel_collection_ink-99321.pdf
    └── paper/                              (belongs to no bill)
        └── christel/
            └── 2024-03-01_notar-beispiel_testament.pdf
```

**One folder per bill (decided by David, 2026-12-26):**
`archive/<category>/<addressee>/<creditor>_<invoice_number>/<issued>_<issuer>_<role>_<number>.pdf`

- The bill's folder is named when the bill is opened and stored on the bill (`folder`). It keeps
  that name when later letters arrive, a collection company takes over or the creditor's
  spelling is corrected. Without an invoice number: the first letter's number, else its date.
- The file name says who wrote the letter, so it also makes sense outside its folder.
- The number is in the file name only if it is that letter's own. Names never collide: a
  further one gets `_2`. An existing file is never overwritten.
- If person or category is corrected, the whole folder moves. If a letter moves to another
  bill, its file moves to that bill's folder. Empty folders are removed.

## Extraction model

Claude Haiku 5.5 by default for structured extraction (cheap, supports structured
outputs); escalate to Sonnet 5.6 only if a document is misread. Filing, renaming, and
DB-insert logic is deterministic Python driven by the model's structured output — the
model never decides filing logic itself.

## Extraction pipeline (confidence-escalation, LangGraph)

The extraction step is a small LangGraph state machine (control flow only — model
calls inside each node go through the Claude Agent SDK on David's Claude Pro login,
not through LangChain's chat-model/output-parser layer, since the Agent SDK's
structured outputs already cover that):

1. `extract_weak` — Haiku 5.5; structured output includes `confidence: float` and
   `uncertain_fields: list[str]` self-reported by the model.
2. `check_confidence` — above threshold → `commit`; below threshold with attempts
   remaining → retry `extract_weak`; attempts exhausted → `extract_strong`.
3. `extract_strong` — Sonnet 5.6, same output shape.
4. `check_confidence_strong` — confident → `commit`; still not → `human_review`.
5. `human_review` — LangGraph `interrupt()`; surfaces the document + both models'
   attempts to the human, resumes with their correction.
6. `commit` — deterministic Python: duplicate check, matching to a bill, filing, JSON write,
   PDF metadata sync. Unchanged regardless of how the graph resolved the extraction.

Starting defaults (tune once we see real data): 2 weak-model attempts before
escalating, 1 strong-model attempt before flagging for human review, confidence
threshold ~0.75. Legacy/backlog ingestion uses the same graph, but the `commit` step
must support recording *historical* event dates (already paid/submitted, not
"today") rather than assuming a document is freshly unpaid.

## Daily-use interface: Claude Desktop (Windows App), not Claude Code

Claude Code is for developing this project (editing code, running tests) — **not**
for day-to-day use. Day-to-day (bulk uploads, resolving ambiguous items the pipeline
flags, the pay-bills loop: query outstanding per person → David pays → reports back
→ JSON+PDFs amended) happens via:

- A **local MCP server** (stdio) — the capability layer. Runs locally alongside the
  project; no hosting/Azure/connector needed since Claude Desktop talks to it
  directly over stdio. Full tool surface below.
- A **Claude Project** in the Windows App — the organizational space David actually
  works in.
- A **Skill** (or the Project's custom instructions) — the behavioral layer on top:
  how to present ambiguous items, how to format an outstanding-bills list, etc. A
  skill alone has no filesystem/tool access — it only works paired with the MCP
  server above.

### MCP tool surface

Tools that pay or reclaim take **bill ids**. `fetch_document` and
`resync_pdf_metadata` take the id of a letter or paper. `query_documents` becomes `query_bills`, which
returns each bill once with its PDFs listed inside, and `query_papers` for the rest.

| Tool | Purpose |
|---|---|
| `query_bills(filter)` | structured search (category, addressee, tags, creditor, any payment reference, date/amount range, paid/reclaim status, bill id); each bill once, with its letters inside |
| `query_papers(filter)` | the same for PDFs that belong to no bill |
| `fetch_document(id)` | returns the page images of one PDF, for content-level questions (find it via the query tools first) |
| `search_full_text(query, filter?)` | **future/optional** — deterministic text search across candidates' invisible text layers, only if the query tools + `fetch_document` ever proves too wasteful for narrowing many candidates. Not built initially. |
| `list_pending_review()` | scans awaiting David's decision: all attempts, confidence, doubtful fields |
| `resolve_ambiguous(id, corrected_fields)` | David's answer for one waiting scan, including which bill it belongs to |
| `mark_paid(transfers, date)` | one transfer per bill, each with its amount or explicitly "everything open"; one atomic write for the batch |
| `mark_submitted_to_insurer(ids, date, submit_to)` | records one reclaim covering these bills, sent by other means; no email |
| `submit_to_insurer(ids, confirm, preview_id)` | the same by email, preview first |
| `mark_reclaimed(from, date, amount, parts?)` | records one refund: the sum received and, if known, its share per bill |
| `mark_reclaim_challenged(parts, date, ...)` | records a refusal per bill, with amount and reason |
| `undo_event`, `correct_record` | see "Undoing mistakes" |
| `resync_pdf_metadata(ids)` | repairs PDFs from the JSON |
| `run_batch_ingest(folder_path, batch_defaults?)` | inbox or any other folder; `batch_defaults` (assume_paid, assume_submitted_to, dates) for old paid bills. Each scan is still read and checked on its own |

All mutation tools (`mark_*`, `resolve_ambiguous`) are the *only* path that changes
status — Claude never writes to `documents.json` or PDF metadata directly.

## Subagents (`.claude/agents/`)

- **project-structure** — owns folder layout, `pyproject.toml`, the OneDrive data
  directories. Never touches `documents.json` or filed PDFs.
- **coding** — implements features and their unit tests, per this plan and the
  agreed schema.
- **review** — read-only; runs the test suite and reports findings, never edits
  code.
- **batch-processing** — a Claude-Code-side entry point to the *same* LangGraph
  ingest pipeline the MCP server exposes to Claude Desktop. Useful when developing/
  debugging the pipeline from within Claude Code; not a lesser or different
  pipeline — both triggers run identical code in `src/christel/`.

## Deferred (explicitly out of current scope)

- Mobile / remote access (Claude app on a phone, Microsoft 365 connector, or
  Microsoft Graph API) — local-first for now. The local MCP server above is
  Desktop-only; mobile would need a reachable server, which is still deferred.

## Resolved decisions (previously open questions)

1. LLM client library: **LangGraph for orchestration + the Claude Agent SDK
   (`claude-agent-sdk`) for model calls** inside each node — not LangChain's
   chat-model wrapper, and not the Anthropic API SDK (David doesn't want an API key).
2. Agent scope: **multi-step, confidence-based escalation** (see pipeline section
   above), not single-shot extraction.
3. Batch-processing interaction style: **confident documents (weak or strong model)
   file automatically within the run; only ambiguous ones queue for human review.**
4. MCP/conversational interface: **coexists, and is not deferred** — it's the
   primary daily-use interface (via Claude Desktop), while Claude Code is
   development-only.

## Test mode vs. live mode

`CHRISTEL_MODE` is `test` or `live`. **Unset means `test`**; any other value is an
error. Mode is decided in `config.py` only; no other module branches on it.

| | live | test |
|---|---|---|
| Database | `data/documents.json` | `data/documents_test.json` |
| Pending review | `data/pending_review.json` | `data/pending_review_test.json` |
| Inbox / archive | `inbox/`, `archive/` | `inbox_test/`, `archive_test/` |
| Insurer email goes to | `INSURER_EMAIL_<ADDRESSEE>` of the bill's addressee | `CHRISTEL_TEST_EMAIL` |

- Test mode must never open, create or modify a live path, and never send to the
  insurer. A missing address is an error, never a fallback to the other one.
- Test-mode mail has a `[TEST]` subject prefix.
- Unit tests use `tmp_path` and fakes only: no OneDrive, network, API or SMTP.
  An autouse fixture enforces this even when a real `.env` exists.

## Emailing the health insurer

- `submit_to_insurer(ids, confirm=False)` is an additional MCP tool. Without
  `confirm` it only returns a preview (recipient, subject, body, attachments, mode).
  With `confirm=True` it sends the filed PDFs over SMTP, then records
  a reclaim on each bill via the same path as `mark_submitted_to_insurer`.
- The recipient comes only from config: never from a tool argument, a document or
  model output.
- **Insurers are per person:** `INSURER_EMAIL_DAVID`, `INSURER_EMAIL_CHRISTEL`,
  `INSURER_EMAIL_JAKOB`, chosen by the bill's `addressee`. A blank one means that
  person's reclaims can't be emailed: refuse, never use someone else's insurer. One
  email covers one addressee; a batch mixing addressees is refused. These rules apply
  in test mode too, where the preview also says whose insurer live mode would use.
  Exception: in test mode a blank address doesn't block the mail (it goes to David);
  the preview says "not configured".
- **Standard text (all insurers):** German, polite, fixed template, never model-written.
  Signed with `EMAIL_SIGNATURE_NAME`. It quotes the insured person's name and
  Vertragsnummer (`<ADDRESSEE>_FULL_NAME`, `INSURER_CONTRACT_NUMBER_<ADDRESSEE>`).
  If either is blank, live mode refuses; test mode sends with a visible "[... fehlt]".

      Betreff: Einreichung von Rechnungen zur Erstattung, Vertragsnummer <nr>

      Sehr geehrte Damen und Herren,

      anbei übersende ich Ihnen <n> Rechnung(en) mit der Bitte um Prüfung und Erstattung.

      Versicherte Person: <name>
      Vertragsnummer: <nr>

      Eingereichte Rechnungen:
      - <Aussteller>, Rechnungsnummer <nr>, Rechnungsdatum <TT.MM.JJJJ>, <1.234,56 EUR>

      Gesamtbetrag: <1.234,56 EUR>

      Die Unterlagen finden Sie als PDF im Anhang. Bei Rückfragen stehe ich Ihnen
      gerne zur Verfügung.

      Ich bedanke mich im Voraus und verbleibe
      mit besten Grüßen,

      <signature>

- **`Gesamtbetrag` line only for two or more bills.** With a single bill it is left out,
  for every insurer and in the estate variant too.
- **Estate variant, addressee `christel` only:** same template, but the opening
  sentence is replaced by the one below. Never used for anyone else.

      für den Nachlass meiner verstorbenen Mutter, <name>, übersende ich Ihnen anbei
      <n> Rechnung(en) mit der Bitte um Prüfung und Erstattung.

- **Attachments** are the bill's invoice and any correction, not its reminders or late
  fees, as PDF copies without our embedded metadata (tags, notes, status). The filed PDFs
  stay unchanged. The mail has one line per bill.
- Only medical bills are eligible, with their principal, never fees. A bill already in a
  counting reclaim to the same body is refused. One ineligible id refuses the whole batch.
- If the mail was sent but recording failed, say exactly that, so it isn't re-sent.
- `mark_submitted_to_insurer` stays for reclaims submitted by other means; no email.

## Implementation decisions

- **Text layer:** no OCR engine is installed. If a scan has no text already, the
  extraction model also returns a per-page transcription, written as invisible text.
  It makes the PDF searchable; word positions are not accurate.
- **Credentials:** the Claude Pro subscription, via the existing Claude Code login on
  this machine, or `CLAUDE_CODE_OAUTH_TOKEN` in `.env` (from `claude setup-token`,
  valid one year). No API key: `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` outrank
  the subscription, so they are kept out of the SDK's environment to avoid API billing.
  Personal use only; offering this to other people would need API keys.
  Changed for others (David, 2026-12-27): `CHRISTEL_ANTHROPIC_API_KEY` in `.env` is a choice, blank by default. Only this
  name counts; `ANTHROPIC_API_KEY` from anywhere else is still removed, so that no key costs money unnoticed.
- **Extraction calls are isolated:** no tools, no user/project settings, MCP servers
  or memory, and no saved session transcripts (these are medical documents).
- **Pro usage limits are shared** with Claude Code and Claude Desktop. Hitting one
  stops a batch cleanly and resumably; it is never treated as low confidence.
- **Models:** `CHRISTEL_WEAK_MODEL` / `CHRISTEL_STRONG_MODEL`, defaulting to
  `claude-haiku-5-5` / `claude-sonnet-5-6`. Send no thinking, effort or sampling
  parameters, so either can be swapped by config alone.
- **Human review survives restarts:** SQLite LangGraph checkpointer in a local state
  directory (`CHRISTEL_STATE_DIR`, default `%USERPROFILE%\.christel`, because Claude
  Desktop may redirect AppData to a private copy; mode-specific
  filename), not on OneDrive. The pending-review JSON is the index for listing.
- **Commit order:** write the archived PDF (with metadata), write the JSON, and only
  then remove the inbox original. Sources outside the inbox are never removed.
- **Duplicates:** an identical checksum is skipped and reported. Uncertain follow-up
  matches go to human review, never silently merged.
- **Outstanding is per bill:** one line per bill, however many PDFs it has, with total
  owed, fees listed separately, paid so far and still open.
- **Mutations:** validate the whole batch first, one atomic JSON write under a file
  lock, then update those PDFs whose own content changed. PDF failures (e.g. file open in a viewer) are reported
  per file. `resync_pdf_metadata(ids)` repairs them from the JSON.
- **Old paid bills without a known payment date:** when `batch_defaults` says
  `assume_paid` but gives no paid date, use each invoice's own issue date and set the
  transfer's note to `Zahlungsdatum geschätzt (Rechnungsdatum)`. An explicit date always
  wins. This applies to payment dates only, never to insurer submission dates.

## Rules added after the first review

- **Debts are never hidden.** A late fee stays open until a payment covers it. A receipt
  counts only if its currency matches; one for a smaller amount is a part payment.
- **Possible same treatment goes to review:** similar vendor plus same amount and
  currency, unless both letters have invoice numbers and those differ. A matching
  invoice/receipt pair always does. This applies in either order of arrival.
- **Doubt about the addressee survives a failed attempt.** An uncertain amount also
  always goes to review.
- **Deleting a scan** requires re-hashing the exact file being deleted.
- **A missing database is not an empty one:** if the archive holds PDFs, refuse to
  write. Recovery from the PDFs is an explicit, separate action.
- **Email needs its preview:** `submit_to_insurer(ids, confirm, preview_id)`. The
  preview returns an id covering mode, recipient, text, bills and attachments; a send
  without the matching id is refused.

## Rules added after the rehearsal and second review

- **Doubt about any deciding field goes to review, whatever the overall confidence:**
  addressee, category, amount, currency, vendor, issue date, invoice number,
  letter role, fees, IBAN and the bill it belongs to.
  A number that is plainly absent is not doubt. Doubt about other fields is a warning.
- **Doubtful fields must be answered explicitly;** `{}` can't accept them. The question
  says what is wrong and shows the competing values.
- **Same vendor, amount and issue date but different invoice numbers:** ask.
- **A late fee equal to one already on the bill:** ask whether it is new or repeated.
- **Amount to pay now** includes everything a reminder demands, listed separately.
- **A pending item can be dismissed** without filing; the scan stays where it is.
- **Attachments** also lose our invisible text layer.

## Decided by David (2026-12-26)

- **No invoice number on the invoice:** file it, with a visible flag in the ingest result
  and in outstanding lists. Absent is not the same as unreadable, which goes to review.
- **Unclear whether it is medical:** always ask.
- **Reminder without its original:** file it as an unpaid debt and say the original is
  missing. If the original arrives later, ask whether they belong together.
- **Several bills in one PDF:** never file. Ask David to split it; the scan stays put.
  If it is really one bill, only David can say so (`single_bill: true`), and it is then filed.

## Undoing mistakes (agreed with David, 2026-12-26)

Nothing is overwritten or removed; mistakes are fixed by **adding** to `history`.

- **Every entry** (letter, charge, transfer, reclaim, refund, part, history) has an `id` and
  `recorded_at`.
- **`cancelled`:** names the id of an earlier entry, with date and reason. That entry stays,
  but no longer counts. A cancellation can itself be cancelled.
- **`corrected`:** id, field, old value, new value, date, reason. The first values stay as they
  were. Allowed for every field of a bill and its entries, including a letter's role and which
  bill it belongs to. The result must pass the same checks as a new entry.
- **One place derives the current state,** and everything uses it: queries, matching, totals,
  email, PDF metadata, recovery. Reading the raw fields elsewhere is a bug.
- **If the category or person changes,** the bill's whole folder moves to the matching place,
  never overwriting. `filed_path` keeps the first path; the current one is computed.
- **MCP tools** `undo_event` and `correct_record`: preview first (old and new values,
  effect on what is outstanding), then confirm with the matching `preview_id`.
- **After an email was sent,** undoing can't recall it. The preview says so and what the
  insurer was told. Cancelling a reclaim makes its bills sendable again only after
  David explicitly confirms that he wants to send it a second time.

## Found in David's test in Claude Desktop (2026-12-26), to fix before live use

- **`fetch_document` must return the pages as images.** Claude Desktop shows Claude only
  our text layer and saves the embedded PDF as a copy on disk. The text layer is the
  model's own reading, so comparing it with the record proves nothing. Return page images
  plus the record; label the text layer as Claude's own transcription; no longer embed the
  PDF, so that no stray copies of medical documents are left behind.
- **`fetch_document` must also work for scans awaiting review,** so David can see a page
  before he decides.
- **Outstanding shows the newest letter's payment deadline,** next to the invoice's due date.
- **A late fee at least as high as its bill** goes to review (V1, fifth review): it is
  probably a misread reminder. V2-V4 must not come back in the new structure.

## Payment details (gap found by David, 2026-12-26; required before live use)

- **In `pay_to`, per letter:** `payee` (account holder, if printed; may differ from the
  vendor, e.g. a billing service), `iban`, `bic`, `reference`.
- **Every outstanding item shows** payee, IBAN, BIC if any, reference, amount and
  deadline. This is what David pays from; a list without them is incomplete.
- **The IBAN's check digits are verified in code.** An unreadable, doubtful or invalid
  IBAN is a deciding field and goes to review; it is never shown as usable. No IBAN
  printed: file the letter and flag it.
- **Changed bank details are a fraud warning:** if a creditor's IBAN differs from an
  earlier bill's, or a later letter's from the invoice's, say so clearly in the ingest result
  and in outstanding, showing both.
- **All payment details can be corrected** through `correct_record`, with history.
- **They go into the hidden JSON** of the PDF they are printed on, but not into the insurer mail.
- **Fake bills need valid example IBANs;** the present ones print `DE00 0000 ...`. New
  scans and truths are added; existing ones stay as the invalid-IBAN case.

## Direct debit and amounts (approved by David, 2026-12-26; required before live use)

- **`payment_method`, per letter:** `transfer` or `direct_debit`. A bill collected by direct
  debit is never listed among bills to transfer. It has its own list, "will be debited, don't transfer", with
  amount and date, until David records that it was debited. Doubt goes to review. A
  reminder for such a bill (e.g. a returned debit) is a warning and is asked about.
- **Part payments** leave the rest open, visibly. More than is owed is refused until David
  confirms.
- **Discount (Skonto):** paying less settles a bill only if David says the rest is waived
  (`rest_waived` in its history). The bill's discount terms are shown if printed.
- **Paying only a reminder's extra charge** is a normal part payment of the bill.
- **Refunds** follow the data model: the sum received plus its share per bill. No amount
  named: ask David; never assume a full refund. More than was reclaimed for a bill is a warning.
- **Totals stay exact** (Decimal), per currency, and are derived from what counts, so undo
  and correction work on all of this too.

## Deadlines to object and the insurer's decision

- **`object_by`** on letters and papers: the last day to object. Printed deadlines are read
  from the page. Open ones are listed first, above outstanding bills, until David says that
  they are dealt with. The tool never says whether objecting is worthwhile.
- **Court payment order (Mahnbescheid), role `court_order`:** the period is two weeks from
  delivery. The delivery date is on the envelope, not the letter, so always ask David for it.
  Until he answers, warn and count from the letter's date, the earliest possible one.
- **Insurer letters:** read per bill what was accepted, refused and why, and show it to David.
  Nothing is recorded until he confirms, because it affects several bills. A refusal without
  money is a refund of 0.00 whose parts carry `refused` and `reason`.
  A claim that was paid in part and refused in part has the status `partly_refused` (David, 2026-12-27).
- **No printed deadline in an insurer's letter:** say so; never invent one.

## Gaps closed by David (2026-12-26)

1. **Control sum after part payments:** if recorded transfers explain the difference exactly, file
   the letter and say so (demands 189.50, 100.00 already paid, 89.50 open). The difference is also
   shown with outstanding bills; it is calculated, not stored. Otherwise the letter waits: ask.
2. **The original creditor writes again after a collection company or court:** ask whom to pay, and
   warn with both payees in every list until David has answered.
3. **Reminder first, invoice later, with a lower amount:** (72.80, then 67.80) ask whether the
   difference is a late fee. If so: principal 67.80 and late fee 5.00.
4. **Growing interest:** (4.12, then 6.80) suggest only the increase, 2.68, as the new charge, and ask.
5. **Invalid or unreadable IBAN:** David may answer "none". The letter is then filed without an IBAN
   and the bill shows "IBAN missing". Receipts are never asked about their IBAN.
6. **Court order:** `delivered` is stored on the letter. The deadline is two weeks after it, even
   if that is a weekend or holiday and the law allows more: always show the earlier day.
7. **Long names:** company names and titles are cut to 40 characters in file and folder names, at a
   word boundary where possible, and the whole path must fit Windows' 260 characters.

Second round, 2026-12-27:

8. **Credit note and reclaim:** reclaim what the treatment really cost, principal minus credits
   (184.50 - 20.00 = 164.50). A credit arriving after the reclaim was sent: warn with both figures.
9. **Moving a letter:** a fee stays with the bill as long as a remaining letter lists it. If that is
   unclear, ask. The same applies to the principal.
10. **Same type, sender, date and amount in a different file:** ask "Is this a second copy?".
11. **Refused or partly refunded reclaims** are not emailed again: the standard mail is no
    objection. David writes those himself; later refunds can still be recorded.
12. **Batch of old paid letters with two payees for the same money:** ask whom he paid.
13. **After a recovery,** "payments unknown" stays until David says that the bill is complete.

Third round, after the review, 2026-12-27:

14. **An older database was put back** (e.g. by OneDrive): after each save, a fingerprint of the
    database is kept in the state folder on this PC. It holds no data and is no backup. If the
    database doesn't match, every tool result says so, names archived PDFs the database doesn't know,
    and nothing is changed until David confirms which state is right. A save interrupted between
    database and fingerprint must not raise a false alarm.
15. **Court order:** the court is never shown or stored as payee. If no payee is printed, show the
    claimant and "payee not printed", and ask David.
16. **New payee without an IBAN:** never combine it with an earlier letter's IBAN; show "IBAN
    missing". If the payee is unchanged and the IBAN comes from an earlier letter, say so.
17. **Doubtful payment reference** on a letter that demands money: ask, as with an IBAN.
18. **Someone else pays part of a bill directly:** hospital 3,500.00, insurer pays it 3,000.00, David
    500.00. Recorded on the bill as `third_party_payments` {paid_by, date, amount, note}, 1 bill : n.
    It lowers what is open but is never one of David's transfers. What the insurer has already paid
    directly isn't reclaimed from it again.
19. **Insurer answers a rolled-up reclaim by the old invoice numbers:** propose the refund for the bill
    they were rolled into. Recovery reports letters that name several restored bills, so that
    combined bills aren't owed twice.
20. **A filed PDF is missing:** scanning the same file again restores it instead of being refused as a
    duplicate. A different scan of the same letter: ask whether it replaces the missing one.
21. **Unclear whether a mail was sent:** David looks in his Sent folder and tells Claude; the tool
    `resolve_unclear_mail` (preview, then OK) records it as sent or as not sent.
22. **Second transfer on the same bill:** ask whether it is entered twice only if amount, date, payee
    and payment reference are all the same. 100.00 to the practice and 100.00 to the collection
    company on one day are two transfers. An unknown payee or reference doesn't count as different.

Settled from existing rules, without a new decision: a duplicate leaves the inbox once its
checksum is confirmed; legal forms such as GmbH are left out of folder names too; a bill opened by a
later letter uses the invoice number that letter names for its folder; papers store who wrote them,
and are named `<date>_<issuer>_<title>.pdf`.

## Special cases of a bill (approved by David, 2026-12-27)

Three marks, each an entry in the bill's `history` and set by its own tool: preview first, then
David's OK with the matching `preview_id`. All can be undone. Claude gets no freer way to edit:
if a situation fits none of the tools, it says so and offers a note on the bill.

**For your records only (`records_only`: paid_by, note).** Someone else paid, e.g. the insurer
directly, or a liability insurer. Example: copy of an invoice over 850.00, addressed to the insurer.
- Filed as a normal bill with its letters. Nothing is owed: it is never listed as outstanding,
  can't be paid, reclaimed or mailed, but is found by every search, marked as such.
- "Kopie", "Duplikat" or a third party as addressee are hints only: always ask, since unpaid bills
  carry them too. The addressee printed on the letter is shown in the question.
- A later letter demanding money from David for it: ask, and warn. Never hide it behind the mark.

**Rolled into (`rolled_into`: bill, amount).** A follow-up letter combines several bills. Example:
bill 1 (100.00) and bill 2 (80.00) are rolled into bill 3, which demands 190.00 with a late fee.
- Bill 3 gets one charge of the type `rolled_in` per earlier bill (`from_bill`, the amount still
  open there: 100.00 and 80.00) plus its own fees (10.00). The control sum applies. If it doesn't
  match, ask David; he may have to write to the creditor first.
- **Payment and letter crossed (David, 2026-12-27).** 40.00 was paid on bill 1 on or after the letter's date, and the
  letter still demands 190.00. If the gap is exactly what was paid since then, the preview says so and rolls in 60.00 and
  80.00: 150.00 to pay. If exactly that was paid before the letter's date, the creditor may have overlooked it: David asks.
- Bills 1 and 2 are "rolled into bill 3", never "paid": nothing is open there, and their transfers
  stay. A transfer for the combined sum is recorded on bill 3 only.
- Reclaim: only bill 3 is sent. Its amount is the principals (minus credits) of all rolled bills not
  reclaimed before, without fees: 180.00. Attached are bill 3's letter and the invoices and
  corrections of those bills. A bill that was already reclaimed is left out and named in the preview.
- The preview shows transfers and reclaims already on bills 1 and 2. With 40.00 paid on bill 1, 60.00
  is rolled in, while 100.00 can be reclaimed.
- Same person, currency and category only; otherwise explain and ask. Bill 3 may itself be rolled on
  later, but never in a circle. A new letter about bill 1 alone: ask, and name bill 3.
- A scan that names several invoice numbers or known bills waits for David. Undoing it after a
  transfer or reclaim on bill 3 warns with the amounts.

**On hold (`on_hold`: note, until?).** For example "wrote to the practice on 12 January".
- Still open and in the totals, but listed separately as "don't pay yet", with the note, its date
  and the newest deadline. Deadlines to object stay at the top. It ends when David says so; if
  `until` has passed, he is reminded. Paying it asks first.

Tools: `mark_records_only`, `roll_into`, `put_on_hold`, `release_hold`.

## When something goes wrong while building or testing (David's rule, 2026-12-26)

| What happened | What to do |
|---|---|
| The code doesn't do what this plan says | Fix it and test again, until it does. Don't interrupt David |
| The code does what the plan says, and the result is wrong, unsafe or impractical | Ask David |
| A test finds a situation that the plan doesn't cover, or covers in a way that doesn't solve it | Ask David: the plan may need revising, or he has to decide |
| Unclear which of these it is | Ask David |

- Never close a gap silently, by a workaround, a reinterpreted rule or an adapted test. An
  obvious technical detail with no effect on what David sees, pays, sends or stores is no gap.
- Ask with a concrete example with amounts, what goes wrong, and a recommendation. Carry on with
  whatever doesn't depend on the answer, and collect questions instead of asking one by one.
- His answer goes into this plan and gets a test.

## Requirements freeze (agreed with David, 2026-12-27)

Once the round with "Special cases of a bill" is built, the requirements are frozen. Still changed
at once: anything that could lose money or data, hide a debt or send something wrong. Everything
else goes on the list below and is decided after a few weeks of real use.

**For later:** splitting costs with Jakob; full-text search; use on the phone; bills paid in
instalments with several due dates (until then: a note); transfers scheduled for a future date;
yearly totals of medical costs for the tax return.

## Acceptance testing

Surnames, email addresses, contract numbers and passwords stand only in `.env`; first names may
be used anywhere (David, 2026-12-27). The model is told the family's names
from `<ADDRESSEE>_FULL_NAME`, so a letter to another David is a question. Made-up letters use the surname Mustermann. `tests/test_private.py` checks it.

How christel is tested: `TESTING.md`. Setting up the Claude app: `CLAUDE_APP_SETUP.md`.

The definition of "it works" is `docs/acceptance_test.md`: the end-to-end run in Claude
Desktop, scenarios with a known truth, 14 tests that David does himself, conditional batches and stage tests.
