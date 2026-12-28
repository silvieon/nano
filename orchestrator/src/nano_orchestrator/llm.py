from __future__ import annotations

import importlib
import json
import os
import time
from collections.abc import Iterator
from typing import Protocol
from urllib import request

from dotenv import load_dotenv

from . import steps
from .catalog import ToolCatalog
from .models import ExecutionGraph, TurnDecision
from .usage import Meter

load_dotenv()


class LLMClient(Protocol):
    """Provider-independent interface used by the Nano orchestrator."""

    def generate_execution_graph(self, prompt: str) -> ExecutionGraph:
        ...


class ChatResponder(Protocol):
    """Optional capability: free-text chat, used to write the reply in chat.

    Clients without it still work in chat; Nano then answers with a
    deterministic summary of the task results instead.
    """

    def chat(self, messages: list[dict[str, str]], *, stream: bool = False) -> str | Iterator[str]:
        ...


def _content_text(content: object) -> str:
    if isinstance(content, list):
        return "".join(
            item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text"
        )
    return content if isinstance(content, str) else ""


class JsonLLMClient:
    """Deterministic fixture client used by tests."""

    def generate_execution_graph(self, response: str) -> ExecutionGraph:
        payload = json.loads(response)
        return ExecutionGraph.model_validate(payload)


