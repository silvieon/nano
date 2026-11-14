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

On the agent PC (Linux or Windows; Python 3.12+ and a Rust toolchain):

```bash
git clone <your repo> nano && cd nano
./nanoctl setup                      # .venv, packages, release build of nano-runtime, .env
#   edit .env: NANO_LLM_BASE_URL / NANO_LLM_MODEL / NANO_LLM_API_KEY
./nanoctl server setup               # NANO_API_ADDR=0.0.0.0:8080, NANO_API_BIND=0.0.0.0, a new NANO_API_TOKEN
./nanoctl check                      # everything should say ok
./nanoctl server install             # register the service and start it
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
Yes/No, keeps past chats in the browser, and lists the registered tools and
recent plans. The console page itself is public; every API call it makes
needs the token. Set `NANO_API_UI=off` to serve only the API.

Building your own frontend: [api-guide.md](api-guide.md) (usage) and
[openapi.json](openapi.json) (contract). A frontend served from another
origin must be listed in `NANO_API_CORS_ORIGINS`; the built-in console needs
nothing.

## 3. The service

| | Linux | Windows |
|---|---|---|
| `server install` (default `--at boot`) | system unit `/etc/systemd/system/nano.service`, runs as your user; uses `sudo` | scheduled task `Nano` at startup, as your user, *whether or not anyone is logged in* (S4U); run from an **elevated** terminal |
| `server install --at logon` | user unit (`systemctl --user`); add `loginctl enable-linger` to start at boot | task at your logon, no admin needed; no console window |
| crash handling | supervisor restarts each component with backoff; systemd restarts the supervisor | same supervisor; Task Scheduler restarts it; no time limit |
| child cleanup | `KillMode=mixed` and parent-death signal | job object: components die with the supervisor, however it exits |
| `server stop` / `start` | `systemctl stop` / `start` | graceful stop / `schtasks /Run` |
| logs | `nanoctl logs`, plus `journalctl -u nano` | `nanoctl logs` |

`server install --print` shows the unit or task definition without
installing anything. `server uninstall` removes it, including the firewall
rule. Use `server stop`, not `nanoctl down`, for an installed service:
`down` also works, but on Linux the service then stays stopped until
`server start` or a reboot.

Logs are in `.nano-state/logs/`, one file per component plus `nanoctl-all.log`
for the supervisor. Each rotates at 20 MB and keeps three old files
(`NANO_LOG_MAX_MB` changes the size). Per-request access logs are off
(`NANO_API_ACCESS_LOG=1` turns them on).

### Things a dedicated box needs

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
- **The network the agent may see.** `NANO_NET_ALLOWED` (CIDRs) bounds
  discovery and network queries; the default is loopback plus this machine's
  private /24. `NANO_PRINT_ALLOWED` bounds printing. `NANO_FS_ROOTS` bounds
  the filesystem tools (default `./workspace`).
- **Browser logins.** `nanoctl browser login <url>` opens the agent's
  browser profile in a window on the agent PC. Sign in, close it, and the
  browser tool can use that site. The profile holds live session cookies:
  include `.nano-state/daemons/browser/profile` in backups, and protect it
  like passwords.
- **Fixed address.** Give the agent PC a DHCP reservation so the URL doesn't
  change.

## 4. Security model

- The API refuses to start on a non-loopback address without
  `NANO_API_TOKEN`; so do `nanoctl up` and `nanoctl check`.
  `NANO_API_ALLOW_INSECURE=1` overrides this; don't use it on a shared network.
- There is one token with full access: anyone who has it can run every tool
  Nano has. Rotate it with `nanoctl server setup --rotate-token`, then restart.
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
./nanoctl server start
```

State to back up: `.env` (the configuration and token), `.nano-state/`
(the runtime event store and daemon state, including **memory**: known
devices, confirmations, preferences) and `workspace/`.
