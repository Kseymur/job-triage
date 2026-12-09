"""Run the gate on a few stored jobs and print the decisions (does not change job states).

    uv run python -m job_triage.scripts.try_gate [count]

For checking prompts by eye; calls are logged to llm_calls and count against the budget.
"""

import sys

from sqlalchemy import select

from job_triage.db import get_sessionmaker
from job_triage.db.tables import JobRow
from job_triage.llm.gate import gate
from job_triage.llm.gateway import Gateway
from job_triage.models import Job
from job_triage.profile import load_preferences
from job_triage.settings import get_settings


def main() -> None:
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    sm = get_sessionmaker()
    gateway = Gateway(get_settings(), sm)
    preferences = load_preferences()
    with sm() as s:
        rows = s.scalars(select(JobRow).order_by(JobRow.published_at.desc()).limit(count)).all()
    for row in rows:
        job = Job.model_validate(row, from_attributes=True)
        result = gate(gateway, job, preferences)
        flag = "  ⚠ injection suspected" if result.injection_suspected else ""
        print(f"[{result.decision:7}] {job.title} | {job.company or '-'}{flag}\n  {result.reason}")


if __name__ == "__main__":
    main()
