# PronsoleD adapter (`nano_pronsole`)

Exposes [PronsoleD](https://github.com/silvieon/pronsoled) printers through
Nano's `ToolService`, so the orchestrator never SSHes into the printer host.

It speaks PronsoleD's control-socket protocol (`{"command": ...}` →
`{"ok", "output"}`) over the Unix socket. It can also use TCP when the socket
is forwarded, for example:

```bash
socat TCP-LISTEN:7070,fork UNIX-CONNECT:/var/lib/pronsoled/pronsoled.sock
```

Each printer is a **durable object** (`object_key = printer`):

| Operation | |
|---|---|
| `printers` | printers this instance can reach |
| `status` | `printing`, `progress`, ETA text, current job (`eta`) |
| `temperature` | parsed `M105` |
| `position` | parsed `M114` |
| `send` | one raw command (disable with `allow_raw_send = false`) |
| `print` | Long-running, exclusive, resumable and pausable; details below. |
| `pause`, `resume`, `abort` | `abort` follows PronsoleD semantics (pause) |

How `print` works:
1. If the printer is busy, it fails with `PRINTER_BUSY`, which is retryable.
2. Otherwise it sends `load` and `print`.
3. It then monitors the job with progress events until the print finishes.

With `wait=false` it returns as soon as the print starts.

Durability:
- A second `print` for the same printer queues behind the first.
- If the adapter restarts mid-print, it re-attaches to monitoring from its stored checkpoint, without re-sending `load` or `print`.
- Runtime `ControlTask` pause, resume and cancel map to PronsoleD `pause` and `resume`.

Configuration: for a single printer, set `PRONSOLED_SOCKET` or
`NANO_PRONSOLE_ADDR`. For several printers, use TOML entries
(`[printers.<name>] address = ...`) in the file named by `NANO_PRONSOLE_CONFIG`.

On Kubernetes the pod is pinned to the printer host and mounts
`/var/lib/pronsoled` (see `deploy/kubernetes/base/pronsole.yaml`).
