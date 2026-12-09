# Job Triage — System Design

Overview of the whole system: read it for context, not before every task. Detailed reference lives with the action that needs it (see the sources-of-truth table in `CLAUDE.md`).

## Goals and non-goals

Every day the system finds remote jobs that match the user's preferences and can be done from their country (`profile/preferences.yaml`), prepares a cover letter in the user's style for the ones they pick (the CV goes out as is; tailoring it per job is deferred), and carries the application to submission. Submission is automatic where it is safe and one click away where it is not, within the budget in `CLAUDE.md` rule 6.

**Goals**

- Collect jobs from Telegram channels; later also hh.ru and LinkedIn (via job alert emails in Gmail), Habr Career and company ATS boards. Telegram is the only source wired in today.
- Drop poor fits cheaply: keywords first, then a binary LLM gate.
- Write letters only from confirmed facts, with no overstatement. CV tailoring is deferred: the user applies with their own CV unchanged.
- Send everything that needs a human decision to Telegram, with buttons.
- Submit by email and through simple ATS forms; for hh, LinkedIn, Habr Career and Telegram DMs, prepare a package for manual submission.
- Capture the user's edits as data for evaluation and improvement.

**Non-goals**

- Numeric scoring and ranking of jobs.
- Anything forbidden by `CLAUDE.md` rule 5 (auto-clicking on job platforms, Telegram DMs from the user's account, captcha bypass).
- Salary negotiation and recruiter correspondence after applying.

## Key decisions

Core principle: a deterministic pipeline with LLM nodes, not an autonomous agent. The model never performs write actions itself.

| # | Decision | Why |
| --- | --- | --- |
| 1 | Workflow graph (LangGraph), not a free-form agent with tools | Errors compound across steps; fewer LLM-decided steps means higher reliability. LangGraph itself was picked to learn it. |
| 2 | Keyword filter + binary gate instead of scoring | Cheap filters before expensive models; the gate catches what keywords miss (eligibility by location, industry) |
| 3 | Fact bank with an id per fact; code checks the references | Fight hallucinations with a groundedness check |
| 4 | Plan CV changes first, then generate (applies once CV tailoring is built) | Separate planning from execution; reflection with an iteration cap |
| 5 | Job text is untrusted input; LLM nodes have no write tools | Defense against indirect prompt injection |
| 6 | Deterministic code submits, after a risk gate | Write actions are the main risk of agentic systems |
| 7 | All model calls go through a gateway (LiteLLM) with a budget cap | Model gateway and router in the architecture |
| 8 | Evals and edit capture from day one | Evaluation-driven development, user feedback |
| 9 | Letter style from few-shot examples of the user's real letters | Examples work better than style descriptions |
| 10 | Synchronous core pipeline; async only in the bot and Telethon | Easier to debug; async only where libraries require it |
| 11 | Reference material lives with the action that uses it (skills, code), not in one big doc | Agents load only what the current task needs; less context, better focus |

## Flow and state graph

Ingestion runs outside the graph: every `WORKER_INTERVAL_HOURS` the worker polls the sources, normalizes and deduplicates records. Each new job then starts its own LangGraph run with `thread_id = job_id`.

```mermaid
stateDiagram-v2
    [*] --> NEW
    NEW --> FILTERED_OUT: keywords - no match
    NEW --> GATE: keywords pass
    GATE --> REJECTED: reject / industry excluded
    GATE --> ASK_GATE: unclear
    ASK_GATE --> SHORTLISTED: user says apply
    ASK_GATE --> REJECTED: user says skip
    GATE --> SHORTLISTED: apply
    SHORTLISTED --> TO_DRAFT: user presses Apply
    REJECTED --> TO_DRAFT: user presses Apply
    TO_DRAFT --> DRAFTED: letter generated
    TO_DRAFT --> DRAFT_FAILED: unexpected error (alert)
    DRAFT_FAILED --> TO_DRAFT: user presses Apply again
    NEEDS_REVIEW --> TO_DRAFT: regenerate (max 2)
    DRAFTED --> NEEDS_REVIEW: the user reads every letter
    DRAFTED --> APPROVED: risk gate - auto (planned)
    NEEDS_REVIEW --> APPROVED: approve (planned)
    NEEDS_REVIEW --> SKIPPED: decline
    SKIPPED --> TO_DRAFT: user presses Apply again
    NEEDS_REVIEW --> SUBMITTED: "sent it myself" (manual channels)
    APPROVED --> SUBMITTED: deterministic submit code (planned)
    SUBMITTED --> [*]
```

Drafting starts only when the user presses Apply on a digest card, whatever the gate decided: a gate `apply` alone drafts nothing. Drafting runs as a second graph per job (`thread_id = "prepare:<job_id>"`), because Apply may come after the first run has ended. Between the keyword filter and the gate, a job whose post links a page with the full description gets that page's text (`fetch/page.py`, limits and denied hosts in `config/page_fetch.yaml`).

The current state of each job is stored in `jobs.state`; an `applications` row is created from `DRAFTED` on (and for imported manual applications). The system submits an application only from `APPROVED`. A gate answer of `unclear` asks a question in Telegram and waits; "Not sure" records a label and keeps waiting. A job with `injection_suspected` is flagged on its card and routed to review. A letter goes from the letter node's code checks straight to the user's review. During calibration, the risk gate sends everything to review.

Sources and their adapters: the `add-job-source` skill. LLM nodes: the `add-llm-node` skill. Data model: `src/job_triage/models.py` and `src/job_triage/db/tables.py`.

## Application channels

Planned: only email and simple ATS forms are submitted fully automatically. Everything else is semi-automatic: the system prepares a package, the user clicks the button.

| Channel | Mode | What the system does |
| --- | --- | --- |
| Email (Gmail API) | Auto after calibration | Letter + PDF CV; first applications go through review |
| Simple ATS form | Auto (Playwright) after calibration | Name, contacts, CV, letter; any custom question → review |
| hh.ru / Habr Career button | Semi-automatic | Package: link, letter, PDF; "Sent" button in the bot |
| LinkedIn Easy Apply | Semi-automatic | Same |
| Telegram, "DM me" | Semi-automatic | Ready-to-copy message text |
| Questionnaire, bad parsing, unknown channel | Human review | Card describing the problem |

## Human-in-the-loop in Telegram

The bot (aiogram) is the only interface. A job's graph stops at `interrupt()`; the bot's answer resumes it via `Command(resume=...)` using the run's `thread_id` (`job_id` for the gate question, `prepare:<job_id>` for the review). The wait can last as long as needed: state lives in Postgres.

The worker never talks to Telegram for cards: it only writes to the DB. The bot polls for jobs whose card has not been sent (`jobs.card_sent_at IS NULL`), sends them and marks them sent. Graph code is synchronous; the bot calls it through `asyncio.to_thread`.

| Card type | When | Buttons |
| --- | --- | --- |
| Digest | every job that passed the keyword filter, with the gate's decision | Apply / Skip / Not sure |
| Gate: unsure | `decision = unclear` (the digest card of a paused job) | Apply / Skip resume the graph; Not sure keeps it paused |
| Application review | Always during calibration; later per risk gate rules. Today it is also the package for manual submission | Sent / Edit letter / Regenerate / Decline; Send will replace Sent on automatic channels |
| Package for manual submission | hh, Habr, LinkedIn, Telegram DM | Sent / Skip |
| Input needed | Questionnaire, custom question, bad parsing | Reply with text / I'll do it myself / Skip |
| Alert | Budget exceeded, source broken, submission error | — |

A review card shows the title, company, link, how to apply, any failed code checks and the letter text. The CV is not attached: the user applies with their own copy.

- **Edits.** With "Edit letter", the user replies with the corrected text. Draft and final are saved to `applications` (`letter_draft`, `letter_final`) for diffs and evals.
- **Employer feedback.** A "Got a reply" button in the application history, for the response rate metric.
- **Risk gate after calibration** submits automatically only if all conditions hold: the channel is email or a simple ATS form; the letter passed its code checks; no custom questions; the language and job are typical; the user has enabled auto-submit for this channel in `profile/preferences.yaml`.

## Security

Main risks: a job posting steers the model via prompt injection, the system sends something unintended on the user's behalf, Gmail and Telegram access tokens leak. The rules are `CLAUDE.md` 1–8; the prompt pattern is in the `add-llm-node` skill. Mechanisms that implement them:

- **Injection:** the gate sets `injection_suspected`; such jobs are flagged and go to review. The submission address and URL come from parsed source fields (`Job.apply_target`), never from model output.
- **Write actions:** idempotency via the unique `applications.job_id`, on which submission is recorded. Daily cap from `profile/preferences.yaml#submission`, plus a pause between submissions. Output guardrail: no contacts other than those in `profile/facts.yaml#contacts`.
- **Secrets:** `.env` on the server, outside the repo, loaded with `pydantic-settings`. Gmail OAuth scopes: `gmail.readonly` for reading alerts, `gmail.send` once submission is built. The Telethon session file grants full access to the account, so it belongs to a separate reader account, not the user's main one: permissions 600, never in plain-text backups. SSH by key only; the firewall opens SSH only.

## Cost and budget

Estimated monthly cost: `README.md#cost`. Real costs per node are in `llm_calls`.

- A cheap model everywhere except text generation.
- Prompt caching: the fact bank and instructions are a fixed prompt prefix.
- Batch API is a later optimization: synchronous calls fit the budget, while batching complicates the graph (waits of up to 24 hours).
- `BudgetGuard` in the gateway: a daily and a monthly LLM cap (values in `.env.example`). When either is exceeded, the pipeline queues jobs and sends an alert to Telegram.

## Observability

Every LLM call is logged to `llm_calls`; every decision the user makes becomes a dataset row. Logs: structured (structlog), keyed by `job_id`. Telegram alerts: a source returned 0 jobs in a day, a submission error, the budget. Evals: the `run-evals` skill.

## Stack, repository, deployment

Python 3.12+, uv, one repository. Postgres runs in Docker Compose; the worker and the bot are two processes next to it (`uv run`, or services on a VPS).

| Layer | Choice |
| --- | --- |
| Environment | uv, ruff, mypy, pytest |
| Config | pydantic-settings, YAML for the profile and keywords |
| Orchestration | LangGraph + PostgresSaver (checkpointer) |
| LLM | LiteLLM → OpenAI Platform |
| Database | Postgres 16, SQLAlchemy 2 + Alembic |
| Sources | Telethon (Telegram channels) |
| Submission (planned) | Gmail API, Playwright |
| Bot | aiogram 3 |
| Job pages | httpx, Playwright as the fallback |
| Scheduler | APScheduler inside the worker |

**Processes:** `postgres`; `worker` (every `WORKER_INTERVAL_HOURS` collects jobs and runs new ones through the graph); `bot` (takes decisions and resumes graphs).

## Open questions

- hh.ru: the vacancy API is closed to applicants (anonymous requests get 403 since April 2026), so hh is read through saved-search alert emails in Gmail. Do alert emails (hh, LinkedIn) carry enough text for the gate, or does most of it end up `unclear`?
- Habr Career: which access method works (API, RSS, pages)?
