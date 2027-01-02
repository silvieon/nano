"""Nano document daemon: compose, render and extract documents.

Operations are pure transformations (no filesystem access): compose a report
from upstream task outputs, render Markdown to HTML, extract text from HTML,
Markdown or PDF artifacts, and fill templates. Persist results with the
filesystem daemon (``write`` with ``content: {"ref": ...}``).
"""

from __future__ import annotations

import html as htmllib
import json
import os
import string
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from nano_daemon import InvalidInput, PermissionDenied, Result, TaskContext, ToolDaemon, Unavailable

S = "string"


def _md_to_html(md: str) -> str:
    try:
        import markdown
    except ImportError:
        return "<pre>" + htmllib.escape(md) + "</pre>"
    return markdown.markdown(md, extensions=["tables", "fenced_code", "sane_lists"])


def _html_to_text(html_text: str) -> str:
    from html.parser import HTMLParser

    class P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.out: list[str] = []
            self.skip = 0

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style"):
                self.skip += 1
            if tag in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"):
                self.out.append("\n")

        def handle_endtag(self, tag):
            if tag in ("script", "style") and self.skip:
                self.skip -= 1

        def handle_data(self, data):
            if not self.skip:
                self.out.append(data)

    p = P()
    p.feed(html_text)
    return "\n".join(" ".join(line.split()) for line in "".join(p.out).splitlines() if line.strip())


def render_value(value: Any, depth: int = 0) -> str:
    """Render an upstream task output as readable Markdown."""
    if value is None:
        return "_(no data)_"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, list):
        if all(isinstance(v, dict) and "url" in v for v in value):
            return "\n".join(
                f"- [{v.get('title') or v['url']}]({v['url']})"
                + (f" — {v['snippet']}" if v.get("snippet") else "")
                for v in value
            )
        return "\n".join(f"- {render_value(v, depth + 1)}" for v in value)
    if isinstance(value, dict):
        for key in ("markdown", "text", "content"):
            if isinstance(value.get(key), str):
                return value[key]
        if isinstance(value.get("candidates"), list):
            return render_value(value["candidates"], depth)
        if depth == 0 and all(not isinstance(v, (dict, list)) for v in value.values()):
            rows = "\n".join(f"| {k} | {v} |" for k, v in value.items())
            return "| field | value |\n|---|---|\n" + rows
        return "```json\n" + json.dumps(value, indent=2, ensure_ascii=False) + "\n```"
    return str(value)


def build_daemon(**daemon_kwargs: Any) -> ToolDaemon:
    d = ToolDaemon("document", version="0.2.0", **daemon_kwargs)

    @d.operation(
        "compose",
        description="Assemble a Markdown (and optional HTML) report from titled sections; section content may be upstream outputs.",
        input_schema={
            "type": "object",
            "required": ["sections"],
            "properties": {
                "title": {"type": S},
                "summary": {"type": S},
                "sections": {"type": "array"},
                "format": {"type": S, "enum": ["markdown", "html", "both"]},
            },
        },
    )
    async def compose(ctx: TaskContext, args: dict[str, Any]):
        parts = []
        if args.get("title"):
            parts.append(f"# {args['title']}")
        if args.get("summary"):
            parts.append(args["summary"])
        for i, section in enumerate(args["sections"], 1):
            if not isinstance(section, dict):
                section = {"content": section}
            heading = section.get("heading") or f"Section {i}"
            parts.append(f"## {heading}\n\n{render_value(section.get('content'))}")
        md = "\n\n".join(parts).strip() + "\n"
        fmt = args.get("format") or "markdown"
        out: dict[str, Any] = {"markdown": md, "sections": len(args["sections"])}
        if fmt in ("html", "both"):
            out["html"] = _md_to_html(md)
        out["content"] = out["html"] if fmt == "html" else md
        return out

    @d.operation(
        "render",
        description="Render Markdown to HTML.",
        input_schema={"type": "object", "required": ["markdown"], "properties": {"markdown": {"type": S}}},
    )
    async def render(ctx, args):
        return {"html": _md_to_html(args["markdown"])}

    # name=path;name=path, as for the filesystem daemon
    roots = [Path(r.partition("=")[2]).resolve() for r in os.environ.get("NANO_FS_ROOTS", "").split(";") if "=" in r]

    def readable(path: Path) -> bool:
        """Workspace files and artifacts. Not, for example, Nano's own configuration."""
        path = path.resolve()
        if any(path.is_relative_to(r) for r in roots):
            return True
        daemons = d.state_dir.resolve().parent  # <daemons>/<name>/artifacts/...
        return path.is_relative_to(daemons) and path.relative_to(daemons).parts[1:2] == ("artifacts",)

    @d.operation(
        "extract_text",
        description="Extract plain text from HTML/Markdown content or a PDF/text artifact URI.",
        input_schema={
            "type": "object",
            "properties": {
                "content": {"type": S},
                "format": {"type": S, "enum": ["html", "markdown", "text"]},
                "uri": {"type": S},
            },
        },
    )
    async def extract_text(ctx, args):
        if args.get("uri"):
            uri = args["uri"]
            parsed = urlparse(uri)
            if parsed.scheme != "file":
                raise InvalidInput("only file:// artifact URIs are supported")
            path = Path(url2pathname(parsed.path))
            if not readable(path):
                raise PermissionDenied(f"{uri} is neither a tool's artifact nor in the workspace")
            if not path.is_file():
                raise InvalidInput(f"artifact not found: {uri}")
            if path.suffix.lower() == ".pdf" or path.read_bytes()[:5] == b"%PDF-":
                try:
                    from pypdf import PdfReader
                except ImportError as e:
                    raise Unavailable("PDF extraction needs pypdf", retryable=False) from e
                reader = PdfReader(str(path))
                text = "\n".join(page.extract_text() or "" for page in reader.pages)
                return {"text": text, "pages": len(reader.pages)}
            return {"text": path.read_text(encoding="utf-8", errors="replace")}
        content = args.get("content")
        if content is None:
            raise InvalidInput("provide content or uri")
        fmt = args.get("format") or ("html" if "<" in content and ">" in content else "text")
        if fmt == "html":
            return {"text": _html_to_text(content)}
        if fmt == "markdown":
            return {"text": _html_to_text(_md_to_html(content))}
        return {"text": content}

    @d.operation(
        "template",
        description="Fill a $placeholder template with values (missing keys are left as-is).",
        input_schema={
            "type": "object",
            "required": ["template", "values"],
            "properties": {"template": {"type": S}, "values": {"type": "object"}},
        },
    )
    async def template(ctx, args):
        values = {k: render_value(v) for k, v in args["values"].items()}
        return {"text": string.Template(args["template"]).safe_substitute(values)}

    @d.operation(
        "save_artifact",
        description="Store text as a downloadable artifact (returns an ArtifactRef).",
        produces_artifacts=True,
        input_schema={
            "type": "object",
            "required": ["content"],
            "properties": {"content": {"type": S}, "filename": {"type": S}, "mime_type": {"type": S}},
        },
    )
    async def save_artifact(ctx, args):
        name = Path(args.get("filename") or "document.md").name
        path = ctx.artifact_dir / name
        path.write_text(args["content"], encoding="utf-8")
        ref = await ctx.artifact(path, args.get("mime_type") or "text/markdown")
        return Result({"uri": ref.uri, "sha256": ref.sha256, "size_bytes": ref.size_bytes}, [ref])

    return d


def main() -> None:
    build_daemon().main()


if __name__ == "__main__":
    main()
