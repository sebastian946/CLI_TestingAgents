"""Tests of `testwise locators --check`: a real browser, and never an LLM.

The page under test is an HTML file that each test can rewrite, to simulate a
site that changed after its page.json was generated.
"""

import json
from datetime import UTC, datetime

import pytest
from typer.testing import CliRunner

from testwise.checker import check_page
from testwise.cli import app
from testwise.locators import Locator, LocatorStatus, PageContext
from testwise.storage import load_page, save_page

runner = CliRunner()

PAGE = """<!doctype html>
<html lang="en">
  <head><meta charset="utf-8" /><title>Login</title></head>
  <body>
    <h1>Welcome</h1>
    <label for="user">Username</label>
    <input id="user" type="text" />
    {body}
  </body>
</html>
"""
LOGIN_BUTTON = "<button>Log in</button>"

USERNAME = {"name": "username_input", "strategy": "label", "value": "Username"}
LOGIN = {
    "name": "login_button",
    "strategy": "role",
    "role": "button",
    "value": "Log in",
}
HEADING = {
    "name": "welcome_heading",
    "strategy": "role",
    "role": "heading",
    "value": "Welcome",
}


@pytest.fixture
def live_page(project):
    """Write the page under test. Call it again to change the site."""
    file = project / "site" / "login.html"
    file.parent.mkdir()

    def write(body: str = LOGIN_BUTTON) -> str:
        file.write_text(PAGE.format(body=body), encoding="utf-8")
        return file.as_uri()

    return write


def save(url: str, *locators: dict, name: str = "login") -> PageContext:
    page = PageContext(
        name=name,
        url=url,
        captured_at=datetime(2026, 11, 1, tzinfo=UTC),
        locators=[Locator(**fields) for fields in locators],
    )
    save_page(page)
    return page


def check(*arguments: str):
    return runner.invoke(app, ["locators", "--check", *arguments])


def row(result, name: str) -> list[str]:
    line = next(line for line in result.stdout.splitlines() if line.startswith(name))
    return line.split()


# --- The flow, without the command ------------------------------------------


def test_check_page_writes_nothing(project, live_page):
    page = save(live_page(), USERNAME, LOGIN)
    before = (project / ".testwise" / "pages" / "login.page.json").read_bytes()

    result = check_page(page)

    assert result.passed
    assert [item.status for item in result.page.locators] == [LocatorStatus.OK] * 2
    # The page given is not changed either: the result is a copy.
    assert all(item.status is LocatorStatus.UNVERIFIED for item in page.locators)
    assert (project / ".testwise" / "pages" / "login.page.json").read_bytes() == before


# --- One page ---------------------------------------------------------------


def test_locators_that_still_work_are_ok(project, live_page):
    save(live_page(), USERNAME, LOGIN, HEADING)

    result = check("login")

    assert result.exit_code == 0, result.output
    assert row(result, "login_button")[-2:] == ["1", "ok"]
    assert "3 ok, 0 broken, 0 ambiguous." in result.stdout
    page = load_page("login")
    assert all(item.status is LocatorStatus.OK for item in page.locators)
    assert all(item.last_verified is not None for item in page.locators)


def test_renamed_button_is_reported_as_broken(project, live_page):
    save(live_page(), USERNAME, LOGIN)
    assert check("login").exit_code == 0
    verified_before = load_page("login").locator("login_button").last_verified

    # The site changes: the button gets another name.
    live_page("<button>Sign in</button>")
    result = check("login")

    assert result.exit_code == 1
    assert row(result, "login_button")[-2:] == ["0", "broken"]
    assert row(result, "username_input")[-2:] == ["1", "ok"]
    assert "1 ok, 1 broken, 0 ambiguous." in result.stdout
    button = load_page("login").locator("login_button")
    assert button.status is LocatorStatus.BROKEN
    # It still tells when the locator last worked.
    assert button.last_verified == verified_before
    assert load_page("login").locator("username_input").status is LocatorStatus.OK


