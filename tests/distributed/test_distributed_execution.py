"""End-to-end distributed tool execution.

Each test runs nano-runtime and tool daemons as separate processes (one per
"pod") and drives them through the orchestrator's RuntimeClient, exactly as
in the Kubernetes deployment described in the README.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from nano_orchestrator.compiler import compile_execution_graph
from nano_orchestrator.models import ExecutionGraph, RuntimePlan, RuntimeTask
from nano_orchestrator.planning import plan_request
from nano_orchestrator.runtime_client import plan_state_name, task_state_name

PROBE = ["tests/distributed/probe_daemon.py"]


def plan(*tasks: dict) -> RuntimePlan:
    return RuntimePlan(tasks=[RuntimeTask(**t) for t in tasks])


def tasks_by_id(snapshot):
    return {t.task_id: t for t in snapshot.tasks}


def output(task) -> dict:
    from google.protobuf import json_format

    return json_format.MessageToDict(task.output)


def test_cross_daemon_pipeline_with_dataflow(make_cluster, tmp_path):
    """filesystem -> document -> filesystem, wired with {"ref": ...}."""
    c = make_cluster()
    ws = tmp_path / "ws"
    c.add_daemon("filesystem", ["-m", "nano_fs"], env={"NANO_FS_ROOTS": f"workspace={ws}"})
    c.add_daemon("document", ["-m", "nano_document"])
    c.start_runtime()

    graph = ExecutionGraph.model_validate({
        "version": 1,
        "nodes": [
            {"id": "seed", "service": "filesystem", "operation": "write",
             "arguments": {"path": "in/notes.txt", "content": "Nozzle at 210C; bed at 60C."}},
            {"id": "read", "service": "filesystem", "operation": "read",
             "arguments": {"path": "in/notes.txt"}, "depends_on": ["seed"]},
            {"id": "report", "service": "document", "operation": "compose",
             "arguments": {"title": "Printer notes",
                           "sections": [{"heading": "Raw", "content": {"ref": "read", "field": "content"}}]},
             "depends_on": ["read"]},
            {"id": "save", "service": "filesystem", "operation": "write",
             "arguments": {"path": "out/report.md", "content": {"ref": "report", "field": "markdown"}},
             "depends_on": ["report"]},
        ],
    })
    with c.client() as client:
        plan_id = client.submit(compile_execution_graph(graph))
        snap = client.wait(plan_id, timeout=30)
    assert plan_state_name(snap.state) == "SUCCEEDED", c.logs()
    text = (ws / "out" / "report.md").read_text()
    assert text.startswith("# Printer notes")
    assert "Nozzle at 210C" in text


def test_submit_is_set_and_forget(make_cluster):
    c = make_cluster()
    c.add_daemon("probe", PROBE)
    c.start_runtime()
    p = plan(
        {"id": "a", "service": "probe", "operation": "sleep", "arguments": {"seconds": 1.0}},
        {"id": "b", "service": "probe", "operation": "sleep", "arguments": {"seconds": 0.2},
         "depends_on": ["a"]},
    )
    client = c.client()
    started = time.monotonic()
    plan_id = client.submit(p)
    submit_latency = time.monotonic() - started
    client.close()  # orchestrator walks away

    assert submit_latency < 0.5, f"submit took {submit_latency:.3f}s"
    time.sleep(1.6)

    with c.client() as later:  # a different client, later
        snap = later.wait(plan_id, timeout=10)
    assert plan_state_name(snap.state) == "SUCCEEDED"
    assert all(output(t)["runs"] == 1 for t in snap.tasks)


def test_idempotent_resubmission(make_cluster):
    c = make_cluster()
    c.add_daemon("probe", PROBE)
    c.start_runtime()
    p = plan({"id": "a", "service": "probe", "operation": "sleep", "arguments": {"seconds": 0.3}})
    with c.client() as client:
        first = client.submit(p, plan_id="fixed-id")
        second = client.submit(p, plan_id="fixed-id")
        snap = client.wait(first, timeout=10)
    assert first == second == "fixed-id"
    assert output(tasks_by_id(snap)["a"])["runs"] == 1


def test_event_stream_resumes_from_cursor_without_gaps(make_cluster):
    c = make_cluster()
    c.add_daemon("probe", PROBE)
    c.start_runtime()
    p = plan(*[
        {"id": f"t{i}", "service": "probe", "operation": "sleep", "arguments": {"seconds": 0.2}}
        for i in range(4)
    ])
    with c.client() as client:
        plan_id = client.submit(p)
        first = []
        for e in client.events(plan_id):
            if e.sequence:
                first.append(e.sequence)
            if len(first) >= 5:
                break  # disconnect mid-plan
        rest = [e.sequence for e in client.events(plan_id, after=first[-1]) if e.sequence]
        replay = [e.sequence for e in client.events(plan_id, follow=False) if e.sequence]
    seqs = first + rest
    assert seqs == list(range(1, len(seqs) + 1)), seqs
    assert replay == seqs


def test_durable_object_routing_is_sticky_across_replicas(make_cluster):
    c = make_cluster()
    c.add_daemon("probe", PROBE, replicas=3)
    c.start_runtime()
    keys = [f"printer-{i}" for i in range(8)]
    p = plan(*[
        {"id": f"{k}-{n}", "service": "probe", "operation": "whoami", "arguments": {"key": k}}
        for k in keys for n in range(3)
    ])
    with c.client() as client:
        snap = client.wait(client.submit(p), timeout=20)
    assert plan_state_name(snap.state) == "SUCCEEDED"
    owner: dict[str, set[str]] = {}
    for t in snap.tasks:
        out = output(t)
        owner.setdefault(out["key"], set()).add(out["instance"])
        assert t.object_key == out["key"]
    assert all(len(v) == 1 for v in owner.values()), owner  # one owner per key
    assert len({next(iter(v)) for v in owner.values()}) > 1  # keys spread over replicas


def test_exclusive_object_serializes_across_plans(make_cluster):
    c = make_cluster()
    c.add_daemon("probe", PROBE, replicas=2)
    c.start_runtime()
    with c.client() as client:
        ids = [
            client.submit(plan({"id": "hold", "service": "probe", "operation": "exclusive_hold",
                                "arguments": {"key": "printer-A", "seconds": 0.2}}))
            for _ in range(4)
        ]
        snaps = [client.wait(i, timeout=20) for i in ids]
    peaks = [output(s.tasks[0])["peak"] for s in snaps]
    instances = {output(s.tasks[0])["instance"] for s in snaps}
    assert peaks == [1, 1, 1, 1]  # four plans, never concurrent on one object
    assert len(instances) == 1


def test_transient_daemon_errors_are_retried(make_cluster):
    c = make_cluster()
    c.add_daemon("probe", PROBE)
    c.start_runtime()
    p = plan(
        {"id": "ok", "service": "probe", "operation": "flaky", "arguments": {"failures": 2}, "retry_limit": 2},
        {"id": "exhausted", "service": "probe", "operation": "flaky", "arguments": {"failures": 5}, "retry_limit": 1},
        {"id": "after", "service": "probe", "operation": "whoami", "depends_on": ["exhausted"]},
    )
    with c.client() as client:
        snap = client.wait(client.submit(p), timeout=20)
    t = tasks_by_id(snap)
    assert task_state_name(t["ok"].state) == "SUCCEEDED" and t["ok"].attempt == 3
    assert task_state_name(t["exhausted"].state) == "FAILED" and t["exhausted"].error.code == "TRANSIENT"
    assert task_state_name(t["after"].state) == "SKIPPED"


def test_daemon_crash_mid_task_is_retried_on_restart(make_cluster):
    c = make_cluster()
    [probe] = c.add_daemon("probe", PROBE)
    c.start_runtime()
    p = plan({"id": "work", "service": "probe", "operation": "sleep",
              "arguments": {"seconds": 1.5}, "retry_limit": 3})
    with c.client() as client:
        plan_id = client.submit(p)
        time.sleep(0.5)
        probe.kill()             # pod crash mid-execution
        time.sleep(0.3)
        probe.start()            # StatefulSet brings the same identity back
        snap = client.wait(plan_id, timeout=30)
    t = snap.tasks[0]
    assert plan_state_name(snap.state) == "SUCCEEDED", c.logs()
    # Attempt 1 was journaled as INTERRUPTED (retryable); the runtime retried.
    assert t.attempt >= 2


def test_resumable_operation_survives_daemon_crash_without_retry(make_cluster):
    c = make_cluster()
    [probe] = c.add_daemon("probe", PROBE)
    c.start_runtime()
    p = plan({"id": "job", "service": "probe", "operation": "resumable_sleep", "arguments": {"seconds": 1.5}})
    with c.client() as client:
        plan_id = client.submit(p)
        time.sleep(0.6)
        probe.kill()
        probe.start()
        snap = client.wait(plan_id, timeout=30)
    t = snap.tasks[0]
    out = output(t)
    assert plan_state_name(snap.state) == "SUCCEEDED", c.logs()
    assert t.attempt == 1          # same attempt: re-attached, not retried
    assert out["resumed"] is True
    assert out["runs"] == 2        # handler re-entered once after restart, continuing its checkpoint


def test_runtime_crash_recovers_in_flight_plan(make_cluster):
    c = make_cluster()
    c.add_daemon("probe", PROBE)
    rt = c.start_runtime()
    p = plan(
        {"id": "first", "service": "probe", "operation": "sleep", "arguments": {"seconds": 1.2}},
        {"id": "second", "service": "probe", "operation": "sleep", "arguments": {"seconds": 0.2},
         "depends_on": ["first"]},
    )
    client = c.client()
    plan_id = client.submit(p)
    time.sleep(0.5)
    client.close()
    rt.kill()                    # runtime pod dies while "first" runs on the daemon
    time.sleep(0.3)
    rt.start()                   # restarted with the same PVC (state_dir)
    with c.client() as client:
        snap = client.wait(plan_id, timeout=30)
    t = tasks_by_id(snap)
    assert plan_state_name(snap.state) == "SUCCEEDED", c.logs()
    # The daemon kept running "first"; the restarted runtime re-attached to
    # the same attempt instead of executing it again.
    assert t["first"].attempt == 1
    assert output(t["first"])["runs"] == 1


def test_cancel_plan_propagates_to_daemon(make_cluster):
    c = make_cluster()
    [probe] = c.add_daemon("probe", PROBE)
    c.start_runtime()
    p = plan(
        {"id": "long", "service": "probe", "operation": "sleep", "arguments": {"seconds": 30}},
        {"id": "next", "service": "probe", "operation": "whoami", "depends_on": ["long"]},
    )
    with c.client() as client:
        plan_id = client.submit(p)
        time.sleep(0.6)
        assert client.cancel(plan_id, "user changed their mind")
        snap = client.wait(plan_id, timeout=10)
    t = tasks_by_id(snap)
    assert plan_state_name(snap.state) == "CANCELLED"
    assert task_state_name(t["long"].state) == "CANCELLED"
    assert task_state_name(t["next"].state) in {"SKIPPED", "CANCELLED"}

    # The daemon's journal shows the execution itself was cancelled.
    journal = Path(probe.env["NANO_DAEMON_STATE_DIR"]) / "journal.sqlite3"
    deadline = time.monotonic() + 5
    state = None
    while time.monotonic() < deadline:
        with sqlite3.connect(journal) as db:
            row = db.execute("SELECT state FROM executions WHERE task_id = ?", (f"{plan_id}/long",)).fetchone()
        state = row and row[0]
        if state == 6:  # TASK_STATE_CANCELLED
            break
        time.sleep(0.1)
    assert state == 6


def test_pause_and_resume_through_runtime(make_cluster):
    c = make_cluster()
    c.add_daemon("probe", PROBE)
    c.start_runtime()
    p = plan({"id": "job", "service": "probe", "operation": "sleep", "arguments": {"seconds": 0.8}})
    with c.client() as client:
        plan_id = client.submit(p)
        time.sleep(0.3)
        assert client.control_task(plan_id, "job", "pause")
        time.sleep(1.0)
        paused = tasks_by_id(client.plan_snapshot(plan_id))["job"]
        assert task_state_name(paused.state) == "PAUSED"
        assert client.control_task(plan_id, "job", "resume")
        snap = client.wait(plan_id, timeout=10)
    assert plan_state_name(snap.state) == "SUCCEEDED"


def test_unknown_service_and_unreachable_daemon(make_cluster):
    c = make_cluster()
    [probe] = c.add_daemon("probe", PROBE)
    c.start_runtime()
    probe.kill()
    p = plan(
        {"id": "ghost", "service": "nope", "operation": "x"},
        {"id": "down", "service": "probe", "operation": "whoami", "retry_limit": 1},
    )
    with c.client() as client:
        snap = client.wait(client.submit(p), timeout=30)
    t = tasks_by_id(snap)
    assert t["ghost"].error.code == "UNKNOWN_SERVICE" and t["ghost"].attempt == 1
    assert t["down"].error.code == "DAEMON_UNAVAILABLE" and t["down"].attempt == 2


def test_daemon_self_registration_and_catalog(make_cluster):
    c = make_cluster()
    from harness import free_port

    c.runtime_port = free_port()
    c.start_runtime()
    c.add_daemon("probe", PROBE, register=True)
    c.add_daemon("document", ["-m", "nano_document"], register=True)
    with c.client() as client:
        deadline = time.monotonic() + 10
        services = {}
        while time.monotonic() < deadline and len(services) < 2:
            services = {s.service: s for s in client.list_services()}
            time.sleep(0.2)
        assert services["probe"].source == "registered"
        catalog = client.catalog(refresh=True)
        assert "compose" in catalog.services["document"].operations
        assert catalog.services["probe"].operations["whoami"].object_key_argument == "key"

        # The planner validates against what is actually deployed.
        class LLM:
            def __init__(self):
                self.prompts = []
                self.responses = [
                    {"version": 1, "nodes": [{"id": "a", "service": "probe", "operation": "teleport"}]},
                    {"version": 1, "nodes": [{"id": "a", "service": "probe", "operation": "whoami",
                                              "arguments": {"key": "k"}}]},
                ]

            def generate_execution_graph(self, prompt):
                self.prompts.append(prompt)
                return ExecutionGraph.model_validate(self.responses.pop(0))

        llm = LLM()
        result = plan_request("who are you", llm, catalog=catalog)
        assert "service: probe" in llm.prompts[0]
        snap = client.wait(client.submit(result.plan), timeout=10)
    assert plan_state_name(snap.state) == "SUCCEEDED"
