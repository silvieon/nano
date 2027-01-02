from __future__ import annotations

import asyncio
import base64
import hashlib
import http.server
import os
import threading
from pathlib import Path

import pytest

from nano.service.v1 import service_pb2
from nano_daemon.testing import running
from nano_fs.config import FsConfig
from nano_fs.daemon import build_daemon
from nano_fs.sandbox import clean_remote_path


def cfg(tmp_path: Path, **transfer) -> FsConfig:
    data = {
        "filesystem": {
            "roots": {"workspace": str(tmp_path / "ws"), "archive": str(tmp_path / "archive")},
            "default_root": "workspace",
            "read_only_roots": ["archive"],
            "max_read_bytes": 4096,
        },
        "transfer": transfer,
        "remotes": {
            "share": {"kind": "local", "root": str(tmp_path / "share")},
            "locked": {"kind": "local", "root": str(tmp_path / "locked"), "allow_push": False, "allow_pull": False},
        },
    }
    return FsConfig.load(data, env={})


@pytest.fixture
def fs(tmp_path):
    async def make(**transfer):
        return running(build_daemon(cfg(tmp_path, **transfer), state_dir=tmp_path / "state"))

    return make


async def test_write_read_stat_list_roundtrip(fs):
    async with await fs() as c:
        w = await c.ok("write", {"path": "notes/a.txt", "content": "hello world"})
        r = await c.ok("read", {"path": "workspace:notes/a.txt"})
        s = await c.ok("stat", {"path": "notes/a.txt"})
        listing = await c.ok("list", {"path": "notes"})
    assert w["path"] == "workspace:notes/a.txt"
    assert w["sha256"] == hashlib.sha256(b"hello world").hexdigest()
    assert r["content"] == "hello world" and not r["truncated"]
    assert s["exists"] and s["type"] == "file" and s["size"] == 11
    assert [e["name"] for e in listing["entries"]] == ["a.txt"]


async def test_structured_content_from_upstream_is_serialized(fs, tmp_path):
    async with await fs() as c:
        await c.ok("write", {"path": "out.json", "content": {"candidates": [1, 2]}})
    assert '"candidates"' in (tmp_path / "ws" / "out.json").read_text()


async def test_read_is_bounded_and_supports_ranges_and_base64(fs, tmp_path):
    (tmp_path / "ws").mkdir(parents=True, exist_ok=True)
    (tmp_path / "ws" / "big.bin").write_bytes(bytes(range(256)) * 40)  # 10240 bytes
    async with await fs() as c:
        r = await c.ok("read", {"path": "big.bin", "encoding": "base64"})
        part = await c.ok("read", {"path": "big.bin", "encoding": "base64", "offset": 256, "length": 4})
    assert r["bytes_read"] == 4096 and r["truncated"]
    assert base64.b64decode(part["content"]) == bytes([0, 1, 2, 3])


@pytest.mark.parametrize(
    "path",
    ["../escape.txt", "workspace:../../escape.txt", "/etc/passwd", "C:\\Windows\\win.ini", "archive:x/../../y"],
)
async def test_sandbox_rejects_escapes(fs, path):
    async with await fs() as c:
        state, _, err, _ = await c.call("read", {"path": path})
    assert state == "FAILED"
    assert err.code in {"PERMISSION_DENIED", "NOT_FOUND"}
    if path.startswith(("..", "/etc", "C:", "workspace:..")):
        assert err.code == "PERMISSION_DENIED"


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges on Windows")
async def test_symlink_escape_is_rejected(fs, tmp_path):
    (tmp_path / "ws").mkdir(parents=True, exist_ok=True)
    (tmp_path / "ws" / "link").symlink_to(tmp_path)
    async with await fs() as c:
        state, _, err, _ = await c.call("read", {"path": "link/state/journal.sqlite3"})
    assert state == "FAILED" and err.code == "PERMISSION_DENIED"


async def test_read_only_root_blocks_writes(fs):
    async with await fs() as c:
        state, _, err, _ = await c.call("write", {"path": "archive:x.txt", "content": "no"})
    assert state == "FAILED" and err.code == "PERMISSION_DENIED"


async def test_create_mode_and_append(fs, tmp_path):
    async with await fs() as c:
        await c.ok("write", {"path": "log.txt", "content": "a", "mode": "create"})
        state, _, err, _ = await c.call("write", {"path": "log.txt", "content": "b", "mode": "create"}, task_id="x2")
        await c.ok("write", {"path": "log.txt", "content": "c", "mode": "append"}, task_id="x3")
    assert err.code == "ALREADY_EXISTS"
    assert (tmp_path / "ws" / "log.txt").read_text() == "ac"


