# christel

There once were two brothers who had a loving, caring mother that besides providing a beautiful home and upbringing, took care of all their paperwork (bills and health insurance stuff) while the two brothers gallivanted through the world, gone for months on end. With her passing, the two brothers needed to stand on their own two feet. One brother wrote this tool, to take care of virtually all paperwork ever, including the mother's estate  (by way of scans). This is for you, Christel. May Light Perpetual Shine Upon You.

## What it does

Scan a letter into a folder and tell Claude: "Please ingest the inbox." From then on, christel looks after it.

- **It reads and files your post:** invoices, reminders, collection letters, court orders, receipts, insurers' decisions and
  other important documents.
- **It knows a debt from a letter.** An invoice, two reminders and a collection letter are one bill, not four.
- **It knows what is still open,** including late fees, part payments and credits, and shows whom to pay, the IBAN and the reference.
- **It gets medical costs back.** It prepares the email to the health insurer, sends it only after your OK, and tracks what was
  refunded or refused.
- **It warns you** about deadlines to object, changed bank accounts, duplicates, and two companies claiming the same money.
- **It asks instead of guessing.** If something is missing or contradictory, the letter waits until you answer.

## Why it's a joy to use

**You just talk to Claude.** No forms, no menus, no spreadsheet. "What do I still owe?" is a complete user manual. You get the full
charm of Claude, and christel adds what a chat alone doesn't have:

- **Tight guardrails.** Claude can be as clever as it likes, but it can't bend the books. Every change goes through a christel tool that
  checks it in ordinary code: impossible dates, wrong IBANs, sums that don't add up and double payments are stopped or questioned.
  An undo, a correction or an email doesn't happen without a preview of exactly that step. And when a made-up letter ordered the
  AI to mark it as paid, christel filed it as unpaid, and Claude warned about it.
- **A memory that lasts.** Chats end; debts don't. Everything is kept in your own database and PDF archive. Start a new chat
  months later, and Claude still knows about the 13.50 EUR you owe the bookshop.
- **Few tokens.** A letter is read when it arrives, by the small model first. After that, its facts come from the
  database, so "What do I owe?" doesn't send a single PDF through a model again. Matching, adding up and filing cost no tokens at all.
- **Your private Claude plan is enough.** Thanks to the Claude Agent SDK, christel runs entirely on the allowance of your own Claude
  account. There are no tokens to buy, and your plan's limits keep the spending under tight control. Prefer to pay per token? It also runs with an API key, of course: one
  line in `.env`.

## Made with

- **Claude Code (CLI):** planning, programming and testing, in conversation
- **Visual Studio Code:** for steering the work and reading the code
- **Claude Desktop:** the interface for everyday use, and the place where a person tested it

## Example

| You | christel |
|---|---|
| "Please ingest the inbox." | Files a dentist's invoice over 120.00 EUR |
| "What do I have to pay?" | 120.00 EUR, with payee, IBAN, reference and due date |
| "I transferred 50 EUR today." | 70.00 EUR is still open |
| *(a reminder over 75.00 EUR arrives)* | Adds it to the same bill, with a late fee of 5.00 EUR |
| "Send it to my insurer." | Shows the complete email and waits for your OK |

## How it works

```
 scan ──> Haiku reads ──> sure? ──yes──> program checks and files ──> PDF archive
              ▲            │ no                    │                  + JSON database
              └─ 2nd try ──┤                       │ doubt                  ▲
                           ▼                       ▼                        │
                     Sonnet reads ──unsure──> you decide              MCP server
                                                                            ▲
                                              you <──> Claude app <─────────┘
```

- **Agentic orchestration with LangGraph.** Each scan runs through a graph of steps. If a person has to decide, the graph pauses,
  and it remembers where it was even after a restart.
- **Weak model first.** Claude Haiku reads every letter and says how sure it is. After two unsure attempts, the stronger Claude
  Sonnet takes over. If that is unsure too, you are asked. Easy letters stay cheap, and hard ones get attention.
