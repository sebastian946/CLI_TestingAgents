"""Verification of locators against the real page, and the single repair call.

A real browser on a local page, with a simulated LLM.
"""

import json
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest
from fakes import ScriptedModel
from playwright.sync_api import sync_playwright
from typer.testing import CliRunner

from testwise import pipeline
from testwise.cli import app
from testwise.llm import LLMError, TokenUsage, repair_locators
from testwise.locators import (
    Locator,
    LocatorCheck,
    LocatorStatus,
    check_locator,
    check_locators,
)
from testwise.pipeline import generate_page

runner = CliRunner()
FIXTURE = Path(__file__).parent / "fixtures" / "verify_page.html"
SNAPSHOT = '- heading "Products"\n- button "Add to cart"\n- link "Cart"'

# Locators for tests/fixtures/verify_page.html, which has two "Add to cart"
# buttons, one heading "Products" and one link "Cart".
HEADING = {
    "name": "products_heading",
    "strategy": "role",
    "role": "heading",
    "value": "Products",
}
CART_LINK = {"name": "cart_link", "strategy": "role", "role": "link", "value": "Cart"}
# Matches two buttons.
AMBIGUOUS = {
    "name": "add_backpack_button",
    "strategy": "role",
    "role": "button",
    "value": "Add to cart",
}
# Matches nothing: "Cart" is on the page, but it is a link and not a button.
MISSING = {"name": "cart_button", "strategy": "role", "role": "button", "value": "Cart"}
# What a good repair of AMBIGUOUS looks like.
FIXED = {"name": "add_backpack_button", "strategy": "test_id", "value": "add-backpack"}


def locator(fields: dict) -> Locator:
    return Locator(**fields)


def statuses(generated) -> dict[str, str]:
    return {item.name: item.status.value for item in generated.page.locators}


def repair_prompt(scripted: ScriptedModel) -> str:
    """The user message of the second request: the repair."""
    messages, _ = scripted.requests[1]
    return str(messages[0].parts[0].content)


# --- Checking one locator, without any LLM ----------------------------------


@pytest.fixture
def browser_page():
    # Not shared by the module: Playwright allows one sync session per thread,
    # and the tests of the flow below open their own.
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_content(FIXTURE.read_text(encoding="utf-8"))
        yield page
        browser.close()


def test_one_match_is_ok(browser_page):
    check = check_locator(browser_page, locator(HEADING))

    assert check.matches == 1
    assert check.ok
    assert check.problem is None


def test_no_match_is_not_found(browser_page):
    check = check_locator(browser_page, locator(MISSING))

    assert check.matches == 0
    assert not check.ok
    assert check.problem == "it matches no element on the page"


def test_several_matches_are_ambiguous(browser_page):
    check = check_locator(browser_page, locator(AMBIGUOUS))

    assert check.matches == 2
    assert not check.ok
    assert "it matches 2 elements" in check.problem
    assert "exactly one" in check.problem


def test_locator_rejected_by_playwright_is_reported_not_raised(browser_page):
    broken = Locator(name="broken", strategy="css", value="div[")

    check = check_locator(browser_page, broken)

    assert not check.ok
    assert check.problem.startswith("it is not a valid locator: ")
    assert "\n" not in check.problem


def test_checks_keep_the_order_of_the_locators(browser_page):
    checks = check_locators(
        browser_page, [locator(MISSING), locator(HEADING), locator(AMBIGUOUS)]
    )

    assert [check.matches for check in checks] == [0, 1, 2]


def test_only_one_match_is_saved_as_ok():
    now = datetime(2026, 11, 30, tzinfo=UTC)

    passed = LocatorCheck(locator(HEADING), 1).as_saved(now)
    assert passed.status is LocatorStatus.OK
    assert passed.last_verified == now

    for matches in (0, 2, 7):
        failed = LocatorCheck(locator(AMBIGUOUS), matches).as_saved(now)
        assert failed.status is LocatorStatus.UNVERIFIED
        assert failed.last_verified is None


