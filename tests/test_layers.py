"""The handoffs between the roles of a small model (contracts.py, layers.py)."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from nano_orchestrator import contracts as c
from nano_orchestrator import layers
from nano_orchestrator.catalog import ToolCatalog
from nano_orchestrator.llm import OpenAICompatibleLLM, load_llm_client

NOTES = [c.Note(id="n1", text="Sea otters can stay under water for five minutes.", source="https://a.org/1"),
         c.Note(id="n2", text="An otter eats about 25% of its weight a day.", source="https://b.org/2")]


class Script:
    """Answers in order; records what was asked."""

    layered = True

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def complete(self, role, messages, *, max_tokens, temperature=0.1, schema=None):
        self.calls.append((role, messages, schema))
        a = self.answers.pop(0)
        return a if isinstance(a, str) else json.dumps(a)


def judged(**verdicts):
    return {"judgements": {k: {"note": n, "verdict": v} for k, (n, v) in verdicts.items()}}


def test_contracts_take_nothing_extra():
    with pytest.raises(ValidationError):
        c.Route.model_validate({"kinds": ["web"], "reason": "because"})
    with pytest.raises(ValidationError):
        c.Route.model_validate({"kinds": ["poetry"]})
    with pytest.raises(ValidationError):
        c.Notes.model_validate({"version": 2, "notes": []})


def test_an_invalid_handoff_goes_back_with_the_reasons():
    llm = Script({"needed": True, "queries": []}, {"needed": True, "queries": ["sea otter diet"]})
    assert layers.order_research(llm, "a page about otters").queries == ["sea otter diet"]
    assert "MISSING_QUERY" in llm.calls[1][1][-1]["content"]
    with pytest.raises(c.HandoffError) as e:
        layers.order_research(Script("nonsense", "nonsense"), "x")
    assert e.value.role == "researcher" and e.value.problems[0].code == "OUTPUT_INVALID"


def test_notes_are_sentences_of_the_page():
    page = "Home | About\n" + " ".join(f"Otter fact number {i} is stated here in one full sentence." for i in range(5))
    llm = Script({"keep": ["p9"]}, {"keep": ["p2", "p2", "p4"]})
    notes = layers.take_notes(llm, "otters", "https://a.org", page, 3)
    assert [n.id for n in notes] == ["n3", "n4"] and all(n.text in page for n in notes)
    assert llm.calls[0][2]["properties"]["keep"]["items"]["enum"] == ["p1", "p2", "p3", "p4", "p5"]
    assert "UNKNOWN_ID" in llm.calls[1][1][-1]["content"]
    assert layers.take_notes(Script(), "otters", "https://a.org", "Menu\nLogin", 1) == []


def test_abbreviations_do_not_end_a_sentence():
    page = "They live between Half Moon Bay and Pt. Conception in the U.S. State of California. Dr. Smith counted them twice."
    assert list(c.sentences(page).values()) == [
        "They live between Half Moon Bay and Pt. Conception in the U.S. State of California."]
    assert len(c.statements("a.txt", page)) == 2


def test_every_statement_needs_a_consistent_verdict():
    found = c.statements("a.txt", "Otters are found in many rivers. They hold hands while sleeping.")
    assert [s.id for s in found] == ["s1", "s2"]
    review = c.Review.model_validate(judged(s1=("none", "supported")))
    assert [p.code for p in c.check_review(review, found, NOTES)] == ["VERDICT_WITHOUT_NOTE", "MISSING_VERDICT"]


def test_numbers_are_compared_by_code():
    found = c.statements("a.txt", "They stay under water for 8 minutes. They dive for five minutes at most.")
    review = c.Review.model_validate(judged(s1=("n1", "supported"), s2=("n1", "supported")))
    assert [(p.code, p.item) for p in c.findings(review, found, NOTES)] == [("NUMBER_NOT_IN_NOTES", "s1")]
    assert c.numbers("1,000 km, 2.50 and eight") == {"1000", "2.5", "8"}


def test_statements_of_latex_and_diagrams():
    tex = ("\\documentclass{article}\n\\title{Otters and their long lives}\n\\begin{document}\n\\maketitle\n"
           "\\section{What they eat every day}\nOtters eat \\textbf{25\\%} of their weight.\nThey sleep in kelp forests.\n"
           "\\end{document}")
    assert [s.text for s in c.statements("a.tex", tex)] == ["Otters eat 25% of their weight.",
                                                            "They sleep in kelp forests."]
    dot = 'digraph { a [label="Ocean"]; b [label="Air"]; a -> b [label="Evaporation"]; b -> Land }'
    assert [s.text for s in c.statements("a.dot", dot)] == ["Evaporation goes from Ocean to Air.", "Air leads to Land."]


@pytest.mark.parametrize("job, wanted", [
    ("Write a one-page PDF", (300, 600)), ("a 2 page report", (600, 1200)), ("about 500 words on tea", (400, 625)),
    ("a pdf about web pages", (0, 0)),
])
def test_length_wanted(job, wanted):
    assert c.length_wanted(job) == wanted


def write(llm, desk, path="a.dot", problem=lambda t: ""):
    return layers.write(llm, [{"role": "system", "content": "W"}, {"role": "user", "content": "write it"}], path,
                        str.strip, problem, desk, 100)


def diagram(*labels):
    return "digraph { " + "; ".join(f'a{i} [label="Otter"]; b{i} [label="Sea"]; a{i} -> b{i} [label="{x}"]'
                                    for i, x in enumerate(labels)) + " }"


def test_the_writer_corrects_what_the_review_found():
    desk = layers.Desk("otters", c.Notes(notes=NOTES), researched=True)
    llm = Script(diagram("dives 8 minutes"), judged(s1=("n1", "contradicted")),
                 diagram("dives five minutes"), judged(s1=("n1", "supported")))
    assert "five" in write(llm, desk)
    assert [r for r, *_ in llm.calls] == ["writer", "reviewer", "writer", "reviewer"]
    assert "n1: Sea otters" in llm.calls[0][1][-1]["content"] and "CONTRADICTED" in llm.calls[2][1][-1]["content"]
    assert desk.review["open"] == [] and desk.summary() == " Facts from: https://a.org/1, https://b.org/2."


def test_a_failed_review_is_said_and_the_text_kept():
    desk = layers.Desk("otters", c.Notes(notes=NOTES), researched=True)
    text = diagram("plays in snow")
    assert write(Script(text, "x", "x"), desk) == text
    assert "could not be compared" in desk.summary()
    assert "unchecked" in layers.Desk("otters", researched=True).summary() and layers.Desk("a poem").summary() == ""


def test_a_verdict_and_its_note_have_to_fit():
    llm = Script(judged(s1=("n1", "supported")))
    layers.review(llm, c.statements("a.txt", "Otters are found in many rivers."), NOTES)
    shapes = llm.calls[0][2]["properties"]["judgements"]["properties"]["s1"]["anyOf"]
    assert [(x["properties"]["note"]["enum"], x["properties"]["verdict"]["enum"]) for x in shapes] == [
        (["n1", "n2"], ["supported", "contradicted"]), (["none"], ["not_in_notes", "no_claim"])]


def test_without_a_desk_only_code_checks():
    llm = Script("bad", "good")
    assert write(llm, None, problem=lambda t: "It is bad." if t == "bad" else "") == "good" and len(llm.calls) == 2


def test_one_page_per_site():
    results = [[{"url": "https://a.org/1"}, {"url": "https://a.org/2"}, {"url": "https://b.org/x.pdf"}],
               [{"url": "https://www.youtube.com/w"}, {"url": "https://c.org/"}]]
    assert layers.pages_to_read(results, 5) == ["https://a.org/1", "https://c.org/"]


def catalog(*names):
    services: dict = {}
    for n in names:
        s, _, o = n.partition(".")
        services.setdefault(s, {"operations": {}})["operations"][o] = {"input_schema": {"type": "object"}}
    return ToolCatalog.from_dict({"services": services})


def test_the_route_decides_the_tools():
    cat = catalog("web-search.search", "shell.run", "schedule.create", "memory.remember", "greenhouse.water")

    def names(kinds):
        return {f"{s.name}.{o}" for s in layers.routed(cat, kinds).services.values() for o in s.operations}

    assert names(["web"]) == {"web-search.search", "memory.remember", "greenhouse.water"}
    assert names(["web", "schedule"]) >= {"web-search.search", "schedule.create"}
    assert len(names(["other"])) == 5
    cat = catalog("servers.run", "servers.status", "shell.run", "web-search.search")
    assert names(["server"]) == {"servers.run", "servers.status"}


def test_every_kind_has_tools():
    assert set(layers.KINDS) == {*layers.TOOLS, "other"} == set(c.Kind.__args__)


def test_a_role_can_have_its_own_model_and_never_gets_the_main_key(monkeypatch):
    for k, v in {"PROVIDER": "openai-compatible", "BASE_URL": "http://localhost:11434/v1", "MODEL": "small",
                 "API_KEY": "main-key", "PLANNING": "steps", "WRITER_MODEL": "big", "WRITER_BASE_URL": "https://h.example/v1",
                 "REVIEWER_MODEL": "strict"}.items():
        monkeypatch.setenv(f"NANO_LLM_{k}", v)
    llm = load_llm_client()
    assert isinstance(llm, OpenAICompatibleLLM) and layers.wanted(llm)
    writer, reviewer = llm.roles["writer"], llm.roles["reviewer"]
    assert (writer.model, writer.api_key) == ("big", "local")
    assert (reviewer.model, reviewer.base_url, reviewer.api_key) == ("strict", "http://localhost:11434/v1", "main-key")
    assert set(llm.roles) == {"writer", "reviewer"}
    request = llm._request({"model": "big"}, writer)
    assert request.full_url == "https://h.example/v1/chat/completions" and "main-key" not in str(request.headers)
    monkeypatch.setenv("NANO_LLM_LAYERS", "off")
    assert not layers.wanted(load_llm_client())
