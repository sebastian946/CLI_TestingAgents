"""The only place that calls the LLM: turns a filtered snapshot into locators.

The model is the one the user configured (BYOK). Its answer is validated
against the `Locator` model, so what comes out is data ready for a page.json,
never free text.
"""

import logging
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.capabilities import RetryOnModelErrors
from pydantic_ai.exceptions import (
    AgentRunError,
    ModelAPIError,
    UnexpectedModelBehavior,
    UserError,
)
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from ..locators.models import Locator, LocatorStatus, Strategy
from ..settings import get_settings

logger = logging.getLogger(__name__)

# How many times a badly formed answer is sent back to the model to be fixed.
MAX_OUTPUT_RETRIES = 2
# How many times a request is attempted when the provider fails (rate limit,
# overload, network). These failures are not the model's fault.
MAX_REQUEST_ATTEMPTS = 2

# Fixed on purpose: it never includes anything about the page. Everything that
# changes between calls goes in the user message, so the provider can cache
# this prefix.
SYSTEM_PROMPT = """\
You are a QA engineer who writes Playwright tests. You receive the \
accessibility snapshot of a web page and return the locators of its elements.

Return one locator for each element a test would interact with or check: \
buttons, links, form fields and the headings or messages that confirm a result.

Rules:

1. Choose the first strategy of this list that identifies the element:
   1. test_id: only when the snapshot shows a test id for the element.
   2. role: the ARIA role in "role" and the accessible name in "value".
   3. label: the text of the label of a form field.
   4. placeholder: the placeholder of a form field.
   5. text: the visible text of the element.
   6. css: a CSS selector, only as a last resort.
   No other strategy exists.

2. Name every locator in snake_case and describe what the element is for: \
login_button, not button_1. Names must be unique.

3. Never invent elements. Every locator must refer to an element that appears \
in the snapshot, and every "value" must be copied from the snapshot exactly \
as it is written there.

4. Write "description" as one short sentence about the purpose of the element.

5. Leave "status" as "unverified" and do not set "last_verified".
"""

# Strategies whose value is text that must be visible in the snapshot.
_TEXT_STRATEGIES = frozenset(
    {Strategy.ROLE, Strategy.LABEL, Strategy.PLACEHOLDER, Strategy.TEXT}
)


class LLMError(Exception):
    """The LLM could not produce valid locators.

    `usage` holds the tokens spent before failing: they are billed anyway.
    """

    def __init__(self, message: str, usage: "TokenUsage | None" = None) -> None:
        super().__init__(message)
        self.usage = usage or TokenUsage()


@dataclass(frozen=True)
class TokenUsage:
    """Tokens spent on the LLM, retries included. Two of them add up."""

    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            requests=self.requests + other.requests,
        )

    def __str__(self) -> str:
        return (
            f"{self.input_tokens:,} input + {self.output_tokens:,} output tokens "
            f"in {self.requests} request(s)"
        )


@dataclass(frozen=True)
class LocatorResult:
    """Locators returned by the model and what the call cost."""

    locators: list[Locator]
    usage: TokenUsage
    model: str


def generate_locators(
    snapshot: str,
    *,
    url: str | None = None,
    model: Model | str | None = None,
) -> LocatorResult:
    """Ask the LLM for the locators of the page described by `snapshot`.

    `snapshot` is the filtered accessibility snapshot (see `filter_snapshot`).
    `model` defaults to TESTWISE_MODEL from the user's configuration; tests
    pass a fake model so that no real API is called.

    Raises LLMError with a user-facing message if the model fails or keeps
    returning invalid locators. Raises SettingsError if the configuration is
    missing; in that case no request is made.
    """
    if not snapshot.strip():
        raise LLMError("The snapshot is empty: there is nothing to find locators for.")

    model, model_name = _resolve_model(model)
    locators, spent = _run(
        _build_agent(model),
        _user_prompt(snapshot, url),
        snapshot,
        model_name,
        invalid_answer=(
            f"The model {model_name} did not return valid locators after "
            f"{MAX_OUTPUT_RETRIES} retries. Run the command again or set a more "
            "capable model in TESTWISE_MODEL."
        ),
    )
    return LocatorResult(
        locators=[_as_new(locator) for locator in locators],
        usage=spent,
        model=model_name,
    )


def repair_locators(
    snapshot: str,
    failed: Sequence[tuple[Locator, str]],
    *,
    url: str | None = None,
    model: Model | str | None = None,
) -> LocatorResult:
    """Ask the LLM, in a single request, to replace locators that failed.

    `failed` pairs each locator that did not pass the check against the real
    page with the reason (see `LocatorCheck.problem`). All of them go in the
    same request: this is never called once per locator.

    The result holds the replacements the model gave, each with the name of the
    locator it replaces. The model may leave some out. They are "unverified":
    the caller must check them on the page before trusting them.

    A badly formed answer is not sent back to the model, so this costs one
    request at most. Raises LLMError in that case, or if the provider fails.
    """
    if not failed:
        raise ValueError("There are no failed locators to repair.")

    model, model_name = _resolve_model(model)
    locators, spent = _run(
        _build_repair_agent(model),
        _repair_prompt(snapshot, url, failed),
        snapshot,
        model_name,
        invalid_answer=(
            f"The model {model_name} did not return valid replacements for the "
            "locators that failed the check."
        ),
    )

    # Only the first replacement of each failed locator is kept: the model was
    # not asked for anything else.
    wanted = {locator.name for locator, _ in failed}
    replacements: dict[str, Locator] = {}
    for locator in locators:
        if locator.name in wanted and locator.name not in replacements:
            replacements[locator.name] = _as_new(locator)
    return LocatorResult(
        locators=list(replacements.values()), usage=spent, model=model_name
    )


def _resolve_model(model: Model | str | None) -> tuple[Model | str, str]:
    """The model to use (the configured one by default) and its name."""
    model = model if model is not None else get_settings().testwise_model
    return model, model if isinstance(model, str) else model.model_name


def _run(
    agent: Agent[str, list[Locator]],
    prompt: str,
    snapshot: str,
    model_name: str,
    *,
    invalid_answer: str,
) -> tuple[list[Locator], TokenUsage]:
    """Run `agent` and turn every failure into an LLMError with the tokens spent."""
    usage = RunUsage()
    try:
        # In its own thread: the browser of the exploration may still be open,
        # and Playwright keeps an event loop running in this thread, where the
        # agent cannot start its own.
        with ThreadPoolExecutor(max_workers=1) as worker:
            result = worker.submit(
                agent.run_sync, prompt, deps=snapshot, usage=usage
            ).result()
    except UnexpectedModelBehavior:
        raise LLMError(invalid_answer, _log_usage(model_name, usage)) from None
    except ModelAPIError as error:
        spent = _log_usage(model_name, usage)
        raise LLMError(
            f"The request to {model_name} failed: {_first_line(error)}", spent
        ) from None
    except (AgentRunError, UserError) as error:
        spent = _log_usage(model_name, usage)
        raise LLMError(
            f"Could not use the model {model_name}: {_first_line(error)}", spent
        ) from None
    return result.output, _log_usage(model_name, usage)


def _build_agent(model: Model | str) -> Agent[str, list[Locator]]:
    """Agent whose answer must be a list of valid locators.

    The dependency of a run is the snapshot, so that the answer can be checked
    against it.
    """
    agent = Agent(
        model,
        deps_type=str,
        output_type=list[Locator],
        instructions=SYSTEM_PROMPT,
        retries={"output": MAX_OUTPUT_RETRIES},
        capabilities=[RetryOnModelErrors(max_attempts=MAX_REQUEST_ATTEMPTS)],
    )

    @agent.output_validator
    def check_locators(context: RunContext[str], locators: list[Locator]):
        problems = _duplicated_names(locators) + _invented(locators, context.deps)
        if problems:
            # Sent back to the model, which gets another try to fix them.
            raise ModelRetry("Fix these problems:\n- " + "\n- ".join(problems))
        return locators

    return agent


def _build_repair_agent(model: Model | str) -> Agent[str, list[Locator]]:
    """Agent for the repair request: same rules, but a single request.

    A wrong answer is not sent back to the model, and a failed request is not
    attempted again: the repair must never cost more than one call.
    """
    return Agent(
        model,
        deps_type=str,
        output_type=list[Locator],
        instructions=SYSTEM_PROMPT,
        retries={"output": 0},
    )


def _repair_prompt(
    snapshot: str, url: str | None, failed: Sequence[tuple[Locator, str]]
) -> str:
    """The same page as the first request, plus the locators that failed.

    The page comes first so that this request starts like the first one.
    """
    lines = [f"- {_as_shown(locator)}: {reason}." for locator, reason in failed]
    return (
        f"{_user_prompt(snapshot, url)}\n\n"
        "These locators were checked against the real page and failed:\n\n"
        + "\n".join(lines)
        + "\n\nReturn a corrected locator for each of them, keeping its name. "
        "Use another strategy or a more specific value so that it matches "
        "exactly one element. Leave a locator out if its element cannot be "
        "told apart with what the snapshot shows. Return no other locator."
    )


def _as_shown(locator: Locator) -> str:
    return locator.model_dump_json(
        include={"name", "strategy", "role", "value"}, exclude_none=True
    )


def _user_prompt(snapshot: str, url: str | None) -> str:
    header = f"Page URL: {url}\n\n" if url else ""
    return f"{header}Accessibility snapshot:\n\n{snapshot}"


def _duplicated_names(locators: list[Locator]) -> list[str]:
    seen: set[str] = set()
    problems = []
    for locator in locators:
        if locator.name in seen:
            problems.append(f"More than one locator is named '{locator.name}'.")
        seen.add(locator.name)
    return problems


def _invented(locators: list[Locator], snapshot: str) -> list[str]:
    """Locators whose text does not appear anywhere in the snapshot."""
    visible = _comparable(snapshot)
    return [
        f"Locator '{locator.name}': \"{locator.value}\" does not appear in the "
        "snapshot. Copy the text exactly or remove the locator."
        for locator in locators
        if locator.strategy in _TEXT_STRATEGIES
        and locator.value
        and _comparable(locator.value) not in visible
    ]


def _comparable(text: str) -> str:
    """Text without the escaping and spacing that the snapshot format adds."""
    return " ".join(text.replace("\\", "").split())


def _as_new(locator: Locator) -> Locator:
    """A locator from the model has never been checked against the real page."""
    return locator.model_copy(
        update={"status": LocatorStatus.UNVERIFIED, "last_verified": None}
    )


def _log_usage(model_name: str, usage: RunUsage) -> TokenUsage:
    spent = TokenUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        requests=usage.requests,
    )
    logger.info("LLM call to %s: %s", model_name, spent)
    return spent


def _first_line(error: Exception) -> str:
    lines = str(error).strip().splitlines()
    return lines[0] if lines else type(error).__name__