def test_a_rejected_locator_is_never_saved_as_ok():
    check = LocatorCheck(locator(HEADING), 1, error="bad selector")

    assert check.as_saved().status is LocatorStatus.UNVERIFIED


# --- The repair request -----------------------------------------------------


def test_repair_sends_every_failed_locator_with_its_reason_in_one_request():
    scripted = ScriptedModel([FIXED])
    failed = [
        (locator(AMBIGUOUS), "it matches 2 elements on the page"),
        (locator(MISSING), "it matches no element on the page"),
    ]

    result = repair_locators(SNAPSHOT, failed, url="http://shop/", model=scripted.model)

    assert len(scripted.requests) == 1
    prompt = scripted.first_prompt
    assert "Page URL: http://shop/" in prompt
    assert SNAPSHOT in prompt
    assert '"name":"add_backpack_button"' in prompt
    assert "it matches 2 elements on the page" in prompt
    assert '"name":"cart_button"' in prompt
    assert "it matches no element on the page" in prompt
    assert [item.name for item in result.locators] == ["add_backpack_button"]
    assert result.locators[0].strategy == "test_id"
    assert result.usage.requests == 1


def test_repair_prompt_starts_like_the_first_request():
    # Same prefix as the generation request, so the provider can reuse it.
    scripted = ScriptedModel([FIXED])

    repair_locators(
        SNAPSHOT, [(locator(AMBIGUOUS), "x")], url="http://shop/", model=scripted.model
    )

    start = f"Page URL: http://shop/\n\nAccessibility snapshot:\n\n{SNAPSHOT}"
    assert scripted.first_prompt.startswith(start)


def test_repair_keeps_only_replacements_of_the_failed_locators():
    other = {"name": "something_else", "strategy": "text", "value": "Cart"}
    again = {"name": "add_backpack_button", "strategy": "css", "value": "li button"}
    scripted = ScriptedModel([other, FIXED, again])

    result = repair_locators(
        SNAPSHOT, [(locator(AMBIGUOUS), "x")], model=scripted.model
    )

    assert len(result.locators) == 1
    assert result.locators[0].value == "add-backpack"


def test_replacements_come_back_unverified():
    claimed = {**FIXED, "status": "ok", "last_verified": "2026-01-01T00:00:00Z"}
    scripted = ScriptedModel([claimed])

    result = repair_locators(
        SNAPSHOT, [(locator(AMBIGUOUS), "x")], model=scripted.model
    )

    assert result.locators[0].status is LocatorStatus.UNVERIFIED
    assert result.locators[0].last_verified is None


def test_malformed_repair_is_not_sent_back_to_the_model():
    scripted = ScriptedModel([{"name": "not valid"}])

    with pytest.raises(LLMError) as raised:
        repair_locators(SNAPSHOT, [(locator(AMBIGUOUS), "x")], model=scripted.model)

    assert "did not return valid replacements" in str(raised.value)
    assert len(scripted.requests) == 1
    assert raised.value.usage.requests == 1


def test_repair_needs_something_to_repair():
    scripted = ScriptedModel([FIXED])

    with pytest.raises(ValueError):
        repair_locators(SNAPSHOT, [], model=scripted.model)

    assert scripted.requests == []


def test_usages_add_up():
    total = TokenUsage(100, 20, 1) + TokenUsage(50, 5, 1)

    assert total == TokenUsage(150, 25, 2)


# --- The flow ---------------------------------------------------------------


def test_locators_that_match_once_are_ok_without_an_extra_call(site):
    scripted = ScriptedModel([HEADING, CART_LINK])

    generated = generate_page(f"{site}/verify_page.html", model=scripted.model)

    assert statuses(generated) == {"products_heading": "ok", "cart_link": "ok"}
    assert all(item.last_verified is not None for item in generated.page.locators)
    assert len(scripted.requests) == 1
    assert generated.usage.requests == 1
    assert generated.verification.sent_to_repair == 0


