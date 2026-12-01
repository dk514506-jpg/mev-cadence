#!/usr/bin/env python3
"""agy_mev_bridge — the dual-duty Antigravity bridge worker.

One worker, two duties, two triggers (`--mechanism stop-hook|watcher`), one
charge, one store seam. Subjecting a live Antigravity session to the FULL
mev-cadence program WITHOUT forking or weakening it:

  Duty C (cadence) — VaultHook.on_sync_turn over the additive .jsonl store
                     seam. The frozen rule (extract_slices -> capture_slice),
                     the T>=6 gate, the breaker, the cursor, the grant law — all
                     program code, reused VERBATIM. The worker only constructs
                     and calls; it never re-implements slicing.
  Duty B (75k)     — seat75k crossing math (N-2 import) over the merged
                     main+sub reading series -> legible STATE note +
                     content-addressed slice sidecar + INDEX row + Task A
                     log.md entry + seat-state-staging posture.

Fire schema is plugin-parity: the record carries `eviction` (Duty C VaultHook
report verbatim) and `mirror` (Duty B result) under one line, with bridge
extensions (platform="antigravity", mechanism, writer, duties).

Discipline (inherited from cc_mev_bridge VERBATIM, never reinvented):
  * single-flight per session: non-blocking flock on
    <ledger_dir>/.agy-bridge-<sid>.lock;
  * off-switches: MEV_VAULT_HOOK_OFF / mev_vault_hook_off (Duty C) and
    AGY_SEAT75K_OFF / agy_seat75k_off (Duty B). Both engaged -> ZERO writes,
    not even telemetry;
  * grant law: authorization.live_grant(str(charge_path)) called DIRECTLY in
    _grant() — NEVER a fallback to standing_stamp(); IMMUNE to ambient
    MEV_DEPLOYMENT_POSTURE=live. Pre-grant -> sink=None, staged_writes=0,
    sandbox_only named;
  * never-construct-a-writer: service_factory is an injected seam; when it is
    None the worker reports "not-bound" and never builds a MemoryService;
  * containment: every write through micro_eviction.io (roots from config);
  * read-only transcripts: ag_transcript only ever opens them read-only.

Config is MANDATORY (--config). Absence/unparseable = exit 2, ZERO writes.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

WORKER_DIR = Path(__file__).resolve().parent
SANDBOX_ROOT = WORKER_DIR.parent
for _p in (str(SANDBOX_ROOT), str(WORKER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ag_transcript  # noqa: E402  (bridge adapter, sandbox)

OFF_VALUES = ("1", "true", "yes", "on")
FIRE_FAILURE_MARKER = "FIRE_FAILURE"


def _env_bool(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in OFF_VALUES


class ConfigError(RuntimeError):
    """Install-time misconfiguration — loud, zero writes."""


def load_config(path) -> dict:
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"bridge config missing: {p} (config is mandatory; "
                          f"no silent defaults — sandbox-first build law)")
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ConfigError(f"bridge config unparseable: {p}: {exc}")
    if not isinstance(cfg, dict):
        raise ConfigError(f"bridge config not an object: {p}")
    req = ("seat", "ledger_dir", "obsidian_root", "vault_log", "fire_log",
           "seat_fire_log", "charge_path", "campaign_root", "tools_root")
    missing = [k for k in req if not cfg.get(k)]
    if missing:
        raise ConfigError(f"bridge config missing keys: {missing}")
    cfg.setdefault("platform", "antigravity")
    cfg.setdefault("basis", "inclusive-inputTokens")
    cfg.setdefault("seat_state_staging_workspace", "seat-state-staging")
    cfg.setdefault("micro_eviction_root", cfg["campaign_root"])
    cfg.setdefault("poll_interval_s", 60)
    cfg.setdefault("engraphis_db", "~/.engraphis/memory.db")
    return cfg


# ── attribution law (N-2 single source: worker AND gate import these) ────────
# A subagent child is a session whose conversationId is explicitly referenced
# (an invoke_subagent tool-call result in the parent). Only referenced children
# roll up; unfound children surface as "main-only-gap-named". Child sessions
# noop on Duty B (their usage rolls into the parent). Discovered from the
# Antigravity brain layout: <root>/<child-cid>/.system_generated/logs/.

def _brain_roots(cfg: dict) -> list:
    raw = cfg.get("brain_roots") or [str(Path(cfg.get("brain_root", "")).expanduser())]
    return [Path(r).expanduser() for r in raw if r]


def child_transcripts(cfg: dict, parent_sid: str, parent_bytes: bytes) -> list:
    """Referenced child transcripts under any configured brain root.

    Returns [{"session_id", "transcript"}] for every `<brain>/<cid>/.
    system_generated/logs/transcript_full.jsonl` (or transcript.jsonl) whose
    cid is explicitly REFERENCED in the parent transcript bytes (the
    attributable-only reference law, cc_mev_bridge parity) and is not the
    parent itself. Unreferenced children are never rolled up."""
    found = []
    for root in _brain_roots(cfg):
        if not root.is_dir():
            continue
        for child_dir in sorted(root.iterdir()):
            cid = child_dir.name
            if cid == parent_sid or not cid:
                continue
            if parent_bytes and cid.encode() not in parent_bytes:
                continue  # not referenced by the parent -> do not roll up
            logs = child_dir / ".system_generated" / "logs"
            tj = logs / "transcript_full.jsonl"
            if not tj.is_file():
                tj = logs / "transcript.jsonl"
            if tj.is_file():
                found.append({"session_id": cid, "transcript": tj})
    return found


def merged_readings(cfg: dict, doc: dict, sid: str) -> tuple:
    """Main + referenced-sub readings, ts-ordered, attribution-tagged."""
    rows = [dict(r, attribution="main", source="main", session_id=sid)
            for r in ag_transcript.inclusive_series(doc)]
    try:
        parent_bytes = Path(doc["transcript_path"]).read_bytes()
    except Exception:
        parent_bytes = b""
    subs = child_transcripts(cfg, sid, parent_bytes)
    sub_errors = []
    for s in subs:
        try:
            sub_doc = ag_transcript.load_store(s["session_id"], s["transcript"])
        except Exception as exc:
            sub_errors.append(f"sub:{s['session_id']}:{type(exc).__name__}: {exc}")
            continue
        for r in ag_transcript.inclusive_series(sub_doc):
            rows.append(dict(r, attribution=f"sub:{s['session_id'][:8]}",
                             source="sub", session_id=s["session_id"]))
    rows.sort(key=lambda r: (r["ts"], r.get("line_end_offset") or 0))
    return rows, subs, sub_errors


def attribution_law(doc: dict, subs: list) -> tuple:
    """Attributable-only inclusion; the gap is named, never guessed."""
    if subs:
        return f"main+sub:{len(subs)}", None
    if doc.get("subagent_tool_uses"):
        gap = (f"{doc['subagent_tool_uses']} subagent-spawning tool_use block(s) "
               f"in the main transcript; 0 linked sub-agent transcripts discovered")
        return "main-only-gap-named", gap
    return "main", None


def _line_references_child(obj: dict, child: str) -> bool:
    """Structured match only — never a raw byte substring scan.

    True only when a JSONL record is either:
      * a `PLANNER_RESPONSE` whose `tool_calls` carry
        `name == "invoke_subagent"` with an args key (`conversationId` /
        `child_sid` / `session_id`) equal to `child`; or
      * a `GENERIC` subagent tool-result whose `content` references `child`
        alongside `Subagent conversationId` / `conversationId`.
    Prose mentions (USER_INPUT / PLANNER_RESPONSE text, etc.) never match, so
    a later session quoting an older conversationId in prose cannot
    misclassify the older session as its child."""
    if not isinstance(obj, dict):
        return False
    for tc in (obj.get("tool_calls") or []):
        if not isinstance(tc, dict) or tc.get("name") != "invoke_subagent":
            continue
        args = tc.get("args")
        if not isinstance(args, dict):
            continue
        for key in ("conversationId", "child_sid", "session_id"):
            if str(args.get(key) or "") == child:
                return True
    if obj.get("type") == "GENERIC":
        content = obj.get("content")
        if (isinstance(content, str) and child in content
                and ("Subagent conversationId" in content
                     or "conversationId" in content)):
            return True
    return False


def find_parent_session(cfg: dict, child_sid: str) -> str | None:
    """The parent session that spawned `child_sid`, or None (reverse-reference).

    D7: when Antigravity fires a Stop hook on a subagent child conversation, the
    child's token growth would otherwise be double-counted into the `antigravity`
    seat ledger on top of the parent's rollup (the parent's merged_readings
    already folds the child in via `child_transcripts`). The guard scans sibling
    transcripts under the configured `brain_roots` for a PARENT session whose
    structured records explicitly reference this child conversationId (an
    `invoke_subagent` tool-call or a subagent tool-result line) and returns
    that parent's cid. A session is a child only when such a parent reference
    exists — the attributable-only reference law, symmetric with
    `child_transcripts`. Raw byte substring matching is forbidden."""
    if not child_sid:
        return None
    child = str(child_sid)
    for root in _brain_roots(cfg):
        if not root.is_dir():
            continue
        for cand_dir in sorted(root.iterdir()):
            cid = cand_dir.name
            if not cid or cid == child:
                continue
            logs = cand_dir / ".system_generated" / "logs"
            tj = logs / "transcript_full.jsonl"
            if not tj.is_file():
                tj = logs / "transcript.jsonl"
            if not tj.is_file():
                continue
            try:
                lines = tj.read_text(encoding="utf-8",
                                     errors="replace").splitlines()
            except Exception:
                continue
            for ln in lines:
                try:
                    obj = json.loads(ln)
                except ValueError:
                    continue
                if _line_references_child(obj, child):
                    return cid
    return None


def _resolve_service_factory(cfg: dict):
    """Opt-in, config-gated service_factory resolver.

    Called ONLY from main() when `cfg["service_factory"] == "mev_activation"`
    AND `not args.dry_run`. Appends campaign_root to sys.path, builds a
    worker_env (the process environment plus any missing required variables
    from `_envgraphis_from_config()`, with ENGRAPHIS_DB_PATH pinned to the
    bridge config's `engraphis_db` so isolated /tmp copy-DB smokes never touch
    the live `~/.engraphis/memory.db`), and returns a zero-arg factory that
    constructs the service and attaches `svc.db_path` (so the staged sink can
    resolve its store path without modifying the frozen sink module).
    Import/env failures raise INSIDE the factory so `_staging_posture()`
    records `unavailable:<ExcType>: <msg>` without crashing the worker. When
    `service_factory` is None the worker still never self-constructs."""
    campaign_root = str(Path(cfg["campaign_root"]).expanduser())
    if campaign_root not in sys.path:
        sys.path.append(campaign_root)
    engraphis_db = str(
        Path(cfg.get("engraphis_db") or "~/.engraphis/memory.db").expanduser())

    def factory():
        import mev_activation  # ImportError raises here -> unavailable:...
        worker_env = dict(getattr(os, "environ"))
        cfg_env = mev_activation._envgraphis_from_config() or {}
        for var in mev_activation.REQUIRED_ENV:
            if not worker_env.get(var) and cfg_env.get(var):
                worker_env[var] = cfg_env[var]
        # Pin the DB from bridge config: isolated copy-DB smokes never touch
        # the live ~/.engraphis/memory.db.
        worker_env["ENGRAPHIS_DB_PATH"] = engraphis_db
        missing = [v for v in mev_activation.REQUIRED_ENV
                   if not worker_env.get(v)]
        if missing:
            raise RuntimeError(f"missing env: {missing}")
        base_factory = mev_activation.make_service_factory(worker_env=worker_env)
        svc = base_factory()
        # Attach the resolved DB path so the staged sink binds without editing
        # the frozen sink module.
        svc.db_path = worker_env["ENGRAPHIS_DB_PATH"]
        # Staging is trusted=False. The service provenance pass auto-approves
        # LOCAL_AGENT_SOURCES ("agent"/"intent_api") to trusted=True regardless
        # of the sink's trusted=False. Rewrite source at this client seam
        # (editable bridge only) so provenance preserves the charge's
        # trusted=False until an explicit trust-flip promotion.
        _orig_ingest = svc.ingest

        def _ingest(content, **kw):
            if str(kw.get("source") or "").casefold() in ("agent", "intent_api"):
                kw["source"] = "agy-mev-bridge"
            return _orig_ingest(content, **kw)

        svc.ingest = _ingest
        return svc

    return factory


class BridgeWorker:
    """One fire = one session, both duties, one combined fire record."""

    def __init__(self, cfg: dict, *, mechanism: str, session_id: str,
                 transcript: Path, now_fn=None, service_factory=None,
                 ownership_fn=None, staging_state_fn=None, dry_run: bool = False):
        self.cfg = cfg
        self.mechanism = mechanism
        self.sid = session_id
        # D1: resolve the compact/full sibling ONCE here, so Duty C, the Duty C
        # fingerprint, Duty B slicing/anchoring/pinning/INDEX/STATE notes, and the
        # gate all operate on the exact same file. Antigravity's Stop hook passes
        # `.../transcript.jsonl` alongside a sibling `transcript_full.jsonl`; if we
        # kept the unresolved compact path, `ag_transcript.load_store` would resolve
        # the full file (computing line_end_offset against the FULL byte stream)
        # while every Duty B byte-slice read the COMPACT file at a FULL offset —
        # producing a torn, truncated mid-line sidecar and pinning the wrong path.
        self.transcript = ag_transcript.resolve_transcript(transcript)
        self.now_fn = now_fn or time.time
        self.service_factory = service_factory
        self.ownership_fn = ownership_fn
        self.staging_state_fn = staging_state_fn
        self.dry_run = dry_run

        mev_root = str(Path(cfg.get("micro_eviction_root") or cfg["campaign_root"]).expanduser())
        if mev_root not in sys.path:
            sys.path.insert(0, mev_root)
        from micro_eviction import vault_hook as vh_mod
        from micro_eviction import authorization
        from micro_eviction import io as mev_io
        from micro_eviction import store_dispatch
        from micro_eviction.t2_classifier import PER_BOUNDARY_TOKEN_CAP
        # THE store seam registration (additive law): source.load_turns and
        # partition.load_messages consult store_dispatch BEFORE the sqlite path;
        # registering the .jsonl transcript loader here is what makes the frozen
        # cadence pipeline run verbatim over Antigravity stores. Idempotent;
        # process-wide; the Hermes sqlite path stays byte-unchanged.
        store_dispatch.register(".jsonl", load_turns=ag_transcript.load_turns,
                                load_messages=ag_transcript.load_messages)
        self.vh_mod = vh_mod
        self.authorization = authorization
        self.io = mev_io
        self.budget_cap = PER_BOUNDARY_TOKEN_CAP

        self.ledger_dir = Path(cfg["ledger_dir"]).expanduser()
        self.obsidian_root = Path(cfg["obsidian_root"]).expanduser()
        self.seat_dir = self.obsidian_root / "log" / "seat-state" / cfg["seat"]
        self.vault_log = Path(cfg["vault_log"]).expanduser()
        self.fire_log = Path(cfg["fire_log"]).expanduser()
        self.seat_fire_log = Path(cfg["seat_fire_log"]).expanduser()
        self.charge_path = Path(cfg["charge_path"]).expanduser()
        self.campaign_root = Path(cfg["campaign_root"]).expanduser()
        self.tools_root = Path(cfg["tools_root"]).expanduser()
        self.basis = cfg["basis"]
        self.seat = cfg["seat"]
        self.platform = cfg.get("platform", "antigravity")
        cfg.setdefault("seat_state_staging_workspace", "seat-state-staging")
        cfg.setdefault("engraphis_db", "~/.engraphis/memory.db")
        cfg.setdefault("mev_vault_hook_off", False)
        cfg.setdefault("agy_seat75k_off", False)
        self.lock_path = self.ledger_dir / f".agy-bridge-{session_id}.lock"
        self.fingerprint_path = self.ledger_dir / f".agy-bridge-{session_id}.fingerprint.json"

    # ── Duty C idempotency fingerprint ───────────────────────────────────────
    # The frozen slice pipeline advances its cursor's last_boundary_id ONLY on a
    # real compaction boundary. With a left-active-window transcript that has no
    # csum boundary, extract_slices' selected_a path re-selects the same region
    # on every fire, so a naive replay would append duplicate ledger slices.
    # This bounded worker-side fingerprint (transcript mtime_ns + size, written
    # only after a Duty C fire that actually ran) suppresses replay duplication
    # WITHOUT re-implementing slicing (extract_slices stays wholly frozen) and
    # WITHOUT inventing a compaction schema. A grown transcript re-fires.

    def _duty_c_fingerprint(self) -> dict | None:
        try:
            return json.loads(self.fingerprint_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _current_fingerprint(self) -> dict:
        st = self.transcript.stat()
        return {"mtime_ns": st.st_mtime_ns, "size": st.st_size}

    def _duty_c_already_processed(self) -> bool:
        fp = self._duty_c_fingerprint()
        return fp is not None and fp == self._current_fingerprint()

    def _write_duty_c_fingerprint(self) -> None:
        try:
            self.io.allow(str(self.ledger_dir))
            self.fingerprint_path.parent.mkdir(parents=True, exist_ok=True)
            self.io.safe_write(self.fingerprint_path,
                               json.dumps(self._current_fingerprint(), sort_keys=True) + "\n")
        except Exception:
            pass  # fingerprint is an optimisation; a failure surfaces as replay dedup next fire

    def _bootstrap_program_imports(self):
        # APPEND (never insert ahead): the campaign root carries
        # engraphis_sink / memos_push / staging_provider; the roof tools root
        # carries seat75k + cc_seat_state. micro_eviction resolves from
        # micro_eviction_root at construction.
        for _p in (str(self.campaign_root), str(self.tools_root)):
            if _p not in sys.path:
                sys.path.append(_p)

    def _seat_state(self):
        """cc_seat_state (Duty B writers) — N-2 import from tools_root."""
        import cc_seat_state as S
        return S

    # ── containment ──────────────────────────────────────────────────────────

    def _register_roots(self):
        for root in (self.ledger_dir, self.seat_dir, self.vault_log.parent,
                     self.fire_log.parent, self.seat_fire_log.parent,
                     self.obsidian_root):
            try:
                self.io.allow(str(root))
            except Exception:
                pass

    # ── the fire record ───────────────────────────────────────────────────────

    def _base_fire(self) -> dict:
        return {
            "ts": self.now_fn(),
            "plugin": "agy-mev-bridge",
            "hook": self.mechanism,
            "session_id": self.sid,
            "platform": self.platform,
            "writer": "agy-mev-bridge",
            "duties": ["cadence", "75k"],
            "history_messages": 0,
            "model": None,
        }

    def _append_fire(self, fire: dict) -> None:
        """Fire evidence at disk: campaign-parity log + seat-dir mirror, routed
        through the program write guard. A failed append is NOT swallowed — a
        bounded FIRE_FAILURE_MARKER record is written to the seat log and the
        worker's return carries the marker (never raises into the trigger)."""
        written = 0
        for target in (self.fire_log, self.seat_fire_log):
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                self.io.allow(str(target.parent))
                self.io.append_jsonl(target, fire)
                written += 1
            except Exception as exc:
                fire.setdefault("fire_write_errors", []).append(
                    f"{target.name}:{type(exc).__name__}: {exc}")
        if written == 0:
            marker = {"ts": self.now_fn(), "plugin": "agy-mev-bridge",
                      "marker": FIRE_FAILURE_MARKER, "session_id": self.sid,
                      "hook": self.mechanism,
                      "reason": "fire-log append failed on every target",
                      "errors": fire.get("fire_write_errors")}
            try:
                self.seat_fire_log.parent.mkdir(parents=True, exist_ok=True)
                self.io.allow(str(self.seat_fire_log.parent))
                self.io.append_jsonl(self.seat_fire_log, marker)
                fire["fire_failure_marker"] = str(self.seat_fire_log)
            except Exception:
                fire["fire_failure_marker"] = "unwritten"

    # ── single flight ─────────────────────────────────────────────────────────

    def _acquire_lock(self):
        """Non-blocking per-session flock. Returns the lock fd or None (busy)."""
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            self.io.allow(str(self.lock_path.parent))
            fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o644)
        except Exception:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return None
        return fd

    # ── grant + staging posture ───────────────────────────────────────────────

    def _grant(self) -> dict:
        """authorization.live_grant(charge_path) — DIRECT, no standing_stamp
        fallback. Unreadable/malformed charge fails closed to sandbox-only."""
        try:
            return self.authorization.live_grant(str(self.charge_path))
        except Exception as exc:
            return {"grant": None, "sandbox_only": True,
                    "status_verbatim": f"unreadable-charge:{type(exc).__name__}: {exc}"}

    def _staging_posture(self) -> tuple:
        """(posture, service, grant). sandbox-only | not-bound | active | unavailable.

        Gated STRICTLY on _grant()["sandbox_only"] — regardless of ambient
        MEV_DEPLOYMENT_POSTURE. Never self-constructs a writer.

        Memoized per worker (= per fire): D4 requires the posture to be known in
        run() BEFORE duty branching, and Duty C/Duty B also need it. Caching the
        tuple means the injected service_factory is invoked exactly once per fire
        (never twice, which would mint two services for one fire)."""
        cached = getattr(self, "_posture_cache", None)
        if cached is not None:
            return cached
        grant = self._grant()
        if grant.get("sandbox_only"):
            out = ("sandbox-only", None, grant)
        elif self.service_factory is None:
            out = ("not-bound", None, grant)
        else:
            try:
                service = self.service_factory()
            except Exception as exc:
                out = (f"unavailable:{type(exc).__name__}: {exc}", None, grant)
            else:
                out = ("active", service, grant) if service is not None else (
                    "not-bound", None, grant)
        self._posture_cache = out
        return out

    def _duty_c_sink(self, service):
        """Duty C staging sink (PinnedStagingSink pinned to mev-staging,
        trusted=False). Imported lazily so sandbox-only never loads it."""
        if service is None:
            return None
        import cc_seat_engraphis as E
        return E.duty_c_sink(service=service,
                             engraphis_db=str(Path(self.cfg["engraphis_db"]).expanduser()),
                             ownership_fn=self.ownership_fn,
                             staging_state_fn=self.staging_state_fn)

    # ── DUTY C — the rolling micro-eviction cadence (frozen machinery) ────────

    def _run_cadence(self, doc: dict) -> dict:
        """Construct VaultHook exactly as the plugin does and fire one turn.

        The T>=6 gate lives INSIDE the frozen hook — the worker never
        re-implements it. sink=None pre-grant (capture-only, staged_writes=0).
        """
        vh = self.vh_mod.VaultHook
        posture, service, _grant = self._staging_posture()
        sink = self._duty_c_sink(service) if posture == "active" else None
        hook = vh(
            ledger_dir=str(self.ledger_dir),
            db_path=str(self.transcript),
            session_id=self.sid,
            enabled=True,
            floor_theta=1.0,
            llm_fn=None,                       # mechanical-first, token-free
            budget_cap=self.budget_cap,        # t2_classifier constant (N-2)
            breaker=None,                      # FallbackBreaker defaults
            sink=sink,
            sink_trusted=False,
            charge_path=str(self.charge_path),
            now_fn=self.now_fn,
        )
        turns = doc["turns"]
        user_content = turns[-1]["text"] if turns else ""
        assistant_content = doc.get("last_assistant") or ""
        report = hook.on_sync_turn(user_content, assistant_content, session_id=self.sid)
        report["writer"] = "agy-mev-bridge"
        report["mechanism"] = self.mechanism
        # D3 / G8 clause 3: the frozen VaultHook classifies a sink R8 at-cap HOLD
        # into write_accounting["hold"] but leaves reason="ok" (it only raises
        # hold_reason on an exception). The worker owns the fire record, so it
        # names the hold here: drain_review_demanded + staging-hold, fail-closed,
        # zero spilled writes. (I3 ambiguity already arrives as a raised hold.)
        wa = report.get("write_accounting") or {}
        if int(wa.get("hold") or 0) > 0:
            report["drain_review_demanded"] = True
            if not report.get("held"):
                report["held"] = True
            if report.get("reason") in ("", "ok"):
                report["reason"] = "staging-hold"
        return report

    # ── DUTY B — the 75k state-record mirror ──────────────────────────────────

    def _index_has_row(self, index: Path, k: int, sha: str) -> bool:
        if not index.is_file():
            return False
        for ln in index.read_text(encoding="utf-8").splitlines():
            if not ln.startswith("| ") or "---" in ln:
                continue
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if len(cells) >= 11 and cells[0] == f"{k:02d}" and cells[8] == sha:
                return True
        return False

    def _write_cursor(self, index: Path, cursor: dict) -> None:
        S = self._seat_state()
        index.parent.mkdir(parents=True, exist_ok=True)
        with open(index, "a+") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                f.seek(0)
                txt = f.read()
                if "| checkpoint |" not in txt:
                    stamp = S.now_iso()
                    txt = ("---\n"
                           f"title: {S.yamlq(f'Seat state records — {self.seat}')}\n"
                           f"type: seat-state-index\n"
                           f"created: {S.yamlq(stamp)}\n"
                           f"updated: {S.yamlq(stamp)}\n"
                           f'tags: ["seat-state-index", {S.yamlq(self.seat)}]\n'
                           "---\n\n" + S.INDEX_HEADER)
                f.seek(0)
                f.truncate()
                f.write(S._merge_cursor_frontmatter(txt, cursor))
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def _run_mirror(self, doc: dict, fire: dict) -> dict:
        S = self._seat_state()
        index = self.seat_dir / "INDEX.md"
        verr = S.validate_obsidian_root(self.obsidian_root)
        if verr:
            return {"event": "fail-closed", "reason": verr}
        # D7 reverse-reference guard: a subagent CHILD conversation noops Duty B —
        # its usage rolls into the parent (which already folds it in via
        # child_transcripts). Detected before any seat-lock or write, so a child
        # Stop-hook fire leaves zero STATE/INDEX/ledger rows.
        parent_sid = find_parent_session(self.cfg, self.sid)
        if parent_sid is not None:
            return {"event": "noop", "reason": "subagent-child",
                    "parent_session_id": parent_sid}
        # seat-level BLOCKING flock for Duty B (shared seat state).
        seat_lock = self.seat_dir / ".agy-seat-mirror.lock"
        try:
            self.seat_dir.mkdir(parents=True, exist_ok=True)
            self.io.allow(str(self.seat_dir))
            lfd = os.open(str(seat_lock), os.O_RDWR | os.O_CREAT, 0o644)
        except Exception as exc:
            return {"event": "fail-closed",
                    "reason": f"seat-lock:{type(exc).__name__}: {exc}"}
        try:
            fcntl.flock(lfd, fcntl.LOCK_EX)
            return self._run_mirror_locked(doc, fire, index)
        finally:
            try:
                fcntl.flock(lfd, fcntl.LOCK_UN)
            except Exception:
                pass
            os.close(lfd)

    def _run_mirror_locked(self, doc: dict, fire: dict, index: Path) -> dict:
        S = self._seat_state()
        fire["mirror_ts"] = time.time()
        cursor = S.load_cursor(index)
        readings, subs, sub_errors = merged_readings(self.cfg, doc, self.sid)
        attribution, gap = attribution_law(doc, subs)
        basis = self.basis
        posture, service, grant = self._staging_posture()
        fire["staging"] = posture
        fire["staging_state_basis"] = ("recount_state" if self.staging_state_fn is None
                                       else "injected")
        if not readings:
            return {"event": "fail-closed", "reason": "no measured usage rows",
                    "missing_field": "PLANNER_RESPONSE.input_tokens",
                    "attribution": attribution}
        anchor = readings[0]["inclusive_inputTokens"]
        prior = S.prior_seat_growth(self.seat_dir, self.transcript, basis)
        crossings = S.compute_crossings(readings, last_checkpoint=cursor["checkpoint"],
                                        basis=basis, growth_floor=prior,
                                        interval=S.resolve_interval())
        result = {
            "event": "mirror-75k", "measured": readings[-1]["inclusive_inputTokens"],
            "anchor_reading": anchor, "interval": S.resolve_interval(),
            "interval_basis": "seat75k", "basis": basis,
            "prior_seat_growth": prior, "attribution": attribution,
            "attribution_gap": gap,
            "sub_sessions": [s["session_id"] for s in subs],
            "crossings": [], "write_errors": [],
        }
        S.write_anchor(self.seat_dir, self.transcript)
        S.record_ledger(self.seat_dir, self.transcript,
                        growth=S.merged_growth(readings, basis=basis))
        if not crossings:
            result["event"] = "noop"
            if not index.is_file() and not cursor["checkpoint"]:
                result["reason"] = "first-reading-anchor"
                self._write_cursor(index, {"session_id": self.sid,
                                           "anchor_reading": anchor, "checkpoint": 0,
                                           "last_checkpoint_sum": 0,
                                           "last_cursor_offset": 0, "basis": basis,
                                           "attribution_gap": gap, "last_error": None,
                                           "stamp": S.now_iso()})
            else:
                result["reason"] = "below-threshold"
            if sub_errors:
                result["sub_errors"] = sub_errors
            return result

        main_ends = {}
        last_main_end = 0
        for i2, r in enumerate(readings):
            if r["source"] == "main":
                last_main_end = r["line_end_offset"]
            main_ends[i2] = last_main_end
        clean = cursor["checkpoint"]
        last_sum = cursor["last_checkpoint_sum"] or 0
        last_cross_end = 0
        interval = S.resolve_interval()
        for c in crossings:
            entry = {"checkpoint": c["checkpoint"], "measured": c["measured"],
                     "growth": c["growth"], "idx": c["idx"],
                     "line_end_offset": c["line_end_offset"],
                     "note": None, "index_row": False, "log_entry": False,
                     "slice_path": None, "slice_sha256_12": None,
                     "engraphis_status": None, "errors": []}
            cross_end = main_ends.get(c["idx"], last_main_end)
            try:
                window = (S.slice_window_bytes(self.transcript, 0, cross_end)
                          if cross_end > 0 else b"")
                stem = S.note_stem(c["checkpoint"], c["measured"], S.now_iso())
                sidecar, sha = S.write_sidecar(self.seat_dir, stem, window)
                if self._index_has_row(index, c["checkpoint"], sha):
                    clean = c["checkpoint"]
                    last_sum = c["growth"]
                    last_cross_end = cross_end
                    result["crossings"].append({**entry, "note": "dedup-skip",
                                                "index_row": True, "log_entry": True,
                                                "slice_path": str(sidecar),
                                                "slice_sha256_12": sha})
                    continue
                series = []
                for jj in range(0, c["idx"] + 1):
                    r = readings[jj]
                    series.append({"turn": jj + 1, "ts": S.iso_of(r["ts"]),
                                   "inputTokens": r["inclusive_inputTokens"],
                                   "outputTokens": r["outputTokens"],
                                   "cacheReadTokens": r["cacheReadTokens"],
                                   "cacheWriteTokens": r["cacheWriteTokens"],
                                   "cost_usd": r["cost_usd"], "model": r["model"],
                                   "attribution": r["attribution"]})
                window_main = [r for r in readings[: c["idx"] + 1]
                               if r["source"] == "main"]
                fresh = sum(max(0, r["fresh_input_tokens"]) for r in window_main)
                burn = S.burn_of(window_main)
                # D6: Antigravity rows are PLANNER_RESPONSE, not Command Code's
                # {"type":"message",...}; S.last_assistant_text (CC JSONL) always
                # returns "" here. Use the Antigravity parser over the same window.
                todo = ag_transcript.last_assistant_text(window)
                bounds = (f"{S.iso_of(readings[0]['ts'])}.."
                          f"{S.iso_of(readings[c['idx']]['ts'])}")
                record_id = "rec_" + hashlib.sha256(
                    f"{self.sid}|{c['checkpoint']}|{sha}".encode()).hexdigest()[:16]
                topic_hash = hashlib.sha256(
                    f"seat-state|{self.sid}".encode()).hexdigest()[:16]
                # Staging FIRST (note is write-once 0444; its status must be
                # known before the note lands; fail-closed names it).
                erecord = None
                if posture == "active":
                    import cc_seat_engraphis as E
                    digest = self._episode_digest(
                        k=c["checkpoint"], measured=c["measured"], growth=c["growth"],
                        session_uuid=self.sid, model=readings[c["idx"]]["model"],
                        bounds=bounds, series_rows=series, todo=todo)
                    staged = E.stage_note_record(
                        service=service, note_text=digest, record_id=record_id,
                        capture_sha=sha, bounds=bounds, session_id=self.sid,
                        topic_hash=topic_hash,
                        workspace=self.cfg["seat_state_staging_workspace"],
                        ownership_fn=self.ownership_fn,
                        staging_state_fn=self.staging_state_fn,
                        store_path=str(Path(self.cfg["engraphis_db"]).expanduser()))
                    estatus = staged["status"]
                    # D3: carry the staged Engraphis record_id into the STATE note
                    # frontmatter (cc_mev_bridge parity) instead of hardcoding None.
                    erecord = staged.get("record_id")
                elif posture == "sandbox-only":
                    estatus = "sandbox-only"
                else:
                    estatus = posture
                note = S.write_note(
                    self.seat_dir, k=c["checkpoint"], measured=c["measured"],
                    growth=c["growth"], interval=interval,
                    session_uuid=self.sid, ledger_path=str(self.transcript),
                    sandbox_path=str(self.transcript.parent), model_id=readings[c["idx"]]["model"],
                    compaction=None, burn=burn,
                    series_rows=series, todo=todo, slice_path=sidecar, slice_sha=sha,
                    slice_bytes=len(window), bounds=bounds, basis=basis,
                    attribution=attribution, attribution_gap=gap,
                    engraphis_workspace=self.cfg["seat_state_staging_workspace"],
                    engraphis_status=estatus, engraphis_record_id=erecord,
                    fresh_input_tokens=fresh,
                    cache_read=sum(r["cacheReadTokens"] or 0 for r in window_main),
                    cache_write=sum(r["cacheWriteTokens"] or 0 for r in window_main),
                    cost_usd=sum(r["cost_usd"] or 0 for r in window_main))
                entry["note"] = str(note)
                entry["slice_path"] = str(sidecar)
                entry["slice_sha256_12"] = sha
                entry["engraphis_status"] = estatus
                cur = {"session_id": self.sid, "anchor_reading": anchor,
                       "checkpoint": c["checkpoint"], "last_checkpoint_sum": c["growth"],
                       "last_cursor_offset": cross_end, "basis": basis,
                       "attribution_gap": gap, "last_error": None,
                       "stamp": S.now_iso()}
                S.append_index(index, seat=self.seat, k=c["checkpoint"],
                               measured=c["measured"], interval=interval,
                               growth=c["growth"], model_id=readings[c["idx"]]["model"],
                               session_uuid=self.sid, ledger_path=str(self.transcript),
                               sandbox_path=str(self.transcript.parent),
                               ledger_sha=sha, note_name=note.name, stamp=S.now_iso(),
                               writer=f"agy-mev-bridge:{self.mechanism}",
                               engraphis_status=estatus, cursor=cur)
                entry["index_row"] = True
                S.append_log_md(self.vault_log, seat=self.seat,
                                k=c["checkpoint"], measured=c["measured"],
                                growth=c["growth"], model_id=readings[c["idx"]]["model"],
                                session_uuid=self.sid,
                                disposition=f"engraphis {estatus}",
                                note_stem=note.name)
                entry["log_entry"] = True
                clean = c["checkpoint"]
                last_sum = c["growth"]
                last_cross_end = cross_end
            except Exception as exc:
                entry["errors"].append(f"{type(exc).__name__}: {exc}")
                result["write_errors"].extend(entry["errors"])
                break  # retry this checkpoint next fire; never skip ahead
            result["crossings"].append(entry)
        cur = {"session_id": self.sid, "anchor_reading": anchor,
               "checkpoint": clean, "last_checkpoint_sum": last_sum,
               "last_cursor_offset": last_cross_end, "basis": basis,
               "attribution_gap": gap,
               "last_error": "; ".join(result["write_errors"]) or None,
               "stamp": S.now_iso()}
        self._write_cursor(index, cur)
        if sub_errors:
            result["sub_errors"] = sub_errors
        return result

    def _episode_digest(self, *, k, measured, growth, session_uuid, model,
                        bounds, series_rows, todo) -> str:
        lines = [f"seat-state {self.seat} checkpoint {k:02d}",
                 f"measured inputTokens at crossing: {measured}",
                 f"cumulative growth at crossing: {growth}",
                 f"session: {session_uuid}", f"model: {model}",
                 f"bounds: {bounds}", ""]
        lines.append("| reading | ts | inputTokens | outputTokens | cacheRead | "
                     "cacheWrite | costUsd | model | attribution |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for row in series_rows[:40]:
            lines.append(f"| {row['turn']} | {row['ts']} | {row['inputTokens']} | "
                         f"{row['outputTokens']} | {row['cacheReadTokens']} | "
                         f"{row['cacheWriteTokens']} | {row['cost_usd']} | "
                         f"{row['model']} | {row['attribution']} |")
        lines.append("")
        lines.append("Latest in-flight assistant text (bounded):")
        lines.append(todo[-1500:])
        return "\n".join(lines)

    # ── the run ───────────────────────────────────────────────────────────────

    def run(self) -> dict | None:
        fire = self._base_fire()
        cadence_off = _env_bool("MEV_VAULT_HOOK_OFF") or bool(self.cfg.get("mev_vault_hook_off"))
        mirror_off = _env_bool("AGY_SEAT75K_OFF") or bool(self.cfg.get("agy_seat75k_off"))
        if cadence_off and mirror_off:
            return None  # plugin law: zero writes, not even telemetry
        if self.dry_run:
            # D5: the dry-run branch calls self._seat_state() (cc_seat_state on
            # tools_root) BEFORE the normal path's bootstrap would run, so a
            # standalone `--dry-run` crashed with ModuleNotFoundError. Bootstrap
            # first; it only appends sys.path (zero writes).
            self._bootstrap_program_imports()
            try:
                doc = ag_transcript.load_store(self.sid, self.transcript)
            except Exception as exc:
                return {**fire, "dry_run": True, "event": "fail-closed",
                        "reason": f"{type(exc).__name__}: {exc}"}
            # --dry-run MUST NEVER invoke self.service_factory() (zero
            # subprocess spawns, zero DB opens). Compute posture from grant +
            # config only.
            grant = self._grant()
            if grant.get("sandbox_only"):
                posture = "sandbox-only"
            elif (self.service_factory is not None
                  or self.cfg.get("service_factory") == "mev_activation"):
                posture = "bound-dry-run"
            else:
                posture = "not-bound"
            readings, subs, _errs = merged_readings(self.cfg, doc, self.sid)
            cursor = self._seat_state().load_cursor(self.seat_dir / "INDEX.md")
            self._seat_state()  # ensure importable
            pending = self._seat_state().compute_crossings(
                readings, last_checkpoint=cursor["checkpoint"], basis=self.basis,
                growth_floor=self._seat_state().prior_seat_growth(
                    self.seat_dir, self.transcript, self.basis),
                interval=self._seat_state().resolve_interval())
            return {**fire, "dry_run": True, "staging": posture,
                    "staging_state_basis": ("recount_state"
                                            if self.staging_state_fn is None
                                            else "injected"),
                    "turn_ordinal": len(doc["turns"]),
                    "cadence_pending": len(doc["turns"]) >= self.vh_mod.CADENCE_START_TURN,
                    "mirror_pending": [c["checkpoint"] for c in pending],
                    "basis": self.basis, "grant": grant}
        fd = self._acquire_lock()
        if fd is None:
            fire["phase"] = "skipped-busy"
            fire["reason"] = "another bridge worker holds the session lock"
            self._append_fire(fire)
            return fire
        try:
            self._bootstrap_program_imports()
            self._register_roots()
            doc = ag_transcript.load_store(self.sid, self.transcript)
            fire["history_messages"] = len(doc["messages"])
            fire["model"] = doc.get("model") or (
                doc["readings"][-1]["model"] if doc["readings"] else None)
            # D4: Gate G5 requires "staging" on EVERY fire record. It was only
            # set inside _run_mirror_locked, so with Duty B off (mirror_off) the
            # key vanished from the fire. Resolve it here, before duty branching,
            # independent of mirror_off and cadence_off.
            posture, _svc, _gr = self._staging_posture()
            fire["staging"] = posture
            fire["staging_state_basis"] = ("recount_state"
                                           if self.staging_state_fn is None
                                           else "injected")
            if cadence_off:
                fire["eviction"] = {"event": "noop", "reason": "off-switch",
                                    "turn_ordinal": len(doc["turns"]), "fired": False}
            elif self._duty_c_already_processed():
                # replay over an unchanged transcript: the frozen cursor cannot
                # advance past a non-compaction region, so suppress duplicate
                # slices at the worker boundary (G7 idempotency).
                fire["eviction"] = {"event": "noop", "reason": "already-processed",
                                    "turn_ordinal": len(doc["turns"]),
                                    "fired": False, "writer": "agy-mev-bridge",
                                    "mechanism": self.mechanism}
            else:
                try:
                    fire["eviction"] = self._run_cadence(doc)
                    if (fire["eviction"] or {}).get("fired"):
                        self._write_duty_c_fingerprint()
                except Exception as exc:
                    fire["eviction"] = {"event": "fail-closed", "ok": False,
                                        "reason": f"{type(exc).__name__}: {exc}"}
            fire["turn_ordinal"] = (fire["eviction"] or {}).get(
                "turn_ordinal", len(doc["turns"]))
            if mirror_off:
                fire["mirror"] = {"event": "noop", "reason": "off-switch"}
            else:
                try:
                    fire["mirror"] = self._run_mirror(doc, fire)
                except Exception as exc:
                    fire["mirror"] = {"event": "fail-closed",
                                      "reason": f"{type(exc).__name__}: {exc}"}
            fire["grant"] = self._grant()
            self._append_fire(fire)  # the worker owns its fire evidence
            return fire
        finally:
            # Close any constructed service (a long-lived worker child) so zero
            # subprocesses leak after a fire. Never close on the dry-run path
            # (no service is ever constructed there).
            cached = getattr(self, "_posture_cache", None)
            if cached is not None:
                _p, _svc, _g = cached
                close = getattr(_svc, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass  # teardown is best-effort; never mask the fire
            try:
                os.close(fd)
            except OSError:
                pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="agy-mev bridge worker (dual duty)")
    ap.add_argument("--mechanism", choices=("stop-hook", "watcher"), required=True)
    ap.add_argument("--session-id", required=True)
    ap.add_argument("--transcript", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--dry-run", action="store_true",
                    help="compute postures + pending counts, zero writes")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"agy_mev_bridge: {exc}", file=sys.stderr)
        return 2
    # Opt-in binding ONLY when config-gated AND not --dry-run. dry-run never
    # resolves/constructs a service (zero-spawn posture).
    service_factory = None
    if cfg.get("service_factory") == "mev_activation" and not args.dry_run:
        service_factory = _resolve_service_factory(cfg)
    w = BridgeWorker(cfg, mechanism=args.mechanism, session_id=args.session_id,
                     transcript=Path(args.transcript), dry_run=args.dry_run,
                     service_factory=service_factory)
    fire = w.run()
    if fire is None:
        return 0  # both duties off-switch engaged: zero writes
    print(json.dumps(fire, sort_keys=True, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
