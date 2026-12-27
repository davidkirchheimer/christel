# Release notes

## 1.0 "good_morning_sir"

The first complete version: from a scan in the inbox to the insurer's refund, by talking to Claude.

**What it can do**

- Read German letters and file them, one folder per debt
- Match reminders, collection letters, court orders and receipts to the right bill
- Record transfers, part payments, late fees, credits, reclaims, refunds and refusals
- Send medical bills to the insurer by email, after a preview and your OK
- Handle special cases: several bills combined into one, bills somebody else paid, bills on hold
- Undo and correct every entry, with the history kept
- Run on a private Claude plan, or on a paid API key
- Restore bills from the PDFs if the database is lost

**How it was tested**

| Level | Result |
|---|---|
| Unit tests | 1,515 passed |
| Simulated pipeline | 25 steps, 27 scenarios, a batch run and the 14 human tests passed |
| Real models | 13 of the 14 human tests passed; test 13 stops at the email preview by design |
| A person in the Claude app | 14 of 14 passed, with one real email to the test address |

In the human test 8 the model overlooked a printed payee. The program was corrected, and the person had the entry corrected
instead of repeating the test. All of this used made-up letters in test mode.

**Known limits**

- Not yet used with real bills. Compare the first ones with the paper.
- Fully tested only on Windows, with Python 3.14. On Linux (Ubuntu 24.04, Python 3.12) the unit tests pass, but it wasn't tried
  with the Claude app. A Mac is untested.
- Away from Windows, the tests need a folder with Windows fonts to draw their letters. christel itself doesn't.
- German letters only. The three family members are fixed in the code.
- The API key was tested only as far as Claude refusing a wrong one, not with a paid key.
- No backups. Payments can't be restored from the PDFs.
- It doesn't notice when two unrelated companies use the same IBAN.
- The insurer's email for an estate was tested only in the simulation, not in the Claude app.

**Going back to this version**

`git checkout v1.0` brings back the program, prompts, instructions and tests of this release. It doesn't change your data. Copy
the data folder before a newer version first touches it. `tests/GOLD.json` holds the checksums of everything that was locked.

**Ideas for later:** saving certain emails, a dashboard for the phone, a warning about shared IBANs.
