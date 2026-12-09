from decimal import Decimal

import pytest
from sqlalchemy.orm import Session, sessionmaker

from evals.letters import (
    LetterCase,
    edit_ratio,
    load_cases,
    report,
    word_diff,
)
from job_triage.db.tables import ApplicationRow, LlmCallRow
from tests.helpers import FakeLetter, draft, draft_pending, press, waiting

DRAFT = "Hello! I built REST APIs on Cloudflare Workers. I'd be glad to talk!"  # 13 words


def case(n: int, final: str | None, **kw: object) -> LetterCase:
    base: dict[str, object] = {
        "job_id": f"job-{n}",
        "title": f"Job {n}",
        "company": "Acme",
        "draft": DRAFT,
        "final": final,
        "version": "letter-v1 / mid-model",
        "review_reason": None,
        "regenerations": 0,
    }
    return LetterCase(**(base | kw))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("final", "ratio"),
    [
        (DRAFT, 0.0),
        ("  Hello!   I built REST APIs on\nCloudflare Workers. I'd be glad to talk! ", 0.0),
        (DRAFT.replace("REST", "serverless"), 1 / 13),  # a replaced word counts once
        (DRAFT.replace("Hello!", "Hello,"), 1 / 13),  # punctuation counts as its word
        (
            DRAFT.replace(" on Cloudflare Workers.", "."),
            4 / 13,
        ),  # 3 words dropped, and "APIs" became "APIs."
        (DRAFT + " Write me anytime.", 3 / 16),  # additions are measured on the longer text
        ("Completely different words here", 1.0),
        ("", 1.0),
    ],
)
def test_edit_ratio(final: str, ratio: float) -> None:
    assert edit_ratio(DRAFT, final) == pytest.approx(ratio)


def test_edit_ratio_of_two_empty_texts_is_zero() -> None:
    assert edit_ratio("", "") == 0.0


def test_word_diff_marks_the_changes() -> None:
    final = DRAFT.replace("REST", "serverless") + " Thanks."
    assert word_diff(DRAFT, final) == (
        "Hello! I built [-REST-] {+serverless+} APIs on Cloudflare Workers. "
        "I'd be glad to talk! {+Thanks.+}"
    )


def line(text: str, start: str) -> str:
    return next(x for x in text.splitlines() if x.startswith(start))


def test_report_counts_and_acceptance() -> None:
    cases = (
        [case(n, DRAFT) for n in range(18)]  # sent unchanged
        + [case(18, DRAFT.replace("REST", "serverless"))]  # 8%
        + [case(19, "Completely different words here")]  # 100%
        + [case(20, None, review_reason="Too short.", version="letter-v2 / mid-model")]
        + [case(21, None, regenerations=1)]  # waiting or declined: not sent
    )

    text = report(cases, "test set")

    assert "Dataset: test set (22 drafted letters, 20 sent)" in text
    assert "letter-v1 / mid-model x21, letter-v2 / mid-model x1" in text
    assert "19 of 20 sent" in line(text, "Edit ratio below")
    assert "18 of 20" in line(text, "Sent unchanged")
    assert "Acceptance: NOT MET (19 of 20)" in text
    assert "letter-v2 / mid-model: 1 of 1 (100%)" in text
    assert "letter-v1 / mid-model: 0 of 21 (0%)" in text
    assert "Regenerated at least once: 1 of 22" in text
    # The most edited first, with its diff; unchanged letters are not listed.
    assert text.index("- 100%  Job 19") < text.index("- 8%  Job 18")
    assert "[-REST-] {+serverless+}" in text and "Job 0 " not in text

    met = report([*cases, case(22, DRAFT)], "test set")
    assert "Acceptance: MET (20 of 20)" in met


def test_report_without_sent_applications() -> None:
    text = report([case(1, None)], "test set")
    assert "No sent applications yet" in text and "Acceptance: NOT MET (0 of 20)" in text


def test_cases_come_from_decisions_in_the_bot(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    waiting(url, sm, 1, 2, 3, 4)
    with sm() as s:
        for n, version in ((1, "letter-v1"), (1, "letter-v2"), (2, "letter-v1")):
            s.add(
                LlmCallRow(
                    job_id=f"job-{n}",
                    node="cover_letter",
                    prompt_version=version,
                    model="mid-model",
                    cost_usd=Decimal("0.01"),
                )
            )
        s.add(LlmCallRow(job_id="job-2", node="gate", prompt_version="gate-v4", model="cheap"))
        # The manual log is not part of this eval.
        s.add(ApplicationRow(source="manual", company_norm="x", title="Old"))
        s.commit()

    sm_press = lambda n, action, text=None: press(url, sm, action, text, job=f"job-{n}")  # noqa: E731
    sm_press(1, "edit", "Hello!\n\nI built serverless APIs.\nI'd be glad to talk!")
    sm_press(1, "sent")
    sm_press(2, "sent")
    sm_press(3, "decline")
    sm_press(4, "regenerate")
    draft_pending(url, sm, FakeLetter(draft("A new letter.", problems=["Too short."])))

    with sm() as s:
        cases = {c.job_id: c for c in load_cases(s)}

    assert set(cases) == {"job-1", "job-2", "job-3", "job-4"}
    assert cases["job-1"].final is not None and "serverless" in cases["job-1"].final
    assert edit_ratio(cases["job-1"].draft, cases["job-1"].final) == pytest.approx(1 / 10)
    assert cases["job-1"].version == "letter-v2 / mid-model"  # the last letter call
    assert cases["job-2"].final == cases["job-2"].draft  # sent unchanged
    assert cases["job-2"].version == "letter-v1 / mid-model"  # the gate call is not counted
    assert cases["job-3"].final is None and cases["job-3"].version == "unknown"  # declined
    assert cases["job-4"].final is None  # waiting for review again
    assert (cases["job-4"].regenerations, cases["job-4"].review_reason) == (1, "Too short.")
    assert "A new letter." in cases["job-4"].draft
