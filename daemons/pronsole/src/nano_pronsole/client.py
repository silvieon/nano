"""Async client for PronsoleD's control socket.

PronsoleD (github.com/silvieon/pronsoled) accepts one newline-terminated
JSON request per connection on a Unix socket::

    -> {"command": "eta"}
    <- {"ok": true, "output": ["...lines..."]}   |   {"ok": false, "error": "..."}

``address`` may be a Unix socket path (``/var/lib/pronsoled/pronsoled.sock``
or ``unix:///...``) or ``tcp://host:port`` for a socket forwarded over TCP
(e.g. ``socat TCP-LISTEN:7070,fork UNIX-CONNECT:/var/lib/pronsoled/pronsoled.sock``).
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass

from nano_daemon import Permanent, Transient, Unavailable


@dataclass
class PronsoleClient:
    address: str
    timeout_s: float = 10.0

    async def _open(self):
        addr = self.address
        try:
            if addr.startswith("tcp://"):
                host, _, port = addr[len("tcp://"):].rpartition(":")
                return await asyncio.wait_for(asyncio.open_connection(host, int(port)), self.timeout_s)
            path = addr.removeprefix("unix://")
            if not hasattr(asyncio, "open_unix_connection"):
                raise Unavailable("unix sockets are not supported on this platform; use tcp://")
            return await asyncio.wait_for(asyncio.open_unix_connection(path), self.timeout_s)
        except (FileNotFoundError, ConnectionRefusedError) as e:
            raise Unavailable(
                f"PronsoleD is not running at {addr} ({e}); start it with `pronsoled start`",
                code="PRONSOLED_DOWN",
            ) from e
        except (TimeoutError, OSError) as e:
            raise Unavailable(f"cannot reach PronsoleD at {addr}: {e}", code="PRONSOLED_UNREACHABLE") from e

    async def command(self, command: str) -> list[str]:
        reader, writer = await self._open()
        try:
            writer.write((json.dumps({"command": command}) + "\n").encode())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), self.timeout_s)
        except TimeoutError as e:
            raise Transient(f"PronsoleD did not answer {command!r} in {self.timeout_s}s") from e
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
        if not line:
            raise Transient(f"PronsoleD closed the connection while running {command!r}")
        response = json.loads(line)
        if not response.get("ok"):
            raise Permanent(response.get("error") or "PronsoleD rejected the command", code="PRONSOLED_ERROR")
        return list(response.get("output", []))


# -- response parsing ---------------------------------------------------------

_TEMP = re.compile(r"\b([TB]\d?):\s*(-?\d+(?:\.\d+)?)\s*(?:/\s*(-?\d+(?:\.\d+)?))?")
_AXIS = re.compile(r"\b([XYZE]):\s*(-?\d+(?:\.\d+)?)")
_PERCENT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")


def parse_status(lines: list[str]) -> dict:
    text = " ".join(lines).strip()
    printing = bool(text) and "not currently printing" not in text.lower()
    m = _PERCENT.search(text)
    return {
        "printing": printing,
        "progress": float(m.group(1)) / 100 if (m and printing) else None,
        "text": text,
    }


def parse_temperatures(lines: list[str]) -> dict:
    out: dict[str, dict] = {}
    for key, cur, target in _TEMP.findall(" ".join(lines)):
        name = "bed" if key == "B" else ("hotend" if key == "T" else f"hotend{key[1:]}")
        out.setdefault(name, {"current": float(cur), "target": float(target) if target else None})
    return out


def parse_position(lines: list[str]) -> dict:
    found: dict[str, float] = {}
    for axis, value in _AXIS.findall(" ".join(lines)):
        found.setdefault(axis.lower(), float(value))
    return found
