# Using the Nano API

This guide is for building a frontend or a script on top of Nano. Everything
goes through one HTTP service, **nano-api**, which by default listens on
`http://127.0.0.1:8080`.

- **Reference:** [http-api.md](http-api.md) covers every endpoint, field and
  error code.
- **Web console:** nano-api serves a ready-made chat client at `/`. It's a
  useful reference for what a frontend has to handle.
- **Dedicated server:** [dedicated-server.md](dedicated-server.md) covers
  serving this API to your whole network from an agent PC, started at boot.
- **Contract:** [openapi.json](openapi.json) is the machine-readable schema,
  the HTTP equivalent of the `.proto` files. Generate a typed client from it,
  for example `npx openapi-typescript docs/openapi.json -o src/nano.d.ts`.
  Interactive docs are served live at `/docs`.

## 1. Start the server

```bash
./nanoctl setup                 # once
./nanoctl up -d                 # headless, in the background
./nanoctl status                # health and the tools that registered
```

`nanoctl up` runs the API, the runtime and every tool daemon. Use
`--target docker` or `--target k8s` to run them in containers instead; the
API is the same everywhere. The planner model is configured in `.env`
(`NANO_LLM_BASE_URL`, `NANO_LLM_MODEL`, `NANO_LLM_API_KEY`). Models on a local
endpoint plan one step at a time; `NANO_LLM_PLANNING` (`auto`, `steps`, `graph`)
overrides that.

| Setting (`.env`) | Purpose |
|---|---|
| `NANO_API_TOKEN` | Requires `Authorization: Bearer <token>` on `/v1/*`. Required for any non-loopback `NANO_API_ADDR`: the API refuses to start without it. `nanoctl server setup` generates one; otherwise `nanoctl up` keeps one in `.nano-state/run/api.token`, because commands Nano runs could reach an open API. The examples below leave the header out. |
| `NANO_API_CORS_ORIGINS` | Browser origins allowed to call the API, e.g. `http://localhost:5173` for a Vite dev server. |
| `NANO_API_ADDR` | Listen address (default `127.0.0.1:8080`; `0.0.0.0:8080` serves the LAN). |
| `NANO_API_UI` | `off` disables the web console at `/`. |

Quick check:

```bash
curl -s localhost:8080/readyz                 # {"status":"ok"}
curl -s localhost:8080/v1/services | jq '.services[].service'
```

## 2. Chat

Chat is the main way to use Nano. You send the conversation; Nano decides
what to do, runs tools, and replies.

```bash
curl -s localhost:8080/v1/chat -H 'content-type: application/json' \
  -d '{"message": "Find PETG first-layer tips and save a summary to notes/petg.md"}'
```

```json
{
  "id": "chat-5b0c…",
  "kind": "reply",
  "message": {"role": "assistant", "content": "I saved a summary to notes/petg.md. The main tips are…"},
  "plan_id": "1f2e…", "plan_ids": ["1f2e…"], "plan_state": "SUCCEEDED",
  "tasks": [{"task_id": "search", "service": "web-search", "operation": "search", "state": "SUCCEEDED", "error": null}],
  "steps": 1, "errors": []
}
```

### Conversation history

The API is stateless: **send the whole conversation every time**, the same
way you would with OpenAI-style chat APIs. Append the assistant's `message`
to your history and add the next user message:

```json
{"messages": [
  {"role": "user", "content": "print 'Hello' on the printer"},
  {"role": "assistant", "content": "I found a device I haven't used before. … (confirm: ipp://192.168.1.20:631/ipp/print)"},
  {"role": "user", "content": "yes"}
]}
```

`message` is shorthand for appending one user message to `messages`.
Optional fields: `timeout_s` (how long to wait for tools before replying,
default 300), `labels` (attached to the plans the turn runs), `use_catalog`
and `max_repairs`.

Keep assistant messages **verbatim** in the history. Device questions end
with a machine-readable line, `(choose: <uri>, …)` or `(confirm: <uri>, …)`.
Nano reads these back on the next turn, which is how "the second one" or
"yes" knows what it refers to. A UI may hide that last line when displaying
the message, but must send it back unchanged.

### What kind of answer you got

`done` and the non-streaming response also have `usage`: the turn's model calls,
`input_tokens`, `output_tokens` and seconds.

Every chat response has a `kind`. A frontend should render each one
differently:

