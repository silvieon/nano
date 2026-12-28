"""Path resolution confined to configured roots.

Accepted path forms (all resolve inside a configured root):

* ``workspace:reports/out.md``  — explicit root name
* ``reports/out.md``            — relative to the default root
* ``/data/workspace/out.md``    — absolute, must lie inside some root
  (``C:\\...`` on Windows)

Resolution follows symlinks before the containment check, so a symlink
pointing outside a root is rejected rather than silently followed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from nano_daemon import InvalidInput, PermissionDenied

from .config import FsConfig

_WINDOWS_ABS = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass(frozen=True)
class ResolvedPath:
    root: str
    base: Path
    path: Path

    @property
    def display(self) -> str:
        """Portable ``root:relative/path`` form returned to callers."""
        rel = self.path.relative_to(self.base).as_posix()
        return f"{self.root}:{'' if rel == '.' else rel}"


class Sandbox:
    def __init__(self, config: FsConfig) -> None:
        self.config = config
        self.roots: dict[str, Path] = {}
        for name, p in config.roots.items():
            p.mkdir(parents=True, exist_ok=True)
            self.roots[name] = p.resolve()

    def _from_root(self, raw: str, root: str) -> str:
        """``~/x`` and ``<root>/x`` mean ``x``, unless there really is such a directory in the root."""
        parts = [p for p in raw.replace("\\", "/").split("/") if p]
        for name in ("~", root):
            if parts and parts[0] == name and not (self.roots[root] / name).exists():
                parts = parts[1:]
                raw = "/".join(parts) or "."
        return raw

    def resolve(self, raw: str, *, write: bool = False) -> ResolvedPath:
        if not isinstance(raw, str) or not raw.strip():
            raise InvalidInput("path must be a non-empty string")
        raw = raw.strip()

        if _WINDOWS_ABS.match(raw) or raw.startswith(("/", "\\\\")):
            candidate = Path(raw)
            root = None
        elif ":" in raw and raw.split(":", 1)[0] in self.roots:
            root, rel = raw.split(":", 1)
            candidate = self.roots[root] / rel.lstrip("/\\")
        else:
            root = self.config.default_root
            candidate = self.roots[root] / self._from_root(raw, root)

        resolved = candidate.resolve()
        matched = None
        for name, base in self.roots.items():
            if (root is None or name == root) and (resolved == base or resolved.is_relative_to(base)):
                matched = name
                break
        if matched is None:
            raise PermissionDenied(
                f"path {raw!r} is outside the configured roots {sorted(self.roots)}; "
                "use a path relative to the workspace, such as 'report.txt'"
            )
        if write and matched in self.config.read_only_roots:
            raise PermissionDenied(f"root {matched!r} is read-only")
        return ResolvedPath(matched, self.roots[matched], resolved)


def clean_remote_path(path: str) -> str:
    """Normalise a remote path and forbid escaping the remote's root."""
    p = PurePosixPath("/" + path.replace("\\", "/").lstrip("/"))
    parts: list[str] = []
    for part in p.parts[1:]:
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                raise PermissionDenied(f"remote path {path!r} escapes the remote root")
            parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)