def test_ambiguous_locator_is_fixed_by_the_model(site):
    scripted = ScriptedModel([HEADING, AMBIGUOUS], [FIXED])

    generated = generate_page(f"{site}/verify_page.html", model=scripted.model)

    assert statuses(generated) == {
        "products_heading": "ok",
        "add_backpack_button": "ok",
    }
    fixed = generated.page.locator("add_backpack_button")
    assert fixed.strategy == "test_id"
    assert fixed.value == "add-backpack"
    assert generated.verification.repaired == 1
    assert len(scripted.requests) == 2
    assert generated.usage.requests == 2
    # The order of the page is kept.
    assert [item.name for item in generated.page.locators] == [
        "products_heading",
        "add_backpack_button",
    ]


def test_the_model_is_told_why_each_locator_failed(site):
    scripted = ScriptedModel([HEADING, AMBIGUOUS, MISSING], [FIXED])

    generate_page(f"{site}/verify_page.html", model=scripted.model)

    prompt = repair_prompt(scripted)
    assert '"name":"add_backpack_button"' in prompt
    assert "it matches 2 elements on the page" in prompt
    assert '"name":"cart_button"' in prompt
    assert "it matches no element on the page" in prompt
    # Locators that passed are not sent again.
    assert "products_heading" not in prompt


def test_replacement_that_is_still_ambiguous_stays_unverified(site):
    still_ambiguous = {
        "name": "add_backpack_button",
        "strategy": "text",
        "value": "Add to cart",
    }
    scripted = ScriptedModel([HEADING, AMBIGUOUS], [still_ambiguous])

    generated = generate_page(f"{site}/verify_page.html", model=scripted.model)

    assert statuses(generated) == {
        "products_heading": "ok",
        "add_backpack_button": "unverified",
    }
    kept = generated.page.locator("add_backpack_button")
    # The original is kept: a replacement is only accepted when it works.
    assert kept.strategy == "role"
    assert kept.last_verified is None
    assert generated.verification.repaired == 0
    assert generated.verification.unverified == 1


def test_locator_the_model_cannot_fix_stays_unverified(site):
    # The model leaves the missing locator out of its repair.
    scripted = ScriptedModel([HEADING, MISSING], [])

    generated = generate_page(f"{site}/verify_page.html", model=scripted.model)

    assert statuses(generated) == {
        "products_heading": "ok",
        "cart_button": "unverified",
    }
    assert len(scripted.requests) == 2


def test_never_more_than_one_extra_call_per_page(site):
    # Several failures, and a repair that fails again: still two requests.
    scripted = ScriptedModel([AMBIGUOUS, MISSING, HEADING], [AMBIGUOUS, MISSING])

    generated = generate_page(f"{site}/verify_page.html", model=scripted.model)

    assert len(scripted.requests) == 2
    assert generated.usage.requests == 2
    assert generated.verification.sent_to_repair == 2
    assert statuses(generated) == {
        "add_backpack_button": "unverified",
        "cart_button": "unverified",
        "products_heading": "ok",
    }


def test_failed_repair_keeps_the_locators_and_counts_its_tokens(site):
    scripted = ScriptedModel([HEADING, AMBIGUOUS], [{"name": "not valid"}])

    generated = generate_page(f"{site}/verify_page.html", model=scripted.model)

    assert statuses(generated) == {
        "products_heading": "ok",
        "add_backpack_button": "unverified",
    }
    assert "did not return valid replacements" in generated.verification.repair_error
    assert len(scripted.requests) == 2
    assert generated.usage.requests == 2


def test_no_locator_with_zero_or_several_matches_is_ever_ok(site):
    scripted = ScriptedModel([HEADING, AMBIGUOUS, MISSING, CART_LINK], [FIXED])

    generated = generate_page(f"{site}/verify_page.html", model=scripted.model)

    for item, check in zip(
        generated.page.locators, generated.verification.checks, strict=True
    ):
        assert (item.status is LocatorStatus.OK) == (check.matches == 1)


