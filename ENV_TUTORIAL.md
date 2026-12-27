# Making your own `.env`

`.env` is a plain text file that holds everything personal: names, addresses, contract numbers and passwords. christel reads it
when it starts. Git ignores it, so it is never uploaded.

## 1. Create the file

Create a file named exactly `.env` in the top folder of this repository, next to `README.md`. Copy this into it:

```dotenv
# Basics
CHRISTEL_MODE=
CHRISTEL_ONEDRIVE_ROOT=

# Who you are
DAVID_FULL_NAME=
CHRISTEL_FULL_NAME=
JAKOB_FULL_NAME=

# Email to the health insurer
CHRISTEL_TEST_EMAIL=
INSURER_EMAIL_DAVID=
INSURER_EMAIL_CHRISTEL=
INSURER_EMAIL_JAKOB=
INSURER_CONTRACT_NUMBER_DAVID=
INSURER_CONTRACT_NUMBER_CHRISTEL=
INSURER_CONTRACT_NUMBER_JAKOB=
EMAIL_SIGNATURE_NAME=

# Your mail account
CHRISTEL_SMTP_HOST=
CHRISTEL_SMTP_PORT=
CHRISTEL_SMTP_USER=
CHRISTEL_SMTP_PASSWORD=

# Claude: your plan OR an API key, never both. All empty = the plan that Claude Code is logged in with
CLAUDE_CODE_OAUTH_TOKEN=
CHRISTEL_ANTHROPIC_API_KEY=
CHRISTEL_WEAK_MODEL=
CHRISTEL_STRONG_MODEL=
CHRISTEL_STATE_DIR=
```

On Windows, choose "All files" when saving in Notepad, or the file is named `.env.txt`. Mac and Linux hide files that begin with a
dot; in a terminal, `nano .env` opens it.

## 2. Fill in what you need

You don't have to fill in everything. An empty line counts as "not set".

| You want to | Fill in |
|---|---|
| Try it in test mode | `CHRISTEL_ONEDRIVE_ROOT` and your full name |
| Try the email to the insurer, sent only to yourself | also `CHRISTEL_TEST_EMAIL` and the four `CHRISTEL_SMTP_...` lines |
| Use it for real | also your insurer's address, your contract number and the signature, then `CHRISTEL_MODE=live` |

**How to write a value:** directly after the `=`, without quotation marks, one per line:

```dotenv
CHRISTEL_ONEDRIVE_ROOT=C:\Users\erika\OneDrive\Documents\christel
DAVID_FULL_NAME=Erika Maria Mustermann
```

On a Mac or Linux, a folder looks like this: `/Users/erika/Documents/christel`. Write it in full, without `~`.

Only if a value contains a `#`, put it in single quotation marks: `'pass #word'`.

## 3. What each variable means

### Basics

| Variable | Meaning | If empty |
|---|---|---|
| `CHRISTEL_MODE` | `test` or `live`. Test mode has its own inbox, archive and database, and mails only you | `test` |
| `CHRISTEL_ONEDRIVE_ROOT` | Full path of the folder for your scans and the database. Any folder works, not only OneDrive. Don't use this repository | christel doesn't work |

### Who you are

christel knows three people, called `DAVID`, `CHRISTEL` and `JAKOB`. **Alone? Use the `DAVID` lines for yourself** and leave the
others empty. [CLAUDE_APP_SETUP.md](CLAUDE_APP_SETUP.md) says where to change the names in the code. If you rename a person
there, rename the variables too: `ERIKA_FULL_NAME`, `INSURER_EMAIL_ERIKA`, `INSURER_CONTRACT_NUMBER_ERIKA`.

| Variable | Meaning | If empty |
|---|---|---|
| `..._FULL_NAME` | All first names, then the surname **as the last word**. Claude uses it to tell whose letter it is, and it stands in the email to the insurer | Letters to strangers are harder to notice; no email in live mode |

**Careful with `CHRISTEL`:** emails for this person say, in German, that they are for the estate of the sender's late mother. Leave
`INSURER_EMAIL_CHRISTEL` empty unless that is true for you.

### Email to the health insurer

christel never sends without showing you the complete email first.

| Variable | Meaning | If empty |
|---|---|---|
| `CHRISTEL_TEST_EMAIL` | **Your own** address. In test mode every email goes here. It must not be an insurer's address | No email in test mode |
| `INSURER_EMAIL_...` | The address where this person's insurer accepts bills. Used only in live mode | No email for this person in live mode |
| `INSURER_CONTRACT_NUMBER_...` | This person's contract number (Vertragsnummer), quoted in the email | A visible gap in test mode; no email in live mode |
| `EMAIL_SIGNATURE_NAME` | The name under the email | A visible gap in test mode; no email in live mode |

### Your mail account

christel sends through your own account. For Gmail:

| Variable | Meaning | For Gmail |
|---|---|---|
| `CHRISTEL_SMTP_HOST` | Your provider's server for outgoing mail | `smtp.gmail.com` |
| `CHRISTEL_SMTP_PORT` | Its port, with STARTTLS. Empty means 587 | `587` |
| `CHRISTEL_SMTP_USER` | Your address; it is also the sender | your Gmail address |
| `CHRISTEL_SMTP_PASSWORD` | The password for sending mail | an **app password**, not your normal one |

A Gmail app password needs 2-step verification. Create one at <https://myaccount.google.com/apppasswords>. For another provider,
search its help pages for "SMTP".

### Claude

christel needs **one** way to reach Claude: your private Claude plan **or** an API key. **With a plan, you don't need an API key.**

| You have | Fill in | You pay |
|---|---|---|
| A Claude plan, and Claude Code is logged in on this computer | nothing | nothing extra; it counts towards your plan's limits |
| A Claude plan, but no login on this computer | only `CLAUDE_CODE_OAUTH_TOKEN` | nothing extra; it counts towards your plan's limits |
| No plan for this, but an API key | only `CHRISTEL_ANTHROPIC_API_KEY` | per token |

Fill in one of the two at most. If both are there, the API key is used, and you pay per token. These settings are only for
christel's reading of the letters; the Claude app has its own login.

| Variable | Meaning | If empty |
|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | **The key to your private Claude plan,** made with `claude setup-token` and valid for one year. With it, no API key is needed | The Claude Code login on this computer is used |
| `CHRISTEL_ANTHROPIC_API_KEY` | An API key from the [Claude Console](https://platform.claude.com). Only if you don't want to use a plan: **you pay per token**. A key set anywhere else on the computer is ignored | Your Claude plan is used |
| `CHRISTEL_WEAK_MODEL` | The model that reads each letter first | `claude-haiku-5-5` |
| `CHRISTEL_STRONG_MODEL` | The model that is asked if the first one is unsure | `claude-sonnet-5-6` |
| `CHRISTEL_STATE_DIR` | Folder for christel's working files. It must not be inside your data folder | `.christel` in your user folder |

## 4. Check it

1. End the Claude app completely (Windows: **Task Manager**; Mac: **Cmd+Q**) and start it again. christel reads `.env` only when it starts.
2. Ask Claude: "Which mode are you in?" It must answer "test".
3. Stay in test mode until you trust it.

**Never** send `.env` to anyone, post it in a bug report or upload it. If a password in it does get out, revoke it at once.
