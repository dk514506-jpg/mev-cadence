#!/usr/bin/env python3
"""agy-mev-stop — the Antigravity `Stop` lifecycle-hook trigger (mechanism 1).

Contract (Antigravity hooks reference):
  * `Stop` fires at every execution-loop termination; the camelCase protojson
    payload arrives on stdin: `conversationId`, `transcriptPath`,
    `continuationActive`, `terminationReason`, `executionNum`, `lastUserInput`,
    `modelName`, `cwd`, `workspacePaths`, `hookEventName`, ...
  * Hooks run SYNCHRONOUSLY and block the agent loop, so this script is
    stdlib-only and FAST (target < 200 ms): parse stdin, write the
    fire-evidence `intent` line FIRST (a killed/SIGKILL'd hook still leaves
    disk proof), then spawn `agy_mev_bridge.py` DETACHED, then exit 0.
  * `continuationActive == true` -> write intent + bail WITHOUT spawning (the
    loop-prevention analog of Command Code's `stop_hook_active`; the worker
    flock + INDEX dedup are the second layer). Missing inputs/config -> bail
    without spawning.
  * CRITICAL contract difference vs. Command Code: Antigravity requires a JSON
    object on stdout with `decision` (`"continue"` blocks stop; any other value
    allows stop). This trigger emits `{"decision": "allow"}` and exits 0 on
    EVERY path (normal, continuationActive, malformed stdin, missing config,
    spawn failure, exception).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

WORKER = Path(__file__).resolve().parent / "agy_mev_bridge.py"
FALLBACK_FIRE_LOG_ENV = "AGY_MEV_FALLBACK_FIRE_LOG"
DECISION = {"decision": "allow"}


def _fallback_fire_log() -> Path:
    """Where fire evidence lands when no bridge config resolves.

    Defaults to `~/.gemini/logs/agy-mev-bridge-fire-intents.jsonl`, but honours
    `AGY_MEV_FALLBACK_FIRE_LOG` so tests (and a sandboxed install) can redirect
    the fallback off the real `$HOME` — otherwise a missing-config run writes into
    the caller's home on a writable filesystem. Resolved at call time so a
    `HOME` override takes effect."""
    override = os.getenv(FALLBACK_FIRE_LOG_ENV)
    if override:
        return Path(override)
    return Path.home() / ".gemini" / "logs" / "agy-mev-bridge-fire-intents.jsonl"


def _config_path() -> tuple:
    """(path, source) — env, then workspace scope, then user scope, then missing."""
    env = os.getenv("AGY_MEV_BRIDGE_CONFIG")
    if env:
        return Path(env), "env"
    ws = os.getenv("ANTIGRAVITY_WORKSPACE_DIR") or os.getenv("PWD")
    if ws:
        cand = Path(ws) / ".agents" / "agy-mev-bridge.json"
        if cand.is_file():
            return cand, "workspace"
    home = Path.home() / ".gemini" / "config" / "agy-mev-bridge.json"
    return (home, "user") if home.is_file() else (home, "missing")


def _seat_fire_log(cfg_path: Path) -> tuple:
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        return Path(cfg["seat_fire_log"]), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _append_fire(path: Path, line: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps(line, sort_keys=True) + "\n")
    except Exception:
        pass  # telemetry must never hold the turn


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    sid = str(payload.get("conversationId") or "")
    tj = payload.get("transcriptPath") or ""
    continuation = payload.get("continuationActive") is True

    cfg_path, cfg_src = _config_path()
    if cfg_src == "missing" or not cfg_path.is_file():
        fire_log, cfg_err = _fallback_fire_log(), "config-missing"
    else:
        fire_log, cfg_err = _seat_fire_log(cfg_path)
        if fire_log is None:
            fire_log, cfg_err = _fallback_fire_log(), f"config-unreadable:{cfg_err}"

    # FIRE EVIDENCE FIRST — before any spawn, so a killed hook still leaves proof.
    _append_fire(fire_log, {
        "ts": time.time(), "mechanism": "stop-hook", "phase": "intent",
        "session_id": sid, "transcript_path": tj,
        "continuation_active": continuation,
        "termination_reason": payload.get("terminationReason"),
        "execution_num": payload.get("executionNum"),
        "model": payload.get("modelName"),
        "config": str(cfg_path), "config_source": cfg_src,
        "config_error": cfg_err})

    if continuation:
        print(json.dumps(DECISION))  # allow stop, no duplicate pass
        return 0
    if not sid or not tj or not Path(tj).is_file():
        _append_fire(fire_log, {"ts": time.time(), "mechanism": "stop-hook",
                                "phase": "refused", "reason": "missing-session-or-transcript",
                                "session_id": sid, "transcript_path": tj})
        print(json.dumps(DECISION))
        return 0
    if cfg_src == "missing" or cfg_err:
        _append_fire(fire_log, {"ts": time.time(), "mechanism": "stop-hook",
                                "phase": "refused", "reason": "no-bridge-config",
                                "session_id": sid, "config": str(cfg_path),
                                "config_error": cfg_err})
        print(json.dumps(DECISION))
        return 0

    # DETACHED SPAWN — the worker is reparented and off the turn path.
    try:
        spawn_log = fire_log.parent / "agy-hook-spawn.log"
        with open(spawn_log, "ab") as lg:
            subprocess.Popen(
                [sys.executable, "-u", str(WORKER),
                 "--mechanism", "stop-hook",
                 "--session-id", sid, "--transcript", tj,
                 "--config", str(cfg_path)],
                stdin=subprocess.DEVNULL, stdout=lg, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True)
        _append_fire(fire_log, {"ts": time.time(), "mechanism": "stop-hook",
                                "phase": "spawned", "session_id": sid,
                                "worker": str(WORKER)})
    except Exception as exc:
        _append_fire(fire_log, {"ts": time.time(), "mechanism": "stop-hook",
                                "phase": "spawn-failed", "session_id": sid,
                                "reason": f"{type(exc).__name__}: {exc}"})
    print(json.dumps(DECISION))
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:
        # absolute last resort: contract demands JSON + exit 0 on EVERY path
        print(json.dumps(DECISION))
        rc = 0
    sys.exit(rc)
