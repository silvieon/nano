from __future__ import annotations

import http.server
import json
import threading

import pytest

from nano_codegen.daemon import Settings as CodegenSettings
from nano_codegen.daemon import build_daemon as build_codegen
from nano_codegen.daemon import check_code, strip_fences
from nano_daemon.testing import running
from nano_document.daemon import build_daemon as build_document
from nano_document.daemon import render_value

# -- document ------------------------------------------------------------------


async def test_compose_report_from_upstream_outputs(tmp_path):
    search_output = {
        "status": "FOUND",
        "candidates": [{"title": "Guide", "url": "https://x/guide", "snippet": "first layer"}],
    }
    async with running(build_document(state_dir=tmp_path)) as c:
        out = await c.ok(
            "compose",
            {
                "title": "Printer report",
                "summary": "All systems nominal.",
                "sections": [
                    {"heading": "Sources", "content": search_output},
                    {"heading": "Status", "content": {"printing": False, "progress": None}},
                    {"heading": "Notes", "content": "Plain text."},
                    "untitled content",
                ],
                "format": "both",
            },
        )
    md = out["markdown"]
    assert md.startswith("# Printer report")
    assert "- [Guide](https://x/guide) — first layer" in md
    assert "| printing | False |" in md
    assert "## Section 4" in md
    assert "<h1>Printer report</h1>" in out["html"]
    assert out["content"] == md


async def test_render_extract_template_and_artifact(tmp_path):
    async with running(build_document(state_dir=tmp_path)) as c:
        html = (await c.ok("render", {"markdown": "# T\n\n*x*"}))["html"]
        text = (await c.ok("extract_text", {"content": "<p>a</p><script>z</script><p>b</p>"}))["text"]
        filled = (await c.ok("template", {"template": "Hi $name, $missing", "values": {"name": "Ada"}}))["text"]
        state, saved, _, events = await c.call("save_artifact", {"content": "# Doc", "filename": "r.md"})
        from_file = await c.ok("extract_text", {"uri": saved["uri"]})
    assert "<em>x</em>" in html
    assert text == "a\nb"
    assert filled == "Hi Ada, $missing"
    assert state == "SUCCEEDED" and saved["size_bytes"] == 5
    assert from_file["text"] == "# Doc"


def test_render_value_fallbacks():
    assert render_value({"text": "t"}) == "t"
    assert render_value(None) == "_(no data)_"
    assert render_value({"a": {"b": 1}}).startswith("```json")


# -- codegen -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "lang", "valid"),
    [
        ("x = 1\n", "python", True),
        ("def f(:\n", "python", False),
        ('{"a": 1}', "json", True),
        ("{a: 1}", "json", False),
        ("a = 1", "toml", True),
        ("a: [1, 2]", "yaml", True),
        ("a: [1, 2", "yaml", False),
    ],
)
def test_check_code(code, lang, valid):
    assert check_code(code, lang)["valid"] is valid


def test_strip_fences():
    assert strip_fences("```python\nprint(1)\n```") == "print(1)"
    assert strip_fences("print(1)") == "print(1)"


async def test_run_is_disabled_by_default(tmp_path):
    async with running(build_codegen(CodegenSettings(env={}), state_dir=tmp_path)) as c:
        state, _, err, _ = await c.call("run", {"code": "print(1)"})
    assert state == "FAILED" and err.code == "PERMISSION_DENIED"


async def test_run_executes_isolated_with_timeout(tmp_path):
    s = CodegenSettings(env={"NANO_CODEGEN_ALLOW_RUN": "1", "NANO_CODEGEN_RUN_TIMEOUT_S": "5"})
    async with running(build_codegen(s, state_dir=tmp_path)) as c:
        ok = await c.ok("run", {"code": "import sys; print(sys.stdin.read().upper())", "stdin": "hi"})
        slow = await c.ok("run", {"code": "import time; time.sleep(30)", "timeout_s": 0.5})
        crash = await c.ok("run", {"code": {"code": "raise SystemExit(3)"}})
    assert ok["stdout"].strip() == "HI" and ok["exit_code"] == 0
    assert slow["timed_out"]
    assert crash["exit_code"] == 3


class _FakeLLM(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == "coder"
        reply = {"choices": [{"message": {"content": "```python\ndef add(a, b):\n    return a + b\n```"}}]}
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


async def test_generate_uses_openai_compatible_endpoint(tmp_path):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeLLM)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        s = CodegenSettings(env={
            "NANO_LLM_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}/v1",
            "NANO_CODEGEN_MODEL": "coder",
        })
        async with running(build_codegen(s, state_dir=tmp_path)) as c:
            out = await c.ok("generate", {"spec": "add two numbers", "language": "python"})
    finally:
        server.shutdown()
    assert out["code"].startswith("def add")
    assert out["check"]["valid"]


async def test_generate_without_model_is_not_retryable(tmp_path):
    async with running(build_codegen(CodegenSettings(env={}), state_dir=tmp_path)) as c:
        state, _, err, _ = await c.call("generate", {"spec": "x", "language": "python"})
    assert state == "FAILED" and not err.retryable
