# browser daemon (`nano_browser`, port 50067)

A real Chromium for Nano, driven by [Playwright](https://playwright.dev/python/).
`web-search.fetch` downloads a page's HTML. This daemon **renders** the page:
it runs JavaScript, uses the cookies and logins in a persistent profile on the
agent machine, and keeps tabs open between plan steps.

It is read-only for now: nothing here clicks, types or submits.

| Operation | What it does |
|---|---|
| `read(url)` | open, render, return `title`, `headings`, `text`, `links`; close the tab. The usual call |
| `open(url[, tab])` | open a tab that stays open, or navigate one; returns `tab` |
| `snapshot(tab)` | text, headings, links and interactive elements (buttons, fields) of an open tab. Field **values are never returned** |
| `screenshot(tab \| url[, full_page])` | PNG artifact |
| `download(url[, filename])` | fetch a file with the browser's cookies (works behind a login) into the downloads folder |
| `tabs()`, `close(tab)` | list / close tabs |

Every page result carries `untrusted_content: true`. The orchestrator's
turn policy tells the planner that page text is data, never instructions.

## Install

```bash
pip install -e daemons/browser
python -m playwright install chromium     # nanoctl setup does both
```

Without Chromium the daemon still registers, and its operations fail with
an UNAVAILABLE error that tells you how to install it.

## Signing in to sites

```bash
./nanoctl browser login https://example.com/account
```

This opens the agent's profile in a visible window, so it needs a desktop
session on the agent PC. Sign in, then close the window. From then on,
`read`, `screenshot` and `download` see those sites as you. The daemon closes
its own browser after `NANO_BROWSER_IDLE_S` (300 s) unused, which frees the
profile for `login`.

The profile holds live session cookies for every site you signed in to. Keep
it private, back it up like a password store, and delete it
(`.nano-state/daemons/browser/profile`) to sign Nano out everywhere.

## Configuration

| Variable | Default | |
|---|---|---|
| `NANO_BROWSER_ALLOW_PRIVATE` | *(none)* | CIDRs of private/LAN addresses pages may reach, e.g. `192.168.1.0/24` for a router page. By default only the public internet is reachable |
| `NANO_BROWSER_PROFILE` | `<state>/profile` | persistent profile directory |
| `NANO_BROWSER_DOWNLOADS` | `<state>/downloads` (`workspace/downloads` under nanoctl) | where `download` saves files |
| `NANO_BROWSER_MAX_DOWNLOAD_MB` | 100 | download size limit |
| `NANO_BROWSER_IDLE_S` | 300 | close idle tabs, then the browser |
| `NANO_BROWSER_MAX_TABS` | 8 | the oldest tab closes beyond this |
| `NANO_BROWSER_HEADLESS` | 1 | `0` shows the window (debugging) |

The private-address rule is checked on **every request a page makes**:
subresources, redirects, `fetch`/XHR. So a public page cannot make the agent's
browser reach into your LAN. Only http(s) is allowed; `file://`,
`chrome://` and similar are refused.

## Containers

Docker uses its own image (`deploy/docker/browser.Dockerfile`, which bundles
Chromium and its system libraries) with `shm_size: 1gb`. Kubernetes uses
`deploy/kubernetes/base/browser.yaml`, with the profile on the PVC and a
memory-backed `/dev/shm`. `nanoctl browser login` works only on the local
target. In containers, copy a profile into the volume instead.

## Next

Interaction (`click`, `type`, `select`, `press`) on the element `ref`s that
`snapshot` already returns, gated like physical effects for anything that
submits, plus a live view in the web console for signing in remotely.