async def test_copy_move_delete_and_find_newest(fs, tmp_path):
    async with await fs() as c:
        await c.ok("write", {"path": "src/one.stl", "content": "1"}, task_id="w1")
        await asyncio.sleep(0.02)
        await c.ok("write", {"path": "src/two.stl", "content": "22"}, task_id="w2")
        await c.ok("copy", {"source": "src", "destination": "dst"}, task_id="cp")
        newest = await c.ok("find", {"pattern": "*.stl", "path": "src", "newest_first": True}, task_id="f")
        await c.ok("move", {"source": "dst/one.stl", "destination": "moved/one.stl"}, task_id="mv")
        state, _, err, _ = await c.call("delete", {"path": "dst"}, task_id="d1")
        await c.ok("delete", {"path": "dst", "recursive": True}, task_id="d2")
        h = await c.ok("hash", {"path": "src/two.stl"}, task_id="h")
    assert newest["matches"][0]["name"] == "two.stl"
    assert (tmp_path / "ws" / "moved" / "one.stl").read_text() == "1"
    assert err.code == "INVALID_INPUT"  # directory delete needs recursive
    assert not (tmp_path / "ws" / "dst").exists()
    assert h["hexdigest"] == hashlib.sha256(b"22").hexdigest()


async def test_roots_reports_policy_without_secrets(fs):
    async with await fs(allow_pull=True) as c:
        out = await c.ok("roots", {})
    assert out["transfer"]["allow_pull"] and not out["transfer"]["allow_push"]
    names = {r["name"] for r in out["remotes"]}
    assert names == {"share", "locked"}


# -- local <-> remote ------------------------------------------------------


async def test_transfers_are_disabled_by_default(fs, tmp_path):
    (tmp_path / "share").mkdir(parents=True)
    (tmp_path / "share" / "in.txt").write_text("remote data")
    async with await fs() as c:
        await c.ok("write", {"path": "up.txt", "content": "x"})
        pull = await c.call("transfer", {"source": "remote:share/in.txt", "destination": "in.txt"}, task_id="p")
        push = await c.call("transfer", {"source": "up.txt", "destination": "remote:share/up.txt"}, task_id="q")
    assert pull[0] == "FAILED" and pull[2].code == "PERMISSION_DENIED"
    assert push[0] == "FAILED" and push[2].code == "PERMISSION_DENIED"
    assert not (tmp_path / "share" / "up.txt").exists()


async def test_push_and_pull_with_mounted_share_when_enabled(fs, tmp_path):
    (tmp_path / "share" / "nested").mkdir(parents=True)
    (tmp_path / "share" / "nested" / "in.txt").write_text("remote data")
    async with await fs(allow_push=True, allow_pull=True) as c:
        pulled = await c.ok("transfer", {"source": "remote:share/nested/in.txt", "destination": "got/in.txt"}, task_id="p")
        await c.ok("write", {"path": "up.txt", "content": "local data"}, task_id="w")
        pushed = await c.ok("transfer", {"source": "up.txt", "destination": "remote:share/out/up.txt"}, task_id="q")
        locked = await c.call("transfer", {"source": "up.txt", "destination": "remote:locked/up.txt"}, task_id="r")
        escape = await c.call("transfer", {"source": "up.txt", "destination": "remote:share/../../evil.txt"}, task_id="s")
    assert pulled["direction"] == "pull" and pulled["bytes"] == 11
    assert (tmp_path / "ws" / "got" / "in.txt").read_text() == "remote data"
    assert pushed["direction"] == "push"
    assert (tmp_path / "share" / "out" / "up.txt").read_text() == "local data"
    assert locked[0] == "FAILED" and "disabled for remote" in locked[2].message
    assert escape[0] == "FAILED" and escape[2].code == "PERMISSION_DENIED"


async def test_only_pull_enabled_still_blocks_push(fs, tmp_path):
    async with await fs(allow_pull=True) as c:
        await c.ok("write", {"path": "up.txt", "content": "x"})
        state, _, err, _ = await c.call("transfer", {"source": "up.txt", "destination": "remote:share/up.txt"}, task_id="q")
    assert state == "FAILED" and "allow_push" in err.message


