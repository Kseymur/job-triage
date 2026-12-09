---
name: edit-fact-bank
description: Use when adding, changing, confirming or deprecating facts, roles, contacts or limits in profile/facts.yaml.
---

# Edit the fact bank

`profile/facts.yaml` is the only source of claims and contact details about the user; `limits:` lists what must never be claimed. Schema: `FactBank`, `Fact`, `Role`, `Contacts` and `Limit` in `src/job_triage/models.py`; an unknown key in the file is a load error. How generation uses it: the `add-llm-node` skill.

## Rules

- **Only the user adds or confirms facts.** Claude may propose a fact (e.g. from a letter they wrote or a question they answered) with `status: unconfirmed` and must tell them; it becomes `confirmed` only after they say so in the conversation.
- `unconfirmed` facts are never used in generated text. They exist so the user sees the open question.
- **Stable ids.** `<area>.<short_name>`, snake_case. Never rename or delete an id that may appear in stored applications or eval data; deprecate with `deprecated: true` and add a new id.
- `text_en` is canonical. `text_ru` only with wording the user approved (their letters are good sources).
- Keep numbers exactly as the user stated them.
- **Limits** follow the same rule as facts: propose one when the user removes an overstatement from a draft, add it only after they confirm.

## Steps

1. Make the change.
2. Bump `updated`.
3. Validate the file: `uv run python -c "from job_triage.profile import load_facts; load_facts()"` (schema, unique ids, known roles).
4. Report added / changed / unconfirmed facts to the user.
