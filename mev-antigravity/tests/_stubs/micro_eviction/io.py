"""Containment shim: register roots, safe_write, append_jsonl."""
from __future__ import annotations

import json
import os
from pathlib import Path

_ALLOWED: set[str] = set()


def allow(root: str) -> None:
    _ALLOWED.add(os.path.realpath(root))


def _ok(path: Path) -> bool:
    rp = os.path.realpath(str(path))
    return any(rp == a or rp.startswith(a + os.sep) for a in _ALLOWED)


def safe_write(path, text: str) -> None:
    p = Path(path)
    if not _ok(p):
        raise PermissionError(f"write outside allowed roots: {p}")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def append_jsonl(path, obj: dict) -> None:
    p = Path(path)
    if not _ok(p):
        raise PermissionError(f"append outside allowed roots: {p}")
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, sort_keys=True) + "\n")
