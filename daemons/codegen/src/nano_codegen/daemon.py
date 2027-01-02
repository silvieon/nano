"""Nano codegen daemon: generate, check and (optionally) run code.

* ``generate`` calls an OpenAI-compatible model (``NANO_CODEGEN_*``, falling
  back to the planner's ``NANO_LLM_*`` settings).
* ``check`` validates Python/JSON/TOML/YAML syntax without executing it.
* ``run`` executes Python in an isolated interpreter (``-I``) in a temporary
  directory with a timeout. It is **disabled** unless
  ``NANO_CODEGEN_ALLOW_RUN=1`` — run this daemon in its own container/pod
  (see deploy/kubernetes) when enabling it.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import sys
import tempfile
import time
import tomllib
from typing import Any

from nano_daemon import InvalidInput, PermissionDenied, TaskContext, ToolDaemon, Transient, Unavailable

S = "string"
_FENCE = re.compile(r"^```[\w+-]*\n(.*?)\n```\s*$", re.S)


class Settings:
    def __init__(self, env: dict[str, str] | None = None) -> None:
        env = dict(os.environ if env is None else env)
        pick = lambda k, d=None: env.get(f"NANO_CODEGEN_{k}") or env.get(f"NANO_LLM_{k}") or d  # noqa: E731
        self.base_url = pick("BASE_URL")
        self.api_key = pick("API_KEY", "local")
        self.model = pick("MODEL")
        self.allow_run = env.get("NANO_CODEGEN_ALLOW_RUN", "").lower() in {"1", "true", "yes"}
        self.run_timeout_s = float(env.get("NANO_CODEGEN_RUN_TIMEOUT_S", "20"))
        self.max_output = int(env.get("NANO_CODEGEN_MAX_OUTPUT", "65536"))


def strip_fences(text: str) -> str:
    m = _FENCE.match(text.strip())
    return m.group(1) if m else text.strip()


def check_code(code: str, language: str) -> dict[str, Any]:
    errors: list[str] = []
    lang = language.lower()
    try:
        if lang in ("python", "py"):
            ast.parse(code)
        elif lang == "json":
            json.loads(code)
        elif lang == "toml":
            tomllib.loads(code)
        elif lang in ("yaml", "yml"):
            try:
                import yaml
            except ImportError as e:
                raise Unavailable("YAML checks need PyYAML", retryable=False) from e
            list(yaml.safe_load_all(code))
        else:
            raise InvalidInput(f"unsupported language {language!r}")
    except (SyntaxError, ValueError, tomllib.TOMLDecodeError) as e:
        errors.append(f"{type(e).__name__}: {e}")
    except Exception as e:  # yaml.YAMLError and friends
        if isinstance(e, (InvalidInput, Unavailable)):
            raise
        errors.append(f"{type(e).__name__}: {e}")
    return {"valid": not errors, "errors": errors, "language": lang}


def build_daemon(settings: Settings | None = None, **daemon_kwargs: Any) -> ToolDaemon:
    st = settings or Settings()
    d = ToolDaemon("codegen", version="0.2.0", **daemon_kwargs)

    @d.operation(
        "generate",
        description="Generate code for a specification using the configured model.",
        long_running=True,
        input_schema={
            "type": "object",
            "required": ["spec", "language"],
            "properties": {"spec": {"type": S}, "language": {"type": S}, "context": {"type": ["string", "object", "array"]}},
        },
    )
    async def generate(ctx: TaskContext, args: dict[str, Any]):
        if not (st.base_url and st.model):
            raise Unavailable(
                "no model configured (NANO_CODEGEN_BASE_URL/MODEL or NANO_LLM_*)", retryable=False
            )
        import httpx

        context = args.get("context")
        if context is not None and not isinstance(context, str):
            context = json.dumps(context, indent=2)
        messages = [
            {
                "role": "system",
                "content": (
                    f"You write {args['language']} code. Reply with one fenced code block "
                    "containing only the complete code, no explanation."
                ),
            },
            {"role": "user", "content": args["spec"] + (f"\n\nContext:\n{context}" if context else "")},
        ]
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120)) as client:
                r = await client.post(
                    st.base_url.rstrip("/") + "/chat/completions",
                    headers={"Authorization": f"Bearer {st.api_key}"},
                    json={"model": st.model, "messages": messages},
                )
        except httpx.TransportError as e:
            raise Unavailable(f"model endpoint unreachable: {e}") from e
        if r.status_code == 429 or r.status_code >= 500:
            raise Transient(f"model endpoint returned {r.status_code}")
        if r.status_code >= 400:
            raise InvalidInput(f"model endpoint returned {r.status_code}: {r.text[:200]}")
        body = r.json()
        content = body["choices"][0]["message"]["content"]
        code = strip_fences(content if isinstance(content, str) else "")
        used = body.get("usage") or {}
        result = {"language": args["language"], "code": code, "usage": {
            "model": st.model, "seconds": round(time.monotonic() - started, 2),
            "prompt_tokens": used.get("prompt_tokens") or 0, "completion_tokens": used.get("completion_tokens") or 0}}
        if args["language"].lower() in ("python", "py", "json", "toml"):
            result["check"] = check_code(code, args["language"])
        return result

    @d.operation(
        "check",
        description="Syntax-check Python, JSON, TOML or YAML without executing it.",
        input_schema={
            "type": "object",
            "required": ["code", "language"],
            "properties": {"code": {"type": S}, "language": {"type": S}},
        },
    )
    async def check(ctx, args):
        code = args["code"]
        return check_code(code, args["language"])

    @d.operation(
        "run",
        description="Run Python in an isolated interpreter with a timeout (operator must enable).",
        long_running=True,
        input_schema={
            "type": "object",
            "required": ["code"],
            "properties": {
                "code": {"type": ["string", "object"]},
                "language": {"type": S, "enum": ["python"]},
                "stdin": {"type": S},
                "timeout_s": {"type": "number"},
            },
        },
    )
    async def run(ctx: TaskContext, args: dict[str, Any]):
        if not st.allow_run:
            raise PermissionDenied("code execution is disabled (NANO_CODEGEN_ALLOW_RUN)")
        code = args["code"]
        if isinstance(code, dict):  # output of `generate` via {"ref": ...}
            code = code.get("code", "")
        timeout = min(float(args.get("timeout_s") or st.run_timeout_s), st.run_timeout_s)
        with tempfile.TemporaryDirectory(prefix="nano-codegen-", ignore_cleanup_errors=True) as tmp:
            script = os.path.join(tmp, "main.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write(code)
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", script,
                cwd=tmp,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={k: os.environ.get(k, "") for k in ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "PROGRAMDATA")},
            )
            try:
                out, err = await asyncio.wait_for(
                    proc.communicate((args.get("stdin") or "").encode()), timeout
                )
                timed_out = False
            except TimeoutError:
                proc.kill()
                out, err = await proc.communicate()
                timed_out = True
            except asyncio.CancelledError:
                proc.kill()
                await proc.wait()
                raise
        cap = st.max_output
        return {
            "exit_code": proc.returncode,
            "timed_out": timed_out,
            "stdout": out.decode(errors="replace")[:cap],
            "stderr": err.decode(errors="replace")[:cap],
        }

    return d


def main() -> None:
    build_daemon().main()


if __name__ == "__main__":
    main()
