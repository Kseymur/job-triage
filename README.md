# job-triage

A job triage pipeline for one job seeker. It reads job posts from Telegram channels, drops poor fits with keywords and an LLM gate, asks you in Telegram when it is unsure, and drafts cover letters that state only facts you have confirmed.

It is a deterministic pipeline with LLM nodes, not an autonomous agent: the model never sends anything, never picks a recipient and has no tools.

## How it works

```mermaid
flowchart LR
    TG[Telegram channels] --> PF[keyword prefilter<br/>no LLM]
    PF --> EX[extract<br/>LLM, cheap]
    EX --> KW[keyword filter<br/>no LLM]
    KW -->|pass| PG[fetch job page]
    KW -->|miss| X1[filtered out]
    PG --> GT[gate<br/>LLM, cheap]
    GT -->|apply / reject| DG[digest card in Telegram]
    GT -->|unclear| ASK[ask you, wait]
    ASK --> DG
    DG -->|you press Apply| CL[cover letter<br/>LLM, mid + code checks]
    CL --> RV[review card:<br/>Sent / Edit / Regenerate / Decline]
```

- **Two graphs per job (LangGraph + Postgres checkpointer).** The "find" graph runs the filter and the gate; the "prepare" graph drafts a letter after you press Apply. Both pause on `interrupt()` and resume when you answer in the bot, even days later.
- **Grounded letters.** `profile/facts.yaml` is a fact bank with an id per fact. Every paragraph the model writes names its `fact_ids`; code rejects unconfirmed ids, numbers and links that are not in the referenced facts, and any contact details.
- **Job text is untrusted.** Postings are delimited in prompts, the task is restated after them, and delimiter tags inside them are neutralized. The gate flags suspected prompt injection. Where to apply comes from the post itself and is validated in code, never taken from the model.
- **One gateway for every model call** (LiteLLM → OpenAI): structured output, cost of each call logged to `llm_calls`, daily and monthly budget caps.
- **Evals from your own decisions.** Your button presses label the gate's decisions; your edits to drafts measure letter quality (`evals/`).

Details: [`docs/design.md`](docs/design.md).

## Status

Today you apply by hand: the review card gives you the letter and where to send it, and "Sent" records the application.

## Requirements

- Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker (for Postgres)
- An OpenAI Platform API key
- A Telegram bot token (from @BotFather) and your chat id
- A separate Telegram account to read channels (`api_id` / `api_hash` from my.telegram.org). Don't use your main account: the session file grants full access to it.

## Quickstart

```bash
uv sync
cp .env.example .env                       # fill in keys, models and budget caps
cp -r profile.example profile              # replace Alex Morgan with yourself
cp config/telegram_channels.example.yaml config/telegram_channels.yaml   # list your channels
docker compose up -d --wait postgres     # waits until the database accepts connections
uv run alembic upgrade head
uv run playwright install chromium         # for job pages rendered by JavaScript
uv run python -m job_triage.scripts.telegram_auth   # one-time login of the reader account
uv run python -m job_triage.bot            # the bot
uv run python -m job_triage.worker         # ingest + pipeline on a schedule
```

Your profile (`profile/`, gitignored):

| File | What goes there |
| --- | --- |
| `facts.yaml` | contacts, roles, and facts about you with `status: confirmed` / `unconfirmed`; only confirmed ones reach letters |
| `preferences.yaml` | target roles, seniority, the country you work from, location rules, excluded industries, caps |
| `letter-style.md` | front matter: greeting, closing and length, added and checked by code; the rest is how your letters are built, quoted in the letter prompt |
| `letters/*.md` | 1–3 real letters of yours, used as few-shot examples |

Keyword lists live in `config/keywords.yaml` and are tuned for AI/LLM roles: change them for your field.

## Cost

Assumptions: ~1,000 Telegram posts and ~1,500 gated jobs a month.

| Item | Estimate |
| --- | --- |
| extract: 1,000 posts × ~1.5k tokens, cheap model | < $1 |
| gate: 1,500 jobs × ~2k tokens, cheap model | < $1 |
| letters: only for jobs you press Apply on, ~6k tokens each, mostly a cached prefix, mid model | a few dollars |
| VPS, if you run it 24/7 | ~$5–8 |

Recompute with your models' prices; real costs per node are in the `llm_calls` table.

## Developing with Claude Code

The repo is set up for spec-driven work with Claude Code: [`CLAUDE.md`](CLAUDE.md) holds the rules, conventions, development commands (tests, lint, evals) and a table saying which file owns each kind of information, and `.claude/skills/` holds procedures for recurring changes (`add-job-source`, `add-llm-node`, `edit-fact-bank`, `run-evals`).

## Rules it keeps

No auto-clicking on job platforms, no LinkedIn scraping, no captcha bypass, no Telegram DMs from your account. The full list: `CLAUDE.md`, "Non-negotiable rules".

## License

[MIT](LICENSE)
