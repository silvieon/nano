"""Write the nano-api contract to docs/openapi.json.

The HTTP API's equivalent of the .proto files: a machine-readable schema for
generating typed clients (TypeScript, Python, Swift, ...). It is generated from
the code, checked in, and ``tests/test_api.py`` fails if it drifts.

    python tools/scripts/gen_openapi.py          # regenerate
    python tools/scripts/gen_openapi.py --check  # exit 1 if out of date
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "openapi.json"
sys.path[:0] = [str(ROOT / "proto" / "python"), str(ROOT / "orchestrator" / "src")]


def render() -> str:
    from nano_orchestrator.api import create_app

    spec = create_app("127.0.0.1:1", token="", cors_origins=[]).openapi()
    return json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main() -> int:
    text = render()
    if "--check" in sys.argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != text:
            print(f"{OUT.relative_to(ROOT)} is out of date; run python tools/scripts/gen_openapi.py")
            return 1
        print("openapi.json is up to date")
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
