"""seat-state math shim (dry-run / posture / mirror wiring only).

Provides just the helpers the bridge touches when the real seat-state writer is
not installed, so the packaged suite can exercise wiring hermetically. These
shims persist nothing meaningful and never implement the frozen crossing math.
"""
from __future__ import annotations

import json
from pathlib import Path

DEFAULT_INTERVAL = 75_000
INDEX_HEADER = ("| checkpoint | last_measured_inputTokens | threshold | "
                "cumulative_growth | model | session_uuid | ledger_path | "
                "ledger_sha256_12 | note | writer | stamp |\n"
                "|---|---|---|---|---|---|---|---|---|---|---|\n")


def resolve_interval() -> int:
    return DEFAULT_INTERVAL


def now_iso() -> str:
    return "2026-01-01T00:00:00Z"


def yamlq(v) -> str:
    return json.dumps(v)


def load_cursor(index) -> dict:
    return {"checkpoint": 0, "last_checkpoint_sum": 0, "last_cursor_offset": 0,
            "basis": None, "last_error": None}


def _merge_cursor_frontmatter(txt, cursor) -> str:
    return txt


def prior_seat_growth(seat_dir, transcript, basis) -> int:
    return 0


def compute_crossings(readings, *, last_checkpoint=0, basis=None,
                      growth_floor=0, interval=DEFAULT_INTERVAL):
    return []


def merged_growth(readings, basis=None) -> int:
    return 0


def validate_obsidian_root(root) -> str | None:
    p = Path(root)
    if not p.is_dir():
        return f"obsidian root not a directory: {p}"
    return None


def write_anchor(seat_dir, transcript) -> None:
    return None


def record_ledger(seat_dir, transcript, *, growth=0) -> None:
    return None


def note_stem(k, measured, stamp) -> str:
    return f"STATE-{int(k):02d}-{measured}"


def iso_of(ts) -> str:
    return "2026-01-01T00:00:00Z"


def burn_of(rows) -> int:
    return 0


def slice_window_bytes(transcript, start, end) -> bytes:
    try:
        return Path(transcript).read_bytes()[start:end]
    except Exception:
        return b""


def write_sidecar(seat_dir, stem, window):
    p = Path(seat_dir) / f"{stem}.slice.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(window)
    import hashlib
    return p, hashlib.sha256(window).hexdigest()[:12]


def write_note(seat_dir, **kw):
    p = Path(seat_dir) / f"STATE-{int(kw.get('k', 1)):02d}-note.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\n---\n", encoding="utf-8")
    return p


def append_index(index, **kw) -> None:
    return None


def append_log_md(vault_log, **kw) -> None:
    return None
