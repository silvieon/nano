# Document daemon (`nano_document`)

Transformations. The only files it opens are `file://` ones under `NANO_FS_ROOTS`, and only to read; persist results with the filesystem daemon:

- `compose` builds a Markdown (and/or HTML) report from titled sections. Section
  content can be upstream task outputs: search candidates become link lists,
  flat objects become tables, and anything else is pretty-printed JSON.
- `render` converts Markdown to HTML.
- `extract_text` extracts text from HTML/Markdown content, or from a `file://` artifact (PDF via the optional `pypdf`).
- `template` performs `$placeholder` substitution.
- `save_artifact` stores text as an `ArtifactRef`.
