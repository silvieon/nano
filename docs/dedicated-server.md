# Running Nano as a dedicated server

This turns one machine, the *agent PC*, into a Nano server. It starts at boot,
runs headless, restarts whatever crashes, and serves one HTTP endpoint that
every other device on your network uses: the built-in web console, your own
frontend, scripts, or any OpenAI-compatible client.

```text
 phone / laptop / your frontend ──HTTP──▶  agent PC :8080  nano-api ─┬─ nano-runtime (scheduler, event store)
                                                                     ├─ tool daemons (files, web, memory, network, printing, …)
                                                                     └─ LLM endpoint (Ollama on the same box, or a hosted API)
```

## 1. Install

On the agent PC (Linux or Windows; Python 3.12+ and a Rust toolchain; on Linux
also `bubblewrap`, which confines the commands Nano runs):

```bash
git clone <your repo> nano && cd nano
./nanoctl setup                      # .venv, packages, release build of nano-runtime, .env
#   edit .env: NANO_LLM_BASE_URL / NANO_LLM_MODEL / NANO_LLM_API_KEY
./nanoctl server setup               # NANO_API_ADDR=0.0.0.0:8080, NANO_API_BIND=0.0.0.0, a new NANO_API_TOKEN
./nanoctl check                      # everything should say ok
./nanoctl server install             # elevated: create Nano's own user, install an admin-owned copy, start it
./nanoctl server info                # what clients need
```

Use `.\nanoctl` in PowerShell. `server setup` keeps an existing token. Pass
`--rotate-token` for a new one, and `--port` or `--host` to change where it
listens (for example `--host 192.168.1.20` to serve one interface only).

## 2. Connect

`nanoctl server info` prints:

- **URLs:** `http://<lan-ip>:8080/` and `http://<hostname>:8080/`.
- **The token,** and a sign-in link `http://<lan-ip>:8080/#token=<token>`.
  Opening the link once stores the token in that browser and removes it from
  the address bar. Treat the link like a password.
- **Client settings:** frontends send `Authorization: Bearer <token>`.
  OpenAI-compatible clients use base URL `http://<agent-pc>:8080/v1`, the
  token as the API key, and model `nano`.

The **web console** at `/` is a full client. It streams replies, shows each
tool step as it runs, shows device questions as buttons and confirmations as
Yes/No, and keeps past chats in the browser. Its other pages show the sub-agents
(what each one is doing, with a stop button), scheduled tasks, model usage, and
the registered tools and recent plans. The console page itself is public; every API call it makes
needs the token. Set `NANO_API_UI=off` to serve only the API.

Building your own frontend: [api-guide.md](api-guide.md) (usage) and
[openapi.json](openapi.json) (contract). A frontend served from another
origin must be listed in `NANO_API_CORS_ORIGINS`; the built-in console needs
nothing.

## 3. The service

`server install` (at boot) copies everything Nano executes or reads as
configuration to `C:\Program Files\Nano` or `/opt/nano`: Python and its
packages, the runtime, Chromium, the configuration and `.env`. The service runs
from that copy **as a user of its own, `nano`, without admin rights**. Nobody can
sign in as that user: on Windows its random password is known only to the Task
Scheduler, on Linux it has none. Changing the copy or the service needs elevation.
Editing the checkout or its `.env` therefore has no effect on the service until
you run `server install` again. `nanoctl server status`, run without elevation,
checks that the copy is locked.

What Nano writes is in `C:\ProgramData\Nano` or `/var/lib/nano`:

| | | Who can open it |
|---|---|---|
| `workspace/` | files you and Nano work on | Nano and you |
| `.nano-state/` | event store, memory, logs, browser profile | Nano (and administrators) |
| `.nano-space/` | software Nano installed for itself | Nano (and administrators) |
| `inbox/` | website logins on their way to Nano | Nano and you |

The first install copies the state and workspace of the checkout there, so memory
and history carry over; the originals stay. On Linux you get access to the
workspace through the group `nano-files`: log out and in again once.

| Option | |
|---|---|
| `--user NAME` | another name for the user. An existing account that `nanoctl` did not create is refused |
| `--data DIR` | another data directory. An existing directory that is not Nano's is refused |
| `--prefix DIR` | another place for the copy |
| `--as-me` | no separate user: Nano runs as you and writes to the checkout. Commands Nano runs can then read your files on Windows |

