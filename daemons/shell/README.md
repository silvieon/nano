# shell daemon (`nano_shell`, port 50068)

Terminal commands for Nano, confined to a directory it owns: the *space*.

| Operation | What it does |
|---|---|
| `run(command[, shell, cwd, timeout_s, stdin, env, allow_failure])` | run a command, return `exit_code`, `stdout`, `stderr`. PowerShell or `cmd` on Windows, `sh`/`bash` elsewhere |
| `install(packages)` | install software by name, e.g. `["tectonic"]` for LaTeX; returns the programs and how to use them |
| `info([programs])` | OS, shells, where to install, what is installed, where given programs are |

Commands start in the workspace. A non-zero exit code fails the step unless
`allow_failure` is set. When a command ends, times out or is cancelled,
everything it started is killed.

## The space

```text
.nano-space/
  home/       $HOME / %USERPROFILE%
  opt/        installed software, one directory per program
  bin/        on PATH
  tmp/
  paths.txt   more PATH directories, one per line
```

`install` takes [conda-forge](https://conda-forge.org) package names, and everyday names such
as `latex`, `word` or `node` for the usual ones. It downloads micromamba (a pinned
version with a checked hash) on first use, runs it in the sandbox like any other
command, and puts everything into `opt/conda`. It refuses when less than 3 GB of disk
space is free. `apt`, `brew`, `winget`, `conda` and the like are refused with a pointer to it.

`pip`, `npm` and `cargo` install into the space by default. Inside it, commands can do
anything. `nanoctl space size` shows what it holds and `nanoctl space reset`
deletes it, which undoes everything Nano installed.

## What a command cannot do

| | Windows | Linux | Docker / Kubernetes |
|---|---|---|---|
| Boundary | low-integrity token + job object | bubblewrap (install `bubblewrap`) | the container (`NANO_SHELL_SANDBOX=container`) |
| Write outside the space and workspace | denied, registry included | read-only filesystem | read-only image |
| Get administrator rights | denied; privileges are removed | root only in its own namespace | capabilities dropped |
| Read Nano's secrets and state | denied | not visible | in other containers |
| Call Nano's own ports | refused without a token | refused without a token | separate network / NetworkPolicy |

Before the first command, the daemon tries to break out itself, and refuses to
run anything if that works. There is no unconfined mode, and it also refuses to
run as administrator or root. macOS has no supported boundary yet.

**What a command can do:** use the network, reach other services on this machine
and LAN, and on Windows *read* whatever the account Nano runs as can read. A malicious web page or
package that takes control of a command could therefore send those files
somewhere. On Linux the home directory is hidden. On Windows it depends on how
Nano was started:

- `nanoctl server install` runs it as its own user, which cannot open your user
  folder, only files that every user may read.
- `nanoctl up`, `--as-me` and `--at logon` run it as you, so commands can read
  everything you can, for example `~/.ssh`. `ssh` and the like are refused in favour of the
  [servers](../servers/) tools, but only a user of its own keeps your keys out of reach.

Not everything runs confined on Windows: Git Bash and other MSYS2 programs do
not start, and programs that insist on writing the registry fail.

On Ubuntu 23.10 and later, bubblewrap needs an AppArmor profile:
[dedicated-server.md](../../docs/dedicated-server.md#things-a-dedicated-box-needs).

## Configuration

`nanoctl` sets the paths.

| Variable | Default | |
|---|---|---|
| `NANO_SHELL` | `on` | `off` disables commands |
| `NANO_SPACE` | `.nano-space` | |
| `NANO_SHELL_WORKSPACE` | `workspace` | where commands start; the filesystem tools see it too |
| `NANO_SHELL_PRIVATE`, `NANO_SHELL_HARNESS` | | paths commands must not read / write (checked at start) |
| `NANO_SHELL_SANDBOX` | `auto` | `container`: this process already runs in a dedicated container |
| `NANO_SHELL_TIMEOUT_S`, `NANO_SHELL_MAX_TIMEOUT_S` | 600, 3600 | default and maximum per command |
| `NANO_SHELL_MAX_OUTPUT` | 20000 | characters kept of each stream (start and end) |
