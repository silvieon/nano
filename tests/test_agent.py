"""Turn policy: memory context, confirmation gate, confirmation parsing, decide/repair."""

from __future__ import annotations

import pytest

from nano_orchestrator import agent
from nano_orchestrator.catalog import ToolCatalog
from nano_orchestrator.models import RuntimePlan, RuntimeTask, TurnDecision

CATALOG = ToolCatalog.from_dict({"services": {
    "printing": {"operations": {"print": {
        "object_key_argument": "printer",
        "input_schema": {"type": "object", "required": ["printer"], "x-nano-effects": "physical",
                         "properties": {"printer": {"type": "string", "x-nano-uri-schemes": ["ipp", "ipps", "socket"]},
                                        "content": {"type": "string"}}}}}},
    "memory": {"operations": {"recall": {"input_schema": {"type": "object", "properties": {}}}}},
    "network": {"operations": {"discover": {"input_schema": {"type": "object", "properties": {}}}}},
}})
URI = "ipp://10.0.0.5:631/ipp/print"


def memory_with(confirmed: bool | None) -> agent.MemoryContext:
    data = {"kind": "printer", "protocols": [{"protocol": "ipp", "uri": URI}]}
    if confirmed is not None:
        data["confirmed"] = confirmed
    return agent.MemoryContext(available=True, devices=[
        {"category": "devices", "key": "net-10.0.0.5", "title": "Office LaserJet", "tags": [], "data": data}])


def print_plan(printer) -> RuntimePlan:
    return RuntimePlan(tasks=[RuntimeTask(id="p", service="printing", operation="print",
                                          arguments={"printer": printer, "content": "Hello"})])


def test_gate_asks_for_unconfirmed_device_with_machine_readable_marker():
    mem = memory_with(None)
    gate = agent.physical_gate(print_plan(URI), CATALOG, mem.confirmed_uris(), mem, [])
    assert gate.pending == [URI]
    assert "**Office LaserJet**" in gate.question and "'Hello'" in gate.question
    assert gate.question.rstrip().endswith(f"(confirm: {URI})")


def test_gate_passes_confirmed_device_and_non_physical_ops():
    mem = memory_with(True)
    assert agent.physical_gate(print_plan(URI), CATALOG, mem.confirmed_uris(), mem, []).question == ""
    plan = RuntimePlan(tasks=[RuntimeTask(id="d", service="network", operation="discover")])
    assert agent.physical_gate(plan, CATALOG, set(), agent.MemoryContext(), []).question == ""


def test_gate_rejects_ref_targets_for_physical_ops():
    gate = agent.physical_gate(print_plan({"ref": "identify", "field": "devices"}), CATALOG, set(),
                               agent.MemoryContext(), [])
    assert gate.replan_note and not gate.question


def test_confirmation_round_trip():
    question = agent.physical_gate(print_plan(URI), CATALOG, set(), memory_with(None), []).question
    history = [{"role": "user", "content": "print hello"}, {"role": "assistant", "content": question},
               {"role": "user", "content": "Yes please"}]
    assert agent.pending_confirmation(history) == [URI]
    assert agent.is_affirmative("Yes please") and agent.is_affirmative("ok, go ahead")
    assert not agent.is_affirmative("no") and not agent.is_affirmative("which one is faster?")
    # Only the immediately preceding assistant message counts.
    later = history + [{"role": "assistant", "content": "Printed."}, {"role": "user", "content": "yes"}]
    assert agent.pending_confirmation(later) == []


def test_confirm_plan_marks_memory_and_updates_context():
    mem = memory_with(None)
    plan = agent.confirm_plan(mem, [URI, "socket://unknown:9100"])
    assert [t.arguments for t in plan.tasks] == [
        {"category": "devices", "key": "net-10.0.0.5", "data": {"confirmed": True}}]
    assert URI in mem.confirmed_uris()


def test_memory_context_from_recall_outputs():
    outputs = {
        "recall": {"entries": [
            {"category": "preferences", "key": "paper", "title": "Paper", "data": {"value": "A4"}, "tags": []},
            {"category": "devices", "key": "net-10.0.0.5", "title": "dup", "data": {}, "tags": []}]},
        "devices": {"entries": [{"category": "devices", "key": "net-10.0.0.5", "title": "Office LaserJet",
                                 "data": {"kind": "printer", "evidence": ["x" * 1000]}, "tags": ["printer"]}]},
    }
    mem = agent.MemoryContext.from_outputs(outputs)
    assert [r["key"] for r in mem.relevant] == ["paper"]  # devices are not listed twice
    assert "evidence" not in mem.devices[0]["data"]
    rendered = mem.render()
    assert rendered.startswith("KNOWN FROM MEMORY\n") and "Office LaserJet" in rendered