| | Linux | Windows |
|---|---|---|
| `server install` (default `--at boot`) | system unit `/etc/systemd/system/nano.service`, runs as `nano`; uses `sudo` | scheduled task `Nano` at startup, as `nano`, *whether or not anyone is logged in*; run from an **elevated** terminal |
| `server install --at logon` | user unit (`systemctl --user`), as you, from the checkout; add `loginctl enable-linger` to start at boot | task at your logon, as you, no admin needed; no console window. Runs from the checkout, which your own programs can change |
| crash handling | supervisor restarts each component with backoff; systemd restarts the supervisor | same supervisor; Task Scheduler restarts it; no time limit |
| child cleanup | `KillMode=mixed` and parent-death signal | job object: components die with the supervisor, however it exits |
| `server stop` / `start` | `systemctl stop` / `start` | graceful stop / `schtasks /Run` |
| logs | `nanoctl logs`, plus `journalctl -u nano` | `nanoctl logs` |

`server install --print` shows the unit or task definition without
installing anything. `server uninstall` removes the service, the copy and the
firewall rule but keeps Nano's user and data, so that a later install continues
where it left off. `server uninstall --purge` deletes those too: memory,
workspace, logins and all. Use `server stop`, not `nanoctl down`, for an installed service:
`down` also works, but on Linux the service then stays stopped until
`server start` or a reboot.

Logs are in `.nano-state/logs/` in the data directory; `nanoctl logs` reads them
(from an elevated terminal on Windows; it uses `sudo` on Linux). There is one file per component plus
`nanoctl-all.log` for the supervisor. Each rotates at 20 MB and keeps three old files
(`NANO_LOG_MAX_MB` changes the size). Per-request access logs are off
(`NANO_API_ACCESS_LOG=1` turns them on).

### Your other servers

`nanoctl ssh add NAME USER@HOST` lets Nano look at a server, and run commands on it after you say yes:
[daemons/servers/README.md](../daemons/servers/README.md).

## Things a dedicated box needs

- **Firewall.** On Windows, an elevated `server install` adds an inbound rule
  for the API port on private and domain networks only (skip it with
  `--no-firewall`). On Linux with ufw, allow your LAN:
  `sudo ufw allow from 192.168.1.0/24 to any port 8080 proto tcp`.
- **No sleep.** `server install --no-sleep` sets the AC sleep and hibernate
  timeouts to never (Windows `powercfg`) or masks the sleep targets (Linux).
- **The LLM at boot.** Nano starts without an LLM, and chat answers with an
  error until the endpoint is reachable. A local Ollama must also start at
  boot: on Linux the Ollama installer adds a systemd service. On Windows the
  Ollama app starts at *login*, so either enable automatic login, use
  `--at logon` with automatic login, or run `ollama serve` as its own startup
  task. A hosted API (`NANO_LLM_BASE_URL=https://…`) has no such dependency.
- **A large enough context window.** Ollama gives models 4096 tokens by default
  and silently cuts off longer prompts; Nano's planning prompt is longer. Set
  `OLLAMA_CONTEXT_LENGTH=16384` (or more) for the Ollama server.
- **Small models plan one step at a time.** This is automatic when the endpoint is
  on this machine or network. `NANO_LLM_PLANNING=graph` turns it off for a local
  model that can plan whole graphs; `steps` turns it on for a hosted small model.
  `nanoctl check` warns if the loaded model has less.
- **The network the agent may see.** `NANO_NET_ALLOWED` (CIDRs) bounds
  discovery and network queries; the default is loopback plus this machine's
  private /24. `NANO_PRINT_ALLOWED` bounds printing. `NANO_FS_ROOTS` bounds
  the filesystem tools (default: the workspace).
- **Browser logins.** `nanoctl browser login <url>` opens a browser window on
  the agent PC. Sign in and close it, and the browser tool can use that site.
  When Nano has its own user, the window runs as you and the cookies are handed
  over through `inbox/`, where Nano picks them up and deletes the file. Only
  cookies are handed over: a site that keeps its login elsewhere (local storage)
  will not work this way. The profile holds live sessions, so protect it like
  passwords. On Windows its encryption is tied to the task's logon, and a
  reinstall that changes the task itself (for example another `--data`) signs
  Nano out everywhere. An ordinary update does not.
