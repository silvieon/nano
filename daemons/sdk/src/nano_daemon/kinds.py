"""File types that are not text, and how to recognise them.

A planner that cannot make a PDF is tempted to write its text into ``x.pdf``.
"""

from __future__ import annotations

_ZIP = (b"PK\x03\x04", b"PK\x05\x06")
_MAGIC: dict[str, tuple[bytes, ...]] = {
    "pdf": (b"%PDF-",), "png": (b"\x89PNG",), "jpg": (b"\xff\xd8",), "jpeg": (b"\xff\xd8",), "gif": (b"GIF8",),
    "webp": (b"RIFF",), "bmp": (b"BM",), "tif": (b"II", b"MM"), "tiff": (b"II", b"MM"),
    **dict.fromkeys(("docx", "xlsx", "pptx", "odt", "ods", "odp", "epub", "zip"), _ZIP),
    "gz": (b"\x1f\x8b",), "7z": (b"7z\xbc\xaf",), "wav": (b"RIFF",), "avi": (b"RIFF",), "ogg": (b"OggS",),
    "flac": (b"fLaC",), "mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"),
    "mkv": (b"\x1aE\xdf\xa3",), "webm": (b"\x1aE\xdf\xa3",),
}
HEAD = 16  # bytes needed to tell


def extension(path: str) -> str:
    return path.replace("\\", "/").rpartition("/")[2].rpartition(".")[2].lower() if "." in path else ""


def mismatch(path: str, head: bytes) -> str:
    """Why a file that starts with ``head`` is not what the name ``path`` promises; "" if it may be."""
    ext = extension(path)
    if not head:
        return f"{path} is empty"
    if ext in ("mp4", "m4a", "mov"):
        ok = head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide")
    else:
        ok = ext not in _MAGIC or head.startswith(_MAGIC[ext])
    return "" if ok else f"{path} is not a real .{ext} file"