def test_turn_prompt_orders_sections():
    p = agent.build_turn_prompt([], memory_with(None), [], CATALOG, "user: hi", "print it", [URI])
    order = ["AVAILABLE TOOLS", "NANO TURN POLICY", "KNOWN FROM MEMORY", "CONVERSATION SO FAR",
             "CURRENT USER MESSAGE", "JUST CONFIRMED BY THE USER", "STEPS ALREADY RUN THIS TURN", "DECIDE"]
    positions = [p.index(s) for s in order]
    assert positions == sorted(positions)
    assert "Memory has already been searched" in p


class ScriptedDecider:
    def __init__(self, decisions):
        self.decisions = list(decisions)
        self.prompts: list[str] = []

    def decide(self, prompt):
        self.prompts.append(prompt)
        d = self.decisions.pop(0)
        if isinstance(d, Exception):
            raise d
        return d

    def generate_execution_graph(self, prompt):  # pragma: no cover
        raise NotImplementedError


def test_decide_turn_repairs_invalid_graph_then_compiles():
    bad = TurnDecision(action="run", graph={"version": 1, "nodes": [
        {"id": "p", "service": "printing", "operation": "print", "arguments": {"content": "x"}}]})
    good = TurnDecision(action="run", graph={"version": 1, "nodes": [
        {"id": "p", "service": "printing", "operation": "print", "arguments": {"printer": URI}}]})
    llm = ScriptedDecider([ValueError("not json"), bad, good])
    decision, plan, attempts = agent.decide_turn("PROMPT", llm, CATALOG, max_repairs=2)
    assert attempts == 3 and plan.tasks[0].arguments == {"printer": URI}
    assert "NOT A VALID TurnDecision" in llm.prompts[1]
    assert "MISSING_REQUIRED_ARGUMENT" in llm.prompts[2]


def test_decide_turn_gives_up_after_budget():
    llm = ScriptedDecider([ValueError("x")] * 3)
    with pytest.raises(agent.TurnPlanningError) as e:
        agent.decide_turn("PROMPT", llm, CATALOG, max_repairs=2)
    assert e.value.attempts == 3


def test_decide_turn_empty_run_is_a_reply():
    llm = ScriptedDecider([TurnDecision(action="run", graph={"version": 1, "nodes": []}, message="hi")])
    decision, plan, _ = agent.decide_turn("PROMPT", llm, CATALOG)
    assert decision.action == "reply" and decision.message == "hi" and plan is None


def test_device_intents_from_physical_operation_verbs():
    assert agent.device_intents("print 'hi' on the printer", CATALOG) == [agent.Intent("printing", "print")]
    assert agent.device_intents("Please get this printed", CATALOG) == [agent.Intent("printing", "print")]
    assert agent.device_intents("how do printers print?", CATALOG) == []
    assert agent.device_intents("what's on my network?", CATALOG) == []
    assert agent.device_intents("print it", None) == []


def test_devices_for_intent_uses_identified_capabilities():
    mem = memory_with(None)
    assert agent.devices_for(mem, agent.Intent("printing", "print")) == []
    mem.devices[0]["data"]["capabilities"] = ["print"]
    assert len(agent.devices_for(mem, agent.Intent("printing", "print"))) == 1


def test_unfulfilled_note_only_when_the_action_did_not_run():
    intents = [agent.Intent("printing", "print")]
    assert "printing.print did not run" in agent.unfulfilled_note(intents, [])
    ran = [{"tasks": [{"tool": "printing.print", "state": "SUCCEEDED"}]}]
    assert agent.unfulfilled_note(intents, ran) == ""
    failed = [{"tasks": [{"tool": "printing.print", "state": "FAILED"}]}]
    assert agent.unfulfilled_note(intents, failed) != ""


def test_device_references_resolve_to_accepted_uri():
    cat = ToolCatalog.from_dict({"services": {"printing": {"operations": {"print": {
        "object_key_argument": "printer",
        "input_schema": {"type": "object", "x-nano-effects": "physical", "properties": {
            "printer": {"type": "string", "x-nano-uri-schemes": ["ipp", "socket"]}}}}}}}})
    mem = memory_with(None)
    mem.devices[0]["data"]["protocols"].insert(0, {"protocol": "http", "uri": "http://10.0.0.5/"})
    mem.devices[0]["data"]["address"] = "10.0.0.5"
    for ref in ("net-10.0.0.5", "Office LaserJet", "10.0.0.5", URI):
        plan = print_plan(ref)
        agent.resolve_device_arguments(plan, cat, mem, [])
        assert plan.tasks[0].arguments["printer"] == URI, ref
    unknown = print_plan("the blue one")
    agent.resolve_device_arguments(unknown, cat, mem, [])
    assert unknown.tasks[0].arguments["printer"] == "the blue one"
    # Devices identified earlier in the same turn resolve too.
    steps = [{"tasks": [{"tool": "network.identify", "output": {"devices": [
        {"key": "net-10.0.0.9", "name": "Brother", "address": "10.0.0.9",
         "protocols": [{"protocol": "raw", "uri": "socket://10.0.0.9:9100"}]}]}}]}]
    plan = print_plan("net-10.0.0.9")
    agent.resolve_device_arguments(plan, cat, agent.MemoryContext(), steps)
    assert plan.tasks[0].arguments["printer"] == "socket://10.0.0.9:9100"


