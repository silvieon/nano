"""Remote endpoints for local <-> remote transfers.

Every backend implements two streaming primitives:

* ``pull(remote_path, local_file, progress)`` — remote -> local
* ``push(local_file, remote_path, progress)`` — local -> remote

``progress(done_bytes, total_bytes_or_0)`` is awaited between chunks; it is
also the cancellation/pause point (it calls ``ctx.checkpoint()``).
"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from nano_daemon import InvalidInput, NotFound, Permanent, Transient, Unavailable

from .config import RemoteConfig
from .sandbox import clean_remote_path

Progress = Callable[[int, int], Awaitable[None]]
CHUNK = 1 << 20


class Remote:
    def __init__(self, config: RemoteConfig) -> None:
        self.config = config
        self.name = config.name

    async def pull(self, remote_path: str, dest: Path, progress: Progress) -> int:
        raise NotImplementedError

    async def push(self, src: Path, remote_path: str, progress: Progress) -> int:
        raise NotImplementedError

    def setting(self, key: str, default: Any = None) -> Any:
        return self.config.settings.get(key, default)

    def secret(self, key: str) -> str | None:
        """Secrets come from the environment (``<key>_env``) or inline."""
        env_name = self.setting(f"{key}_env")
        if env_name:
            return os.environ.get(env_name)
        return self.setting(key)


class LocalRemote(Remote):
    """A directory reachable through the OS: mounted NFS/SMB share, UNC path."""

    def _path(self, remote_path: str) -> Path:
        root = self.setting("root")
        if not root:
            raise InvalidInput(f"remote {self.name!r} has no root configured")
        return Path(root) / clean_remote_path(remote_path)

    async def pull(self, remote_path: str, dest: Path, progress: Progress) -> int:
        src = self._path(remote_path)
        if not src.is_file():
            raise NotFound(f"remote file not found: {self.name}:{remote_path}")
        return await copy_stream(src, dest, progress)

    async def push(self, src: Path, remote_path: str, progress: Progress) -> int:
        dst = self._path(remote_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        return await copy_stream(src, dst, progress)


class HttpRemote(Remote):
    """HTTP(S) object endpoint: GET to pull, PUT/POST to push."""

    def _url(self, remote_path: str) -> str:
        base = self.setting("base_url")
        if not base:
            # url-mode remote: the path *is* the URL.
            return remote_path
        return base.rstrip("/") + "/" + clean_remote_path(remote_path)

    def _headers(self) -> dict[str, str]:
        headers = dict(self.setting("headers", {}))
        token = self.secret("token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def pull(self, remote_path: str, dest: Path, progress: Progress) -> int:
        import httpx

        url = self._url(remote_path)
        tmp = dest.with_name(dest.name + ".part")
        done = 0
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30, read=120),
                follow_redirects=True,
                verify=self.setting("verify_tls", True),
            ) as client:
                async with client.stream("GET", url, headers=self._headers()) as r:
                    _raise_for_status(r.status_code, url)
                    total = int(r.headers.get("content-length") or 0)
                    with tmp.open("wb") as f:
                        async for chunk in r.aiter_bytes(CHUNK):
                            await asyncio.to_thread(f.write, chunk)
                            done += len(chunk)
                            await progress(done, total)
            os.replace(tmp, dest)
            return done
        except httpx.TransportError as e:
            raise Unavailable(f"GET {url} failed: {e}") from e
        finally:
            tmp.unlink(missing_ok=True)

    async def push(self, src: Path, remote_path: str, progress: Progress) -> int:
        import httpx

        url = self._url(remote_path)
        total = src.stat().st_size
        method = str(self.setting("upload_method", "PUT")).upper()

        async def body():
            done = 0
            with src.open("rb") as f:
                while chunk := await asyncio.to_thread(f.read, CHUNK):
                    done += len(chunk)
                    await progress(done, total)
                    yield chunk

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30, write=120), verify=self.setting("verify_tls", True)
            ) as client:
                headers = {**self._headers(), "Content-Length": str(total)}
                r = await client.request(method, url, content=body(), headers=headers)
                _raise_for_status(r.status_code, url)
        except httpx.TransportError as e:
            raise Unavailable(f"{method} {url} failed: {e}") from e
        return total


class SftpRemote(Remote):
    """SSH/SFTP host (requires the optional ``paramiko`` dependency)."""

    def _connect(self):
        try:
            import paramiko
        except ImportError as e:
            raise Unavailable(
                "SFTP remotes need paramiko: pip install 'nano-fs-daemon[sftp]'",
                code="DEPENDENCY_MISSING",
                retryable=False,
            ) from e
        client = paramiko.SSHClient()
        if self.setting("known_hosts"):
            client.load_host_keys(self.setting("known_hosts"))
            client.set_missing_host_key_policy(paramiko.RejectPolicy())
        elif self.setting("trust_unknown_hosts", False):
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        else:
            client.load_system_host_keys()
            client.set_missing_host_key_policy(paramiko.RejectPolicy())
        try:
            client.connect(
                self.setting("host"),
                port=int(self.setting("port", 22)),
                username=self.setting("username"),
                key_filename=self.setting("key_file"),
                password=self.secret("password"),
                timeout=15,
            )
        except Exception as e:  # noqa: BLE001
            raise Unavailable(f"SFTP connect to {self.setting('host')} failed: {e}") from e
        return client

    def _remote(self, remote_path: str) -> str:
        root = str(self.setting("root", "")).rstrip("/")
        return f"{root}/{clean_remote_path(remote_path)}"

    async def _run(self, fn, progress: Progress, total_hint: int) -> int:
        loop = asyncio.get_running_loop()
        state = {"done": 0, "total": total_hint}

        def callback(done: int, total: int) -> None:
            state["done"], state["total"] = done, total

        task = loop.run_in_executor(None, fn, callback)
        while not task.done():
            await asyncio.sleep(0.25)
            await progress(state["done"], state["total"])
        return await task

    async def pull(self, remote_path: str, dest: Path, progress: Progress) -> int:
        def run(cb):
            client = self._connect()
            try:
                sftp = client.open_sftp()
                sftp.get(self._remote(remote_path), str(dest), callback=cb)
                return dest.stat().st_size
            except FileNotFoundError as e:
                raise NotFound(f"remote file not found: {self.name}:{remote_path}") from e
            finally:
                client.close()

        return await self._run(run, progress, 0)

    async def push(self, src: Path, remote_path: str, progress: Progress) -> int:
        def run(cb):
            client = self._connect()
            try:
                sftp = client.open_sftp()
                target = self._remote(remote_path)
                _sftp_makedirs(sftp, target.rsplit("/", 1)[0])
                sftp.put(str(src), target, callback=cb)
                return src.stat().st_size
            finally:
                client.close()

        return await self._run(run, progress, src.stat().st_size)


def _sftp_makedirs(sftp, path: str) -> None:
    parts = [p for p in path.split("/") if p]
    current = "/" if path.startswith("/") else ""
    for part in parts:
        current = f"{current}{part}/"
        try:
            sftp.stat(current)
        except OSError:
            sftp.mkdir(current)


def _raise_for_status(code: int, url: str) -> None:
    if code < 400:
        return
    if code == 404:
        raise NotFound(f"{url} returned 404")
    if code in (401, 403):
        raise Permanent(f"{url} returned {code}", code="REMOTE_FORBIDDEN")
    if code in (408, 429) or code >= 500:
        raise Transient(f"{url} returned {code}", code=f"HTTP_{code}")
    raise Permanent(f"{url} returned {code}", code=f"HTTP_{code}")


async def copy_stream(src: Path, dst: Path, progress: Progress) -> int:
    """Chunked, cancellable, atomic file copy with progress."""
    total = src.stat().st_size
    tmp = dst.with_name(dst.name + ".part")
    done = 0
    try:
        with src.open("rb") as fi, tmp.open("wb") as fo:
            while chunk := await asyncio.to_thread(fi.read, CHUNK):
                await asyncio.to_thread(fo.write, chunk)
                done += len(chunk)
                await progress(done, total)
        shutil.copystat(src, tmp)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)
    return done


BACKENDS: dict[str, type[Remote]] = {
    "local": LocalRemote,
    "http": HttpRemote,
    "sftp": SftpRemote,
}


def build_remote(config: RemoteConfig) -> Remote:
    try:
        return BACKENDS[config.kind](config)
    except KeyError:
        raise InvalidInput(f"remote {config.name!r} has unknown kind {config.kind!r}") from None
