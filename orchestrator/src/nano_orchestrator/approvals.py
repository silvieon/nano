"""Approval of steps that act on websites, and of steps that keep acting later.

Four values of ``x-nano-effects`` are handled here (``physical`` is in agent.py):

* ``external`` (browser.click, browser.fill): the user approves a *site* once.
  The approval is stored in memory, category ``sites``.
* ``consequential`` (browser.submit: order, send, delete, ...): the user
  approves every single one, and sees the button it presses.
* ``command`` (servers.run): the user approves every single one, and sees the
  server and the exact command. Only literal text can be approved.
* ``persistent`` (schedule.create): refused once the turn has read content
  that somebody else wrote, so that a web page cannot plant a scheduled task.

What the user approves is what runs. The question carries the exact steps in
its ``(confirm: run:...)`` marker, and a plain "yes" runs them without asking
the planner again. The marker is signed, because the text of a reply can be
influenced by content the model read, and a forged marker would turn the
user's next "yes" into something they never saw.
"""

from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import unicodedata
import zlib
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .catalog import ToolCatalog
from .models import RuntimePlan

WEBSITE_EFFECTS = ("external", "consequential")
EVERY_TIME = ("consequential", "command")
PREFIX = "run:"
VALID_S = 3600.0
# Tools whose results are written by others.
_UNTRUSTED = ("web-search.", "browser.", "agents.", "servers.")
_MARKER_RE = re.compile(r"\((confirm|choose):", re.I)
SEALED_RE = re.compile(r"\n*\(confirm: run:[^)]*\)")
_YES_RE = re.compile(r"\W*(yes|y|yeah|yep|yup|sure|ok|okay|confirm(ed)?|approved?|go ahead|do it|proceed|please( do)?)"
                     r"(\W+(please|go ahead|do it|proceed|thanks|thank you|that'?s (right|fine)))*\W*", re.I)


