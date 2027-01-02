# Codegen daemon (`nano_codegen`)

- `generate` produces code for a spec via an OpenAI-compatible model
  (`NANO_CODEGEN_BASE_URL/MODEL/API_KEY`, falling back to `NANO_LLM_*`). The
  result is syntax-checked when possible.
- `check` syntax-checks Python, JSON, TOML or YAML without executing anything.
- `run` executes Python with `-I` in a temp dir, with a minimal environment and a
  timeout. **Disabled unless `NANO_CODEGEN_ALLOW_RUN=1`.** Enable it only in an
  isolated pod; the Kubernetes manifest restricts this pod's egress and does not mount a service-account token.
