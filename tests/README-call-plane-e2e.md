# Call-plane E2E corpus

Run from the repository root:

```bash
pytest -q tests/test_call_plane_e2e.py
```

The test starts a real `nano-call-plane` daemon with an isolated filesystem root, then runs a real Rust scheduler with `NANO_CALL_PLANE_ADDR` pointed at that daemon.

Each case starts from natural-language input and uses a deterministic LLM fixture so the planning boundary is exercised without making the test dependent on model behavior.
