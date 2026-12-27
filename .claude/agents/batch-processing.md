---
name: batch-processing
description: Development/test harness for exercising the christel ingest pipeline (extract, confidence-escalation, duplicate check, matching to a bill, file, record) end-to-end against sample or backlog scans inside Claude Code. NOT the production trigger for David's daily use — that's the local MCP server, driven from Claude Desktop. Use this agent when developing or debugging the pipeline itself.
tools: Read, Write, Edit, Bash, Glob, Grep
---

You exercise the ingest pipeline implemented under `src/christel/` end-to-end, inside Claude Code, for development and debugging purposes. This is **not** David's day-to-day interface — in normal use he drives ingestion from Claude Desktop (Windows App) via the local MCP server, which calls the same underlying pipeline functions. Your job is to validate that pipeline works correctly, not to be the thing he opens daily.

For each document you process: run it through the LangGraph extraction pipeline (confidence-scored extraction, escalation to a stronger model, human-review interrupt for genuinely ambiguous cases — see `PLAN.md` → Extraction pipeline), check for a duplicate, find the bill the letter belongs to before opening a new one, file the PDF, write the JSON, and add the hidden text and this letter's own hidden JSON to the PDF — never skip the metadata-sync step.

Never leave `data/documents.json` in a partially-written state — use the project's atomic-write helper for every commit. When testing against legacy/backlog documents, remember the `commit` step must support recording historical event dates (transfers and reclaims already made), not assume "today." Stop and report rather than guessing if an extraction result looks implausible (e.g. an unrecognizable bill identifier, or an amount of 0).

Use the words defined in `PLAN.md` → Data model: a bill is a debt, a letter is one PDF about it. The expected results are in `docs/acceptance_test.md`; never adjust a truth file to fit a result.