def test_locator_that_matches_several_elements_is_ambiguous(project, live_page):
    save(live_page(LOGIN_BUTTON + LOGIN_BUTTON), LOGIN)

    result = check("login")

    assert result.exit_code == 1
    assert row(result, "login_button")[-2:] == ["2", "ambiguous"]
    assert "0 ok, 0 broken, 1 ambiguous." in result.stdout
    assert load_page("login").locator("login_button").status is LocatorStatus.BROKEN


def test_fixed_page_makes_the_locator_ok_again(project, live_page):
    save(live_page("<button>Sign in</button>"), LOGIN)
    assert check("login").exit_code == 1

    live_page()
    result = check("login")

    assert result.exit_code == 0
    assert load_page("login").locator("login_button").status is LocatorStatus.OK


def test_invalid_locator_is_broken_and_does_not_stop_the_check(project, live_page):
    bad = {"name": "bad_selector", "strategy": "css", "value": "div["}
    save(live_page(), bad, LOGIN)

    result = check("login")

    assert result.exit_code == 1
    assert row(result, "bad_selector")[-2:] == ["invalid", "broken"]
    assert row(result, "login_button")[-2:] == ["1", "ok"]
    assert "Traceback" not in result.output


def test_check_reports_zero_tokens_and_needs_no_configuration(project, live_page):
    # The project has no .env: no model and no API key.
    save(live_page(), LOGIN)

    result = check("login")

    assert result.exit_code == 0
    assert "Tokens used: 0" in result.stdout
    assert "Incomplete configuration" not in result.output


def test_dry_run_checks_without_updating_the_file(project, live_page):
    save(live_page(), LOGIN)
    file = project / ".testwise" / "pages" / "login.page.json"
    before = file.read_bytes()

    result = check("login", "--dry-run")

    assert result.exit_code == 0
    assert row(result, "login_button")[-1] == "ok"
    assert file.read_bytes() == before


# --- New elements -----------------------------------------------------------


def test_new_interactive_elements_are_listed(project, live_page):
    save(live_page(), USERNAME, LOGIN)

    live_page(LOGIN_BUTTON + '<a href="/reset">Forgot password?</a>')
    result = check("login")

    assert "Elements of the page that no locator covers (1):" in result.stdout
    assert '- link "Forgot password?"' in result.stdout
    # A new element is information, not a failure.
    assert result.exit_code == 0


def test_covered_elements_are_not_listed(project, live_page):
    save(live_page(), USERNAME, LOGIN)

    result = check("login")

    assert "no locator covers" not in result.stdout


def test_element_covered_by_a_text_locator_inside_it_is_not_listed(project, live_page):
    by_text = {"name": "login_button", "strategy": "text", "value": "Log in"}
    save(live_page("<button><span>Log in</span></button>"), USERNAME, by_text)

    result = check("login")

    assert result.exit_code == 0
    assert "no locator covers" not in result.stdout


def test_element_of_a_broken_locator_counts_as_not_covered(project, live_page):
    save(live_page("<button>Sign in</button>"), USERNAME, LOGIN)

    result = check("login")

    assert '- button "Sign in"' in result.stdout


def test_repeated_new_elements_are_grouped(project, live_page):
    save(live_page("<button>Add</button>" * 3), USERNAME)

    result = check("login")

    assert '- button "Add" (x3)' in result.stdout


def test_long_lists_of_new_elements_are_cut_in_the_table(project, live_page):
    links = "".join(f'<a href="/p{i}">Product {i}</a>' for i in range(20))
    save(live_page(links), USERNAME)

    result = check("login")

    assert "no locator covers (20):" in result.stdout
    assert '- link "Product 14"' in result.stdout
    assert '- link "Product 15"' not in result.stdout
    assert "... and 5 more. Use --json to see all of them." in result.stdout


# --- Several pages ----------------------------------------------------------


def test_all_checks_every_saved_page(project, live_page):
    url = live_page()
    save(url, LOGIN, name="login")
    save(url, HEADING, name="home")
    save(url, {**LOGIN, "value": "Sign in"}, name="signup")

    result = check("--all")

    assert result.exit_code == 1
    for name in ("home", "login", "signup"):
        assert f"Checking {name} ..." in result.stdout
    assert "Checked 3 pages: 2 passed, 1 with problems." in result.stdout
    assert load_page("home").locator("welcome_heading").status is LocatorStatus.OK
    assert load_page("signup").locator("login_button").status is LocatorStatus.BROKEN


