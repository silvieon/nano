"""The web console in a real browser, against a real runtime, daemons and API (scripted planner).

Set ``NANO_TEST_SCREENSHOTS`` to a directory to keep a picture of every view.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from harness import Cluster, free_port

pw = pytest.importorskip("playwright.sync_api")
TOKEN = "console-test-token"


@pytest.fixture
def stack(make_cluster, monkeypatch, tmp_path) -> Cluster:
    monkeypatch.setenv("NANO_INTERNAL_TOKEN", "internal-test-token")
    monkeypatch.setenv("NANO_LLM_PROVIDER", "custom")
    monkeypatch.setenv("NANO_LLM_ADAPTER", "agent_planner:AgentPlanner")
    c = make_cluster()
    (tmp_path / "ws").mkdir()
    c.add_daemon("shell", ["-m", "nano_shell"], env={
        "NANO_SPACE": str(tmp_path / "space"), "NANO_SHELL_WORKSPACE": str(tmp_path / "ws")})
    c.add_daemon("memory", ["-m", "nano_memory"])
    c.runtime_port = free_port()
    addr = f"127.0.0.1:{c.runtime_port}"
    c.add_daemon("agents", ["-m", "nano_agents"], env={"NANO_AGENTS_RUNTIME_ADDR": addr})
    c.add_daemon("schedule", ["-m", "nano_schedule"], env={"NANO_SCHEDULE_RUNTIME_ADDR": addr})
    c.start_runtime()
    c.start_api(NANO_API_TOKEN=TOKEN)
    return c


@pytest.fixture
def page():
    with pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except pw.Error as e:
            pytest.skip(f"no browser: {e}")
        context = browser.new_context(viewport={"width": 1200, "height": 850})
        page = context.new_page()
        page.set_default_timeout(20_000)
        yield page
        browser.close()


def shot(page, name: str) -> None:
    if folder := os.environ.get("NANO_TEST_SCREENSHOTS"):
        page.screenshot(path=str(Path(folder) / f"{name}.png"))


def get(c: Cluster, path: str) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{c.api.port}{path}", headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def test_console(stack, page):
    problems: list[str] = []
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.on("console", lambda m: problems.append(m.text) if m.type == "error" and "401" not in m.text else None)
    expect = pw.expect

    # signing in
    page.goto(f"http://127.0.0.1:{stack.api.port}/")
    page.fill("#signin-token", "wrong")
    page.click("#signin-form button")
    expect(page.locator("#signin-error")).to_have_text("That token was not accepted.")
    expect(page.locator("#app")).to_be_hidden()
    shot(page, "signin")
    page.fill("#signin-token", TOKEN)
    page.click("#signin-form button")
    expect(page.locator("#view-chat")).to_be_visible()

    area = page.locator("main").bounding_box()
    assert area["x"] == 250 and area["width"] == 950 and area["height"] == 850

    # a chat turn that starts a sub-agent
    page.fill("#input", "write a greeting with greeter")
    page.keyboard.press("Enter")
    expect(page.locator(".msg.assistant .body")).not_to_be_empty(timeout=60_000)
    expect(page.locator(".msg-foot")).to_contain_text("3,000 tokens, 2 model calls")
    expect(page.locator(".step")).to_contain_text("agents.run")
    shot(page, "chat")
    page.reload()
    expect(page.locator(".msg.user")).to_have_text("write a greeting with greeter")

    # what every layer did, from the message it led to
    page.click(".msg-foot a")
    expect(page.locator("#run-head")).to_contain_text("write a greeting with greeter")
    expect(page.locator("#run-head")).to_contain_text("done")
    rows = page.locator("#run-actions .action")
    expect(rows.first).to_contain_text("orchestrator")
    expect(rows.first).to_contain_text("TurnDecision")
    expect(rows.last).to_contain_text("TurnResult")
    expect(page.locator(".action.sub").first).to_contain_text("Job")
    refused = page.locator(".action.refused")
    expect(refused).to_have_count(1)
    refused.locator("summary").first.click()
    expect(refused).to_contain_text("JOB_NOT_DONE")
    page.locator(".action.sub", has_text="shell.run").last.locator("summary").first.click()
    expect(page.locator(".action.sub .call").last).to_contain_text("exit_code")
    page.wait_for_timeout(2500)
    expect(refused.locator("td").first).to_be_visible()  # polling leaves it open
    shot(page, "activity-run")
    page.select_option("#run-who", "greeter")
    expect(page.locator(".action:not(.sub)")).to_have_count(0)
    page.check("#run-refused")
    expect(rows).to_have_count(1)
    page.click("#run a[href='#activity']")
    expect(page.locator("#runs-list .item")).to_have_count(1)
    shot(page, "activity")

    # the tracker
    page.click("nav a[data-view=agents]")
    agent = page.locator("#agents-list .item")
    expect(agent).to_contain_text("greeter")
    expect(agent).to_contain_text("done")
    expect(page.locator("#agents-list .from")).to_contain_text("From a chat")
    agent.locator("details[data-id=steps] summary").click()
    expect(agent.locator(".tree li").first).to_be_visible()
    page.wait_for_timeout(3500)  # a poll must not close what the user opened
    expect(agent.locator(".tree li").first).to_be_visible()
    shot(page, "agents")

    # scheduled tasks
    page.click("nav a[data-view=scheduled]")
    page.click("#schedule-new")
    page.fill("[name=name]", "Morning greeting")
    page.fill("[name=goal]", "write a greeting <img src=x onerror=alert(1)>")
    page.select_option("[name=kind]", "weekdays")
    page.fill("[name=time]", "08:30")
    shot(page, "schedule-form")
    page.click("#schedule-form button[type=submit]")
    task = page.locator("#schedule-list .item")
    expect(task).to_contain_text("morning-greeting")
    expect(task).to_contain_text("Monday to Friday at 08:30")
    expect(task.locator(".goal")).to_have_text("write a greeting <img src=x onerror=alert(1)>")
    assert get(stack, "/v1/schedules")["tasks"][0]["cron"] == "30 8 * * 1-5"
    task.get_by_role("button", name="Run now").click()
    expect(task.locator("details")).to_contain_text("done", timeout=60_000)
    task.locator("summary").click()
    expect(task.locator(".report")).to_contain_text("Installed greeter")
    run = next(r for r in get(stack, "/v1/activity")["runs"] if r["source"] == "schedule")  # no chat turn started it
    seen = get(stack, f"/v1/activity/{run['id']}")
    assert seen["run"]["request"] == "morning-greeting" and seen["run"]["state"] == "SUCCEEDED"
    assert [seen["actions"][i]["contract"] for i in (0, -1)] == ["Job", "JobResult"]
    task.get_by_role("button", name="Pause").click()
    expect(task).to_contain_text("paused")
    task.get_by_role("button", name="Edit").click()
    assert page.input_value("[name=kind]") == "weekdays" and page.input_value("[name=time]") == "08:30"
    page.select_option("[name=kind]", "cron")
    page.fill("[name=cron]", "99 * * * *")
    page.click("#schedule-form button[type=submit]")
    expect(page.locator("#schedule-error")).not_to_be_empty()
    page.click("#schedule-cancel")
    shot(page, "scheduled")
    task.get_by_role("button", name="Delete").click()
    task.get_by_role("button", name="Really delete?").click()
    expect(page.locator("#schedule-list")).to_contain_text("Nothing scheduled")
    problems[:] = [p for p in problems if "400" not in p]  # the refused cron line

    # usage: chat, sub-agents and scheduled jobs are told apart
    page.click("nav a[data-view=usage]")
    table = page.locator("#usage-body")
    expect(table).to_contain_text("scripted")
    expect(table).to_contain_text("Sub-agents")
    expect(table).to_contain_text("morning-greeting")
    page.locator(".chart g.col").last.hover()
    expect(page.locator("#tooltip")).to_contain_text("read")
    shot(page, "usage")
    page.click("nav a[data-view=tools]")
    expect(page.locator("#tools-list")).to_contain_text("schedule")
    expect(page.locator("#plans-list .item").first).to_be_visible()
    assert "usage_add" not in page.locator("#plans-list").text_content()
    shot(page, "tools")

    # narrow and dark
    page.set_viewport_size({"width": 390, "height": 800})
    page.emulate_media(color_scheme="dark")
    page.click("#menu")
    page.click("nav a[data-view=usage]")
    expect(page.locator(".chart svg")).to_be_visible()
    page.wait_for_timeout(400)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    shot(page, "usage-phone-dark")
    page.goto(page.url.split("#")[0] + "#agents")
    expect(page.locator("#agents-list .item").first).to_be_visible()
    shot(page, "agents-phone-dark")

    # signing out forgets the token
    page.click("#menu")
    page.click("#signout")
    page.check("#signout-chats")
    page.click("#signout-dlg button[value=ok]")
    expect(page.locator("#signin")).to_be_visible()
    assert page.evaluate("Object.keys(localStorage)") == []
    assert not problems


def test_stopping_an_agent(stack, page):
    page.goto(f"http://127.0.0.1:{stack.api.port}/ui/#token={TOKEN}")
    page.wait_for_selector("#view-chat")
    assert TOKEN not in page.url
    req = urllib.request.Request(
        f"http://127.0.0.1:{stack.api.port}/v1/plans", method="POST",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        data=json.dumps({"plan": {"tasks": [{"id": "a", "service": "agents", "operation": "run", "arguments": {
            "name": "sleeper", "goal": "sleep forever"}}]}}).encode())
    urllib.request.urlopen(req, timeout=20).close()
    page.click("nav a[data-view=agents]")
    agent = page.locator("#agents-list .item")
    pw.expect(agent).to_contain_text("running")
    pw.expect(agent.locator(".tree li")).to_have_count(1)
    shot(page, "agent-running")
    agent.get_by_role("button", name="Stop").click()
    agent.get_by_role("button", name="Really stop?").click()
    pw.expect(agent).to_contain_text("stopped")


def test_foreign_requests_are_refused(stack):
    for path in ("/v1/agents", "/v1/activity", "/v1/activity/chat-1", "/v1/usage", "/v1/schedules", f"/v1/services?access_token={TOKEN}"):
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"http://127.0.0.1:{stack.api.port}{path}", timeout=10)
        assert e.value.code == 401, path


def test_the_handoffs_of_a_researched_job(make_cluster, monkeypatch, tmp_path, page):
    from test_agents import researched_stack

    problems: list[str] = []
    page.on("pageerror", lambda e: problems.append(str(e)))
    with researched_stack(make_cluster, monkeypatch, tmp_path) as (c, _ws, url):
        page.goto(f"http://127.0.0.1:{c.api.port}/")
        page.fill("#input", "please write a page about otters")
        page.keyboard.press("Enter")
        page.locator(".msg-foot a").click(timeout=60_000)
        for actor, contract, text in (
                ("router", "Route", "make"), ("researcher", "Selection", "1 sentence kept"),
                ("researcher", "Notes", "1 note from 1 page"), ("writer", "Draft", "otters.md, 6 words"),
                ("page", "Revision", "NUMBER_NOT_IN_NOTES")):
            row = page.locator(".action", has=page.locator(f".who:text-is('{actor}')")).filter(
                has=page.locator(f"code:text-is('{contract}')")).first
            pw.expect(row).to_contain_text(text)
        review = page.locator(".action", has=page.locator("code:text-is('Review')")).first
        review.locator("summary").first.click()
        pw.expect(review).to_contain_text("Sea otters dive for eight minutes.")
        pw.expect(review).to_contain_text("supported")
        notes = page.locator(".action", has=page.locator("code:text-is('Notes')"))
        notes.locator("summary").first.click()
        pw.expect(notes.locator("a")).to_have_attribute("href", f"{url}/otters")
        shot(page, "activity-layers")
        page.set_viewport_size({"width": 390, "height": 800})
        page.emulate_media(color_scheme="dark")
        page.wait_for_timeout(400)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        shot(page, "activity-phone-dark")
    assert not problems