def _two_printer_memory() -> agent.MemoryContext:
    def dev(key, title, model, uri, confirmed=None):
        data = {"kind": "printer", "model": model, "capabilities": ["print"],
                "protocols": [{"protocol": "http", "uri": "http://x/"}, {"protocol": "ipp", "uri": uri}]}
        if confirmed:
            data["confirmed"] = True
        return {"category": "devices", "key": key, "title": title, "tags": [], "data": data}
    return agent.MemoryContext(available=True, devices=[
        dev("net-10.0.0.5", "Office LaserJet", "LaserJet Pro", "ipp://10.0.0.5:631/ipp/print"),
        dev("net-10.0.0.6", "Brother HL-L2350DW", "HL-L2350DW", "socket://10.0.0.6:9100"),
        {"category": "devices", "key": "net-10.0.0.7", "title": "Router", "tags": [], "data": {"kind": "router"}},
    ])


def test_candidates_question_and_pick():
    intent = agent.Intent("printing", "print")
    mem = _two_printer_memory()
    cands = agent.candidates(intent, CATALOG, mem, [])
    assert [c.uri for c in cands] == ["ipp://10.0.0.5:631/ipp/print", "socket://10.0.0.6:9100"]
    question, options = agent.choice_question(intent, cands)
    assert options == ["Office LaserJet (ipp://10.0.0.5:631/ipp/print)",
                       "Brother HL-L2350DW (socket://10.0.0.6:9100)"]
    history = [{"role": "user", "content": "print it"}, {"role": "assistant", "content": question},
               {"role": "user", "content": "the brother"}]
    uris = agent.pending_choice(history)
    assert uris == [c.uri for c in cands]
    assert agent.pick("the brother", uris, cands) == "socket://10.0.0.6:9100"
    assert agent.pick("second one", uris, cands) == "socket://10.0.0.6:9100"
    assert agent.pick("2", uris, cands) == "socket://10.0.0.6:9100"
    assert agent.pick("LaserJet please", uris, cands) == "ipp://10.0.0.5:631/ipp/print"
    assert agent.pick("whichever", uris, cands) is None
    assert agent.active_request(history, CATALOG) == "print it"


def test_mentioned_ignores_generic_words():
    cands = agent.candidates(agent.Intent("printing", "print"), CATALOG, _two_printer_memory(), [])
    assert agent.mentioned("print this on the printer", cands) == []
    assert [c.name for c in agent.mentioned("print on the laserjet", cands)] == ["Office LaserJet"]
    assert [c.name for c in agent.mentioned("print on 10.0.0.6", cands)] == ["Brother HL-L2350DW"]


def test_recent_device_follows_the_conversation():
    intent = agent.Intent("printing", "print")
    cands = agent.candidates(intent, CATALOG, _two_printer_memory(), [])
    question, _ = agent.choice_question(intent, cands)
    history = [
        {"role": "user", "content": "print it"},
        {"role": "assistant", "content": question},
        {"role": "user", "content": "the brother"},
        {"role": "assistant", "content": "Printed."},
        {"role": "user", "content": "print another on it"},
    ]
    assert agent.recent_device(history, cands) == "socket://10.0.0.6:9100"
    confirm_q = agent.physical_gate(print_plan("ipp://10.0.0.5:631/ipp/print"), CATALOG, set(),
                                    _two_printer_memory(), []).question
    history += [{"role": "assistant", "content": confirm_q}, {"role": "user", "content": "and again"}]
    assert agent.recent_device(history, cands) == "ipp://10.0.0.5:631/ipp/print"
    assert agent.recent_device([{"role": "user", "content": "print"}], cands) is None


def test_template_strings_and_nulls():
    from nano_orchestrator.catalog import argument_problems

    op = CATALOG.operation("printing", "print")
    assert argument_problems(op, {"printer": URI, "content": None}) == []
    problems = argument_problems(op, {"printer": "@{print_jobs.current.printer}", "content": "${text}"})
    assert len(problems) == 2 and all("template syntax" in p for p in problems)
    assert argument_problems(op, {"printer": URI, "content": "Price: {not a template"}) == []