def test_all_passes_when_every_page_passes(project, live_page):
    url = live_page()
    save(url, LOGIN, name="login")
    save(url, HEADING, name="home")

    result = check("--all")

    assert result.exit_code == 0
    assert "Checked 2 pages: 2 passed, 0 with problems." in result.stdout


def test_all_goes_on_after_a_page_that_cannot_be_opened(project, live_page):
    save(live_page(), LOGIN, name="login")
    save((project / "missing.html").as_uri(), LOGIN, name="gone")

    result = check("--all")

    assert result.exit_code == 1
    assert "gone: Could not explore" in result.output
    assert load_page("login").locator("login_button").status is LocatorStatus.OK


def test_all_without_saved_pages_is_an_error(project):
    result = check("--all")

    assert result.exit_code == 1
    assert "There are no saved pages to check" in result.output


# --- JSON -------------------------------------------------------------------


def test_json_output_can_be_read_by_another_tool(project, live_page):
    save(live_page("<button>Sign in</button>"), USERNAME, LOGIN)

    result = check("login", "--json")

    assert result.exit_code == 1
    # The standard output is the JSON and nothing else.
    data = json.loads(result.stdout)
    assert data["passed"] is False
    assert data["tokens_used"] == 0
    (page,) = data["pages"]
    assert page["name"] == "login"
    assert page["url"].startswith("file://")
    assert page["error"] is None
    assert page["summary"] == {
        "ok": 1,
        "broken": 1,
        "ambiguous": 0,
        "new_elements": 1,
    }
    by_name = {item["name"]: item for item in page["locators"]}
    assert by_name["username_input"] == {
        "name": "username_input",
        "strategy": "label",
        "role": None,
        "value": "Username",
        "matches": 1,
        "result": "ok",
        "error": None,
    }
    assert by_name["login_button"]["result"] == "broken"
    assert by_name["login_button"]["matches"] == 0
    assert page["new_elements"] == [{"role": "button", "name": "Sign in", "count": 1}]


def test_json_with_all_has_one_entry_per_page(project, live_page):
    url = live_page()
    save(url, LOGIN, name="login")
    save(url, HEADING, name="home")

    result = check("--all", "--json")

    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["passed"] is True
    assert [page["name"] for page in data["pages"]] == ["home", "login"]


def test_json_reports_a_page_that_could_not_be_checked(project):
    result = check("nothing", "--json")

    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["passed"] is False
    assert "No saved page named 'nothing'" in data["pages"][0]["error"]


# --- Wrong use --------------------------------------------------------------


def test_unknown_page_is_reported(project):
    result = check("nothing")

    assert result.exit_code == 1
    assert "No saved page named 'nothing'" in result.output


def test_check_needs_a_name_or_all(project, live_page):
    save(live_page(), LOGIN)

    result = check()

    assert result.exit_code == 1
    assert "Give the name of the page to check, or --all" in result.output
    assert "Saved pages: login." in result.output


def test_name_and_all_together_are_rejected(project):
    result = check("login", "--all")

    assert result.exit_code == 1
    assert "not both" in result.output


def test_all_and_json_need_check(project):
    for option in ("--all", "--json"):
        result = runner.invoke(app, ["locators", "https://example.com", option])

        assert result.exit_code == 1
        assert "only used with --check" in result.output


def test_page_behind_a_login_tells_how_to_log_in(project, site):
    heading = {**HEADING, "value": "Welcome back"}
    save(f"{site}/account", heading, name="account")

    result = check("account")

    assert result.exit_code == 1
    assert "This page requires logging in." in result.output
    assert f"testwise auth {site}/account" in result.output
    # The file is left as it was.
    saved = load_page("account").locator("welcome_heading")
    assert saved.status is LocatorStatus.UNVERIFIED
