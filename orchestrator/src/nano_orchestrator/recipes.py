"""The usual way to make each kind of file, for small models.

A 7B model can write a good document but does not reliably know which program
turns it into a Word file, nor keep track of how far it has got. Both depend
only on the kind of result and on what has run so far, so sub-agents are told
the next step. The model writes the content and corrects it when a program
complains. For results not listed here it works the steps out itself, with web
search and memory.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

_CHART_RE = re.compile(r"\b(charts?|plots?|histograms?|graph of|bar|pie|scatter|curves?|statistics|populations?)\b", re.I)


# Numbers (or a file with them) in the request itself: "sales of 3, 5 and 8", "from data.csv".
_GIVEN_RE = re.compile(r"\d[\d.,]*\D{1,40}\d|\.(csv|xlsx|json|tsv|txt)\b", re.I)


@dataclass(frozen=True)
class Recipe:
    packages: tuple[str, ...]
    command: str
    source: str = ""    # file the model writes; none for jobs that only need a command
    contains: str = ""
    figures: bool = False  # it shows facts and numbers, which small models make up


_PANDOC = Recipe(("pandoc",), "pandoc {stem}.md -o {file}", "{stem}.md", "the whole document in Markdown")
_DIAGRAM = Recipe(("graphviz",), "dot -T{ext} {stem}.dot -o {file}", "{stem}.dot",
                  "a Graphviz digraph with labelled nodes and arrows")
_CHART = Recipe(("matplotlib",), "python {stem}.py", "{stem}.py",
                "a Python script with the numbers in it (exactly those found or given) that draws the chart with matplotlib and ends with "
                "plt.savefig('{file}')", figures=True)
_AUDIO = Recipe(("ffmpeg",), "", contains="ffmpeg -y with the right input and {file} as output. A tone needs no input "
                'file: ffmpeg -y -f lavfi -i "sine=frequency=440:duration=3" {file}')

BY_EXTENSION = {
    "pdf": Recipe(("tectonic",), "tectonic {stem}.tex", "{stem}.tex", "a complete LaTeX document"),
    **dict.fromkeys(("docx", "odt", "epub", "pptx", "rtf"), _PANDOC),
    "xlsx": Recipe(("openpyxl",), "python {stem}.py", "{stem}.py",
                   "a Python script that builds the workbook with openpyxl and saves {file}"),
    **dict.fromkeys(("png", "svg", "jpg"), _DIAGRAM),
    **dict.fromkeys(("mp3", "wav", "ogg", "flac", "m4a"), _AUDIO),
    **dict.fromkeys(("mp4", "mkv", "webm", "gif"), replace(
        _AUDIO, contains="ffmpeg -y -i <the input file> {file}, with the options the job needs")),
}


def recipe(file: str, job: str) -> Recipe | None:
    """How ``file`` is usually made in ``job``; None when there is no usual way."""
    name = file.replace("\\", "/")
    stem, dot, ext = name.rpartition(".")
    how = BY_EXTENSION.get(ext.lower()) if dot else None
    if how is None:
        return None
    if how is _DIAGRAM and _CHART_RE.search(job):
        how = _CHART

    def fill(text: str) -> str:
        return text.replace("{file}", name).replace("{stem}", stem).replace("{ext}", ext.lower())

    return replace(how, command=fill(how.command), source=fill(how.source), contains=fill(how.contains))


_MAKE_RE = re.compile(r"\b(make|write|create|draw|generate|produce|convert|turn|render|export|build|design|compile|record|"
                      r"plot|save|put)\b", re.I)
_NAMED_RE = re.compile(r"(?:\b(?:as|to|into|called|named)|,)\s+(?:a file (?:called|named)\s+)?[\"'`]?"
                       r"([\w][\w./\\-]*\.([A-Za-z0-9]{2,5}))\b", re.I)


TEXT = {"md", "txt", "html"}
_RESEARCH_RE = re.compile(r"\b(research|summar(y|i[sz]e)|look up|find out|report|overview|sources?|compare|article|about)\b", re.I)


def files_to_make(message: str) -> list[str]:
    """Files the user wants made that take a program or research to make: "... saved as otters.pdf"."""
    if not _MAKE_RE.search(message):
        return []
    wanted = BY_EXTENSION.keys() | (TEXT if _RESEARCH_RE.search(message) else set())
    return list(dict.fromkeys(name for name, ext in _NAMED_RE.findall(message) if ext.lower() in wanted))


@dataclass(frozen=True)
class Done:
    """A step that has run: ``what`` is the packages, the path or the command."""

    tool: str
    what: str
    ok: bool


def next_step(how: Recipe, trail: list[Done], job: str = "") -> str:
    """What to do next to follow ``how`` for ``job`` after the steps in ``trail``."""
    if how.figures and not _GIVEN_RE.search(job) and not any(d.tool == "filesystem.write" for d in trail):
        looked = [d.tool for d in trail if d.tool.startswith("web-search.")]
        if "web-search.search" not in looked:
            return "web-search.search for the real numbers; do not make them up"
        if "web-search.fetch" not in looked:
            return "web-search.fetch on the search result most likely to have the numbers"
    installed = " ".join(d.what for d in trail if d.tool == "shell.install" and d.ok)
    if missing := [p for p in how.packages if p not in installed]:
        return f"shell.install with packages {missing}"
    if not how.source:
        return f"shell.run: {how.contains}"
    runs = [i for i, d in enumerate(trail) if d.tool == "shell.run"]
    writes = [i for i, d in enumerate(trail) if d.tool == "filesystem.write" and d.ok
              and d.what.replace("\\", "/").rpartition(":")[2] == how.source]
    if not writes:
        return f"filesystem.write {how.source}: {how.contains}"
    if not runs or runs[-1] < writes[-1]:
        return f"shell.run: {how.command}"
    if trail[runs[-1]].ok:
        return f"filesystem.write {how.source} again: {how.contains}. It ran without an error but did not make the file"
    return (f"filesystem.write {how.source} again: {how.contains}, with what the last error complains about corrected. "
            "Or install what the error says is missing")
