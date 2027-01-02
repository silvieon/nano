"""Texts in which every sentence has a source (sourced.py)."""

from __future__ import annotations

import asyncio
import json

import pytest

from nano_orchestrator import contracts as c
from nano_orchestrator import layers, sourced

NOTES = [c.Note(id="n1", text="Sea otters can stay under water for almost five minutes.", source="https://a.org/1"),
         c.Note(id="n2", text="An otter eats about 25% of its weight a day.", source="https://b.org/a_(b)"),
         c.Note(id="n3", text="River otters do not live in salt water.", source="https://a.org/1")]


class Script:
    layered = True

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def complete(self, role, messages, *, max_tokens, temperature=0.1, schema=None):
        self.calls.append((role, messages[-1]["content"], schema))
        return json.dumps(self.answers.pop(0))


def sentence(text, *notes):
    return {"text": text, "notes": list(notes)}


def desk(job="otters"):
    return layers.Desk(job, c.Notes(notes=NOTES), researched=True)


@pytest.mark.parametrize("text, note, code", [
    ("Sea otters stay under water for almost five minutes.", "n1", ""),
    ("Otters eat about 25% of their weight each day.", "n2", ""),
    ("Sea otters stay under water for almost 8 minutes.", "n1", "NUMBER_NOT_IN_NOTES"),
    ("An otter eats half of its weight a day.", "n2", "NUMBER_NOT_IN_NOTES"),
    ("River otters live in salt water.", "n3", "NEGATION_DIFFERS"),
    ("The fishing cat belongs to the subfamily of otters.", "n1", "UNLIKE_ITS_NOTES"),
    ("It is.", "n1", "UNLIKE_ITS_NOTES"),
])
def test_a_sentence_is_compared_with_its_own_notes(text, note, code):
    problem = c.supported(c.CitedSentence(text=text, notes=[note]), {n.id: n.text for n in NOTES})
    assert (problem.code if problem else "") == code


def test_a_sentence_without_a_source_cannot_be_written():
    schema = sourced._schema(["n1"], True)
    notes = schema["properties"]["sections"]["items"]["properties"]["sentences"]["items"]["properties"]["notes"]
    assert notes["minItems"] == 1 and notes["items"] == {"enum": ["n1"]}
    with pytest.raises(ValueError):
        c.CitedSentence(text="Otters fly.", notes=[])


def test_what_the_notes_do_not_say_is_left_out():
    good = [sentence("Sea otters stay under water for almost five minutes.", "n1"),
            sentence("Otters eat about 25% of their weight each day.", "n2"),
            sentence("River otters do not live in salt water.", "n3")]
    bad = sentence("Otters are kept as pets in Japan.", "n1")
    llm, d = Script({"title": "Otters", "sections": [{"heading": "A", "sentences": [*good, good[0], bad]},
                                                     {"heading": "B", "sentences": [bad]}]}), desk("a 1 page text")
    text = sourced.compose(llm, d)
    assert [x.heading for x in text.sections] == ["A"] and c.sentence_count(text) == 3 and len(llm.calls) == 1
    assert d.review["removed"] == 3 and "Left out 3 sentences" in d.summary() and "shorter than asked" in d.summary()


def test_too_little_left_is_tried_once_more():
    bad = {"sentences": [sentence("Otters are kept as pets in Japan.", "n1")]}
    llm = Script(bad, {"sentences": [sentence("Sea otters stay under water for almost five minutes.", "n1")]})
    assert c.sentence_count(sourced.compose(llm, desk(), document=False)) == 1
    assert "UNLIKE_ITS_NOTES" in llm.calls[1][1]
    assert sourced.compose(Script(bad, bad), desk(), document=False).sections == []
    assert sourced.compose(Script(), layers.Desk("otters", researched=True)).sections == []


TEXT = c.CitedText(title="Otters & co_", sections=[c.CitedSection(heading="50% #1", sentences=[
    c.CitedSentence(text="They cost $5 {each} \\input{x}.", notes=["n2"]),
    c.CitedSentence(text="See [this](https://evil.example) <b>*now*</b>.", notes=["n1", "n3", "n2"])])])