def test_unresolvable_device_falls_back_to_the_chosen_one():
    plan = print_plan("@{print_jobs.current.printer}")
    agent.resolve_device_arguments(plan, CATALOG, agent.MemoryContext(), [],
                                   {"printing.print": "socket://10.0.0.6:9100"})
    assert plan.tasks[0].arguments["printer"] == "socket://10.0.0.6:9100"
    plan = print_plan(URI)  # an explicit, valid URI is never overridden
    agent.resolve_device_arguments(plan, CATALOG, agent.MemoryContext(), [],
                                   {"printing.print": "socket://10.0.0.6:9100"})
    assert plan.tasks[0].arguments["printer"] == URI


def test_decide_turn_drops_null_arguments():
    llm = ScriptedDecider([TurnDecision(action="run", graph={"version": 1, "nodes": [
        {"id": "p", "service": "printing", "operation": "print",
         "arguments": {"printer": URI, "content": "x", "job_name": None}}]})])
    _, plan, attempts = agent.decide_turn("PROMPT", llm, CATALOG)
    assert attempts == 1 and plan.tasks[0].arguments == {"printer": URI, "content": "x"}


def test_placeholder_device_is_sent_back_to_the_planner_not_the_user():
    gate = agent.physical_gate(print_plan("<URI_of_device_from_previous_step>"), CATALOG, set(),
                               memory_with(None), [])
    assert gate.replan_note and URI in gate.replan_note and not gate.question
    from nano_orchestrator.catalog import argument_problems

    assert argument_problems(CATALOG.operation("printing", "print"),
                             {"printer": "<URI_of_device_from_previous_step>"})
    assert argument_problems(CATALOG.operation("printing", "print"),
                             {"printer": URI, "content": "<b>bold</b> <html>"}) == []


def test_bare_yes_continues_the_last_device_request():
    history = [{"role": "user", "content": "print 'x' on the printer"},
               {"role": "assistant", "content": "Printing 'x' on the LaserJet..."},
               {"role": "user", "content": "yes"}]
    assert agent.active_request(history, CATALOG) == "print 'x' on the printer"
    history[-1]["content"] = "what's the weather?"
    assert agent.active_request(history, CATALOG) == "what's the weather?"


def test_identical_physical_step_is_not_repeated_in_a_turn():
    mem = memory_with(True)
    plan = print_plan(URI)
    done = {agent.physical_signature(plan.tasks[0])}
    gate = agent.physical_gate(plan, CATALOG, mem.confirmed_uris(), mem, [], done)
    assert "already succeeded" in gate.replan_note
    other = RuntimePlan(tasks=[RuntimeTask(id="p", service="printing", operation="print",
                                           arguments={"printer": URI, "content": "Page two"})])
    assert agent.physical_gate(other, CATALOG, mem.confirmed_uris(), mem, [], done).replan_note == ""


BROWSER_CATALOG = ToolCatalog.from_dict({"services": {"browser": {"operations": {"screenshot": {
    "input_schema": {"type": "object", "properties": {
        "url": {"type": "string"},
        "wait": {"type": "string", "enum": ["load", "domcontentloaded", "networkidle"]}}}}}}}})


def test_clarify_about_optional_enum_is_sent_back():
    ask = TurnDecision(action="clarify", message="Which wait?", options=["'load'", "networkidle"])
    note = agent.optional_choice_note(ask, BROWSER_CATALOG)
    assert note and "'wait'" in note and "optional" in note
    real = TurnDecision(action="clarify", message="Which printer?", options=["Brother", "HP"])
    assert agent.optional_choice_note(real, BROWSER_CATALOG) is None


def test_reply_without_opening_a_named_url_is_sent_back():
    assert "https://example.com" in agent.unread_url_note("read https://example.com please", [])
    ran = [{"step": 1, "tasks": [{"task_id": "r", "state": "SUCCEEDED"}]}]
    assert agent.unread_url_note("read https://example.com please", ran) is None
    assert agent.unread_url_note("what is the weather", []) is None


def test_decide_turn_adds_missing_depends_on_for_refs():
    class LLM:
        def decide(self, prompt):
            return TurnDecision(action="run", graph={"version": 1, "nodes": [
                {"id": "a", "service": "network", "operation": "discover", "arguments": {}},
                {"id": "b", "service": "memory", "operation": "recall",
                 "arguments": {"query": {"ref": "a", "field": "hosts"}}}]})

        def generate_execution_graph(self, prompt):
            raise AssertionError("unused")

    decision, plan, attempts = agent.decide_turn("p", LLM(), None, 0)
    assert attempts == 1
    assert next(t for t in plan.tasks if t.id == "b").depends_on == ["a"]