- **Printers and shares.** Nano's user has none of your saved network passwords
  or mapped drives.
- **AppArmor (Ubuntu 23.10 and later).** Ubuntu stops ordinary users from creating
  the namespaces `bubblewrap` needs. The shell tool then refuses to run commands and
  says why. Allow it for `bwrap` alone:

  ```bash
  sudo tee /etc/apparmor.d/bwrap >/dev/null <<'PROFILE'
  abi <abi/4.0>,
  include <tunables/global>

  profile bwrap /usr/bin/bwrap flags=(unconfined) {
    userns,
    include if exists <local/bwrap>
  }
  PROFILE
  sudo apparmor_parser -r /etc/apparmor.d/bwrap
  ```

  This lets every program on the machine create namespaces through `bwrap`, which
  is what Ubuntu's restriction limits.
- **Fixed address.** Give the agent PC a DHCP reservation so the URL doesn't
  change.

## 4. Security model

- **Nano can run terminal commands, but only inside its space.** They have no
  admin rights and can write only to `.nano-space/` and `workspace/`; they cannot
  change Nano or read its secrets. They *can* use the network, and on Windows read
  whatever Nano's user can read. That does not include your user folder, but it does
  include files every user may read: much of `C:\`, and often other drives. See [the shell daemon](../daemons/shell/README.md)
  for the details, and `NANO_SHELL=off` to disable it.
- **The harness is out of reach of commands either way, and with an at-boot
  install also of your other programs.** With `--as-me` or `--at logon`, those can
  still affect the running process and its data, as with any program running as you.
- **Websites.** Nano can click and type in its browser. It asks once per site,
  and again before every button that commits to something (buying, sending,
  deleting). What counts as such a button is partly a guess: see
  [the browser daemon](../daemons/browser/README.md).
- **Scheduled tasks** run with nobody to ask, so they cannot use physical devices or
  act on websites. Nano cannot create one in a turn that has read web content.
- Nano's processes share a generated token (`.nano-state/run/internal.token`),
  so nothing else on the machine can drive the runtime or the tools directly.

- The API refuses to start on a non-loopback address without
  `NANO_API_TOKEN`; so do `nanoctl up` and `nanoctl check`.
  `NANO_API_ALLOW_INSECURE=1` overrides this; don't use it on a shared network.
- There is one token with full access: anyone who has it can run every tool
  Nano has. Rotate it with `nanoctl server setup --rotate-token`, then rerun `server install`
  (or restart, if Nano runs from the checkout).
- Traffic is plain HTTP. On a home LAN that's usually acceptable. Anywhere
  else, put a TLS reverse proxy in front: Caddy (`reverse_proxy
  127.0.0.1:8080`) or nginx. Keep `NANO_API_ADDR=127.0.0.1:8080` and set
  `NANO_API_ROOT_PATH` if it is served under a prefix. For access from
  outside the house, a VPN such as Tailscale or WireGuard is much safer than
  port forwarding.
- Physical actions (printing and other `x-nano-effects: physical`
  operations) still need a per-device "yes" in the conversation. The token
  controls who can ask, and the confirmation controls what runs.

## 5. Docker instead of local processes

`server setup` also sets `NANO_API_BIND=0.0.0.0`, so the same `.env` works
with `./nanoctl up -d --target docker`. Compose services use
`restart: unless-stopped`, so they come back after a reboot as long as the
Docker engine starts at boot (`sudo systemctl enable docker` on Linux; on
Windows, "Start Docker Desktop when you sign in"). `server install` manages
the local target only. Device discovery from containers reaches only what
`NANO_NET_ALLOWED` permits, and SSDP needs host networking.

## 6. Updating and backing up

```bash
./nanoctl server stop
git pull && ./nanoctl setup          # reinstalls packages, rebuilds nano-runtime
./nanoctl server install             # elevated: replaces the installed copy and starts it
```

With `--at logon`, use `./nanoctl server start` instead of the last step.

State to back up: `.env` (the configuration and token) and, from the data directory
(`C:\ProgramData\Nano`, `/var/lib/nano`, or the checkout with `--as-me` and
`--at logon`), `.nano-state/` (the runtime event store and daemon state, including
**memory**: known devices, confirmations, preferences, usage, scheduled tasks) and
`workspace/`. `.nano-space/` need not be backed up: Nano reinstalls what it needs.
