"""Installing programs by name: conda-forge packages, through micromamba.

Working out how to install something on a given OS without admin rights is the
part of an unfamiliar job that planner models get wrong most often. conda-forge
has relocatable builds of most command-line software for Windows and Linux, so
one call replaces it.

Everything runs inside the sandbox like any other command, micromamba included.
All packages share one environment, ``<space>/opt/conda``, whose programs are on
PATH: libraries for Python end up next to the Python that uses them.
"""

from __future__ import annotations

import json
import platform
import re
import urllib.parse
import urllib.request

from .space import IS_WIN, Space

VERSION = "2.10.0-1"
# https://github.com/mamba-org/micromamba-releases; checked before the first use.
BUILDS = {
    ("Windows", "AMD64"): ("win-64.exe", "6435d25936a58e4c23c83429f5e9d925405929725a10107aa2c6b38527eadb79"),
    ("Linux", "x86_64"): ("linux-64", "73ffc9f5294c552c6abf3c647a014e3076a19e6dccd01286302e923a1cba9d1d"),
    ("Linux", "aarch64"): ("linux-aarch64", "5f052d6b83c48b49cadd4a1819600835e8d9d33052879a9b68c9880de90e4b07"),
}
SPEC_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*([=<>]=?[A-Za-z0-9.*_]+)?$")
MIN_FREE_GB = 3  # a large package with everything it needs, and some room to live
MISSING_RE = re.compile(r"([A-Za-z0-9._-]+)[^\n]* does not exist")

# What people call it -> the package. Also the examples in the tool's description.
ALIASES = {
    **dict.fromkeys(("latex", "tex", "texlive", "tex-live", "miktex", "tinytex", "pdflatex", "xelatex", "lualatex",
                     "latexmk", "mactex"), "tectonic"),
    **dict.fromkeys(("word", "docx", "msword", "ms-word", "microsoft-word", "office", "microsoft-office", "openoffice"),
                    "pandoc"),
    "node": "nodejs", "node.js": "nodejs", "npm": "nodejs", "java": "openjdk", "jdk": "openjdk", "jre": "openjdk",
    "r": "r-base", "rscript": "r-base", "python3": "python", "golang": "go", "cargo": "rust", "rustc": "rust",
    "7z": "7zip", "convert": "imagemagick", "magick": "imagemagick", "ffprobe": "ffmpeg", "dot": "graphviz",
    "tesseract-ocr": "tesseract", "ocr": "tesseract", "pdftotext": "poppler", "poppler-utils": "poppler",
    "gs": "ghostscript", "rg": "ripgrep", "mermaid": "mermaid-cli", "mmdc": "mermaid-cli",
    "matplotlib": "matplotlib-base", "pyplot": "matplotlib-base", "sqlite3": "sqlite", "exif": "exiftool",
}
TEX_NAMES = ("pdflatex", "xelatex", "lualatex", "latexmk")
EXAMPLES = ("tectonic (LaTeX to PDF), pandoc (Word and other documents from Markdown), ffmpeg (audio and video), imagemagick (images), "
            "graphviz (diagrams), tesseract (OCR), poppler (PDF tools), matplotlib (charts, with Python), pandas, nodejs, openjdk, r-base")
USAGE = {
    "tectonic": "`tectonic file.tex` writes file.pdf next to file.tex and fetches the LaTeX packages it needs by "
                "itself. `pdflatex file.tex` does the same here.",
    "pandoc": "Write the text as Markdown, then `pandoc in.md -o out.docx` makes a Word document (also odt, epub, html). For PDF output install tectonic too and add `--pdf-engine=tectonic`.",
    "ffmpeg": "`ffmpeg -y -i in.mp4 out.mp3`",
    "imagemagick": "`magick in.png -resize 50% out.jpg`",
    "graphviz": "`dot -Tpng in.dot -o out.png`",
    "mermaid-cli": "`mmdc -i in.mmd -o out.png`",
    "tesseract": "`tesseract in.png out` writes out.txt",
    "poppler": "`pdftotext in.pdf out.txt`, `pdftoppm -png in.pdf page`",
    "r-base": "`Rscript file.R`",
    "matplotlib-base": "Write a script that ends with plt.savefig('out.png'), then `python script.py`.",
    "python": "`python script.py`. Libraries are packages too: install e.g. pandas or matplotlib the same way.",
}


def names(raw: list[str]) -> list[str]:
    out = []
    for item in raw:
        item = re.sub(r"\s+", "", str(item))
        if not SPEC_RE.match(item):
            raise ValueError(f"not a package name: {item[:60]!r}")
        name = item.lower()
        out.append("pandoc" if name.startswith("libreoffice") else ALIASES.get(name, name))  # it has no LibreOffice
    return list(dict.fromkeys(out))


def bare(spec: str) -> str:
    return re.split(r"[=<>]", spec, maxsplit=1)[0]