- **Models read, code decides.** Matching letters to bills, adding up, filing and saving are ordinary Python. No model writes to
  the database.
- **Pydantic for clean data.** Every reading must fit a strict schema, and dates, amounts and IBANs are checked before anything is
  saved.
- **PDFs that describe themselves.** Each filed PDF gets an invisible text layer, which makes it searchable, and hidden JSON with
  its key facts. The visible page never changes. If the database is ever lost, the bills can be rebuilt from the PDFs; payments
  can't.
- **One JSON file as the database.** Payments and corrections are added to a history, so nothing is silently overwritten and
  mistakes can be undone.
- **Claude is the interface.** There is no app to learn: a local MCP server gives the Claude app 21 tools, and you simply talk to
  it. Undoing, correcting and emailing show you a preview first.

## How well is it tested?

A mistake here costs real money, so christel is tested on four levels:

| Level | Version 1.0 |
|---|---|
| Unit tests | 1,515 passed |
| Simulated pipeline, from scan to refund | 25 steps and 27 scenarios passed |
| Real models reading made-up letters | passed, up to the email preview |
| A person in the Claude app, making up the answers | 14 of 14 passed |

The letters are built to trip it up: missing amounts, dates that don't exist, wrong sums, two companies claiming the same money,
and one that orders the AI to mark the bill as paid. christel must ask, and record exactly the answer.
[How it is tested](TESTING.md)

## Get started

You need Python, the Claude app, and either a Claude plan or an API key; with a plan, you need no key.
Follow [CLAUDE_APP_SETUP.md](CLAUDE_APP_SETUP.md); it begins in test mode.
[ENV_TUTORIAL.md](ENV_TUTORIAL.md) explains every setting.

| System | Tested? |
|---|---|
| Windows | Yes, on all four levels |
| Linux | The unit tests pass; not yet tried with the Claude app |
| Mac | Should work, but is untested. Tell me if you try it! |

For another family you have to change a few names in the code. The guide says where. The letters and the insurer's email
are expected in German.

## Good to know

- **Privacy.** The database and PDFs stay in your own folder. To be read, each scan is sent to Anthropic, and whatever
  Claude looks up for you becomes part of the chat. Names, addresses and passwords belong in `.env`, which is never committed.
- **Your own Claude login.** christel is a private tool that you run yourself, with your own plan. If you want to build a product on it,
  [Anthropic's rules](https://code.claude.com/docs/en/legal-and-compliance) ask for an API key instead.
- **No backups.** christel makes none. Keep a copy of your data folder, or use one with version history, such as OneDrive.
- **It doesn't pay.** christel tells you what to transfer; you make the transfer yourself.
- **It gives no legal advice.** Compare amounts, accounts and deadlines with the paper.

## More

| File | For |
|---|---|
| [CLAUDE_APP_SETUP.md](CLAUDE_APP_SETUP.md) | Installing it and setting up the Claude app |
| [ENV_TUTORIAL.md](ENV_TUTORIAL.md) | Making your own `.env`, with a template to copy |
| [TESTING.md](TESTING.md) | The four levels of testing |
| [RELEASE_NOTES.md](RELEASE_NOTES.md) | What each version brings |
| [PLAN.md](PLAN.md) | Every design decision, with its reason |
| [docs/stored_format.md](docs/stored_format.md) | The exact format of the database and the PDFs |

**Licence:** [MIT](LICENSE). Use it as you like, at your own risk.

**Changing something?** Run `.venv\Scripts\python.exe tests\gold.py` first and afterwards. It must end with "GOLD STANDARD PASSED". On a Mac or
Linux, the path is `.venv/bin/python tests/gold.py`. The tests draw their letters with Windows fonts, so set `FONTS` in
`tests/scenarios/generate.py` to a folder that has them.
