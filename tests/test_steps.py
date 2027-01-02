"""Planning one tool call at a time, for small models (steps.py, recipes.py)."""

from __future__ import annotations

import json

import pytest

from nano_orchestrator import agent, chat, steps
from nano_orchestrator.catalog import ToolCatalog
from nano_orchestrator.llm import OpenAICompatibleLLM, load_llm_client
from nano_orchestrator.recipes import Done, files_to_make, next_step, recipe

S = {"type": "string"}
CATALOG = ToolCatalog.from_dict({"services": {
    "filesystem": {"operations": {
        "write": {"input_schema": {"type": "object", "required": ["path", "content"], "properties": {
            "path": S, "content": {"type": ["string", "object"]}, "encoding": S}}},
        "hash": {"input_schema": {"type": "object", "required": ["path"], "properties": {"path": S}}}}},
    "agents": {"operations": {"run": {"input_schema": {
        "type": "object", "required": ["name", "goal"], "x-nano-ask": ["files"],
        "properties": {"name": S, "goal": S, "files": {"type": "array", "items": S}, "verify": S}}}}},
}})


class Model(OpenAICompatibleLLM):
    """Answers from a list, and keeps what it was asked."""

    def __init__(self, *answers) -> None:
        super().__init__("http://localhost:1/v1", "x", "m", one_step=True)
        self.answers, self.asked = list(answers), []

    def _complete(self, payload):
        self.asked.append(payload)
        a = self.answers.pop(0)
        return a if isinstance(a, str) else json.dumps(a)


def call(tool: str, **rest):
    return {"thought": "t", "next": {"tool": tool, **rest}}


def choices(catalog=CATALOG) -> dict:
    return {c["properties"]["tool"]["const"]: c for c in steps.schema(catalog)["properties"]["next"]["anyOf"]}


def test_schema_allows_exactly_the_arguments_a_tool_has():
    c = choices()
    assert set(c) == {"filesystem.write", "filesystem.hash", "agents.run", "reply", "ask_user"}
    run = c["agents.run"]["properties"]["arguments"]
    assert run["required"] == ["name", "goal", "files"] and run["additionalProperties"] is False
    assert "verify" not in run["properties"], "tuning arguments are not offered"
    write = c["filesystem.write"]["properties"]["arguments"]
    assert write["required"] == ["path", steps.ABOUT] and set(write["properties"]) == {"path", steps.ABOUT}
    assert "filesystem.hash" not in choices(steps.shown(CATALOG))


def test_a_file_is_written_by_a_second_call_until_it_is_usable():
    good = "\\documentclass{article}\\begin{document}Otters float.\\end{document}"
    m = Model(call("filesystem.write", arguments={"path": "a.tex", steps.ABOUT: "otters"}),
              "\\documentclass{article}\\author{Your Name}\\begin{document}x\\end{document}",
              f"Sure! Here it is:\n```latex\n{good}\n```\nCompile it with pdflatex.")
    decision, plan, attempts = agent.decide_turn("CURRENT USER MESSAGE\n\npdf please\n\nNEXT\n...", m, CATALOG)
    assert plan.tasks[0].arguments == {"path": "a.tex", "content": good + "\n"} and attempts == 1
    assert "placeholder" in m.asked[2]["messages"][-1]["content"]
    assert "response_format" not in m.asked[1] and all(p["max_tokens"] for p in m.asked)


@pytest.mark.parametrize("path, text, ok", [
    ("a.md", "Otters hold hands while they sleep.", True),
    ("a.md", "Here, you can add more about otters.", False),
    ("a.md", "Lorem ipsum dolor", False),
    ("a.md", "Please put your name on the list by Friday.", True),
    ("a.tex", "\\usepackage{x}\n\\documentclass{article}\\begin{document}a\\end{document}", False),
    ("a.tex", "\\documentclass{article}\\begin{document}a", False),
    ("a.tex", "\\documentclass{article}\\usepackage[a]{geometry, otterlogos}\\begin{document}a\\end{document}", False),
    ("a.tex", "\\documentclass{article}\\usepackage[a]{geometry}\\begin{document}a\\end{document}", True),
    ("a.tex", "\\documentclass{article}\\begin{document}\\maketitle a\\end{document}", False),
    ("a.tex", "\\section{A chapter for \\input}", True),
    ("a.py", "print('hi')", True), ("a.py", "print('hi'", False),
    ("a.json", "{}", True), ("a.json", "{", False), ("a.txt", " ", False),
])
def test_unusable_text_is_noticed(path, text, ok):
    assert (steps.text_problem(path, text) == "") is ok