| `kind` | Meaning | Suggested UI |
|---|---|---|
| `reply` | The turn is finished. | Show the message. |
| `clarify` | Nano needs information before it can continue (several printers fit, it doesn't know what to print, the request is ambiguous). `options` lists the choices it found; for a device question, `choices` holds their URIs in the same order. | Show the question, with `options` as buttons that send the option text as the next user message. |
| `confirm` | Nano is about to do something physical (print, move hardware) on a device the user hasn't confirmed yet. `pending_confirmation` lists the device URIs. Nothing has happened yet. | Show the question with Yes and No buttons. Send "yes" to go ahead; anything else does not confirm. |
| `running` | The work is taking longer than `timeout_s`. It keeps running in the background. | Show progress from `/v1/plans/{plan_id}/events`; ask again later. |
| `error` | Planning failed; the message explains why. | Show the message. |

Confirmation happens once per device: a confirmed device is remembered, so
later requests that use it run straight away.

### Streaming

Add `"stream": true` to receive the turn as Server-Sent Events while it
happens:

| Event | Data |
|---|---|
| `memory` | `{devices, relevant, available}`: what memory returned (it is always queried first) |
| `confirmed` | `{devices}`: the user's "yes" confirmed these devices |
| `plan` | `{plan_id, step, tasks: [{task_id, service, operation, arguments, depends_on}]}`: a step is starting. For `shell.run`, `arguments.command` is what runs |
| `task` | a runtime event (`task_state` or `tool_event` with progress), as in the [events stream](http-api.md#events-sse) |
| `confirm` | `{devices, tasks}`: a physical step is waiting for confirmation |
| `action` | what the orchestrator just decided, as a typed object; the same as in `GET /v1/activity/{id}`, where `id` is its `run`. Those of sub-agents are progress events with phase `action` |
| `delta` | `{content}`: the next piece of the assistant's text |
| `message` | `{role, content}`: the complete assistant message |
| `error` | `{code, message}` (planning or reply problems; the turn still ends normally) |
| `done` | the same summary fields as the non-streaming response (`kind`, `plan_ids`, `options`, `pending_confirmation`, …) |

While nothing happens, the stream carries a comment line (`: …`) every 15 s, so
that proxies keep it open. SSE parsers skip these.

`EventSource` only supports GET, so read a POST stream with `fetch`:

```js
async function chat(messages, onEvent) {
  const res = await fetch("http://127.0.0.1:8080/v1/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${TOKEN}` },
    body: JSON.stringify({ messages, stream: true }),
  });
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += value;
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, i); buf = buf.slice(i + 2);
      const event = /^event: (.*)$/m.exec(block)?.[1];
      const data = /^data: (.*)$/m.exec(block)?.[1];
      if (event && data) onEvent(event, JSON.parse(data));
    }
  }
}

// usage
const history = [{ role: "user", content: "print 'Hello' on the printer" }];
let text = "";
await chat(history, (event, data) => {
  if (event === "plan") showSteps(data.tasks);
  if (event === "task" && data.type === "task_state") updateTask(data.task_id, data.task_state.state);
  if (event === "delta") render((text += data.content));
  if (event === "done") {
    history.push({ role: "assistant", content: text });
    if (data.kind === "clarify") showOptions(data.options);
    if (data.kind === "confirm") showYesNo(data.pending_confirmation);
  }
});
```

From the terminal, `./nanoctl chat` does exactly this.

### OpenAI-compatible endpoint

`POST /v1/chat/completions` and `GET /v1/models` speak the OpenAI chat
format, so OpenAI SDKs and existing chat UIs (Open WebUI, LibreChat, …) work
unchanged. Set the base URL to `http://<host>:8080/v1`, the API key to
`NANO_API_TOKEN` (any string when auth is off), and the model to `nano`.

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="your-token")
stream = client.chat.completions.create(
    model="nano", stream=True,
    messages=[{"role": "user", "content": "What's on my network?"}],
)
for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="", flush=True)
```

Sampling parameters are accepted and ignored. Nano-specific details (plan
IDs, turn `kind`, tasks) are in an extra `nano` field on the completion and on
the final stream chunk. Clarifications and confirmations arrive as ordinary
assistant text, so a generic chat UI handles them naturally.

## 3. Devices: discover, identify, use

Nano can use devices nobody has told it about. Asking it to *"print 'Hello'
on the printer"* with nothing in memory goes like this:

1. **Memory first.** Every turn starts by searching memory: known devices,
   preferences and facts relevant to the message. This always happens before
   any planning.
2. **Discover and identify.** No printer is known, so Nano scans the allowed
   networks (`network.discover`) and identifies what it found by talking to
   each device (`network.identify`: IPP, PJL, HTTP, Moonraker, …). Everything
   it identified is saved in memory under `devices`, not only printers.
3. **Clarify** if more than one printer fits and the request doesn't say which.
   The response has `kind: "clarify"` and lists the printers in `options`. The
   user can answer by name, model, address or position ("the Brother one",
   "2"). A printer the user has confirmed before, or the one this
   conversation was already using ("print another page on it"), is chosen
   without asking.
4. **Confirm** before the first physical use of a device: `kind: "confirm"`,
   naming the printer and what will be printed. Nothing is printed yet.
5. After **"yes"**, it prints, and the printer is stored as `confirmed`.
   Later requests use it directly, with no discovery and no question.

Read-only work such as scanning, identifying and checking printer status is
never gated, so Nano finds things out itself before asking you anything.

Memory first, discovery when nothing suitable is known, the device question,
the confirmation, and not repeating a physical action within a turn are all
enforced by the orchestrator in code, not left to the model. If a reply claims
an action that never ran, Nano appends a note saying nothing was sent to a
device.

Restrict where Nano may look with `NANO_NET_ALLOWED` (CIDRs; default:
loopback and this machine's private /24) and where it may print with
`NANO_PRINT_ALLOWED`. Without hardware, `python tests/devices/dummy_devices.py`
starts a fake LAN with two printers, a 3D printer and a router, and prints the
settings to put in `.env`.

## 4. Sub-agents, scheduled tasks and usage

```bash
curl -s localhost:8080/v1/agents                               # newest first, with their steps
curl -s "localhost:8080/v1/usage?days=30"                      # total, by_day, by_source, by_model, by_agent
curl -s localhost:8080/v1/schedules
curl -s localhost:8080/v1/schedules -H 'content-type: application/json' \
  -d '{"name": "morning news", "goal": "Save a summary of the top science news to news.md", "cron": "0 8 * * 1-5"}'
