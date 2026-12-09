import copy
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from job_triage.models import FactBank
from job_triage.profile import load_facts

ROOT = Path(__file__).resolve().parents[1]
BANK = load_facts(ROOT / "profile.example/facts.yaml")


@pytest.fixture
def raw() -> dict[str, Any]:
    """A small valid bank as it comes out of YAML; tests break one thing in a copy."""
    return {
        "version": 1,
        "updated": "2026-11-12",
        "contacts": BANK.contacts.model_dump(),
        "roles": [{"id": "role.a", "title": "T", "company": "C", "location": "L", "start": 2017}],
        "limits": [{"id": "limit.x", "text_en": "Never claim X."}],
        "facts": [
            {
                "id": "a.one",
                "kind": "experience",
                "role": "role.a",
                "status": "confirmed",
                "tags": [],
                "text_en": "One.",
            },
            {
                "id": "a.two",
                "kind": "skill",
                "status": "unconfirmed",
                "tags": [],
                "text_en": "Two.",
            },
            {
                "id": "a.old",
                "kind": "skill",
                "status": "confirmed",
                "tags": [],
                "text_en": "Old.",
                "deprecated": True,
            },
        ],
    }


def test_example_file_loads() -> None:
    assert BANK.contacts.name and BANK.contacts.headline
    assert BANK.facts and BANK.limits
    # The facts the example letter style relies on exist and may be used.
    assert {"project.oss_evals", "basic.location"} <= BANK.confirmed().keys()


def test_confirmed_excludes_unconfirmed_and_deprecated(raw: dict[str, Any]) -> None:
    assert FactBank.model_validate(raw).confirmed().keys() == {"a.one"}


def test_bare_year_becomes_text(raw: dict[str, Any]) -> None:
    assert FactBank.model_validate(raw).roles[0].start == "2017"


def _broken(raw: dict[str, Any], change: str) -> dict[str, Any]:
    bad = copy.deepcopy(raw)
    match change:
        case "duplicate_id":
            bad["facts"].append(copy.deepcopy(bad["facts"][0]))
        case "dangling_role":
            bad["facts"][0]["role"] = "role.missing"
        case "unknown_status":
            bad["facts"][0]["status"] = "maybe"
        case "unknown_kind":
            bad["facts"][0]["kind"] = "rumor"
        case "unknown_key":
            bad["facts"][0]["text_eng"] = "typo"
        case "no_limits":
            del bad["limits"]
    return bad


@pytest.mark.parametrize(
    "change",
    ["duplicate_id", "dangling_role", "unknown_status", "unknown_kind", "unknown_key", "no_limits"],
)
def test_invalid_bank_is_rejected(raw: dict[str, Any], change: str) -> None:
    with pytest.raises(ValidationError):
        FactBank.model_validate(_broken(raw, change))
