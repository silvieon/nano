"""Raw/JetDirect (port 9100) printing and PJL queries."""

from __future__ import annotations

import asyncio

UEL = b"\x1b%-12345X"


async def query(host: str, port: int, command: str, timeout: float = 3.0) -> str:
    """Send ``@PJL <command>`` (e.g. ``INFO ID``) and return the reply text."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    try:
        writer.write(UEL + f"@PJL {command}\r\n".encode() + UEL)
        await writer.drain()
        chunks: list[bytes] = []
        try:
            while True:
                chunk = await asyncio.wait_for(reader.read(4096), timeout)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\x0c" in chunk:  # PJL replies end with a form feed
                    break
        except TimeoutError:
            pass
        text = b"".join(chunks).decode("latin-1").replace("\x0c", "").strip()
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        head = f"@PJL {command.split()[0]} {command.split()[1] if len(command.split()) > 1 else ''}".strip()
        return "\n".join(ln for ln in lines if not ln.upper().startswith(head.upper())).strip('"')
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass


async def send(host: str, port: int, document: bytes, job_name: str = "nano", timeout: float = 30.0) -> int:
    """Send a document as a raw print job; returns bytes sent."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    try:
        header = UEL + f'@PJL JOB NAME="{job_name[:80]}"\r\n'.encode()
        footer = UEL + f'@PJL EOJ NAME="{job_name[:80]}"\r\n'.encode() + UEL
        writer.write(header + document + footer)
        await asyncio.wait_for(writer.drain(), timeout)
        return len(document)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass
