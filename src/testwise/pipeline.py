"""From a URL to the locators of its page: explore, filter, ask the LLM, verify.

This is the flow behind `testwise locators`. It does not write anything: the
caller decides whether to save the result.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from playwright.sync_api import Page, StorageState
from pydantic_ai.models import Model

from .explorer import (
    DEFAULT_TIMEOUT,
    FilterStats,
    filter_with_stats,
    open_page,
    snapshot_page,
)
from .llm import LLMError, TokenUsage, generate_locators, repair_locators
from .locators import Locator, LocatorCheck, PageContext, check_locator, check_locators
from .storage import slug_from_url


@dataclass(frozen=True)
class Verification:
    """Result of checking the locators of a page against the real page."""

    # One per locator of the page, in the same order.
    checks: list[LocatorCheck]
    # How many locators failed the first check and were sent to the LLM.
    sent_to_repair: int = 0
    # How many of those came back matching exactly one element.
    repaired: int = 0
    # Why the repair request failed, if it did. The locators are kept anyway.
    repair_error: str | None = None

    @property
    def ok(self) -> int:
        return sum(check.ok for check in self.checks)

    @property
    def unverified(self) -> int:
        return len(self.checks) - self.ok


@dataclass(frozen=True)
class GeneratedPage:
    """A page ready to be saved, and what it cost to produce."""

    page: PageContext
    usage: TokenUsage
    model: str
    snapshot_stats: FilterStats
    verification: Verification


def generate_page(
    url: str,
    *,
    name: str | None = None,
    storage_state: str | Path | StorageState | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    check_status: bool = True,
    check_login: bool = True,
    model: Model | str | None = None,
) -> GeneratedPage:
    """Explore `url` and return its PageContext with verified locators.

    The steps run in order, in one browser session, and each one can stop the
    flow before the next:

    1. Explore: open the page and take its accessibility snapshot. A page that
       needs a login raises LoginRequiredError here, before any token is spent.
    2. Filter: reduce the snapshot to what the LLM needs.
    3. Generate: one call to the LLM, whose answer is validated against the
       Locator model (see `generate_locators`).
    4. Verify: try every locator on the page that is still open. One that
       matches exactly one element is "ok". The ones that match none or
       several go back to the LLM, all together, in a single extra call; a
       replacement is accepted only if it matches exactly one element.
       Whatever still fails is kept as "unverified".

    So a page costs at most one extra call to the LLM, and no locator is ever
    marked "ok" without having matched exactly one element.

    `name` defaults to a slug of the URL. Raises ExploreError, LLMError,
    SettingsError or pydantic's ValidationError (for an invalid `name`).
    """
    with open_page(
        url,
        storage_state=storage_state,
        timeout=timeout,
        check_status=check_status,
        check_login=check_login,
    ) as browser_page:
        snapshot = snapshot_page(browser_page)
        filtered, snapshot_stats = filter_with_stats(snapshot.aria_snapshot)
        result = generate_locators(filtered, url=snapshot.url, model=model)
        verification, repair_usage = _verify(
            browser_page, result.locators, filtered, snapshot.url, model
        )

    verified_at = datetime.now(UTC)
    page = PageContext(
        name=name or slug_from_url(url),
        # The URL the browser ended on is the one the locators belong to.
        url=snapshot.url,
        captured_at=snapshot.captured_at,
        locators=[check.as_saved(verified_at) for check in verification.checks],
    )
    return GeneratedPage(
        page=page,
        usage=result.usage + repair_usage,
        model=result.model,
        snapshot_stats=snapshot_stats,
        verification=verification,
    )


def _verify(
    browser_page: Page,
    locators: list[Locator],
    snapshot: str,
    url: str,
    model: Model | str | None,
) -> tuple[Verification, TokenUsage]:
    """Check `locators` on the open page and give the failed ones one repair.

    Returns the verification and the tokens the repair cost (none if every
    locator passed the first check).
    """
    checks = check_locators(browser_page, locators)
    failed = [check for check in checks if not check.ok]
    if not failed:
        return Verification(checks), TokenUsage()

    try:
        repair = repair_locators(
            snapshot,
            [(check.locator, check.problem or "") for check in failed],
            url=url,
            model=model,
        )
    except LLMError as error:
        # The locators that passed are still worth saving.
        return (
            Verification(checks, sent_to_repair=len(failed), repair_error=str(error)),
            error.usage,
        )

    replacements = {locator.name: locator for locator in repair.locators}
    repaired = 0
    for index, check in enumerate(checks):
        replacement = replacements.get(check.locator.name)
        if check.ok or replacement is None:
            continue
        second = check_locator(browser_page, replacement)
        # A replacement that fails too is dropped: the original stays, unverified.
        if second.ok:
            checks[index] = second
            repaired += 1
    return (
        Verification(checks, sent_to_repair=len(failed), repaired=repaired),
        repair.usage,
    )