curl -s -X POST "localhost:8080/v1/schedules/morning%20news/run"  # or pause / resume
curl -s -X DELETE "localhost:8080/v1/schedules/morning%20news"
```

- **Sub-agents.** Each entry has `name`, `goal`, `state`, `status`, `tokens`,
  `report` and `steps`, plus where it came from (`source`, `request`, `schedule`).
  `state` is the task's; `status` is what the agent itself reported, so an agent can
  succeed as a task and still say that something is missing. Poll while one is
  running, and stop it with `POST /v1/plans/{plan_id}/cancel`.
- **Scheduled tasks** take exactly one of `cron`, `every_minutes` (5 or more) and
  `at`, in the server's local time. Posting an existing name replaces that task. A
  sub-agent does the work, without devices or acting on websites; the last runs are
  in `runs`, with their reports.
- **Usage** counts model calls and tokens as the model's server reports them. Nano
  does not know prices.

## 5. Lower-level control

Chat is built on these endpoints, and a frontend can use them directly:

```bash
# submit work you built yourself (validated against the deployed tools)
curl -s localhost:8080/v1/plans -H 'content-type: application/json' -d '{
  "graph": {"version": 1, "nodes": [
    {"id": "find", "service": "network", "operation": "discover", "arguments": {}},
    {"id": "what", "service": "network", "operation": "identify",
     "arguments": {"hosts": {"ref": "find", "field": "hosts"}}, "depends_on": ["find"]}]}}'
# → 202 {"plan_id": "…"}  (returns at once; the work keeps running)

curl -s localhost:8080/v1/plans/<id>                           # snapshot: states, outputs, errors
curl -N localhost:8080/v1/plans/<id>/events                    # live SSE; resume with ?after=<last id>
curl -s -X POST localhost:8080/v1/plans/<id>/cancel
curl -s -X POST localhost:8080/v1/plans/<id>/tasks/<task>/pause  # or resume / cancel
curl -s "localhost:8080/v1/plans?active=true"
curl -s localhost:8080/v1/services                             # tools, with JSON schemas of their arguments
```

- **Memory from a frontend.** Run memory operations as plans, for example
  `{"plan": {"tasks": [{"id": "m", "service": "memory", "operation": "recall",
  "arguments": {"category": "devices"}}]}}`, then read the task output from the
  plan snapshot. This is how a "known devices" page would list the user's
  devices.
- **Plan preview.** `POST /v1/requests` with `"dry_run": true` returns the
  plan for a request without running it.

## 6. Errors

| Status | When |
|---|---|
| 401 | Missing or wrong bearer token. |
| 404 | Unknown plan or task. |
| 422 | Invalid request body, or a submitted graph or plan that fails validation (`failures` lists why). |
| 503 | Runtime unreachable, or the planner (`NANO_LLM_*`) not configured. |

Chat turns that fail during planning return 200 with `kind: "error"` and an
explanation in `message`, so a chat UI can show them like any other reply.