def test_bad_answers_are_sent_back():
    m = Model("no json", call("nope.nope", arguments={}), call("reply", message="hi"))
    decision, plan, attempts = agent.decide_turn("P", m, CATALOG)
    assert decision.message == "hi" and plan is None and attempts == 3
    assert "WAS REFUSED" in m.asked[2]["messages"][1]["content"]


def test_prompt_is_the_short_one():
    args = ([{"role": "user", "content": "x"}], agent.MemoryContext(available=True), [], CATALOG, "", "x")
    short = agent.build_turn_prompt(*args, one_step=True)
    assert "NANO TURN POLICY" not in short and "RULES" in short and short.rstrip().endswith("current user message.")
    assert "NANO TURN POLICY" in agent.build_turn_prompt(*args)


@pytest.mark.parametrize("url, planning, expected", [
    ("http://localhost:11434/v1", "", True), ("http://192.168.1.5:8000/v1", "auto", True),
    ("http://host.docker.internal:11434/v1", "", True), ("https://api.example.com/v1", "", False),
    ("https://api.example.com/v1", "steps", True), ("http://localhost:11434/v1", "graph", False),
])
def test_small_models_are_recognised_by_where_they_run(monkeypatch, url, planning, expected):
    monkeypatch.setenv("NANO_LLM_PROVIDER", "openai-compatible")
    monkeypatch.setenv("NANO_LLM_BASE_URL", url)
    monkeypatch.setenv("NANO_LLM_MODEL", "m")
    monkeypatch.setenv("NANO_LLM_PLANNING", planning)
    assert steps.wanted(load_llm_client()) is expected


def test_recipe_leads_from_step_to_step():
    how, trail = recipe("out/otters.pdf", "a page about otters"), []
    assert next_step(how, trail).startswith("shell.install with packages ['tectonic']")
    trail.append(Done("shell.install", "['tectonic']", True))
    assert next_step(how, trail).startswith("filesystem.write out/otters.tex")
    trail.append(Done("filesystem.write", "workspace:out/otters.tex", True))
    assert next_step(how, trail) == "shell.run: tectonic out/otters.tex"
    assert "did not make the file" in next_step(how, [*trail, Done("shell.run", "tectonic out/otters.tex", True)])
    trail.append(Done("shell.run", "tectonic out/otters.tex", False))
    assert "again" in next_step(how, trail)
    trail.append(Done("filesystem.write", "out/otters.tex", True))
    assert next_step(how, trail) == "shell.run: tectonic out/otters.tex"


def test_recipe_depends_on_the_kind_of_picture():
    assert recipe("a.png", "a bar chart of sales").source == "a.py"
    assert recipe("a.png", "how rain forms").source == "a.dot"
    assert recipe("a.xyz", "anything") is None and recipe("README", "anything") is None


@pytest.mark.parametrize("message, files", [
    ("Make me a LaTeX PDF about otters, saved as otters.pdf", ["otters.pdf"]),
    ("Write a report as a Word document, sky.docx", ["sky.docx"]),
    ("convert talk.mp4 to talk.mp3", ["talk.mp3"]),
    ("summarize report.pdf", []), ("What is in the file a.pdf?", []), ("Save milk to shopping.txt", []),
    ("Create a summary of the data in sales.xlsx", []),
])
def test_files_to_make(message, files):
    assert files_to_make(message) == files


