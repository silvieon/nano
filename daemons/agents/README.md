# agents daemon (`nano_agents`, port 50069)

Sub-agents: planners of their own for jobs that need figuring out.

| Operation | What it does |
|---|---|
| `run(name, goal[, files, context, verify])` | do a whole job: look up how, install what is missing into the [space](../shell/README.md), do it, check it |
| `status(name)` | the last report under that name |

Example: "make me a LaTeX document" on a machine without TeX. The planner sees
that no tool can do it and runs a sub-agent named `latex`. That agent installs TeX
into the space (`shell.install`, or a method it finds online), writes the document and
compiles it. The model does not decide whether the job is done. `files` have to exist, be
new and be what their name says (a `.pdf` that is a PDF), and the `verify` command has
to succeed; a failure goes back to the agent, up to four rounds. What worked is saved in memory
under `procedures`, so the next request needs no sub-agent.

A sub-agent is a durable object keyed by `name`. Runs with one name take turns,
and on Kubernetes different names spread over the StatefulSet's replicas and run
in parallel. Sub-agents cannot start others, use physical devices, delete
memories, act on websites, create scheduled tasks or ask questions.

The web console's *Agents* page and `GET /v1/agents` show each one with its steps.
They read this from the runtime: every step is a plan labelled with the
`agents.run` task it belongs to. A report includes the model tokens it used.

## Small models

With a small local model (`NANO_LLM_PLANNING=steps`, automatic for a local endpoint) the
harness does more of the work:

- One tool call at a time, constrained to the arguments the tools really have, and the
  text of files written in a separate call.
- For common results (PDF, Word, charts, diagrams, audio, spreadsheets, ...) the agent
  is led through the usual way of making them
  ([recipes.py](../../orchestrator/src/nano_orchestrator/recipes.py)): only the tool
  for the next step is offered. After 14 steps without a result it may try anything.
- The job ends as soon as the files pass the check. A result made from another
  job's source file is refused.

- Documents with facts consist only of sentences that name a source
  ([sourced.py](../../orchestrator/src/nano_orchestrator/sourced.py)). Without a usable
  source the job fails and nothing is written. The report names the sources and how many
  sentences were left out. Diagrams are drawn from notes and reviewed.
- A full disk ends the job at once, since only the user can fix it.

Sources can be wrong, and a restated sentence can still shift their meaning: read the result.
More in [BUILDOUT_REPORT.md](../../BUILDOUT_REPORT.md), Parts 9 and 10.

| Variable | Default | |
|---|---|---|
| `NANO_AGENTS_RUNTIME_ADDR` | `127.0.0.1:50050` | |
| `NANO_AGENTS_MAX_STEPS` | 24 | per round |
| `NANO_AGENTS_TIMEOUT_S` | 3600 | per job |
| `NANO_LLM_*` | | the planner |
