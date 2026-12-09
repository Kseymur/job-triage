"""The only way to call a model (CLAUDE.md rule 6).

LiteLLM → OpenAI Platform with structured output; every call (also failed ones) is logged
to `llm_calls`; `BudgetGuard` refuses calls once the daily or monthly cap is reached.
Docs: https://docs.litellm.ai/docs/providers/openai and
https://docs.litellm.ai/docs/completion/json_mode
Prompt caching is automatic on OpenAI for long prompts with a stable prefix, which is why
prompts keep their static part first.
"""

import os
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

# Use the price table bundled with LiteLLM instead of downloading it on import:
# no network at import time, and costs do not change under our feet.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import litellm
import structlog
from litellm.exceptions import (
    APIConnectionError,
    AuthenticationError,
    BadGatewayError,
    InternalServerError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
)
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from job_triage.db.tables import LlmCallRow
from job_triage.settings import Settings

log = structlog.get_logger(__name__)

type Tier = Literal["cheap", "mid"]
type Message = dict[str, str]


class LLMConfigError(Exception):
    """The API key is missing or refused, or a tier's model cannot be priced or lacks
    structured output."""


class BudgetExceededError(Exception):
    """The daily or monthly LLM cap is reached. Callers leave the work queued."""


class LLMOutputError(Exception):
    """The model did not return a valid object, also after one retry."""


class LLMUnavailableError(Exception):
    """The provider cannot be reached right now (network, timeout, 429, 5xx), also after
    LiteLLM's retries. Says nothing about the input: callers leave the work queued."""


# Provider errors that a later call may not hit.
_TRANSIENT_ERRORS = (
    APIConnectionError,
    Timeout,
    RateLimitError,
    InternalServerError,
    BadGatewayError,
    ServiceUnavailableError,
)


class BudgetGuard:
    """Sums `llm_calls.cost_usd` for the current UTC day and month."""

    def __init__(self, make_session: sessionmaker[Session], daily: float, monthly: float) -> None:
        self._make_session = make_session
        self._daily = Decimal(str(daily))
        self._monthly = Decimal(str(monthly))

    def spent(self, since: datetime) -> Decimal:
        with self._make_session() as s:
            total = s.scalar(
                select(func.coalesce(func.sum(LlmCallRow.cost_usd), 0)).where(
                    LlmCallRow.created_at >= since
                )
            )
        return Decimal(total or 0)

    def check(self) -> None:
        now = datetime.now(UTC)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if (today := self.spent(day_start)) >= self._daily:
            raise BudgetExceededError(f"daily LLM budget reached: ${today:.4f} of ${self._daily}")
        if (month := self.spent(day_start.replace(day=1))) >= self._monthly:
            raise BudgetExceededError(
                f"monthly LLM budget reached: ${month:.4f} of ${self._monthly}"
            )


class Gateway:
    def __init__(
        self,
        settings: Settings,
        make_session: sessionmaker[Session],
        *,
        completion: Callable[..., Any] = litellm.completion,
        cost: Callable[..., float] = litellm.completion_cost,
    ) -> None:
        self._settings = settings
        self._make_session = make_session
        self._completion = completion
        self._cost = cost
        self.guard = BudgetGuard(
            make_session, settings.llm_daily_budget_usd, settings.llm_monthly_budget_usd
        )

    def complete[T: BaseModel](
        self,
        *,
        node: str,
        prompt_version: str,
        model_tier: Tier,
        messages: Sequence[Message],
        response_model: type[T],
        job_id: str | None = None,
    ) -> T:
        """Call the tier's model and parse its answer into `response_model`.

        If the answer does not match the schema, asks once more with the error appended.
        Raises BudgetExceededError before calling when a cap is reached, LLMOutputError
        when the second answer is invalid too, LLMUnavailableError when the provider
        cannot be reached, LLMConfigError when it refuses the API key.
        """
        model, api_key = self._tier(model_tier)
        self.guard.check()
        bound = log.bind(node=node, job_id=job_id, prompt_version=prompt_version)
        msgs = list(messages)
        for attempt in range(2):
            started = time.monotonic()
            try:
                resp = self._completion(
                    model=f"openai/{model}",
                    messages=msgs,
                    response_format=response_model,
                    api_key=api_key,
                    num_retries=2,  # network errors and 429s, inside LiteLLM
                    timeout=60,
                )
            except Exception as e:
                self._log_call(node, prompt_version, model, job_id, started, error=repr(e))
                if isinstance(e, _TRANSIENT_ERRORS):
                    raise LLMUnavailableError(f"{node}: {type(e).__name__}") from e
                if isinstance(e, AuthenticationError):
                    raise LLMConfigError("OPENAI_API_KEY was refused by the provider") from e
                raise
            usage = getattr(resp, "usage", None)
            cost = self._cost(completion_response=resp, model=model)
            content = resp.choices[0].message.content or ""
            try:
                parsed = response_model.model_validate_json(content)
            except ValidationError as e:
                self._log_call(
                    node,
                    prompt_version,
                    model,
                    job_id,
                    started,
                    usage,
                    cost,
                    error=f"invalid output: {e.errors()[:3]}",
                )
                bound.warning("llm_invalid_output", attempt=attempt)
                msgs += [
                    {"role": "assistant", "content": content},
                    {
                        "role": "user",
                        "content": f"That answer does not match the schema: {e}. "
                        "Return only a JSON object that matches it.",
                    },
                ]
                continue
            self._log_call(node, prompt_version, model, job_id, started, usage, cost)
            bound.info("llm_call", model=model, cost_usd=round(cost, 6))
            return parsed
        raise LLMOutputError(f"{node}: invalid model output twice")

    def _tier(self, tier: Tier) -> tuple[str, str]:
        """(model, API key) for a tier, after checking the model is usable."""
        s = self._settings
        model = s.llm_model_cheap if tier == "cheap" else s.llm_model_mid
        setting = f"LLM_MODEL_{tier.upper()}"
        if s.openai_api_key is None:
            raise LLMConfigError("OPENAI_API_KEY is not set")
        # A model LiteLLM cannot price would be logged at $0 and slip past BudgetGuard.
        if model not in litellm.model_cost:
            raise LLMConfigError(f"{setting}={model!r} is not in LiteLLM's price table")
        if not litellm.supports_response_schema(model=model, custom_llm_provider="openai"):
            raise LLMConfigError(f"{setting}={model!r} does not support structured output")
        return model, s.openai_api_key.get_secret_value()

    def _log_call(
        self,
        node: str,
        prompt_version: str,
        model: str,
        job_id: str | None,
        started: float,
        usage: Any = None,
        cost: float = 0.0,
        error: str | None = None,
    ) -> None:
        with self._make_session() as s:
            s.add(
                LlmCallRow(
                    node=node,
                    prompt_version=prompt_version,
                    model=model,
                    job_id=job_id,
                    prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                    completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                    cost_usd=Decimal(str(cost)),
                    latency_ms=int((time.monotonic() - started) * 1000),
                    error=error,
                )
            )
            s.commit()