def test_a_correction_sees_the_old_version_and_the_error():
    ran = [{"step": 1, "tasks": [{"tool": "filesystem.write", "arguments": {"path": "a.py", "content": "plt.bar(x)"}}]},
           {"step": 2, "tasks": [{"tool": "shell.run", "state": "FAILED", "error": {"message": "TypeError: bar()"}}]}]
    prompt = ("NEXT STEP: filesystem.write a.py again: a script ending with plt.savefig('a.png')\n\n"
              f"CURRENT USER MESSAGE\n\na chart\n\nSTEPS ALREADY RUN THIS TURN\n{json.dumps(ran)}\n\nNEXT\nChoose")
    ask = steps.writer_messages(prompt, "a.py", "the chart")[1]["content"]
    assert "plt.bar(x)" in ask and "TypeError: bar()" in ask and '"tool"' not in ask
    assert steps.missing_piece(ask, "plt.show()") and not steps.missing_piece(ask, "plt.savefig('a.png')")


def test_numbers_are_looked_up_unless_they_are_given():
    how = recipe("a.png", "a bar chart of populations")
    assert next_step(how, [], "a bar chart of populations").startswith("web-search.search")
    found = [Done("web-search.search", "q", True)]
    assert next_step(how, found, "a bar chart").startswith("web-search.fetch")
    assert next_step(how, [*found, Done("web-search.fetch", "u", False)], "a bar chart").startswith("shell.install")
    assert next_step(how, [], "a bar chart of sales: 3 in May, 5 in June").startswith("shell.install")


def test_quoted_text_is_copied_not_rewritten():
    prompt = "CURRENT USER MESSAGE\n\nSave the text 'milk, eggs' to shopping.txt\n\nSTEPS ALREADY RUN THIS TURN\nnone"
    assert steps.exact(prompt, "milk\neggs\n") == "milk, eggs"
    assert steps.exact(prompt, "bread") == "bread"


@pytest.mark.parametrize("message, cron, ok", [
    ("Every weekday at 8 save the news", "0 8 * * 1", False), ("Every weekday at 8 save the news", "0 8 * * 1-5", True),
    ("every morning at 7", "0 7 * * *", True), ("every morning at 7", "0 7 1 * 1", False),
    ("each Monday at 9", "0 9 * * 1", True),
])
def test_schedules_mean_the_days_the_user_said(message, cron, ok):
    decision = steps.parse(json.dumps(call("schedule.create", arguments={"name": "n", "goal": "g", "cron": cron})))
    assert (steps.cron_problem(message, decision.graph.nodes[0]) == "") is ok


def test_narrowed_leaves_only_the_next_tool():
    only = steps.narrowed(CATALOG, ("filesystem.write",))
    assert set(choices(steps.shown(only))) == {"filesystem.write"}
    assert not steps.narrowed(CATALOG, ("no.such",)).must_act and not CATALOG.must_act


def test_results_are_part_of_the_question():
    from nano_orchestrator.chat import reply_messages

    said = [{"role": "user", "content": "how much space?"}]
    asked = reply_messages(said, [{"output": {"stdout": "123"}}], "SUCCEEDED", in_question=True)
    assert [m["role"] for m in asked] == ["system", "user"] and "123" in asked[1]["content"]
    assert reply_messages(said, [], "SUCCEEDED")[-1]["role"] == "system"


@pytest.mark.parametrize("message, asks", [
    ("What files are in the workspace?", True), ("How much disk space is free?", True),
    ("Can you make a file?", False), ("What is 2+2? Save it to a.txt", False), ("Do me a favour and print it?", False),
    ("Save this", False),
])
def test_questions_change_nothing(message, asks):
    assert steps.only_asks(message) is asks
    assert "filesystem.write" not in choices(steps.reading(CATALOG))


@pytest.mark.parametrize("message, more", [
    ("Write a PDF about otters with LaTeX and save it as otters.pdf", False),
    ("Write a PDF about otters, then save it to docs/otters.pdf.", False),
    ("Draw the water cycle as water.png", False),
    ("Write a PDF about otters and save it as otters.pdf, then print it", True),
    ("Write about otters and save it as otters.pdf and otters.docx", True),
    ("Make otters.pdf and print it", True),
])
def test_naming_the_file_is_not_a_second_request(message, more):
    assert chat._wants_more(message) is more
