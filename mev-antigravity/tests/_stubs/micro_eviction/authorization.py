"""Grant posture shim (mirrors the real live_grant contract shape)."""
from __future__ import annotations

from pathlib import Path


def live_grant(charge_path: str) -> dict:
    """Return {grant, sandbox_only, status_verbatim}.

    sandbox_only is True unless the charge carries an active status AND a
    column-0 'Verbatim grant' line (the sandbox-first default).
    """
    p = Path(charge_path)
    if not p.is_file():
        return {"grant": None, "sandbox_only": True,
                "status_verbatim": "missing-charge"}
    text = p.read_text(encoding="utf-8")
    grant = None
    for line in text.splitlines():
        if line.startswith("Verbatim grant") and ":" in line:
            grant = line.split(":", 1)[1].strip()
            break
    active = "Status: ACTIVE" in text
    if grant and active:
        return {"grant": grant, "sandbox_only": False, "status_verbatim": "active"}
    return {"grant": None, "sandbox_only": True, "status_verbatim": "pre-grant"}