def origin(url: Any) -> str | None:
    """``https://host[:port]`` of a URL, or of a bare host name; None if it is neither."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        u = urlsplit(url.strip() if "://" in url else "https://" + url.strip())
        host, port = (u.hostname or "").rstrip("."), u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not re.fullmatch(r"[a-z0-9.:_-]+", host):
        return None
    host = f"[{host}]" if ":" in host else host
    return f"{u.scheme}://{host}" + (f":{port}" if port and port != {"http": 80, "https": 443}[u.scheme] else "")


# -- signed markers ------------------------------------------------------------


@functools.cache
def _key() -> bytes:
    # Every nano-api replica must accept the others' markers.
    secret = os.environ.get("NANO_INTERNAL_TOKEN") or os.environ.get("NANO_API_TOKEN") or secrets.token_hex(32)
    return hashlib.sha256(b"nano approval\0" + secret.encode()).digest()


def _mac(body: str) -> str:
    return hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()[:32]


def seal(plan: RuntimePlan, sites: list[str]) -> str:
    data = {"t": int(time.time()), "sites": sites, "tasks": [t.model_dump() for t in plan.tasks]}
    raw = zlib.compress(json.dumps(data, separators=(",", ":")).encode(), 9)
    body = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"{PREFIX}{body}.{_mac(body)}"


def unseal(token: str) -> tuple[RuntimePlan, list[str]] | None:
    """The steps and newly approved sites of a marker this server made in the last hour."""
    body, _, mac = token.removeprefix(PREFIX).partition(".")
    if not token.startswith(PREFIX) or not hmac.compare_digest(mac.encode(), _mac(body).encode()):
        return None
    try:
        data = json.loads(zlib.decompress(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))))
    except (binascii.Error, zlib.error, ValueError):
        return None
    if time.time() - data["t"] > VALID_S:
        return None
    return RuntimePlan(tasks=data["tasks"]), data["sites"]


def is_plain_yes(text: str) -> bool:
    """Only "yes" and the like. "Yes, but ..." changes the request, so the planner has to see it."""
    return bool(_YES_RE.fullmatch(text.strip()))


def without_markers(text: str) -> str:
    """Text a model wrote must not contain the markers Nano acts on."""
    return _MARKER_RE.sub(r"(\1 ", text)


# -- the gate ------------------------------------------------------------------


@dataclass
class Approval:
    replan_note: str = ""
    question: str = ""
    pending: list[str] = field(default_factory=list)


def review(plan: RuntimePlan, catalog: ToolCatalog | None, approved_sites: set[str],
           steps: list[dict[str, Any]]) -> Approval:
    if catalog is None:
        if any(t.service == "servers" for t in plan.tasks):  # what needs approval is not known
            return Approval(replan_note="the servers tools need the tool catalog")
        return Approval()
    new_sites: list[str] = []
    lines: list[str] = []
    commands: list[tuple[str, str]] = []
    for t in plan.tasks:
        op = catalog.operation(t.service, t.operation)
        effects = op.effects if op else ""
        if effects == "persistent" and any(
                str(r.get("tool", "")).startswith(_UNTRUSTED) for s in steps for r in s.get("tasks", [])):
            return Approval(replan_note=(
                f"{t.service}.{t.operation} is not allowed after reading web content in the same turn. If the user "
                "asked for it, reply with what you found and ask them to repeat that part of the request."))
        if effects == "command":
            server, command = t.arguments.get(op.object_key_argument), t.arguments.get("command")
            if note := _unclear(server, command):
                return Approval(replan_note=f"Step {t.id!r}: {note}")
            t.retry_limit = 0
            commands.append((str(server), str(command).strip()))
            continue
        if effects not in WEBSITE_EFFECTS:
            continue
        target = t.arguments.get(op.object_key_argument)
        site = origin(target)
        if site is None:
            return Approval(replan_note=(
                f"Step {t.id!r}: {op.object_key_argument!r} must be the site of the open tab, like "
                f"https://example.com, taken from the url in an earlier step's result; got {target!r}."))
        t.arguments[op.object_key_argument] = site
        if site not in approved_sites and site not in new_sites:
            new_sites.append(site)
        if effects == "consequential":
            shown = {k: v for k, v in t.arguments.items()
                     if k not in (op.object_key_argument, "tab", "element") and v is not None}
            lines.append(f"- press **{_plain(shown.pop('label', '?'))}** on {site}"
                         + (f" ({_plain(json.dumps(shown, ensure_ascii=False))})" if shown else ""))
    if not new_sites and not lines and not commands:
        return Approval()
    parts = []
    if new_sites:
        parts.append("I'd like to use " + " and ".join(f"**{s}**" for s in new_sites)
                     + ": click, and fill in fields. You only approve a site once; I still ask each time before I "
                       "submit something like an order or a message.\n"
                     + "\n".join(f"- {d}" for d in _describe(plan, catalog)))
    if lines:
        parts.append("This can't be undone by me, so please confirm:\n" + "\n".join(lines))
    for server, command in commands:
        parts.append(f"I'd like to run this on your server **{server}**:\n```\n{command}\n```")
    question = "\n\n".join(parts) + f"\n\nReply **yes** to go ahead.\n(confirm: {seal(plan, new_sites)})"
    return Approval(question=question, pending=[
        *new_sites, *(ln.removeprefix("- ") for ln in lines), *(f"{s}: {c}" for s, c in commands)])


def _unclear(server: Any, command: Any) -> str:
    """Why the user could not see from the question what would run; "" if they can."""
    if not isinstance(server, str) or not re.fullmatch(r"[\w.:-]{1,253}", server):
        return "server must be the name of one server from servers.list"
    if not isinstance(command, str) or not command.strip():
        return "command must be written out: the user has to see it, so it cannot come from another step"
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cn", "Zl", "Zp") and ch not in "\n\t" for ch in command):
        return "the command has invisible characters"
    if "```" in command or _MARKER_RE.search(command):
        return "the command has text that cannot be shown to the user as it is; write it differently"
    return ""


def _plain(text: Any) -> str:
    """Page text shown in a question: one line, no Markdown."""
    return re.sub(r"[\s*_`\[\]()<>]+", " ", str(text)).strip()[:200]


def _describe(plan: RuntimePlan, catalog: ToolCatalog) -> list[str]:
    out = []
    for t in plan.tasks:
        op = catalog.operation(t.service, t.operation)
        if op is None or op.effects != "external":
            continue
        fields = t.arguments.get("fields")
        what = ", ".join(_plain(f.get("value", "")) for f in fields if isinstance(f, dict)) if isinstance(
            fields, list) else _plain(t.arguments.get("label") or "")
        out.append(f"{t.operation}" + (f": {what}" if what else ""))
    return out
