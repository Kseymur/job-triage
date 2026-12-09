---
# Read by code: the fixed first and last lines of every letter, and its length in words
# (greeting and closing included). Everything below the front matter is for the model.
greeting: {ru: "Здравствуйте!", en: "Hello!"}
closing: {ru: "Будет здорово пообщаться!", en: "I'd be glad to talk!"}
other_greetings: {ru: ["Привет!"]}   # greetings in your letters the model may copy; dropped
min_words: 60
max_words: 150
---

# Cover-letter style

The user's own style, read by the cover_letter node (sections "Structure" and "Tone and length" go into the prompt). A fictional example: rewrite it from your real letters in `profile/letters/`; those files are the ground truth and this page summarizes them.

## Structure

1. **Greeting**, alone on its line. Added by code, not by the model.
2. **Opening, 1–2 sentences:** who the candidate is and what they build: AI engineer, LLM features in production on top of a Python backend.
3. **Overlap with the job, 1–3 points.** A short lead-in ("What overlaps with your tasks:" / «Что из моего опыта пересекается с вашими задачами:») and bullets. Each point maps to a concrete requirement in the posting and to fact ids, and carries one example: no second example behind "Also…" and no list of skills at the end of a point. The lead-in and its bullets are one block: nothing between them.
4. **Evidence link:** a point about evals may end with the link of fact `project.oss_evals`.
5. **Logistics, one line (optional):** fact `basic.location`.
6. **Closing line.** Added by code, not by the model.

Layout: an empty line after the greeting, between the opening, the overlap block, the logistics line and the closing; bullets follow each other without empty lines (`render_letter` does this).

## Tone and length

- Short sentences. Plain, concrete, first person.
- No flattery of the company, no "I'm excited/thrilled to apply", no "passionate", no "proven track record", no buzzword stacks.
- A requirement without a strong example in the facts gets no point at all.
- Match the posting's language. Do not translate idioms literally; use the letters in the same language as the model.
- Reusing the same sentences across letters is fine: consistency is part of the style.
