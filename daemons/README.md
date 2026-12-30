# Daemons

Resource-specific services implementing `nano.service.v1.ToolService`. Language
is deliberately not fixed; the Python daemons are built on the durable SDK.

| Daemon | Module | Port | Operations |
|---|---|---|---|
| [`filesystem/`](filesystem/) | `nano_fs` | 50060 | roots, stat, list, find, read, write, mkdir, hash, copy, move, delete, **transfer** (local↔remote, opt-in) |
| [`web-search/`](web-search/) | `nano_websearch` | 50061 | search (multi-provider, FOUND/NONE/AMBIGUOUS), fetch |
| [`document/`](document/) | `nano_document` | 50062 | compose, render, extract_text, template, save_artifact |
| [`codegen/`](codegen/) | `nano_codegen` | 50063 | generate, check, run (opt-in) |
| [`memory/`](memory/) | `nano_memory` | 50064 | categories, remember, remember_many, recall, get, forget, usage_add, usage_report |
| [`network/`](network/) | `nano_network` | 50065 | interfaces, discover, identify, query |
| [`printing/`](printing/) | `nano_printing` | 50066 | status, **print** (physical effect) |
| [`browser/`](browser/) | `nano_browser` | 50067 | read, open, snapshot, screenshot, download, tabs, close, click, fill, **submit** (headless Chromium) |
| [`shell/`](shell/) | `nano_shell` | 50068 | run, install, info (terminal commands confined to Nano's space) |
| [`agents/`](agents/) | `nano_agents` | 50069 | run, status (sub-agents that research, install and do a whole job) |
| [`pronsole/`](pronsole/) | `nano_pronsole` | 50070 | printers, status, temperature, position, send, print, pause, resume, abort |
| [`schedule/`](schedule/) | `nano_schedule` | 50071 | create, list, pause, resume, run, delete (jobs that run later or regularly) |
| [`servers/`](servers/) | `nano_servers` | 50072 | list, status, look, logs, **run** (your servers over SSH) |
| [`../tools/echo-daemon`](../tools/echo-daemon) | Rust | 50051 | echo (reference implementation) |

Every daemon runs locally (`python -m <module>`), in a container
(`deploy/docker`), or as a Kubernetes StatefulSet (`deploy/kubernetes`).

Common environment variables:
- `NANO_DAEMON_ADDR`: listen address.
- `NANO_DAEMON_STATE_DIR`: location of the journal and object storage.
- `NANO_HEARTBEAT_INTERVAL`: seconds between heartbeats.
- `NANO_RUNTIME_ADDR` and `NANO_ADVERTISE_ADDR` (optional): enable self-registration with the runtime.

- `NANO_INTERNAL_TOKEN`: shared by the runtime, daemons, API and CLI; calls without it are refused. `nanoctl` generates it.

An operation that may take longer than the default 30 s task timeout declares it
with `"x-nano-timeout-ms"` in its input schema.

## Side effects and confirmation

An operation that changes the physical world (printing, moving hardware,
dispensing anything) declares it in its input schema:

```python
input_schema={"type": "object", "x-nano-effects": "physical", ...}, object_key_argument="printer"
```

Chat then only runs it against a device the user has confirmed, identified by
the value of the operation's `object_key_argument`. The user is asked once per
device, and the confirmation is remembered in memory (`devices`,
`confirmed: true`). With `x-nano-effects: command` the user sees the exact
`command` argument and is asked every time. `x-nano-effects: destructive` marks irreversible
operations (for example `memory.forget`) for the planner's policy.

## Writing a new daemon

```python
from nano_daemon import ToolDaemon, TaskContext, InvalidInput

daemon = ToolDaemon("thermostat", version="0.1.0")

@daemon.operation(
    "set_target",
    description="Set the target temperature of one thermostat.",
    object_key_argument="device",   # each device is a durable object
    exclusive=True,                 # one change per device at a time
    input_schema={"type": "object", "required": ["device", "celsius"],
                  "properties": {"device": {"type": "string"}, "celsius": {"type": "number"}}},
)
async def set_target(ctx: TaskContext, args: dict) -> dict:
    if not 5 <= args["celsius"] <= 30:
        raise InvalidInput("celsius must be between 5 and 30")
    previous = ctx.storage.get("target")          # durable per-device storage
    ctx.storage.put("target", args["celsius"])
    return {"device": ctx.object_key, "previous": previous, "target": args["celsius"]}

if __name__ == "__main__":
    daemon.main()
```

To deploy it, add a StatefulSet and headless Service (copy one from
`deploy/kubernetes/base/`) and a `[services.<name>]` entry in the runtime
ConfigMap. `tests/k8s` will fail until the two agree. See
[`sdk/README.md`](sdk/README.md) for long-running work, pause/resume,
resumable operations and artifacts.
