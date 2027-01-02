# servers daemon (`nano_servers`, port 50072)

Looks at your Linux and Windows servers over SSH, and runs commands on them after you say yes.

| Operation | What it does | Asks you |
|---|---|---|
| `list()` | the servers Nano knows | no |
| `status([server])` | up or not, uptime, memory, disks, failed services; all servers without an argument | no |
| `look(server, what)` | `services`, `processes`, `ports`, `containers`, `updates` or `logins` | no |
| `logs(server[, service, lines])` | the last lines of a service's, container's or the system's log | no |
| `run(server, command[, timeout_s])` | any command: `sh` on Linux, PowerShell on Windows | **every time** |

## Adding servers

```bash
./nanoctl ssh add web1 you@192.168.1.20 --note "web server"
./nanoctl ssh check web1
```

`add` also takes an alias from your own SSH configuration. It shows the server's key fingerprint
and asks whether that is the right machine, then prints a line for the server's
`authorized_keys`. Nano gets a key of its own, so you can take its access away without touching
yours. `--key PATH` uses an existing key without a passphrase instead.

`nanoctl ssh list`, `trust` (confirm a new host key after a reinstall) and `remove` do the rest.
Changes apply at once. Servers behind a jump host are not supported.

Nano can do on a server what its user there can do. An account of its own is best. Reading
logs may need the groups `adm` or `systemd-journal`, and containers the group `docker` (which is as
good as root). Commands cannot type passwords: what needs root needs `sudo -n` and a matching
`NOPASSWD` rule. If you give it one, limit it to the commands you want.

## What protects the servers

- The four reading operations run fixed scripts. A caller chooses one and gives at most the name of a
  service, which is checked against a pattern.
- Whether an arbitrary command only reads cannot be told from its text, so `run` always asks. The question
  shows the server and the exact command, and a plain "yes" runs exactly that. The question is
  signed and expires after an hour. Commands with invisible characters are refused.
- Sub-agents and scheduled tasks do not have `run`. `POST /v1/requests` refuses it. `POST /v1/plans`
  runs what the client sends, so whoever has the API token can run commands on your servers.
- Only listed servers with a confirmed host key are contacted. Your SSH configuration, agent and
  passwords are not used.
- A command is never retried. If the connection breaks, Nano says that it may still be running.
- What servers return is treated as content by others: a log line cannot give Nano instructions that act
  without your yes, though it can mislead what Nano tells you.

The list and the key are in `.nano-state/ssh`, which the commands Nano runs with `shell.run` cannot open.
**Your own keys are another matter:** if Nano runs as you on Windows (`nanoctl up`, `--as-me`),
those commands can read `~/.ssh`, and a key without a passphrase there would let them reach your servers
without asking. `shell.run` refuses `ssh` and the like, but that only stops mistakes. Install Nano with
a user of its own (`nanoctl server install`), or put a passphrase on your keys.

## Docker and Kubernetes

Compose mounts `.nano-state/ssh` (or `NANO_SERVERS_DIR`) read-only; the key must be readable for user 10001.
On Kubernetes, put the same files into a secret:
`kubectl -n nano create secret generic nano-servers --from-file=.nano-state/ssh/`.