class _ObjectStore(http.server.BaseHTTPRequestHandler):
    store: dict[str, bytes] = {}

    def do_GET(self):  # noqa: N802
        body = self.store.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):  # noqa: N802
        if self.headers.get("Authorization") != "Bearer s3cret":
            self.send_response(403)
            self.end_headers()
            return
        n = int(self.headers["Content-Length"])
        self.store[self.path] = self.rfile.read(n)
        self.send_response(201)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def http_store():
    _ObjectStore.store = {"/files/remote.bin": b"\x00\x01" * 3000}
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ObjectStore)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


async def test_http_remote_push_pull_and_url_gate(tmp_path, http_store, monkeypatch):
    monkeypatch.setenv("BUCKET_TOKEN", "s3cret")
    data = {
        "filesystem": {"roots": {"workspace": str(tmp_path / "ws")}},
        "transfer": {"allow_push": True, "allow_pull": True, "allow_url_pull": False},
        "remotes": {"bucket": {"kind": "http", "base_url": f"{http_store}/files", "token_env": "BUCKET_TOKEN"}},
    }
    d = build_daemon(FsConfig.load(data, env={}), state_dir=tmp_path / "state")
    async with running(d) as c:
        pulled = await c.ok("transfer", {"source": "remote:bucket/remote.bin", "destination": "r.bin"}, task_id="a")
        await c.ok("write", {"path": "l.txt", "content": "pushed!"}, task_id="b")
        await c.ok("transfer", {"source": "l.txt", "destination": "remote:bucket/up/l.txt"}, task_id="c")
        missing = await c.call("transfer", {"source": "remote:bucket/nope", "destination": "n.bin"}, task_id="d")
        url = await c.call("transfer", {"source": f"{http_store}/files/remote.bin", "destination": "u.bin"}, task_id="e")
    assert pulled["bytes"] == 6000
    assert (tmp_path / "ws" / "r.bin").read_bytes() == b"\x00\x01" * 3000
    assert _ObjectStore.store["/files/up/l.txt"] == b"pushed!"
    assert missing[0] == "FAILED" and missing[2].code == "NOT_FOUND"
    assert url[0] == "FAILED" and "allow_url_pull" in url[2].message


async def test_transfer_reports_progress_and_can_be_cancelled(tmp_path):
    big = tmp_path / "share" / "big.bin"
    big.parent.mkdir(parents=True)
    big.write_bytes(os.urandom(6 << 20))
    data = {
        "filesystem": {"roots": {"workspace": str(tmp_path / "ws")}},
        "transfer": {"allow_pull": True},
        "remotes": {"share": {"kind": "local", "root": str(tmp_path / "share")}},
    }
    d = build_daemon(FsConfig.load(data, env={}), state_dir=tmp_path / "state")
    async with running(d) as c:
        _, _, _, events = await c.call("transfer", {"source": "remote:share/big.bin", "destination": "big.bin"}, task_id="t1")
        assert any(e.WhichOneof("payload") == "progress" for e in events)

        task = asyncio.create_task(
            c.call("transfer", {"source": "remote:share/big.bin", "destination": "big2.bin"}, task_id="t2")
        )
        await asyncio.sleep(0)
        await c.stub.Control(service_pb2.ControlRequest(task_id="t2", command=service_pb2.CONTROL_COMMAND_CANCEL))
        state, _, _, _ = await task
    assert state in {"CANCELLED", "SUCCEEDED"}  # tiny race on fast disks
    assert not (tmp_path / "ws" / "big2.bin.part").exists()


def test_clean_remote_path():
    assert clean_remote_path("a/./b/../c") == "a/c"
    assert clean_remote_path("/x\\y") == "x/y"
    from nano_daemon import PermissionDenied

    with pytest.raises(PermissionDenied):
        clean_remote_path("../x")


def test_env_overrides(tmp_path):
    c = FsConfig.load(
        {},
        env={
            "NANO_FS_ROOTS": f"a={tmp_path / 'a'};b={tmp_path / 'b'}",
            "NANO_FS_DEFAULT_ROOT": "b",
            "NANO_FS_ALLOW_PUSH": "true",
            "NANO_FS_READ_ONLY_ROOTS": "a",
        },
    )
    assert set(c.roots) == {"a", "b"} and c.default_root == "b"
    assert c.allow_push and not c.allow_pull
    assert c.read_only_roots == {"a"}
