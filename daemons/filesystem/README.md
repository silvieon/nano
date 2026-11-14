# Filesystem daemon (`nano_fs`)

Local file operations confined to configured **roots**, plus opt-in movement
between local roots and **remotes**.

Paths can be written as `workspace:reports/a.md` (qualified by root), `reports/a.md` (relative to the default root), or an absolute path inside a root. Symlinks are resolved before the containment check, and read-only roots reject writes.

| Operation | Notes |
|---|---|
| `roots` | roots, read-only flags, transfer policy, remotes (no secrets) |
| `stat`, `list`, `find`, `hash` | `find` supports `contains` and `newest_first` |
| `read` | utf-8 or base64, `offset`/`length`, capped by `max_read_bytes` |
| `write` | `overwrite` (atomic), `create`, `append`; structured content is JSON-encoded |
| `mkdir`, `copy`, `move`, `delete` | `copy` is long-running, pausable, cancellable |
| `transfer` | `source`/`destination` are local paths, `remote:<name>/<path>`, or (pull only) `http(s)://` URLs |

## Local ↔ remote

Disabled by default. Enable with user parameters in the config file or
environment:

| Direction | Global switch | Per remote |
|---|---|---|
| local → remote (push) | `transfer.allow_push` / `NANO_FS_ALLOW_PUSH=1` | `allow_push` (default true) |
| remote → local (pull) | `transfer.allow_pull` / `NANO_FS_ALLOW_PULL=1` | `allow_pull` (default true) |
| URL → local | `transfer.allow_url_pull` / `NANO_FS_ALLOW_URL_PULL=1` | n/a |

Both levels must allow a transfer. The permissions are operator-side: a
planned task cannot grant itself access.

Remote kinds:
- `local`: a mounted share, SMB/UNC path, or NFS mount.
- `http`: GET/PUT, with a bearer token read from an environment variable.
- `sftp`: requires `pip install 'nano-fs-daemon[sftp]'`; host keys are verified by default.

Remote paths cannot escape the remote's root. Transfers stream in 1 MiB
chunks, emit progress events, can be paused or cancelled, and are atomic
(written to `.part`, then renamed). See `config/filesystem.example.toml`.