class Packages:
    def __init__(self, space: Space) -> None:
        self.space = space
        self.root = space.root / "conda"
        self.prefix = space.root / "opt" / "conda"
        self.exe = self.root / ("micromamba.exe" if IS_WIN else "micromamba")

    def env(self) -> dict[str, str]:
        return {"MAMBA_ROOT_PREFIX": str(self.root), "CONDA_PKGS_DIRS": str(self.root / "pkgs"),
                "MAMBA_NO_BANNER": "1"}

    def bootstrap(self) -> tuple[str, str]:
        """(shell, script) that downloads and checks micromamba."""
        build = BUILDS.get((platform.system(), platform.machine()))
        if build is None:
            raise ValueError(f"no package manager for {platform.system()} {platform.machine()}")
        url = f"https://github.com/mamba-org/micromamba-releases/releases/download/{VERSION}/micromamba-{build[0]}"
        if IS_WIN:
            quoted = str(self.exe).replace("'", "''")
            return "powershell", (
                "$ErrorActionPreference='Stop'\n"
                f"$exe='{quoted}'; $new=\"$exe.new\"\n"
                "New-Item -ItemType Directory -Force (Split-Path $exe) | Out-Null\n"
                "[Net.ServicePointManager]::SecurityProtocol='Tls12'\n"
                f"Invoke-WebRequest -UseBasicParsing '{url}' -OutFile $new\n"
                f"if ((Get-FileHash -LiteralPath $new -Algorithm SHA256).Hash -ne '{build[1]}') "
                "{ Remove-Item -LiteralPath $new; throw 'the download does not match its checksum' }\n"
                "Move-Item -Force -LiteralPath $new $exe")
        return "sh", (
            'set -e; exe="$MAMBA_ROOT_PREFIX/micromamba"; mkdir -p "$MAMBA_ROOT_PREFIX"\n'
            f'if command -v curl >/dev/null; then curl -fsSL -o "$exe.new" {url}; else wget -qO "$exe.new" {url}; fi\n'
            f'echo "{build[1]}  $exe.new" | sha256sum -c - >/dev/null\n'
            'chmod +x "$exe.new"; mv "$exe.new" "$exe"')

    def command(self, action: str, *args: str) -> list[str]:
        return [str(self.exe), action, "--no-rc", "--override-channels", "-c", "conda-forge", *args]

    def install(self, specs: list[str]) -> list[str]:
        action = "install" if (self.prefix / "conda-meta").is_dir() else "create"
        return self.command(action, "-y", "-p", str(self.prefix), *specs)

    def shims(self, specs: list[str]) -> list[tuple[str, str]]:
        """(shell, script) that make the names everybody knows work: pdflatex runs tectonic."""
        if "tectonic" not in {bare(s) for s in specs}:
            return []
        if IS_WIN:
            body = ('@echo off\r\nsetlocal\r\nset "F="\r\nfor %%a in (%*) do set "F=%%~a"\r\n'
                    'if not exist "%F%" set "F=%F%.tex"\r\n'
                    '"%~dp0..\\opt\\conda\\Library\\bin\\tectonic.exe" "%F%"\r\n')
            return [("powershell", "\n".join(
                f"[IO.File]::WriteAllText(\"$env:NANO_SPACE\\bin\\{n}.cmd\", '{body}')" for n in TEX_NAMES))]
        body = ('#!/bin/sh\nfor f; do :; done\n[ -f "$f" ] || f="$f.tex"\n'
                'exec "$(dirname "$0")/../opt/conda/bin/tectonic" "$f"\n')
        return [("sh", f'cd "$NANO_SPACE/bin" && for n in {" ".join(TEX_NAMES)}; do '
                       f"printf '%s' '{body}' > $n && chmod +x $n; done")]

    def installed(self) -> dict[str, dict]:
        """name -> {version, programs} of what is in the environment."""
        out = {}
        for meta in (self.prefix / "conda-meta").glob("*.json"):
            if not meta.resolve().is_relative_to(self.space.root.resolve()):
                continue  # a link planted by a command
            try:
                data = json.loads(meta.read_text(encoding="utf-8"))
                out[data["name"]] = {"version": data["version"], "programs": _programs(data.get("files", []))}
            except (OSError, ValueError, KeyError):
                continue
        return out


def _programs(files: list[str]) -> list[str]:
    found = set()
    for f in files:
        folder, _, name = f.replace("\\", "/").rpartition("/")
        if IS_WIN:
            stem, _, ext = name.rpartition(".")
            if folder in ("", "Library/bin", "Scripts", "bin", "Library/mingw-w64/bin") and ext.lower() in (
                    "exe", "bat", "cmd"):
                found.add(stem)
        elif folder == "bin":
            found.add(name)
    return sorted(found)


def unknown(output: str) -> list[str]:
    return list(dict.fromkeys(bare(m) for m in MISSING_RE.findall(output)))


def similar(name: str, limit: int = 12) -> list[str]:
    """conda-forge packages with ``name`` in theirs, closest first; [] if that cannot be found out."""
    url = "https://api.anaconda.org/search?" + urllib.parse.urlencode({"name": name})
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            found = {p["name"] for p in json.loads(r.read(20 << 20))
                     if p.get("owner") == "conda-forge" or p["owner"]["login"] == "conda-forge"}
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return sorted(found, key=lambda n: (not n.startswith(name), len(n), n))[:limit]
