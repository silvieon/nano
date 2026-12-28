"""shell.install: names, what it reports, and what it refuses. Nothing is downloaded."""

from __future__ import annotations

import json
import os
import shutil

import pytest

from nano_daemon import kinds
from nano_daemon.testing import running
from nano_shell import packages
from nano_shell.daemon import Settings, and_then, build_daemon
from nano_shell.space import IS_WIN, Space


def test_everyday_names_become_packages():
    assert packages.names(["LaTeX", "tectonic", "pandoc>=3", "libreoffice-writer"]) == ["tectonic", "pandoc>=3", "pandoc"]
    for bad in ("--channel=evil", "a b;c", "http://x/y.tar.bz2", "../x", "", "-p"):
        with pytest.raises(ValueError):
            packages.names([bad])


def test_reads_what_is_installed(tmp_path):
    space = Space(tmp_path / "s", tmp_path / "w", "", {})
    space.create()
    p = packages.Packages(space)
    meta = p.prefix / "conda-meta"
    meta.mkdir(parents=True)
    exe = "Library/bin/dot.exe" if IS_WIN else "bin/dot"
    (meta / "graphviz-1.json").write_text(json.dumps({"name": "graphviz", "version": "1", "files": [exe, "share/x"]}))
    (meta / "broken.json").write_text("{")
    assert p.installed() == {"graphviz": {"version": "1", "programs": ["dot"]}}
    assert any(str(p.prefix) in d for d in space.search_path())


def test_unknown_names_are_found_in_the_error():
    out = "├─ graphvizz =* * does not exist (perhaps a typo);\n└─ latexx =* * does not exist"
    assert packages.unknown(out) == ["graphvizz", "latexx"]


def test_and_then():
    assert "exit 1" in and_then("a && b") and "&&" not in and_then("a && b")
    for same in ("a; b", "if ($x) { a && b }", "a || b && c", 'echo "a && b'):
        assert and_then(same) == same
    assert and_then('echo "x && y" && b').startswith('echo "x && y"\n')


@pytest.mark.skipif(not IS_WIN and not shutil.which("bwrap"), reason="needs Windows or bubblewrap")
async def test_refusals_say_what_to_do_instead(tmp_path, monkeypatch):
    env = {**os.environ, "NANO_SPACE": str(tmp_path / "s"), "NANO_SHELL_WORKSPACE": str(tmp_path / "w")}
    async with running(build_daemon(Settings(env), state_dir=tmp_path / "d", heartbeat_interval=0)) as c:
        with pytest.raises(AssertionError, match="shell.install"):
            await c.ok("run", {"command": "conda install pandoc"})
        with pytest.raises(AssertionError, match="not a package name"):
            await c.ok("install", {"packages": ["--channel=evil"]})
        monkeypatch.setattr(packages, "MIN_FREE_GB", 10**9)
        with pytest.raises(AssertionError, match="disk space"):
            await c.ok("install", {"packages": ["pandoc"]})
        if IS_WIN:
            out = await c.ok("run", {"command": 'cd "$NANO_SPACE" && Write-Output (Get-Location).Path'})
            assert out["stdout"].strip().lower() == str(tmp_path / "s").lower()
            with pytest.raises(AssertionError):
                await c.ok("run", {"command": "Get-Item nope && Write-Output reached"})


def test_file_kinds():
    assert kinds.mismatch("a.pdf", b"%PDF-1.7") == "" and kinds.mismatch("a.txt", b"hello") == ""
    assert "not a real .pdf" in kinds.mismatch("a.pdf", b"Otters are")
    assert "empty" in kinds.mismatch("a.png", b"")
