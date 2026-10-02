# Call-plane end-to-end corpus

Each case contains:

- `*.md` — natural-language user request
- `*.json` — deterministic LLM response (`ExecutionGraph` JSON)
- `*.expect.json` — observable end-to-end contract

The corpus exercises:

```text
NL input
  -> orchestrator planning
  -> ExecutionGraph
  -> RuntimePlan
  -> Rust scheduler
  -> gRPC call plane
  -> real tool
  -> scheduler outcome
  -> test-level normalized execution outcome
```

The LLM is deterministic by design: the `.json` file replaces the model response while the `.md` remains the user-facing input. This makes failures attributable to planning/compiler/runtime behavior rather than model nondeterminism.
