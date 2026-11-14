# Example plans

ExecutionGraphs you can submit directly (`nano submit examples/<file>.json`).
`tests/test_examples.py` validates each one against the catalog the real
daemons publish, so these stay in sync with the tools.

- `research_report.json`: search → fetch the top result → compose a report → save it.
- `print_job.json`: check temperatures → print (long-running, exclusive per
  printer, survives adapter restarts) → log the result.
