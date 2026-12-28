"""Nano filesystem daemon.

Local operations are confined to configured roots. Movement between local
roots and named remotes goes through ``transfer`` and is disabled unless the
operator enables push and/or pull (globally *and* per remote).
"""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import hashlib
import os
import shutil
import stat as statmod
import time
from pathlib import Path
from typing import Any

from nano_daemon import (
    InvalidInput,
    NotFound,
    Permanent,
    PermissionDenied,
    TaskContext,
    ToolDaemon,
    kinds,
    load_config,
)

from .config import FsConfig
from .remotes import Remote, build_remote, copy_stream
from .sandbox import ResolvedPath, Sandbox

S = "string"


def _schema(required: list[str], **props: Any) -> dict[str, Any]:
    return {"type": "object", "required": required, "properties": props}


def _entry(rp: ResolvedPath, p: Path, st: os.stat_result | None = None) -> dict[str, Any]:
    st = st or p.stat()
    kind = "dir" if statmod.S_ISDIR(st.st_mode) else "file" if statmod.S_ISREG(st.st_mode) else "other"
    rel = p.relative_to(rp.base).as_posix()
    return {
        "path": f"{rp.root}:{rel}",
        "name": p.name,
        "type": kind,
        "size": st.st_size if kind == "file" else 0,
        "modified": st.st_mtime,
    }


