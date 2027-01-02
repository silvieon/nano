# Call-plane end-to-end corpus

Each case contains:

- `*.md`: the user's request in natural language
- `*.json`: the model's answer, fixed (`ExecutionGraph` JSON)
- `*.expect.json`: the outcome of the plan and of each task: state, attempts, error, output

A case runs through the whole stack:

```text
request -> planning -> ExecutionGraph -> RuntimePlan -> nano-runtime -> gRPC -> tool daemon -> outcome
```

The `.json` file replaces the model, so that a failure points at planning, compiling or running and not at
the model.

```bash
pytest -q tests/distributed/test_corpus.py
```
