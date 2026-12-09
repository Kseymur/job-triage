"""Gate node: is a job worth the user's attention? (cheap tier) → `GateResult`.

Code checks after the model (the add-llm-node skill): an excluded industry or a location
that rules out the user's country force `reject`, whatever the model's decision says.
"""

from job_triage.llm.gateway import Gateway
from job_triage.llm.prompting import job_fields, render
from job_triage.models import GateResult, Job
from job_triage.profile import Preferences

PROMPT_VERSION = "gate-v1"


def enforce_rules(result: GateResult) -> GateResult:
    """Make the decision consistent with the fields the model filled in."""
    if result.industry_excluded and result.decision != "reject":
        return result.model_copy(
            update={
                "decision": "reject",
                "reason": f"Excluded industry: {result.industry_excluded}. {result.reason}",
            }
        )
    if result.location_ok is False and result.decision != "reject":
        return result.model_copy(
            update={"decision": "reject", "reason": f"Location ruled out. {result.reason}"}
        )
    return result


def gate(gateway: Gateway, job: Job, preferences: Preferences) -> GateResult:
    result = gateway.complete(
        node="gate",
        prompt_version=PROMPT_VERSION,
        model_tier="cheap",
        messages=render("gate", preferences=preferences, **job_fields(job)),
        response_model=GateResult,
        job_id=job.id,
    )
    return enforce_rules(result)
