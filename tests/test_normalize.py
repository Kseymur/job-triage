import pytest

from job_triage.normalize import company_norm, dedupe_key, detect_language, title_norm


def test_same_company_different_legal_forms() -> None:
    assert company_norm("DATAI SERVICES MCHJ") == company_norm("ООО DATAI SERVICES")
    assert company_norm("DATAI SERVICES MCHJ") == "datai services"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ТОО ЧК TECH LAB LTD.", "tech lab"),
        ("TOO Quantum Technology", "quantum technology"),
        ("Brightwave FZ-LLC", "brightwave"),
        ("Genesis Group AG", "genesis group"),
        # Quotes and spaces.
        ("ООО «Яндекс»", "яндекс"),
        ('АО "Тинькофф Банк"', "тинькофф банк"),
        ("  Acme   Inc  ", "acme"),
        ("ОАО Газпром", "газпром"),
        ("ИП Иванов", "иванов"),
        ("Foo GmbH", "foo"),
        ("Bar Ltd", "bar"),
        ("Baz LLC", "baz"),
        # Whole words only: forms inside other words stay.
        ("Agency Inc", "agency"),
        ("Taoo Labs", "taoo labs"),
        ("Ипотека Центр", "ипотека центр"),
        ("Magnit", "magnit"),
        ("", ""),
    ],
)
def test_company_norm(raw: str, expected: str) -> None:
    assert company_norm(raw) == expected


def test_title_norm() -> None:
    assert title_norm("  AI-Разработчик (LLM / RAG) ") == "ai разработчик llm rag"
    assert title_norm("Senior C++ / C# Engineer") == "senior c++ c# engineer"
    assert title_norm("Стажёр") == "стажер"


def test_dedupe_key_without_company_uses_fallback() -> None:
    assert dedupe_key(None, "AI Engineer", "hh:1") == "hh:1|ai engineer"
    assert dedupe_key("ООО Acme", "AI Engineer", "hh:1") == "acme|ai engineer"


@pytest.mark.parametrize(
    ("text", "lang"),
    [
        ("Ищем AI-разработчика: Python, LLM, RAG, FastAPI, Docker", "ru"),
        ("We are looking for an AI engineer with Python and LLM experience", "en"),
        ("", "en"),
    ],
)
def test_detect_language(text: str, lang: str) -> None:
    assert detect_language(text) == lang
