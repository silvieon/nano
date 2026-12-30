"""What the layers of a job hand to each other.

The planner's ExecutionGraph is typed, validated and repaired before anything
runs. The same holds between the roles that small models are split into
(layers.py): every handoff is one of these models (no extra fields), and is
checked here by code, not by another model. Wherever possible a role points at
something by its id instead of repeating it, so it cannot misquote it::

    request -> router     -> Route          kinds of work; decides the tools offered
    job     -> researcher -> ResearchOrder  whether facts are needed, what to search
    page    -> researcher -> Selection      ids of sentences of that page
                             Notes          those sentences, verbatim, with their source
    notes   -> writer     -> CitedText      sentences that name their notes (sourced.py); code builds the document
    order   -> writer     -> text           free text, for what needs no facts, and diagrams
    text    -> reviewer   -> Review         one verdict per statement, with the note it rests on
                             Revision       what the writer has to correct
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1


class HandoffCode(StrEnum):
    OUTPUT_INVALID = "OUTPUT_INVALID"
    DUPLICATE_ITEM = "DUPLICATE_ITEM"
    MISSING_QUERY = "MISSING_QUERY"
    UNKNOWN_ID = "UNKNOWN_ID"
    MISSING_VERDICT = "MISSING_VERDICT"
    VERDICT_WITHOUT_NOTE = "VERDICT_WITHOUT_NOTE"
    # In a Revision.
    CONTRADICTED = "CONTRADICTED"
    NUMBER_NOT_IN_NOTES = "NUMBER_NOT_IN_NOTES"
    NOT_IN_NOTES = "NOT_IN_NOTES"
    # Of a sentence and the notes it names.
    UNLIKE_ITS_NOTES = "UNLIKE_ITS_NOTES"
    NEGATION_DIFFERS = "NEGATION_DIFFERS"
    REPEATED = "REPEATED"
    TOO_SHORT = "TOO_SHORT"
    TOO_LONG = "TOO_LONG"
    UNUSABLE = "UNUSABLE"


class Problem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: HandoffCode
    message: str
    item: str = ""


class HandoffError(RuntimeError):
    def __init__(self, role: str, problems: list[Problem]) -> None:
        super().__init__(f"{role} did not produce a valid handoff: {'; '.join(p.message for p in problems)[:600]}")
        self.role, self.problems = role, problems


Kind = Literal["web", "machine", "files", "make", "schedule", "memory", "device", "server", "website", "talk", "other"]


class Route(Contract):
    kinds: list[Kind] = Field(min_length=1, max_length=3)


class ResearchOrder(Contract):
    needed: bool
    queries: list[str] = Field(default_factory=list, max_length=3)


class Selection(Contract):
    """Sentences of one page, by id."""

    keep: list[str] = Field(default_factory=list, max_length=8)


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    text: str    # verbatim from the page
    source: str  # URL


class Notes(Contract):
    notes: list[Note] = Field(default_factory=list)


class CitedSentence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1)
    notes: list[str] = Field(min_length=1, max_length=3)


class CitedSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    heading: str
    sentences: list[CitedSentence]


class CitedText(Contract):
    """A document in which no sentence can stand without a source."""

    title: str
    sections: list[CitedSection]


class CitedAnswer(Contract):
    sentences: list[CitedSentence]


class Cut(Contract):
    """Sentences that code took out because their notes do not say them."""

    removed: int
    kept: int


class WritingOrder(Contract):
    path: str
    contains: str
    words_min: int = 0
    words_max: int = 0
    notes: list[Note] = Field(default_factory=list)


class Statement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    text: str


Verdict = Literal["supported", "contradicted", "not_in_notes", "no_claim"]


class Judgement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str
    verdict: Verdict


class Review(Contract):
    judgements: dict[str, Judgement]


class Revision(Contract):
    problems: list[Problem]


# -- checks ----------------------------------------------------------------------

NO_NOTE = "none"


def check_route(route: Route) -> list[Problem]:
    if len(set(route.kinds)) != len(route.kinds):
        return [Problem(code=HandoffCode.DUPLICATE_ITEM, message="kinds has duplicates")]
    return []


def check_order(order: ResearchOrder) -> list[Problem]:
    if order.needed and not any(q.strip() for q in order.queries):
        return [Problem(code=HandoffCode.MISSING_QUERY, message="needed is true, but there is no query")]
    return []


def check_selection(selection: Selection, ids: Iterable[str]) -> list[Problem]:
    return [Problem(code=HandoffCode.UNKNOWN_ID, item=i, message=f"{i!r} is not a sentence of the page")
            for i in sorted(set(selection.keep).difference(ids))]


def check_review(review: Review, statements: list[Statement], notes: Iterable[Note]) -> list[Problem]:
    """Whether the review itself is complete and consistent, whatever it says."""
    known, out = {n.id for n in notes}, []
    for s in statements:
        j = review.judgements.get(s.id)
        if j is None:
            out.append(Problem(code=HandoffCode.MISSING_VERDICT, item=s.id, message=f"{s.id} has no verdict"))
        elif j.note not in known | {NO_NOTE}:
            out.append(Problem(code=HandoffCode.UNKNOWN_ID, item=s.id, message=f"{s.id} names unknown note {j.note!r}"))
        elif j.verdict in ("supported", "contradicted") and j.note == NO_NOTE:
            out.append(Problem(code=HandoffCode.VERDICT_WITHOUT_NOTE, item=s.id,
                               message=f"{s.id} is {j.verdict!r} but names no note; without one it is 'not_in_notes'"))
    out += [Problem(code=HandoffCode.UNKNOWN_ID, item=i, message=f"{i!r} is not a statement of the text")
            for i in review.judgements.keys() - {s.id for s in statements}]
    return out


_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
_WORDS = {w: str(i) for i, w in enumerate(
    "two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen".split(), 2)} | {
    "twenty": "20", "thirty": "30", "forty": "40", "fifty": "50", "sixty": "60", "hundred": "100",
    "half": "0.5", "twice": "2", "double": "2"}
_WORD_RE = re.compile(rf"\b({'|'.join(_WORDS)})\b", re.I)


def numbers(text: str) -> set[str]:
    found = {n.replace(",", "") for n in _NUMBER_RE.findall(text)}
    found = {n.rstrip("0").rstrip(".") if "." in n else n for n in found}
    return found | {_WORDS[w.lower()] for w in _WORD_RE.findall(text)}


def findings(review: Review, statements: list[Statement], notes: list[Note]) -> list[Problem]:
    """What a valid review means for the text. Numbers are compared by code, whatever the reviewer said."""
    known, text = set().union(*(numbers(n.text) for n in notes)), {n.id: n.text for n in notes}
    out = []
    for s in statements:
        j = review.judgements[s.id]
        if j.verdict == "contradicted":
            out.append(Problem(code=HandoffCode.CONTRADICTED, item=s.id,
                               message=f"{s.text!r} is contradicted by note {j.note}: {text[j.note]!r}"))
        elif odd := sorted(numbers(s.text) - known):
            out.append(Problem(code=HandoffCode.NUMBER_NOT_IN_NOTES, item=s.id,
                               message=f"{s.text!r} has a number that is in no note: {', '.join(odd)}"))
        elif j.verdict == "not_in_notes":
            out.append(Problem(code=HandoffCode.NOT_IN_NOTES, item=s.id, message=f"{s.text!r} is in none of the notes"))
    return out


_COMMON = set("""a about all also an and any are as at be been both but by can could each for from had has have he her his how
    if in into is it its itself just many may might more most much of on one only or other our out over own she so some such
    than that the their them then there these they this those through to under up very was we were what when where which
    while who will with would you your""".split())
_NEGATION_RE = re.compile(r"\b(not|no|never|none|cannot|without|nor|neither|lack(s|ed|ing)?)\b|n['’]t\b", re.I)
ALIKE = 0.6


def _stems(text: str) -> set[str]:
    return {re.sub(r"(ing|ies|ied|ed|es|ly|e|y|s)$", "", w) for w in re.findall(r"[^\W\d_]{2,}", text.lower()) if w not in _COMMON}


def check_citations(text: CitedText | CitedAnswer, notes: list[Note]) -> list[Problem]:
    known = {n.id for n in notes}
    sentences = text.sentences if isinstance(text, CitedAnswer) else [s for x in text.sections for s in x.sentences]
    return [Problem(code=HandoffCode.UNKNOWN_ID, item=i, message=f"{i!r} is not a note")
            for i in sorted({i for s in sentences for i in s.notes} - known)]


def relevant(sentence: CitedSentence, notes: dict[str, str]) -> CitedSentence:
    """Without the notes that give other numbers: "five minutes" has no source in "eight minutes"."""
    said = numbers(sentence.text)
    fit = [i for i in dict.fromkeys(sentence.notes) if not said or not (has := numbers(notes[i])) or has & said]
    return sentence.model_copy(update={"notes": fit or sentence.notes})


def supported(sentence: CitedSentence, notes: dict[str, str]) -> Problem | None:
    """What a sentence says that its notes do not. Words are compared, not meaning."""
    source = " ".join(notes[i] for i in sentence.notes)
    where, said = ", ".join(sentence.notes), _stems(sentence.text)
    if odd := sorted(numbers(sentence.text) - numbers(source)):
        return Problem(code=HandoffCode.NUMBER_NOT_IN_NOTES, item=where,
                       message=f"{sentence.text!r} has a number that its note does not have: {', '.join(odd)}")
    if not said or len(said & _stems(source)) / len(said) < ALIKE:
        return Problem(code=HandoffCode.UNLIKE_ITS_NOTES, item=where, message=f"{sentence.text!r} is not what its note says")
    negated = [bool(_NEGATION_RE.search(re.sub(r"\bnot (only|just|solely)\b", "", t, flags=re.I))) for t in (sentence.text, source)]
    if negated[0] != negated[1]:
        return Problem(code=HandoffCode.NEGATION_DIFFERS, item=where,
                       message=f"{sentence.text!r} says no where its note says yes, or the other way round")
    return None


def only_supported(text: CitedText, notes: list[Note]) -> tuple[CitedText, list[Problem]]:
    of, problems, seen, sections = {n.id: n.text for n in notes}, [], set(), []
    for section in text.sections:
        kept = []
        for s in section.sentences:
            s = relevant(s, of)
            problem = supported(s, of)
            if problem is None and s.text.strip().lower() in seen:
                problem = Problem(code=HandoffCode.REPEATED, message=f"{s.text!r} is there twice")
            if problem:
                problems.append(problem)
            else:
                seen.add(s.text.strip().lower())
                kept.append(s)
        if kept:
            sections.append(section.model_copy(update={"sentences": kept}))
    return text.model_copy(update={"sections": sections}), problems


def sentence_count(text: CitedText) -> int:
    return sum(len(x.sentences) for x in text.sections)


_COUNTS = {"a": 1, "one": 1, "single": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_PAGES_RE = re.compile(r"\b(\d{1,2}|a|one|single|two|three|four|five)[ -]pages?\b", re.I)
_WANTED_WORDS_RE = re.compile(r"\b(\d[\d,]{1,5})[ -]words?\b", re.I)


def length_wanted(job: str) -> tuple[int, int]:
    """(least, most) words the request asks for; (0, 0) when it says nothing."""
    if m := _WANTED_WORDS_RE.search(job):
        n = int(m[1].replace(",", ""))
        return int(n * 0.8), int(n * 1.25)
    if m := _PAGES_RE.search(job):
        n = int(m[1]) if m[1].isdigit() else _COUNTS[m[1].lower()]
        return 300 * n, 600 * n
    return 0, 0


def check_length(words: int, order: WritingOrder) -> list[Problem]:
    if order.words_min and words < order.words_min:
        return [Problem(code=HandoffCode.TOO_SHORT, message=f"It has {words} words; at least {order.words_min} are asked for. "
                        "Use more of the notes.")]
    if order.words_max and words > order.words_max:
        return [Problem(code=HandoffCode.TOO_LONG, message=f"It has {words} words; at most {order.words_max} are asked for")]
    return []


# -- splitting text --------------------------------------------------------------

_ABBREVIATIONS = ("Pt", "St", "Mt", "Ft", "Dr", "Mr", "Ms", "Mrs", "Prof", "vs", "cf", "ca", "approx", "No", "Fig", "Eq", "e.g", "i.e")
_SENTENCE_RE = re.compile("".join(rf"(?<!\b{re.escape(a)}\.)" for a in _ABBREVIATIONS) + r"(?<!\b[A-Z]\.)"
                          r"(?<=[.!?])[\"')\]]?\s+(?=[A-Z0-9\"'(\\])")
_ENDS_RE = re.compile(r"[.!?][\"'”’)\]]*$")
_COMMAND_RE = re.compile(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?")
_TEX_SKIP_RE = re.compile(r"\s*(%|\\(begin|end|section|subsection|subsubsection|chapter|title|author|date|maketitle|"
                          r"documentclass|usepackage|tableofcontents|newpage|label|geometry|vspace|bibitem)\b)")
_EDGE_RE = re.compile(r'("[^"]+"|\w+)\s*->\s*("[^"]+"|\w+)\s*(?:\[([^\]]*)\])?')
_NODE_RE = re.compile(r'("[^"]+"|\w+)\s*\[([^\]]*)\]')
_LABEL_RE = re.compile(r'\blabel\s*=\s*(?:"([^"]*)"|(\w+))')
PROSE = {"tex", "md", "txt", "html", "rst"}
REVIEWED = PROSE | {"dot"}
MAX_STATEMENTS = 40


def _plain(raw: str, ext: str) -> str:
    if ext == "tex":
        raw = re.sub(r"\\([%&#$_])", r"\1", raw)
        raw = _COMMAND_RE.sub(" ", raw).replace("{", "").replace("}", "").replace("~", " ").replace("\\", " ")
    elif ext == "html":
        raw = re.sub(r"<[^>]+>", " ", raw)
    else:
        raw = re.sub(r"^\s*([-*+>]|\d+\.)\s+|[*_`]{1,3}", "", raw)
    return " ".join(raw.split())


def _body(text: str, ext: str) -> str:
    if ext == "tex" and "\\begin{document}" in text:
        return text.partition("\\begin{document}")[2].partition("\\end{document}")[0]
    return text


def _label(attributes: str | None) -> str:
    m = _LABEL_RE.search(attributes or "")
    return (m[1] or m[2] or "").replace("\\n", " ") if m else ""


def statements(path: str, text: str) -> list[Statement]:
    """The sentences of a document, or the arrows of a diagram, that can be true or false."""
    ext, found = path.rpartition(".")[2].lower(), []
    if ext == "dot":
        names = {n.strip('"'): _label(a) for n, a in _NODE_RE.findall(_EDGE_RE.sub('', text)) if _label(a)}
        for m in _EDGE_RE.finditer(text):
            a, b = (names.get(x.strip('"'), x.strip('"')) for x in (m[1], m[2]))
            label = _label(m[3])
            found.append(f"{label} goes from {a} to {b}." if label else f"{a} leads to {b}.")
    elif ext in PROSE:
        for para in re.split(r"\n\s*\n|\n(?=\s*(?:\\item|[-*+]\s|\d+\.\s|#))", _body(text, ext)):
            lines = [ln for ln in para.splitlines() if ln.strip()
                     and not (ext == "tex" and _TEX_SKIP_RE.match(ln)) and not (ext == "md" and ln.startswith("#"))]
            for raw in _SENTENCE_RE.split("\n".join(lines)):
                plain = _plain(raw, ext)
                if len(plain.split()) >= 4:
                    found.append(plain)
    return [Statement(id=f"s{i}", text=t) for i, t in enumerate(found[:MAX_STATEMENTS], 1)]


def word_count(path: str, text: str) -> int:
    ext = path.rpartition(".")[2].lower()
    return len(_plain(_body(text, ext), ext).split())


def sentences(page: str, limit: int = 9_000) -> dict[str, str]:
    """The full sentences of a web page, numbered. Menus, captions and halves are not sentences."""
    out, used = {}, 0
    seen: set[str] = set()
    for line in page.splitlines():
        for s in _SENTENCE_RE.split(re.sub(r"\[\s*\d+\s*\]", "", line)):
            s = re.sub(r"^[-*•#|\s]+", "", " ".join(s.split()))
            if not 40 <= len(s) <= 500 or s[0].islower() or not _ENDS_RE.search(s) or s in seen:
                continue
            if used + len(s) > limit:
                return out
            seen.add(s)
            used += len(s)
            out[f"p{len(out) + 1}"] = s
    return out


# -- the record of what every layer did --------------------------------------------


class Job(Contract):
    """What a sub-agent was given."""

    name: str
    goal: str
    files: list[str] = Field(default_factory=list)
    verify: str = ""


class JobResult(Contract):
    status: Literal["done", "failed", "needs_input", "cancelled", "not_yet"]
    message: str = ""


class Draft(Contract):
    """A text the writer handed in."""

    path: str
    words: int
    text: str
    statements: list[Statement] = Field(default_factory=list)  # what the reviewer gets to judge


class TurnResult(Contract):
    kind: str
    message: str = ""


Actor = Literal["orchestrator", "agent", "router", "researcher", "writer", "reviewer"]
ContractName = Literal["Job", "JobResult", "TurnDecision", "RuntimePlan", "TurnResult", "Route", "ResearchOrder",
                       "Selection", "Notes", "CitedText", "CitedAnswer", "Cut", "WritingOrder", "Draft", "Review", "Revision"]


class Refusal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str
    message: str
    item: str = ""


class Action(Contract):
    """One typed object that one layer handed to the next, and whether it was taken (trace.py)."""

    id: str
    at_unix_ms: int
    run: str         # the chat turn, or "<plan>/<task>" of a sub-agent
    actor: Actor
    agent: str = ""  # the sub-agent's name; empty for the orchestrator's own
    contract: ContractName
    status: Literal["accepted", "refused"]
    payload: dict[str, Any]
    problems: list[Refusal] = Field(default_factory=list)
    model: str = ""      # the model that produced it; empty when code did
    seconds: float = 0
    plan_id: str = ""    # RuntimePlan: where the runtime has its state
