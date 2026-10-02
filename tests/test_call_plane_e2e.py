from __future__ import annotations
import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
import pytest
from nano_orchestrator.llm import JsonLLMClient
from nano_orchestrator.planning import plan_request
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "call_plane_e2e"

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]

def _build_binary(manifest: Path, name: str) -> Path:
    cargo = shutil.which("cargo")
    if cargo is None:
        pytest.skip("cargo is not installed")
    binary_name = f"{name}.exe" if os.name == "nt" else name
    binary = manifest.parent / "target" / "debug" / binary_name
    result = subprocess.run([cargo, "build", "--quiet", "--manifest-path", str(manifest)], text=True, capture_output=True, cwd=ROOT, check=False)
    if result.returncode != 0:
        raise AssertionError(f"failed to build {name}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}")
    if not binary.is_file():
        raise AssertionError(f"binary was not produced: {binary}")
    return binary

@pytest.fixture(scope="module")
def call_plane():
    binary = _build_binary(ROOT / "call-plane" / "Cargo.toml", "nano-call-plane")
    port = _free_port()
    filesystem_root = ROOT / "tests" / ".call-plane-e2e-root"
    filesystem_root.mkdir(parents=True, exist_ok=True)
    (filesystem_root / "inside.txt").write_text("hello from corpus\n", encoding="utf-8")
    (filesystem_root / "a.txt").write_text("A\n", encoding="utf-8")
    (filesystem_root / "b.txt").write_text("B\n", encoding="utf-8")
    env = os.environ.copy()
    env["NANO_CALL_PLANE_ADDR"] = f"127.0.0.1:{port}"
    env["NANO_FILESYSTEM_ROOT"] = str(filesystem_root)
    process = subprocess.Popen([str(binary)], cwd=ROOT / "call-plane", env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            if process.poll() is not None:
                stdout, stderr = process.communicate(timeout=1)
                raise AssertionError(f"call plane exited before becoming ready\nstdout:\n{stdout}\nstderr:\n{stderr}")
            time.sleep(0.05)
    else:
        process.kill()
        stdout, stderr = process.communicate(timeout=1)
        raise AssertionError(f"call plane did not become ready\nstdout:\n{stdout}\nstderr:\n{stderr}")
    yield f"127.0.0.1:{port}"
    process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)
    shutil.rmtree(filesystem_root, ignore_errors=True)

def _run_scheduler(plan_json: str, address: str) -> tuple[int, str, str]:
    binary = _build_binary(ROOT / "scheduler" / "Cargo.toml", "nano-scheduler")
    env = os.environ.copy()
    env["NANO_CALL_PLANE_ADDR"] = address
    result = subprocess.run([str(binary)], input=plan_json + "\n", text=True, capture_output=True, cwd=ROOT, env=env, check=False, timeout=30)
    return result.returncode, result.stdout, result.stderr

def _assert_expectations(trace: str, stderr: str, exit_code: int, expected: dict) -> None:
    assert exit_code == expected["exit_code"]
    for fragment in expected.get("require_trace", []):
        assert fragment in trace, f"missing trace fragment: {fragment!r}\n{trace}"
    for fragment in expected.get("forbid_trace", []):
        assert fragment not in trace, f"unexpected trace fragment: {fragment!r}\n{trace}"
    if expected["outcome"] == "failure":
        assert expected["error_code"] in trace
        assert f"retryable={str(expected['retryable']).lower()}" in trace
        assert trace.count("ATTEMPT  ") == expected["attempts"]
        assert "scheduler: task failure" in stderr
    else:
        assert "scheduler: plan complete" in trace

@pytest.mark.parametrize(
    "case",
    sorted(
        path.stem
        for path in FIXTURES.glob("*.md")
        if path.stem != "README"
    ),
)
def test_nl_to_call_plane_to_scheduler(case: str, call_plane: str):
    prompt = (FIXTURES / f"{case}.md").read_text(encoding="utf-8").strip()
    llm_response = (FIXTURES / f"{case}.json").read_text(encoding="utf-8")
    expected = json.loads((FIXTURES / f"{case}.expect.json").read_text(encoding="utf-8"))
    class FixtureLLM:
        def __init__(self):
            self.prompts = []

        def generate_execution_graph(self, received_prompt):
            self.prompts.append(received_prompt)
            return JsonLLMClient().generate_execution_graph(llm_response)

    fixture_llm = FixtureLLM()
    planning_result = plan_request(prompt, fixture_llm)
    assert fixture_llm.prompts == [prompt]
    plan = planning_result.plan
    exit_code, stdout, stderr = _run_scheduler(plan.model_dump_json(), call_plane)
    assert prompt
    assert planning_result.graph.nodes
    assert plan.tasks
    _assert_expectations(stdout, stderr, exit_code, expected)