class OpenAICompatibleLLM:
    """LLM client for OpenAI-compatible chat-completions APIs."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 300.0,
        reasoning_effort: str = "",
        one_step: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.reasoning_effort = reasoning_effort
        self.one_step = one_step  # plan one tool call at a time; see steps.py
        self.meter: Meter | None = None  # see usage.py

    def _request(self, payload: dict) -> request.Request:
        if self.reasoning_effort:
            payload = {**payload, "reasoning_effort": self.reasoning_effort}
        return request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )

    def _count(self, usage: dict | None, started: float) -> None:
        if self.meter is not None:
            self.meter.add(self.model, usage, time.monotonic() - started)

    def _complete(self, payload: dict) -> str:
        started = time.monotonic()
        with request.urlopen(self._request(payload), timeout=self.timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
        self._count(result.get("usage"), started)
        return _content_text(result["choices"][0]["message"]["content"])

    def decide(self, prompt: str) -> TurnDecision:
        """Next step of a chat turn: run a graph, ask a question, or reply."""
        system = (
            "You are the planning component of Nano, an assistant that gets work done by running tools. "
            "Read the tool list, policy, memory, conversation and the results of steps already run, then "
            "return only JSON matching the TurnDecision schema. "
            'action "run": put an ExecutionGraph in graph; nodes call the listed services and operations '
            "with exactly the listed argument names. depends_on orders nodes; a node that consumes another "
            'node\'s output uses {"ref": "<node_id>", "field": "<path>"} and lists that node in depends_on. '
            "Node IDs are unique; no cycles. "
            'action "clarify": put one short question in message and the choices in options. '
            'action "reply": put the answer for the user in message; graph is null. '
            "Never claim a step succeeded unless its result says so."
        )
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "turn_decision", "strict": False,
                                "schema": TurnDecision.model_json_schema()},
            },
        }
        content = self._complete(payload)
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError("LLM returned invalid JSON for TurnDecision") from exc
        return TurnDecision.model_validate(data)

    def next_step(self, prompt: str, catalog: ToolCatalog) -> TurnDecision:
        """Like :meth:`decide`, one tool call at a time and constrained to the catalog (see steps.py)."""
        decision = steps.parse(self._complete({
            "model": self.model, "temperature": 0.1, "max_tokens": steps.MAX_TOKENS,
            "messages": [{"role": "system", "content": steps.SYSTEM}, {"role": "user", "content": prompt}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "next_step", "strict": False, "schema": steps.schema(steps.shown(catalog))}},
        }))
        if missing := steps.text_to_write(decision):
            node, argument, about = missing
            path = str(node.arguments.get("path", ""))
            messages = steps.writer_messages(prompt, path, about)
            for _ in range(3):
                text = steps.unfenced(self._complete({
                    "model": self.model, "temperature": 0.3, "max_tokens": steps.MAX_TEXT_TOKENS, "messages": messages}),
                    path)
                node.arguments[argument] = steps.exact(prompt, text)
                if not (problem := steps.text_problem(path, text)
                        or steps.missing_piece(messages[1]["content"], text)):
                    break
                messages = [*messages[:2], {"role": "assistant", "content": text}, {
                    "role": "user", "content": f"{problem} Write the complete, corrected file. Only the file."}]
        return decision

    def chat(self, messages: list[dict[str, str]], *, stream: bool = False) -> str | Iterator[str]:
        """Plain chat completion; with ``stream`` yields text deltas."""
        payload = {"model": self.model, "messages": messages, "stream": stream}
        if not stream:
            return self._complete(payload)
        return self._stream({**payload, "stream_options": {"include_usage": True}})

    def _stream(self, payload: dict) -> Iterator[str]:
        started, usage = time.monotonic(), None
        with request.urlopen(self._request(payload), timeout=self.timeout) as response:
            for raw in response:
                line = raw.decode("utf-8").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                usage = chunk.get("usage") or usage
                for choice in chunk.get("choices") or []:
                    text = _content_text((choice.get("delta") or {}).get("content"))
                    if text:
                        yield text
        self._count(usage, started)

    def generate_execution_graph(self, prompt: str) -> ExecutionGraph:
        schema = ExecutionGraph.model_json_schema()

        system_prompt = (
            "You are the planning component of Nano, an agentic intelligence focused on automated task execution. "
            "Convert the user's request into an execution graph. "
            "Return only JSON matching the supplied schema. "
            "Do not execute tools yourself. "

            "The execution graph has two separate dependency concepts. "
            "depends_on expresses execution ordering: a node must not start "
            "until every node listed in depends_on has completed successfully. "
            "Independent nodes must have an empty depends_on list. "
            "Do not add dependencies merely because two nodes are related. "
            "Only add a dependency when the later operation actually requires "
            "the earlier operation to complete. "

            "When an argument consumes the output of another node, represent "
            "that data dependency using exactly this form: "
            '{"ref": "<node_id>"}. '
            "The referenced value must be an actual node ID in the graph. "

            "Every node that consumes another node's output must include that "
            "producer in depends_on as well as using the structured ref. "

            "Never use ref for service names, device names, filenames, URLs, "
            "external resources, literal strings, or other ordinary values. "

            "Do not use ref_id or source to represent task dependencies. "
            "source is ordinary argument data. "

            "Do not encode task references using templates, interpolation, "
            "dollar-sign syntax, bracket syntax, or bare strings. "
            "Use only the structured {ref: node_id} representation. "

            "Keep ordinary argument values as ordinary values. "
            "Do not turn identifiers into task references merely because they "
            "resemble node IDs. "

            "For multi-step operations where a later step requires an earlier "
            "step to finish but does not consume its output, include the earlier "
            "node in depends_on. "

            "The graph must contain unique node IDs, valid dependencies, no "
            "self-dependencies, and no dependency cycles."
        )

        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": system_prompt,
                },
                {
                    "role": "user",
                    "content": prompt,
                },
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "execution_graph",
                    "strict": True,
                    "schema": schema,
                },
            },
        }

        content = self._complete(payload)

        try:
            graph_payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "LLM returned invalid JSON for ExecutionGraph"
            ) from exc

        return ExecutionGraph.model_validate(graph_payload)


def load_custom_adapter(spec: str) -> LLMClient:
    """
    Load a user-defined adapter.

    Example:
        NANO_LLM_ADAPTER=my_adapter:MyLLM
    """
    try:
        module_name, class_name = spec.split(":", 1)
    except ValueError as exc:
        raise ValueError(
            "NANO_LLM_ADAPTER must have the form module:ClassName"
        ) from exc

    module = importlib.import_module(module_name)
    adapter_class = getattr(module, class_name)

    client = adapter_class()

    if not hasattr(client, "generate_execution_graph"):
        raise TypeError(
            f"{spec} does not implement generate_execution_graph()"
        )

    return client


def load_llm_client() -> LLMClient:
    """
    Construct the configured LLM provider.

    Supported providers:

        fixture
            Deterministic JSON fixture client.

        openai-compatible
            Any OpenAI-compatible chat-completions endpoint.

        custom
            Python adapter specified by NANO_LLM_ADAPTER.
    """
    provider = os.getenv("NANO_LLM_PROVIDER", "openai-compatible")

    if provider == "fixture":
        return JsonLLMClient()

    if provider == "openai-compatible":
        base_url = os.getenv(
            "NANO_LLM_BASE_URL",
            "http://localhost:11434/v1",
        )
        api_key = os.getenv("NANO_LLM_API_KEY", "local")
        model = os.getenv("NANO_LLM_MODEL")

        if not model:
            raise RuntimeError(
                "NANO_LLM_MODEL must be set when using "
                "the openai-compatible provider"
            )

        planning = os.getenv("NANO_LLM_PLANNING") or "auto"
        if planning not in ("auto", "steps", "graph"):
            raise ValueError(f"NANO_LLM_PLANNING must be auto, steps or graph, not {planning!r}")

        return OpenAICompatibleLLM(
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout=float(os.getenv("NANO_LLM_TIMEOUT_S") or 300),
            reasoning_effort=os.getenv("NANO_LLM_REASONING_EFFORT", ""),
            one_step=planning == "steps" or (planning == "auto" and steps.is_local(base_url)),
        )

    if provider == "custom":
        adapter = os.getenv("NANO_LLM_ADAPTER")

        if not adapter:
            raise RuntimeError(
                "NANO_LLM_ADAPTER must be set when using "
                "the custom provider"
            )

        return load_custom_adapter(adapter)

    raise ValueError(
        f"Unknown NANO_LLM_PROVIDER: {provider!r}"
    )
