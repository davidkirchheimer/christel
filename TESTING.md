# How christel is tested

christel handles real debts, so a mistake costs money. It is tested on four levels, each closer to real use than the one before.

| Level | Question | Models | People | Time |
|---|---|---|---|---|
| 0. Unit tests | Does each part of the code do what it should? | none | none | together |
| 1. Simulated pipeline | Known letters in: does exactly the right record come out? | scripted | simulated | about 4 minutes |
| 2. Real models | Do the real models read the letters correctly, and doubt where they should? | real | simulated | about 5 minutes |
| 3. Human | Does Claude ask the person, and record exactly the answer? | real | real | three sittings |

All letters are made up and drawn by `tests/scenarios`. For each one, what is printed and what must be on file in the end is
written down beforehand. After every step an independent checker (`tests/acceptance/checker.py`), which never uses
christel's own code, compares the database, the PDFs and the folders with that.

## Levels 0 and 1: the gold standard

```powershell
.venv\Scripts\python.exe tests\gold.py
```

Free and offline; it sends nothing. **Every change must pass it.**

- Level 0: all unit tests, including 150 random sequences of actions.
- Level 1: one bill from scan to refund in 25 steps, 27 scenarios, a batch run, and the 14 human tests with a simulated person.

A release is locked with `--lock VERSION`, which writes `tests/GOLD.json`: a checksum of every test, made-up letter,
instruction, sub-agent, prompt, tool description and model name. New tests are welcome. A locked one that was changed or
removed is reported, because a new version must not pass by lowering the bar.

## Level 2: real models

```powershell
.venv\Scripts\python.exe tests\acceptance\sitting.py play C:\some\empty\folder --real
```

Uses your Claude allowance: about 45 readings for all 25 letters. It never sends mail, so it stops at the preview in test 13; start
test 14 by its number, in another folder. Repeat this level whenever a prompt, a model or a question to the user changes. It has found
errors that no simulation could, such as a model that took a letter to the user for a letter to somebody else.

## Level 3: human

14 tests in the Claude app, in test mode. Each letter leaves something out or contradicts itself. Claude must ask, and the person
**makes up** the answer, so that it can't have been guessed. A test passes if Claude asked before recording anything, pressed no
guess of its own, and recorded exactly that answer and nothing else.

`sitting.py place`, `look` and `check` put the letters into the test inbox and compare the result. Test 13 sends one real mail to
your own test address. Repeat the affected tests when the Project instructions, a prompt or a model changes.

Set up the app first: [CLAUDE_APP_SETUP.md](CLAUDE_APP_SETUP.md). Every test and scenario in detail:
[docs/acceptance_test.md](docs/acceptance_test.md).

## What these tests can't show

Made-up letters are cleaner than real scans. Left-out information shows whether Claude notices a gap, not how often it misreads a
crumpled page. Compare your first real bills with the paper.