def build_daemon(config: FsConfig | None = None, **daemon_kwargs: Any) -> ToolDaemon:
    cfg = config or FsConfig.load(load_config("filesystem"))
    box = Sandbox(cfg)
    remotes: dict[str, Remote] = {name: build_remote(rc) for name, rc in cfg.remotes.items()}
    d = ToolDaemon("filesystem", version="0.2.0", **daemon_kwargs)

    async def thread(fn, *a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)

    def progress_cb(ctx: TaskContext, phase: str):
        last = [0.0]

        async def cb(done: int, total: int) -> None:
            await ctx.checkpoint()
            now = time.monotonic()
            if now - last[0] >= 0.25 or (total and done >= total):
                last[0] = now
                frac = done / total if total else 0.0
                ctx.progress(frac, f"{done} / {total or '?'} bytes", phase)

        return cb

    # -- inspection -------------------------------------------------------

    @d.operation(
        "roots",
        description="List configured roots, which are read-only, and the remote transfer policy.",
    )
    async def roots(ctx, args):
        return {
            "default_root": cfg.default_root,
            "roots": [
                {"name": n, "read_only": n in cfg.read_only_roots} for n in sorted(box.roots)
            ],
            "transfer": {
                "allow_push": cfg.allow_push,
                "allow_pull": cfg.allow_pull,
                "allow_url_pull": cfg.allow_url_pull,
            },
            "remotes": [rc.public() for rc in cfg.remotes.values()],
        }

    @d.operation(
        "stat",
        description="Metadata for a path (exists, type, size, modified time).",
        input_schema=_schema(["path"], path={"type": S}),
    )
    async def stat(ctx, args):
        rp = box.resolve(args["path"])
        if not rp.path.exists():
            return {"path": rp.display, "exists": False}
        return {"exists": True, **_entry(rp, rp.path)}

    @d.operation(
        "list",
        description="List a directory (optionally recursive, glob-filtered).",
        input_schema=_schema(
            [],
            path={"type": S},
            recursive={"type": "boolean"},
            pattern={"type": S},
            include_hidden={"type": "boolean"},
            limit={"type": "integer"},
        ),
    )
    async def list_dir(ctx, args):
        rp = box.resolve(args.get("path") or ".")
        if not rp.path.is_dir():
            raise NotFound(f"not a directory: {rp.display}")
        pattern = args.get("pattern") or "*"
        limit = int(args.get("limit") or 1000)
        hidden = bool(args.get("include_hidden"))

        def walk() -> tuple[list[dict], bool]:
            out: list[dict] = []
            iterator = rp.path.rglob("*") if args.get("recursive") else rp.path.iterdir()
            for p in iterator:
                if not hidden and any(part.startswith(".") for part in p.relative_to(rp.path).parts):
                    continue
                if not fnmatch.fnmatch(p.name, pattern):
                    continue
                try:
                    out.append(_entry(rp, p))
                except OSError:
                    continue
                if len(out) >= limit:
                    return out, True
            return out, False

        entries, truncated = await thread(walk)
        entries.sort(key=lambda e: e["path"])
        return {"path": rp.display, "entries": entries, "count": len(entries), "truncated": truncated}

    @d.operation(
        "find",
        description="Find files by glob under a path; optionally filter by content and sort newest first.",
        input_schema=_schema(
            ["pattern"],
            path={"type": S},
            pattern={"type": S},
            contains={"type": S},
            newest_first={"type": "boolean"},
            limit={"type": "integer"},
        ),
    )
    async def find(ctx, args):
        rp = box.resolve(args.get("path") or ".")
        pattern = args["pattern"]
        needle = args.get("contains")
        limit = int(args.get("limit") or 100)

        def search() -> list[dict]:
            hits = []
            for p in rp.path.rglob(pattern):
                if not p.is_file():
                    continue
                if needle is not None:
                    try:
                        if p.stat().st_size > cfg.max_read_bytes * 8:
                            continue
                        if needle not in p.read_text(encoding="utf-8", errors="ignore"):
                            continue
                    except OSError:
                        continue
                hits.append(_entry(rp, p))
            return hits

        hits = await thread(search)
        if args.get("newest_first"):
            hits.sort(key=lambda e: e["modified"], reverse=True)
        else:
            hits.sort(key=lambda e: e["path"])
        return {"matches": hits[:limit], "count": len(hits), "truncated": len(hits) > limit}

    @d.operation(
        "read",
        description="Read a file as utf-8 text or base64, with optional byte range.",
        input_schema=_schema(
            ["path"],
            path={"type": S},
            encoding={"type": S, "enum": ["utf-8", "base64"]},
            offset={"type": "integer"},
            length={"type": "integer"},
        ),
    )
    async def read(ctx, args):
        rp = box.resolve(args["path"])
        if not rp.path.is_file():
            raise NotFound(f"file not found: {rp.display}")
        offset = max(0, int(args.get("offset") or 0))
        length = int(args.get("length") or cfg.max_read_bytes)
        length = min(length, cfg.max_read_bytes)
        encoding = args.get("encoding") or "utf-8"

        def do_read() -> tuple[bytes, int]:
            size = rp.path.stat().st_size
            with rp.path.open("rb") as f:
                f.seek(offset)
                return f.read(length), size

        data, size = await thread(do_read)
        if encoding == "base64":
            content = base64.b64encode(data).decode("ascii")
        else:
            content = data.decode("utf-8", errors="replace")
        return {
            "path": rp.display,
            "content": content,
            "encoding": encoding,
            "size": size,
            "offset": offset,
            "bytes_read": len(data),
            "truncated": offset + len(data) < size,
        }

    @d.operation(
        "write",
        description="Write text/base64 content to a file (atomic overwrite, create-only, or append).",
        input_schema=_schema(
            ["path", "content"],
            path={"type": S},
            content={"type": ["string", "object", "array", "number", "boolean"]},
            encoding={"type": S, "enum": ["utf-8", "base64"]},
            mode={"type": S, "enum": ["overwrite", "create", "append"]},
            make_parents={"type": "boolean"},
        ),
    )
    async def write(ctx, args):
        rp = box.resolve(args["path"], write=True)
        content = args["content"]
        if not isinstance(content, str):
            # Structured output from an upstream task (via {"ref": ...}).
            import json

            content = json.dumps(content, indent=2, ensure_ascii=False)
        encoding = args.get("encoding") or "utf-8"
        data = base64.b64decode(content) if encoding == "base64" else content.encode("utf-8")
        mode = args.get("mode") or "overwrite"
        if encoding == "utf-8" and mode != "append" and (problem := kinds.mismatch(rp.display, data[:kinds.HEAD] or b"-")):
            raise InvalidInput(f"{problem}: this content is text. Make the file with a program that writes that format, "
                               "or use another extension.", code="NOT_TEXT")

        def do_write() -> None:
            if args.get("make_parents", True):
                rp.path.parent.mkdir(parents=True, exist_ok=True)
            if rp.path.is_dir():
                raise InvalidInput(f"path is a directory: {rp.display}")
            if mode == "create" and rp.path.exists():
                raise Permanent(f"file already exists: {rp.display}", code="ALREADY_EXISTS")
            if mode == "append":
                with rp.path.open("ab") as f:
                    f.write(data)
                return
            tmp = rp.path.with_name(f".{rp.path.name}.{ctx.attempt}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, rp.path)

        await thread(do_write)
        return {
            "path": rp.display,
            "bytes_written": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "mode": mode,
        }

    @d.operation(
        "mkdir",
        description="Create a directory (parents included).",
        input_schema=_schema(["path"], path={"type": S}),
    )
    async def mkdir(ctx, args):
        rp = box.resolve(args["path"], write=True)
        await thread(rp.path.mkdir, parents=True, exist_ok=True)
        return {"path": rp.display, "created": True}

    @d.operation(
        "hash",
        description="Hash a file (sha256 default).",
        input_schema=_schema(
            ["path"], path={"type": S}, algorithm={"type": S, "enum": ["sha256", "sha1", "md5"]}
        ),
    )
    async def hash_file(ctx, args):
        rp = box.resolve(args["path"])
        if not rp.path.is_file():
            raise NotFound(f"file not found: {rp.display}")
        algo = args.get("algorithm") or "sha256"

        def digest() -> str:
            h = hashlib.new(algo)
            with rp.path.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            return h.hexdigest()

        return {"path": rp.display, "algorithm": algo, "hexdigest": await thread(digest)}

    @d.operation(
        "copy",
        description="Copy a file or directory between local paths.",
        long_running=True,
        pausable=True,
        input_schema=_schema(
            ["source", "destination"],
            source={"type": S},
            destination={"type": S},
            overwrite={"type": "boolean"},
        ),
    )
    async def copy(ctx, args):
        src = box.resolve(args["source"])
        dst = box.resolve(args["destination"], write=True)
        if not src.path.exists():
            raise NotFound(f"source not found: {src.display}")
        if dst.path.exists() and not args.get("overwrite"):
            raise Permanent(f"destination exists: {dst.display}", code="ALREADY_EXISTS")
        if src.path.is_dir():
            if dst.path.is_relative_to(src.path):
                raise InvalidInput("cannot copy a directory into itself")
            files = [p for p in src.path.rglob("*") if p.is_file()]
            total = sum(p.stat().st_size for p in files) or 1
            done = 0
            for p in files:
                await ctx.checkpoint()
                target = dst.path / p.relative_to(src.path)
                target.parent.mkdir(parents=True, exist_ok=True)
                done += await copy_stream(p, target, _noop)
                ctx.progress(done / total, f"{done} / {total} bytes", "copy")
            return {"source": src.display, "destination": dst.display, "files": len(files), "bytes": done}
        dst.path.parent.mkdir(parents=True, exist_ok=True)
        n = await copy_stream(src.path, dst.path, progress_cb(ctx, "copy"))
        return {"source": src.display, "destination": dst.display, "files": 1, "bytes": n}

    @d.operation(
        "move",
        description="Move/rename a file or directory between local paths.",
        input_schema=_schema(
            ["source", "destination"],
            source={"type": S},
            destination={"type": S},
            overwrite={"type": "boolean"},
        ),
    )
    async def move(ctx, args):
        src = box.resolve(args["source"], write=True)
        dst = box.resolve(args["destination"], write=True)
        if not src.path.exists():
            raise NotFound(f"source not found: {src.display}")
        if dst.path.exists() and not args.get("overwrite"):
            raise Permanent(f"destination exists: {dst.display}", code="ALREADY_EXISTS")
        if src.path == src.base:
            raise PermissionDenied("cannot move a root")
        dst.path.parent.mkdir(parents=True, exist_ok=True)
        await thread(shutil.move, str(src.path), str(dst.path))
        return {"source": src.display, "destination": dst.display}

    @d.operation(
        "delete",
        description="Delete a file, or a directory with recursive=true.",
        input_schema=_schema(["path"], path={"type": S}, recursive={"type": "boolean"}),
    )
    async def delete(ctx, args):
        if not cfg.allow_delete:
            raise PermissionDenied("delete is disabled by daemon configuration")
        rp = box.resolve(args["path"], write=True)
        if rp.path == rp.base:
            raise PermissionDenied("cannot delete a root")
        if not rp.path.exists():
            return {"path": rp.display, "deleted": False}
        if rp.path.is_dir():
            if not args.get("recursive"):
                raise InvalidInput(f"{rp.display} is a directory; pass recursive=true")
            await thread(shutil.rmtree, rp.path)
        else:
            await thread(rp.path.unlink)
        return {"path": rp.display, "deleted": True}

    # -- local <-> remote -------------------------------------------------

    def parse_endpoint(spec: str) -> tuple[str, Any]:
        """('local', ResolvedPath) | ('remote', (Remote, path)) | ('url', url)."""
        if spec.startswith("remote:"):
            rest = spec[len("remote:"):]
            name, _, path = rest.partition("/")
            remote = remotes.get(name)
            if remote is None:
                raise InvalidInput(f"unknown remote {name!r}; configured: {sorted(remotes)}")
            if not path:
                raise InvalidInput("remote path is empty (use remote:<name>/<path>)")
            return "remote", (remote, path)
        if spec.startswith(("http://", "https://")):
            return "url", spec
        return "local", None

    @d.operation(
        "transfer",
        description=(
            "Move bytes between a local path and a remote (remote:<name>/<path>) "
            "or URL. Direction must be enabled by the operator."
        ),
        long_running=True,
        pausable=True,
        object_key_argument="",
        input_schema=_schema(
            ["source", "destination"],
            source={"type": S},
            destination={"type": S},
            overwrite={"type": "boolean"},
        ),
    )
    async def transfer(ctx, args):
        src_kind, src_remote = parse_endpoint(args["source"])
        dst_kind, dst_remote = parse_endpoint(args["destination"])

        if src_kind != "local" and dst_kind != "local":
            raise InvalidInput("remote-to-remote transfers are not supported; stage through a local root")
        if src_kind == "local" and dst_kind == "local":
            raise InvalidInput("both ends are local; use copy")
        if dst_kind == "url":
            raise InvalidInput("URL destinations are not supported; configure an http remote")

        if dst_kind == "local":
            # PULL: remote -> local
            if not cfg.allow_pull:
                raise PermissionDenied("remote-to-local transfers are disabled (transfer.allow_pull)")
            if src_kind == "url":
                if not cfg.allow_url_pull:
                    raise PermissionDenied("pulling from arbitrary URLs is disabled (transfer.allow_url_pull)")
                from .config import RemoteConfig
                from .remotes import HttpRemote

                remote, rpath = HttpRemote(RemoteConfig("url", "http", {})), src_remote
            else:
                remote, rpath = src_remote
                if not remote.config.allow_pull:
                    raise PermissionDenied(f"pull is disabled for remote {remote.name!r}")
            dst = box.resolve(args["destination"], write=True)
            if dst.path.exists() and not args.get("overwrite"):
                raise Permanent(f"destination exists: {dst.display}", code="ALREADY_EXISTS")
            dst.path.parent.mkdir(parents=True, exist_ok=True)
            n = await remote.pull(rpath, dst.path, _limited(cfg, progress_cb(ctx, "pull")))
            return {
                "direction": "pull",
                "source": args["source"],
                "destination": dst.display,
                "bytes": n,
            }

        # PUSH: local -> remote
        if not cfg.allow_push:
            raise PermissionDenied("local-to-remote transfers are disabled (transfer.allow_push)")
        remote, rpath = dst_remote
        if not remote.config.allow_push:
            raise PermissionDenied(f"push is disabled for remote {remote.name!r}")
        src = box.resolve(args["source"])
        if not src.path.is_file():
            raise NotFound(f"source file not found: {src.display}")
        if cfg.max_transfer_bytes and src.path.stat().st_size > cfg.max_transfer_bytes:
            raise PermissionDenied("file exceeds transfer.max_transfer_bytes")
        n = await remote.push(src.path, rpath, progress_cb(ctx, "push"))
        return {"direction": "push", "source": src.display, "destination": args["destination"], "bytes": n}

    return d


async def _noop(done: int, total: int) -> None:
    return None


def _limited(cfg: FsConfig, inner):
    if not cfg.max_transfer_bytes:
        return inner

    async def cb(done: int, total: int) -> None:
        if done > cfg.max_transfer_bytes:
            raise PermissionDenied("transfer exceeds transfer.max_transfer_bytes")
        await inner(done, total)

    return cb


def main() -> None:
    build_daemon().main()


if __name__ == "__main__":
    main()