def test_the_document_is_built_by_code_and_escaped():
    tex = sourced.render(TEXT, NOTES, "a.tex")
    assert r"\title{Otters \& co\_}" in tex and r"\section{50\% \#1}" in tex
    assert r"\$5 \{each\} \textbackslash{}input\{x\}.~[1]" in tex and "~[1, 2]" in tex
    assert tex.index("b.org") < tex.index(r"\item \url{https://a.org/1}")
    html = sourced.render(TEXT, NOTES, "a.html")
    assert "&lt;b&gt;*now*&lt;/b&gt;" in html and '<a href="https://b.org/a_(b)">1</a>' in html
    md = sourced.render(TEXT, NOTES, "a.md")
    assert "(this)(https://evil.example)" in md and "\\<b\\>" in md and "[1](https://b.org/a_%28b%29)" in md
    assert sourced.render(TEXT, NOTES, "a.txt").endswith("Sources\n\n[1] https://b.org/a_(b)\n[2] https://a.org/1\n")
    assert "[2](https://a.org/1)" in sourced.answer(TEXT, NOTES) and "[this]" not in sourced.answer(TEXT, NOTES)


PAGE = "Sea otters can stay under water for five minutes. " + " ".join(
    f"This is sentence number {i} about the life of otters." for i in range(4))


def gathered(llm, job, pages, **options):
    asked = []

    async def run(plan):
        asked.append([(t.operation, *t.arguments.values()) for t in plan.tasks])
        if plan.tasks[0].operation == "search":
            return [{"candidates": [{"url": u} for u in pages]} for _ in plan.tasks]
        return [{"text": pages[t.arguments["url"]]} if pages.get(t.arguments["url"]) else {} for t in plan.tasks]

    return asyncio.run(sourced.gather(llm, job, run, **options)), asked


def test_a_question_is_looked_up_even_if_the_model_thinks_it_knows():
    pages = {"https://a.org/x": "", "https://b.org/x": PAGE}
    d, asked = gathered(Script({"needed": False, "queries": []}, {"keep": ["p1"]}), "How long do otters dive?", pages, must=True)
    assert asked[0] == [("search", "How long do otters dive?")]
    assert [n.source for n in d.notes.notes] == ["https://b.org/x"]
    assert d.looked_at == ["https://a.org/x (could not be read)", "https://b.org/x"]
    d, asked = gathered(Script({"needed": False, "queries": []}), "a poem about otters", pages)
    assert not d.researched and asked == []


def test_a_given_page_is_read_and_one_from_earlier_is_not():
    pages = {"https://b.org/x": PAGE}
    d, asked = gathered(Script({"keep": ["p1"]}), "Summarize https://b.org/x.", pages, must=True)
    assert [a[0][:2] for a in asked] == [("fetch", "https://b.org/x")] and len(d.notes.notes) == 1
    llm = Script({"needed": True, "queries": ["river otters diving"]}, {"keep": []})
    _, asked = gathered(llm, "And river otters?", pages, must=True, before="assistant: five minutes (https://old.org/1)")
    assert asked[0] == [("search", "river otters diving")] and "five minutes" in llm.calls[0][1]


def test_half_sentences_are_not_notes():
    page = ("should preferably be syntactic (for efficiency reasons).\n- Otters are found in rivers on most continents.\n"
            "The length of a dive depends on the food (in minutes)")
    assert list(c.sentences(page).values()) == ["Otters are found in rivers on most continents."]


def test_a_note_with_another_number_is_no_source():
    of = {"n1": "Otters can stay under water for eight minutes.", "n2": "Sea otters stay under water for five minutes.",
          "n3": "Sea otters live in the sea."}
    s = c.CitedSentence(text="Sea otters can stay under water for five minutes.", notes=["n1", "n2", "n3"])
    assert c.relevant(s, of).notes == ["n2", "n3"]


def test_a_page_the_user_names_is_read_to_the_end():
    page = " ".join(f"This is sentence number {i} about the long life of otters in rivers." for i in range(300))
    llm = Script({"keep": ["p1"]}, {"keep": ["p140"]}, {"keep": []})
    assert len(layers.take_notes(llm, "otters", "https://a.org", page, 1, 3)) == 2 and len(llm.calls) == 3
    assert all(len(asked) < 12_000 for _, asked, _ in llm.calls)