def test_verification_reuses_the_browser_of_the_exploration(site, monkeypatch):
    opened = []
    real_open_page = pipeline.open_page

    def counting_open_page(*args, **kwargs):
        opened.append(args)
        return real_open_page(*args, **kwargs)

    monkeypatch.setattr(pipeline, "open_page", counting_open_page)
    scripted = ScriptedModel([HEADING, AMBIGUOUS], [FIXED])

    generated = generate_page(f"{site}/verify_page.html", model=scripted.model)

    assert statuses(generated)["add_backpack_button"] == "ok"
    assert len(opened) == 1


# --- The command ------------------------------------------------------------


@pytest.fixture
def fake_llm(project, monkeypatch):
    (project / ".env").write_text(
        "TESTWISE_MODEL=anthropic:claude-test\nANTHROPIC_API_KEY=sk-ant-fake\n",
        encoding="utf-8",
    )

    def install(*responses) -> ScriptedModel:
        scripted = ScriptedModel(*responses)
        monkeypatch.setattr(
            pipeline, "generate_page", partial(generate_page, model=scripted.model)
        )
        return scripted

    return install


def saved(project) -> dict:
    path = project / ".testwise" / "pages" / "verify-page.page.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_command_saves_the_status_of_every_locator(project, site, fake_llm):
    fake_llm([HEADING, AMBIGUOUS, MISSING], [FIXED])

    result = runner.invoke(app, ["locators", f"{site}/verify_page.html"])

    assert result.exit_code == 0, result.output
    by_name = {item["name"]: item for item in saved(project)["locators"]}
    assert by_name["products_heading"]["status"] == "ok"
    assert "last_verified" in by_name["products_heading"]
    assert by_name["add_backpack_button"]["status"] == "ok"
    assert by_name["add_backpack_button"]["strategy"] == "test_id"
    assert by_name["cart_button"]["status"] == "unverified"
    assert "last_verified" not in by_name["cart_button"]


def test_command_reports_the_check_and_the_extra_call(project, site, fake_llm):
    fake_llm([HEADING, AMBIGUOUS, MISSING], [FIXED])

    result = runner.invoke(app, ["locators", f"{site}/verify_page.html"])

    lines = result.output.splitlines()
    header = next(line for line in lines if line.startswith("Name"))
    assert header.split() == ["Name", "Strategy", "Target", "Matches", "Status"]
    missing = next(line for line in lines if line.startswith("cart_button"))
    assert missing.split()[-2:] == ["0", "unverified"]
    fixed = next(line for line in lines if line.startswith("add_backpack_button"))
    assert fixed.split()[-2:] == ["1", "ok"]
    assert "Checked on the page: 2 ok, 1 unverified." in result.output
    assert "2 failed the first check" in result.output
    assert "one extra call: 1 fixed." in result.output
    assert "Review them" in result.output
    assert "in 2 request(s)" in result.output


def test_command_says_nothing_about_repairs_when_all_pass(project, site, fake_llm):
    fake_llm([HEADING, CART_LINK])

    result = runner.invoke(app, ["locators", f"{site}/verify_page.html"])

    assert "Checked on the page: 2 ok, 0 unverified." in result.output
    assert "extra call" not in result.output
    assert "Review them" not in result.output
    assert "in 1 request(s)" in result.output


def test_command_still_saves_when_the_repair_fails(project, site, fake_llm):
    fake_llm([HEADING, AMBIGUOUS], [{"name": "not valid"}])

    result = runner.invoke(app, ["locators", f"{site}/verify_page.html"])

    assert result.exit_code == 0, result.output
    assert "could not be fixed" in result.output
    assert "Traceback" not in result.output
    by_name = {item["name"]: item for item in saved(project)["locators"]}
    assert by_name["products_heading"]["status"] == "ok"
    assert by_name["add_backpack_button"]["status"] == "unverified"
