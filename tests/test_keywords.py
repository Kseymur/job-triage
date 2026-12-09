"""Keyword filter tests. Expected outcomes come from the header comment of config/keywords.yaml."""

import pytest

from job_triage.filters.keywords import KeywordFilter
from tests.conftest import ROOT

KF = KeywordFilter.from_yaml(ROOT / "config/keywords.yaml")

# In scope by the title alone (title.role_any).
ROLE_TITLES = [
    "AI Engineer",
    "Senior LLM Engineer",
    "Applied AI Engineer (RAG)",
    "ML Engineer",
    "MLOps Engineer",
    "Prompt Engineer",
    "AI-разработчик",
    "Разработчик LLM-агентов",
]
# In scope only when the description mentions AI (title.backend_with_ai).
BACKEND_TITLES = [
    "Senior Python Developer",
    "Backend Engineer",
    "Fullstack Developer (Node.js)",
]

AI_DESCRIPTION = "We build RAG pipelines on top of OpenAI models."
PLAIN_DESCRIPTION = "Django, PostgreSQL, Celery. Remote."


@pytest.mark.parametrize("title", ROLE_TITLES)
def test_role_title_passes(title: str) -> None:
    result = KF.check(title)
    assert result.passed, result.reason
    assert not result.needs_description_check


@pytest.mark.parametrize("title", BACKEND_TITLES)
def test_backend_title_needs_ai_in_the_description(title: str) -> None:
    result = KF.check(title)
    assert not result.passed and result.needs_description_check
    assert KF.check(title, AI_DESCRIPTION).passed
    assert not KF.check(title, PLAIN_DESCRIPTION).passed


@pytest.mark.parametrize(
    "title",
    [
        "AI Engineer Intern",
        "Junior LLM Developer",
        "Backend Developer (Junior / Middle)",
        "SEO Specialist (AI tools)",
    ],
)
def test_negative_stopped(title: str) -> None:
    result = KF.check(title, AI_DESCRIPTION)
    assert not result.passed
    assert result.reason.startswith("title stop")


@pytest.mark.parametrize("title", ["Data Scientist", "No-Code Automation Engineer"])
def test_negative_miss(title: str) -> None:
    result = KF.check(title, AI_DESCRIPTION)
    assert not result.passed
    assert not result.needs_description_check
    assert result.reason == "no role keyword in title"


def test_igaming_ml_passes_keywords() -> None:
    # Industry is the gate's job, not the keyword filter's.
    assert KF.check("ML Engineer (NLP), online casino").passed


@pytest.mark.parametrize(
    ("title", "passed"),
    [
        # \bии\b: standalone only, never inside a word.
        ("Разработчик в компании", False),
        ("Специалист по ИИ", True),
        ("ИИ-разработчик", True),
        # ё normalized to е.
        ("Стажёр AI", False),
        ("Стажер AI", False),
        # Case-insensitive.
        ("LLM ENGINEER", True),
        # 1С with Cyrillic or Latin С.
        ("Программист 1С", False),
        ("Программист 1C", False),
        # Stems: "агент" is Russian, "agent" catches "agentic".
        ("Agentic Systems Engineer", True),
        ("Разработчик нейросетевых сервисов", True),
        # Stop words beat role words.
        ("Head of AI", False),
        ("Senior Frontend Engineer (AI)", False),
        ("AI Product Designer", False),
        # Words that only contain a keyword.
        ("Email Marketing Manager", False),
        ("Staffing Coordinator", False),
    ],
)
def test_edge_cases(title: str, passed: bool) -> None:
    assert KF.check(title).passed is passed


@pytest.mark.parametrize(
    "description",
    [
        "Работа только офис, Москва",
        "Hybrid? No: on-site only in Austin",
        "US citizens only. Security clearance required.",
    ],
)
def test_description_stop(description: str) -> None:
    result = KF.check("AI Engineer", description)
    assert not result.passed
    assert result.reason.startswith("description stop")


def test_description_without_stop_passes() -> None:
    assert KF.check("AI Engineer", "Удалённо, офис по желанию").passed


# --- stage 0: raw Telegram posts before the extract LLM call ---------------------------


@pytest.mark.parametrize("title", ROLE_TITLES + BACKEND_TITLES)
def test_post_prefilter_keeps_every_in_scope_title(title: str) -> None:
    # Backend titles pass too when the post mentions AI anywhere.
    post = f"#вакансия\n{title}\nУдалённо." + (" Работа с LLM." if title in BACKEND_TITLES else "")
    assert KF.post_may_have_jobs(post).passed


@pytest.mark.parametrize(
    ("post", "passed"),
    [
        ("Ищем Frontend-разработчика (React), удалённо, 300к", False),
        ("Senior Java Developer в банк, офис в Москве", False),
        ("Продажи в крупной компании, высокий доход", False),  # "компании" ≠ \bии\b
        # Stops are not applied at this stage: the AI vacancy in the post must survive.
        ("1) Junior QA\n2) Middle AI Engineer (LLM) — удалённо", True),
        ("Разработчик ИИ-ассистентов", True),
        ("Backend на Python, интеграции с OpenAI", True),  # description.ai_any
    ],
)
def test_post_prefilter(post: str, passed: bool) -> None:
    assert KF.post_may_have_jobs(post).passed is passed
