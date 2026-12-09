---
name: add-job-source
description: Use when adding or changing a job source adapter (hh.ru, Gmail/LinkedIn alerts, Telegram channels, Habr Career, ATS boards) in src/job_triage/sources/.
---

# Add a job source

A source adapter turns an external feed into normalized `Job` records (`Job` schema: `src/job_triage/models.py`). It never applies to jobs and never sends anything.

## Sources

| Source | How we read it | Notes |
| --- | --- | --- |
| hh.ru | Saved-search alert emails in Gmail (Gmail API, `gmail.readonly`), parsed without an LLM | The vacancy API is closed to applicants. Never request hh.ru pages by script. The applicant API (applying, resumes) has been closed since December 2024: never try to apply via API ([Apify](https://apify.com/mcpbay/hh-mcp), [Habr](https://habr.com/en/articles/948698/comments)). Remote filtering happens in the saved searches behind the alerts |
| LinkedIn | Job alert emails in Gmail, Gmail API (`gmail.readonly`) | Extract job links and titles from the email; fetch the job text from the company's own careers page when linked. No script requests to linkedin.com job pages |
| Telegram channels | Telethon, a separate reader account (not the user's main one), read-only; channel list in `config/telegram_channels.yaml` | Unstructured posts → the `extract` node produces a `Job`. The `.session` file is a secret |
| Habr Career | Official API or RSS first; pages only if allowed | Applying stays semi-automatic, like hh; planned |
| Company ATS boards | Public job board APIs of Greenhouse, Lever, Ashby, per company slug | Company list in config, maintained by hand; optional, planned |

Open questions per source: `docs/design.md#open-questions`.

## Interface

`sources/telegram.py` is the only source: a raw feed read into `source_items` and turned into jobs by the `extract` node (`ingest_telegram()` and `extract_new_items()` in `src/job_triage/worker.py`). `SourceError` is in `src/job_triage/sources/base.py`. A structured source (one that yields job fields, e.g. alert emails) gets its interface with the first such source, following these rules:

- `fetch` handles pagination, rate limits (backoff on 429) and retries with httpx; it yields raw payloads and raises `SourceError` when the source cannot be read.
- `normalize` fills `Job`: `id = sha256(source + external_id)`, `company_norm()`, `dedupe_key`, `language` (ru/en detection), `published_at`. `apply_channel` and `apply_target` come **from structured fields only**, except for Telegram, where the `extract` node's output is validated.
- `description` is stored as is: untrusted text.

## Before writing code

1. Read the source's row above: what it may and may not do.
2. Look up the source's **current** official docs (API reference, rate limits, required headers, terms). Do not rely on memory; record the doc URL in the module docstring.
3. Confirm the access is allowed (CLAUDE.md rule 5). Stop and ask if the only way in is scraping or bypassing anti-bot measures.

## Checklist

- [ ] Module `src/job_triage/sources/<name>.py` with docstring: what it reads, doc URL, limits.
- [ ] Settings for credentials and queries in `settings.py` / `.env.example` (no secrets in code).
- [ ] Recorded fixtures in `tests/fixtures/<name>/` (scrub personal data); tests for `normalize` on each fixture, including a broken one.
- [ ] Dedupe test: the same job seen twice → one row; same company under a different legal form → same `company_norm`.
- [ ] Registered in the worker: a failure in one source is logged and alerted and does not stop the others.
- [ ] Alert if the source returns 0 jobs for 24 hours (likely broken).
- [ ] Update the sources table above and `docs/design.md#open-questions` if anything differs.
