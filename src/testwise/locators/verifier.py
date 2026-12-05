"""Checks locators against a real page. Plain code: no LLM and no tokens.

A locator is only trusted when it finds exactly one element. Finding none means
that the element is not there; finding several means that a test using it could
act on the wrong one.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from .builder import build_locator
from .models import Locator, LocatorStatus


@dataclass(frozen=True)
class LocatorCheck:
    """What happened when a locator was tried on the page."""

    locator: Locator
    matches: int
    # Set when Playwright rejected the locator, e.g. a CSS selector with a typo.
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.matches == 1

    @property
    def problem(self) -> str | None:
        """Why the locator cannot be trusted, or None if it is fine."""
        if self.error is not None:
            return f"it is not a valid locator: {self.error}"
        if self.matches == 0:
            return "it matches no element on the page"
        if self.matches > 1:
            return (
                f"it matches {self.matches} elements on the page and it must "
                "match exactly one"
            )
        return None

    @property
    def result(self) -> str:
        """One word for reports: "ok", "broken" (no match) or "ambiguous"."""
        if self.ok:
            return "ok"
        return "ambiguous" if self.error is None and self.matches > 1 else "broken"

    def as_checked(self, now: datetime | None = None) -> Locator:
        """The locator after a later check of a page.json that already exists.

        A locator that does not match exactly one element is "broken". Its
        `last_verified` is kept: it tells when the locator last worked.
        """
        if self.ok:
            update = {
                "status": LocatorStatus.OK,
                "last_verified": now or datetime.now(UTC),
            }
        else:
            update = {"status": LocatorStatus.BROKEN}
        return self.locator.model_copy(update=update)

    def as_saved(self, now: datetime | None = None) -> Locator:
        """The locator with the status this check gives it.

        Only a locator that matched exactly one element is ever marked "ok".
        """
        if self.ok:
            update = {
                "status": LocatorStatus.OK,
                "last_verified": now or datetime.now(UTC),
            }
        else:
            update = {"status": LocatorStatus.UNVERIFIED, "last_verified": None}
        return self.locator.model_copy(update=update)


def check_locator(page: Page, locator: Locator) -> LocatorCheck:
    """Count the elements that `locator` finds on `page`, as it is right now."""
    try:
        return LocatorCheck(locator, build_locator(page, locator).count())
    except PlaywrightError as error:
        return LocatorCheck(locator, 0, error=_first_line(error.message))


def check_locators(page: Page, locators: list[Locator]) -> list[LocatorCheck]:
    """Check every locator on `page`. The result keeps the order of `locators`."""
    return [check_locator(page, locator) for locator in locators]


def _first_line(message: str) -> str:
    lines = message.strip().splitlines()
    return lines[0] if lines else "unknown error"
