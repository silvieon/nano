# Memory daemon (`nano_memory`)

Durable, categorized long-term memory, stored in one SQLite database in the
daemon's state directory. Run a single replica: it is the system of record.

| Category | For |
|---|---|
| `devices` | printers, 3D printers, cameras, NAS, routers: `kind`, `name`, `manufacturer`, `model`, `protocols [{protocol, uri}]`, `confirmed`, `last_seen` |
| `networks` | subnets and what they are for |
| `people` | names, roles, contact preferences |
| `preferences` | how the user wants things done (default printer, paper size, units) |
| `places` | rooms and locations, and what is in them |
| `procedures` | multi-step procedures that worked or that the user taught |
| `sites` | websites the user lets Nano act on; only Nano itself writes these |
| `facts` | other durable facts |

Custom categories are allowed (lowercase, `[a-z0-9_-]`).

- `remember(category, key?, title?, data, tags, merge=true)` merges into an
  existing entry by default, so rediscovering a device refreshes it without
  losing user-given fields such as `confirmed` or a nickname.
- `remember_many(category, entries)` takes `network.identify`'s `devices`
  directly (each entry's `key`/`title`/`tags`; everything else becomes data).
- `recall(query?, category?, tags?, where?, limit)` ranks by query words over
  titles, tags and data (with light stemming and substring matches, so an IP
  address finds the device). `where` filters on exact data fields, e.g.
  `{"kind": "printer"}`.
- `get`, `forget`, `categories`.
- `confirm` records the user's permission. Only the orchestrator may call it.
- `trace_add`, `trace_list`, `trace_get`: what each layer did in the last 500 chat turns,
  behind `GET /v1/activity`. For Nano itself, not for planners.
- `usage_add`, `usage_report`: the model calls and tokens behind `GET /v1/usage`,
  kept in a table of their own, by day, source, model and sub-agent.

The orchestrator calls `recall` at the start of every chat turn, before any
planning ("memory first").
