"""Checks a saved page.json against the live page. No LLM: it costs no tokens.

This is the flow behind `testwise locators --check`. It tells that a locator
broke before the tests that use it fail. It does not write anything: the caller
decides whether to save the updated page.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from playwright.sync_api import Page, StorageState

from .explorer import DEFAULT_TIMEOUT, open_page
from .explorer.snapshot_filter import Node, parse_snapshot
from .locators import LocatorCheck, PageContext, build_locator, check_locators

# An option belongs to its list, which is the element a test acts on.
_NOT_REPORTED = frozenset({"option"})

# Counts the elements that no working locator points to. A locator by text can
# point to an element inside the control (the <span> of a button), so that
# control counts as covered too.
_COUNT_UNCOVERED = """
(elements, covered) => elements.filter(
  element => !covered.some(other => other === element || element.contains(other))
).length
"""


@dataclass(frozen=True)
class UncoveredElement:
    """An interactive element of the page that no working locator points to."""

    role: str
    name: str
    count: int = 1  # How many elements of the page share this role and name.

    def __str__(self) -> str:
        times = f" (x{self.count})" if self.count > 1 else ""
        return f'{self.role} "{self.name}"{times}'


@dataclass(frozen=True)
class PageCheck:
    """Result of checking one page.json against its page."""

    # The page with the status and last_verified of every locator updated.
    page: PageContext
    # One per locator of the page, in the same order.
    checks: list[LocatorCheck]
    uncovered: list[UncoveredElement]

    def count(self, result: str) -> int:
        """How many locators ended as `result`: "ok", "broken" or "ambiguous"."""
        return sum(check.result == result for check in self.checks)

    @property
    def passed(self) -> bool:
        """True when every locator matched exactly one element."""
        return all(check.ok for check in self.checks)

    def as_dict(self) -> dict:
        """Plain data for `--json`: only strings, numbers and lists."""
        return {
            "name": self.page.name,
            "url": self.page.url,
            "passed": self.passed,
            "summary": {
                "ok": self.count("ok"),
                "broken": self.count("broken"),
                "ambiguous": self.count("ambiguous"),
                "new_elements": len(self.uncovered),
            },
            "locators": [
                {
                    "name": check.locator.name,
                    "strategy": check.locator.strategy.value,
                    "role": check.locator.role,
                    "value": check.locator.value,
                    "matches": check.matches,
                    "result": check.result,
                    "error": check.error,
                }
                for check in self.checks
            ],
            "new_elements": [
                {"role": element.role, "name": element.name, "count": element.count}
                for element in self.uncovered
            ],
        }


def check_page(
    page: PageContext,
    *,
    storage_state: str | Path | StorageState | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    check_status: bool = True,
    check_login: bool = True,
) -> PageCheck:
    """Open the URL of `page` and try every one of its locators there.

    A locator that matches exactly one element is "ok" and gets a new
    `last_verified`; one that matches none or several is "broken". The page
    is also searched for interactive elements that no working locator covers.

    Raises ExploreError if the page cannot be opened, and LoginRequiredError if
    it needs a session.
    """
    with open_page(
        page.url,
        storage_state=storage_state,
        timeout=timeout,
        check_status=check_status,
        check_login=check_login,
    ) as browser_page:
        checks = check_locators(browser_page, page.locators)
        uncovered = find_uncovered(browser_page, checks)

    now = datetime.now(UTC)
    updated = page.model_copy(
        update={"locators": [check.as_checked(now) for check in checks]}
    )
    return PageCheck(page=updated, checks=checks, uncovered=uncovered)


def find_uncovered(
    browser_page: Page, checks: list[LocatorCheck]
) -> list[UncoveredElement]:
    """Interactive elements of the page that no working locator points to.

    Only elements with an accessible name are reported: without one there is
    no reliable way to tell the user which element it is.
    """
    covered = [
        build_locator(browser_page, check.locator).element_handle()
        for check in checks
        if check.ok
    ]
    snapshot = browser_page.locator("body").aria_snapshot()

    uncovered = []
    for role, name in _interactive_elements(parse_snapshot(snapshot)):
        # The role comes from the snapshot of this same page, so it is valid.
        elements = browser_page.get_by_role(cast(Any, role), name=name, exact=True)
        count = elements.evaluate_all(_COUNT_UNCOVERED, covered)
        if count:
            uncovered.append(UncoveredElement(role, name, count))
    return uncovered


def _interactive_elements(nodes: list[Node]) -> list[tuple[str, str]]:
    """Distinct (role, name) of the interactive elements, in page order."""
    found: dict[tuple[str, str], None] = {}

    def walk(node: Node) -> None:
        if node.is_interactive and node.name and node.role not in _NOT_REPORTED:
            found[(node.role, node.name)] = None
        for child in node.children:
            walk(child)

    for node in nodes:
        walk(node)
    return list(found)
