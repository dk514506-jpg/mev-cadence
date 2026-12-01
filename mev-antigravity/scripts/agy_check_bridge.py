#!/usr/bin/env python3
"""agy_check_bridge — the strictly read-only mechanical gate for agy-mev-bridge.

Two modes, both STRICTLY READ-ONLY — the gate never opens anything for write,
never takes a lock, never constructs a service. It recomputes the expected
artifact set from the transcript via the seam and the frozen program math, then
compares against what is durable on disk. Every defect is NAMED.

  cadence  Recompute expected eviction boundaries from the transcript via the
           seam (extract_slices + capture_slice build-only). Verify the ledger
           rows (record_id / capture_sha / topic_hash / bounds / content / type /
           turn_id / provenance), the slice cursor, and the cadence fire lines
           (platform, writer, grant posture, staged_writes==0 pre-grant, slice
           coverage, turn ordinals). An unrecognized compaction/summary step
           fails closed via ag_transcript (G3 open deferral).
  duty-b   Recompute the seat's expected 75k checkpoints from the pinned
           registry (ledgers.jsonl) and verify every durable carrier: INDEX rows
           (dedup on (checkpoint, sha)), STATE notes (0444, frontmatter, series,
           TODO trail), slice sidecars (R-C byte-prefix + sha chain), Task A
           log.md entries, cursor frontmatter, launch anchor, and the mirror
           fire lines (attribution, platform, basis).

Exit: 0 PASS / 1 FAIL (naming the exact broken invariant) / 2 invalid config.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

GATE_DIR = Path(__file__).resolve().parent
SANDBOX_ROOT = GATE_DIR.parent
for _p in (str(SANDBOX_ROOT), str(GATE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ag_transcript                         # noqa: E402  (bridge store seam)
import agy_mev_bridge as B                   # noqa: E402  (config + attribution law, N-2)

ALLOWED_ENGRAPHIS = ("sandbox-only", "not-bound", "ingested", "held")
PLATFORM = "antigravity"
WRITER = "agy-mev-bridge"


# ── bootstrap (program roots APPENDED, seam registered) ──────────────────────

def _bootstrap_program(cfg: dict) -> dict:
    for root in (cfg["micro_eviction_root"], cfg["campaign_root"], cfg["tools_root"]):
        rp = str(Path(root).expanduser())
        if rp not in sys.path:
            sys.path.append(rp)
    from micro_eviction import authorization, capture, partition, source
    from micro_eviction import store_dispatch, vault_hook
    store_dispatch.register(".jsonl", load_turns=ag_transcript.load_turns,
                            load_messages=ag_transcript.load_messages)
    import cc_seat_state as S
    return {"authorization": authorization, "capture": capture,
            "partition": partition, "source": source, "vault_hook": vault_hook,
            "S": S}


# ── small read-only parsers ──────────────────────────────────────────────────

def _sha12_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()[:12]


def _read_jsonl(p: Path) -> list:
    if not p.is_file():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


def _parse_frontmatter(text: str) -> dict:
    d = {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return d
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        if ": " not in ln:
            if ln.endswith(":"):
                k = ln[:-1].strip()
                d[k] = None
            continue
        k, v = ln.split(": ", 1)
        v = v.strip()
        if v.startswith('"') and v.endswith('"') and len(v) >= 2:
            try:
                v = json.loads(v)
            except ValueError:
                v = v[1:-1]
        elif v == "None":
            v = None
        else:
            try:
                v = int(v)
            except ValueError:
                try:
                    v = float(v)
                except ValueError:
                    pass
        d[k] = v
    return d


_INDEX_INT_CELLS = ("checkpoint", "last_measured_inputTokens", "threshold",
                    "cumulative_growth")


def _parse_index(index: Path) -> list:
    rows, header = [], None
    if not index.is_file():
        return rows
    for ln in index.read_text(encoding="utf-8").splitlines():
        if ln.startswith("| checkpoint |"):
            header = [c.strip() for c in ln.strip().strip("|").split("|")]
            continue
        if header and ln.startswith("| ") and "---" not in ln:
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if len(cells) == len(header):
                d = dict(zip(header, cells))
                for ik in _INDEX_INT_CELLS:
                    try:
                        d[ik] = int(d[ik])
                    except (KeyError, ValueError, TypeError):
                        pass
                rows.append(d)
    return rows


# ── cadvice: the duty-C gate ─────────────────────────────────────────────────

def gate_cadence(cfg: dict, sid: str, transcript: Path, prog: dict) -> tuple:
    fails = []
    # D1: resolve the compact/full sibling EXACTLY as BridgeWorker.__init__ does,
    # so the gate recomputes against the same file the worker sliced/pinned
    # (never the truncated compact sibling).
    transcript = ag_transcript.resolve_transcript(Path(transcript).expanduser())
    ledger_dir = Path(cfg["ledger_dir"]).expanduser()
    cap, part, src = prog["capture"], prog["partition"], prog["source"]
    vh = prog["vault_hook"]
    grant = prog["authorization"].live_grant(str(Path(cfg["charge_path"]).expanduser()))
    sandbox_only = bool(grant.get("sandbox_only"))

    turns = src.load_turns(sid, str(transcript))
    ordinal = len(turns)
    messages = part.load_messages(sid, str(transcript))
    comp_ids = [b["boundary_id"] for b in part.compaction_boundaries(messages)]
    slices = cap.extract_slices(sid, db_path=str(transcript), last_boundary_id=0,
                                last_processed_max_msg_id=0, last_turn_ordinal=0,
                                turns=turns)
    if ordinal < vh.CADENCE_START_TURN:
        slices = []
    expected_rows = []
    for sl in slices:
        expected_rows.extend(cap.capture_slice(sid, sl, turns=turns, now=0.0,
                                               ledger_dir=None))
    exp_ids = {r["record_id"]: r for r in expected_rows}

    ledger = ledger_dir / f"{sid}.jsonl"
    disk_rows = _read_jsonl(ledger)
    disk_ids = {r["record_id"]: r for r in disk_rows}
    for rid in sorted(set(exp_ids) - set(disk_ids)):
        fails.append(f"ledger missing expected record {rid} "
                     f"(turn {exp_ids[rid]['turn_id']}, bounds {exp_ids[rid]['bounds']})")
    for rid in sorted(set(disk_ids) - set(exp_ids)):
        fails.append(f"ledger phantom record {rid} — not recomputable from the "
                     f"transcript via the seam (tamper or foreign write)")
    for rid, exp in exp_ids.items():
        got = disk_ids.get(rid)
        if got is None:
            continue
        for fld in ("content", "type", "turn_id", "bounds", "confidence", "scope",
                    "mutable", "topic_hash", "capture_sha", "authoring_tier"):
            if got.get(fld) != exp.get(fld):
                fails.append(f"record {rid}: {fld} carrier {got.get(fld)!r} != "
                             f"recomputed {exp.get(fld)!r} (frozen derivation)")
        if (got.get("provenance") or {}).get("source_exchange_bounds") != \
                exp["provenance"]["source_exchange_bounds"]:
            fails.append(f"record {rid}: provenance.source_exchange_bounds "
                         f"{(got.get('provenance') or {}).get('source_exchange_bounds')} != "
                         f"{exp['provenance']['source_exchange_bounds']}")

    # cursor
    cur_path = ledger_dir / f".slice_cursor_{sid}.json"
    if slices:
        if not cur_path.is_file():
            fails.append("slice cursor missing after expected boundaries")
        else:
            cur = json.loads(cur_path.read_text(encoding="utf-8"))
            want_b = max(comp_ids) if comp_ids else 0
            if int(cur.get("last_boundary_id") or 0) != want_b:
                fails.append(f"cursor last_boundary_id {cur.get('last_boundary_id')} != "
                             f"max compaction boundary {want_b}")
            want_m = max(sl["bounds"][0][1] for sl in slices)
            if int(cur.get("last_processed_max_msg_id") or 0) != want_m:
                fails.append(f"cursor last_processed_max_msg_id "
                             f"{cur.get('last_processed_max_msg_id')} != {want_m}")
            want_t = max(sl["turn_id"] for sl in slices)
            if int(cur.get("last_turn_ordinal") or 0) != want_t:
                fails.append(f"cursor last_turn_ordinal {cur.get('last_turn_ordinal')} "
                             f"!= {want_t}")
    elif cur_path.is_file():
        cur = json.loads(cur_path.read_text(encoding="utf-8"))
        if any(cur.get(k) for k in ("last_boundary_id", "last_processed_max_msg_id",
                                    "last_turn_ordinal")):
            fails.append("phantom cursor progress with no expected boundaries")

    # fire lines
    fire_lines = _read_jsonl(Path(cfg["seat_fire_log"]).expanduser())
    cad = [l for l in fire_lines if l.get("session_id") == sid
           and isinstance(l.get("eviction"), dict)]
    boundary_lines = [l for l in cad if l["eviction"].get("event") == "cadence-boundary"]
    noop_lines = [l for l in cad if l["eviction"].get("event") == "noop"]
    if ordinal < vh.CADENCE_START_TURN and boundary_lines:
        fails.append(f"phantom cadence-boundary fire(s) below cadence start "
                     f"{vh.CADENCE_START_TURN}: {[l.get('ts') for l in boundary_lines]}")
    live_ids = set()
    for l in boundary_lines:
        if l.get("platform") != PLATFORM:
            fails.append(f"cadence fire platform {l.get('platform')!r} != {PLATFORM!r} "
                         f"(G5 parity)")
        if l.get("writer") != WRITER:
            fails.append(f"cadence fire writer {l.get('writer')!r} != {WRITER}")
        if "cadence" not in (l.get("duties") or []):
            fails.append("cadence fire duties carrier missing 'cadence'")
        ev = l["eviction"]
        if not ev.get("fired"):
            fails.append("cadence fire line fired=false (boundary law)")
        for sl in ev.get("slices") or []:
            live_ids.add(sl.get("boundary_id"))
        line_ids = set()
        for sl in ev.get("slices") or []:
            for rid in sl.get("record_ids") or []:
                if rid not in exp_ids:
                    fails.append(f"fire line carries phantom record {rid}")
                line_ids.add(rid)
        if ev.get("records_total") != len(line_ids):
            fails.append(f"fire line records_total {ev.get('records_total')} != unique "
                         f"slice record_ids {len(line_ids)}")
        if not ev.get("evicted"):
            fails.append("cadence fire line evicted=false with records present")
        if sandbox_only and int(ev.get("staged_writes") or 0) != 0:
            fails.append(f"pre-grant cadence fire staged_writes="
                         f"{ev.get('staged_writes')} != 0 (capture-only law)")
        if (l.get("grant") or {}).get("sandbox_only") != sandbox_only:
            fails.append("cadence fire grant.sandbox_only carrier != charge posture")
        if not (0 <= (ev.get("turn_ordinal") or 0) <= ordinal):
            fails.append(f"cadence fire turn_ordinal {ev.get('turn_ordinal')} out of "
                         f"range 0..{ordinal}")
    if slices:
        want_b = max(comp_ids) if comp_ids else 0
        if want_b not in live_ids:
            fails.append(f"no fire line carries the expected boundary {want_b}")
        covered = {(sl["turn_id"], tuple(sl["bounds"][0]), sl["slice_kind"])
                   for l in boundary_lines for sl in (l["eviction"].get("slices") or [])}
        for sl in slices:
            if (sl["turn_id"], tuple(sl["bounds"][0]), sl["slice_kind"]) not in covered:
                fails.append(f"expected slice turn {sl['turn_id']} bounds {sl['bounds']} "
                             f"({sl['slice_kind']}) absent from every fire line")
    for l in noop_lines:
        if l["eviction"].get("fired"):
            fails.append("noop fire line fired=true (noop law)")

    n_boundaries = len({sl["boundary_id"] for sl in slices})
    summary = (f"gate[cadence]: session={sid}; turns={ordinal}; expected boundaries="
               f"{n_boundaries}; expected records={len(exp_ids)}; ledger rows={len(disk_rows)}; "
               f"boundary fires={len(boundary_lines)}; noop fires={len(noop_lines)}; "
               f"posture={'sandbox-only' if sandbox_only else 'grant-active'}")
    return fails, summary


# ── duty B: the 75k seat-state gate ──────────────────────────────────────────

def gate_duty_b(cfg: dict, seat_dir: Path, prog: dict) -> tuple:
    fails = []
    S = prog["S"]
    seat_dir = Path(seat_dir).expanduser()
    basis = cfg["basis"]
    interval = S.resolve_interval()
    grant = prog["authorization"].live_grant(str(Path(cfg["charge_path"]).expanduser()))
    sandbox_only = bool(grant.get("sandbox_only"))

    rows = []
    lj = seat_dir / "ledgers.jsonl"
    if not lj.is_file():
        return ([f"seat registry missing: {lj} — a gated seat must have pinned "
                 f"its episode (record_ledger law)"],
                f"gate[duty-b]: seat={cfg['seat']}; registry missing")
    for ln in lj.read_text(encoding="utf-8").splitlines():
        try:
            d = json.loads(ln)
        except ValueError:
            fails.append(f"ledgers.jsonl unparseable row: {ln[:120]}")
            continue
        lp = Path(d.get("ledger") or "")
        if not lp.is_file():
            fails.append(f"pinned ledger missing on disk: {lp}")
            continue
        if not isinstance(d.get("growth"), int):
            fails.append(f"registry row without growth carrier (carrier law): {lp}")
            continue
        rows.append({"path": lp, "sid": d.get("session_uuid") or lp.stem,
                     "pinned_at_epoch": float(d.get("pinned_at_epoch") or 0),
                     "last_pinned_at_epoch": float(
                         d.get("last_pinned_at_epoch") or d.get("pinned_at_epoch") or 0),
                     "growth": int(d["growth"])})
    if not rows:
        return (fails, f"gate[duty-b]: seat={cfg['seat']}; registry empty")

    sessions = []
    for row in rows:
        doc = ag_transcript.load_store(row["sid"], row["path"])
        readings, subs, sub_errors = B.merged_readings(cfg, doc, row["sid"])
        attribution, gap = B.attribution_law(doc, subs)
        own = S.merged_growth(readings, basis=basis)
        if row["growth"] > own:
            fails.append(f"registry growth carrier {row['growth']} > recomputed "
                         f"{own} for {row['sid']} (carrier law — tamper or lie)")
        sessions.append({"row": row, "doc": doc, "readings": readings,
                         "attribution": attribution, "gap": gap,
                         "own_growth": own, "bytes": row["path"].read_bytes()})
    by_path = {Path(x["row"]["path"]).resolve(): x for x in sessions}
    total_growth = sum(r["growth"] for r in rows)
    total_expected = total_growth // interval

    index = seat_dir / "INDEX.md"
    if not index.is_file():
        return (fails + [f"seat INDEX missing: {index}"],
                f"gate[duty-b]: seat={cfg['seat']}; registry growth={total_growth}")
    cursor = S.load_cursor(index)
    irows = _parse_index(index)
    ks = sorted(int(r["checkpoint"]) for r in irows)
    if ks != list(range(1, total_expected + 1)):
        fails.append(f"INDEX checkpoints {ks} != growth-derived expected "
                     f"1..{total_expected} (R-D count law; registry growth={total_growth}, "
                     f"INTERVAL={interval})")
    seen = set()
    for r in irows:
        key = (r["checkpoint"], r["ledger_sha256_12"])
        if key in seen:
            fails.append(f"INDEX duplicate row (checkpoint, sha) {key} (dedup law)")
        seen.add(key)

    fire_lines = _read_jsonl(Path(cfg["seat_fire_log"]).expanduser())
    mirror_lines = [l for l in fire_lines
                    if l.get("plugin") == "agy-mev-bridge" and isinstance(l.get("mirror"), dict)]

    log_md = Path(cfg["vault_log"]).expanduser()
    log_txt = log_md.read_text(encoding="utf-8") if log_md.is_file() else ""
    ref_sidecars = set()
    notes_seen = set()
    for r in irows:
        k = int(r["checkpoint"])
        # Join registry<->INDEX by the resolved ledger path both carry (the
        # INDEX ledger_path column is authoritative; session_uuid may be a
        # display label). Fall back to session_uuid match.
        s = by_path.get(Path(r.get("ledger_path") or "").resolve())
        if s is None:
            s = next((x for x in sessions if x["row"]["sid"] == r["session_uuid"]), None)
        if s is None:
            fails.append(f"INDEX row {k:02d}: ledger_path {r.get('ledger_path')!r} / "
                         f"session {r['session_uuid']} not in the pin registry "
                         f"(phantom row)")
            continue
        # The bridge session identity (INDEX session_uuid, note frontmatter,
        # mirror fire line session_id) is the worker's conversationId; the pin
        # registry row carries the transcript file stem. Recompute the series
        # from the registry path; gate the carriers against the bridge identity.
        sid = r["session_uuid"]
        reg_path = s["row"]["path"]
        m = re.search(r"\[\[([^\]]+)\]\]", r.get("note") or "")
        if not m:
            fails.append(f"INDEX row {k:02d}: note cell is not a wikilink")
            continue
        note = seat_dir / (m.group(1) + ".md")
        if not note.is_file():
            fails.append(f"INDEX row {k:02d}: note {note.name} missing (missing STATE)")
            continue
        notes_seen.add(note.name)
        if oct(os.stat(note).st_mode & 0o777) != "0o444":
            fails.append(f"note {note.name} not write-once 0444 (R-K)")
        txt = note.read_text(encoding="utf-8")
        fm = _parse_frontmatter(txt)
        if fm.get("slice_path"):
            ref_sidecars.add(Path(fm.get("slice_path")).name)
        twins = [p for p in seat_dir.glob(f"STATE-{k:02d}-*.md") if p.is_file()]
        if len(twins) != 1:
            fails.append(f"checkpoint {k:02d}: {len(twins)} STATE notes on disk "
                         f"(exactly-one-note-per-checkpoint law)")
        line, entry = _find_mirror_entry(mirror_lines, sid, k)
        if line is None or entry is None:
            fails.append(f"checkpoint {k:02d}: no mirror fire line carries it "
                         f"(fire evidence law)")
            continue
        if line.get("platform") != PLATFORM:
            fails.append(f"checkpoint {k:02d}: mirror fire platform "
                         f"{line.get('platform')!r} != {PLATFORM!r} (G5 parity)")
        if line.get("writer") != WRITER:
            fails.append(f"checkpoint {k:02d}: mirror fire writer {line.get('writer')!r} "
                         f"!= {WRITER}")
        readings = s["readings"]
        idx = entry.get("idx")
        if not isinstance(idx, int) or not (0 <= idx < len(readings)):
            fails.append(f"checkpoint {k:02d}: fire entry idx {idx} out of range")
            continue
        if readings[idx]["inclusive_inputTokens"] != entry.get("measured"):
            fails.append(f"checkpoint {k:02d}: fire measured {entry.get('measured')} "
                         f"!= verbatim inclusive reading "
                         f"{readings[idx]['inclusive_inputTokens']} (R-C)")
        for where, val in (("note", fm.get("last_measured_inputTokens")),
                           ("INDEX", r.get("last_measured_inputTokens"))):
            if val != entry.get("measured"):
                fails.append(f"checkpoint {k:02d}: {where} measured {val} != fire "
                             f"entry {entry.get('measured')} (verbatim law)")
        if (line.get("mirror") or {}).get("interval_basis") != "seat75k":
            fails.append(f"checkpoint {k:02d}: fire interval_basis != seat75k (N-2)")
        if (line.get("mirror") or {}).get("basis") != basis:
            fails.append(f"checkpoint {k:02d}: fire basis != {basis}")
        if (line.get("mirror") or {}).get("attribution") != s["attribution"]:
            fails.append(f"checkpoint {k:02d}: fire attribution "
                         f"{(line.get('mirror') or {}).get('attribution')} != recomputed "
                         f"{s['attribution']}")
        if fm.get("attribution") != s["attribution"]:
            fails.append(f"checkpoint {k:02d}: note attribution {fm.get('attribution')} "
                         f"!= recomputed {s['attribution']} (attributable-only law)")
        if fm.get("basis") != basis:
            fails.append(f"checkpoint {k:02d}: basis {fm.get('basis')} != {basis}")
        if fm.get("threshold") != interval or r.get("threshold") != interval:
            fails.append(f"checkpoint {k:02d}: threshold != shared INTERVAL {interval} (N-2)")
        if fm.get("session_uuid") != sid:
            fails.append(f"checkpoint {k:02d}: session_uuid {fm.get('session_uuid')} != {sid}")
        if Path(fm.get("ledger_path") or "").resolve() != reg_path.resolve():
            fails.append(f"checkpoint {k:02d}: note ledger_path "
                         f"{fm.get('ledger_path')!r} != pinned transcript {reg_path}")
        sha = r.get("ledger_sha256_12")
        if fm.get("slice_sha256_12") != sha or fm.get("capture_sha") != sha:
            fails.append(f"checkpoint {k:02d}: note sha carriers != INDEX "
                         f"ledger_sha256_12 (sidecar sha tamper)")
        exp_rid = "rec_" + hashlib.sha256(f"{sid}|{k}|{sha}".encode()).hexdigest()[:16]
        if fm.get("record_id") != exp_rid:
            fails.append(f"checkpoint {k:02d}: record_id derivation mismatch (R15) — "
                         f"{fm.get('record_id')!r} != {exp_rid!r}")
        if fm.get("topic_hash") != hashlib.sha256(
                f"seat-state|{sid}".encode()).hexdigest()[:16]:
            fails.append(f"checkpoint {k:02d}: topic_hash derivation mismatch")
        sidecar = Path(fm.get("slice_path") or "")
        if not sidecar.is_file():
            fails.append(f"checkpoint {k:02d}: sidecar {sidecar.name} missing")
        else:
            try:
                if sidecar.resolve().parent != seat_dir.resolve():
                    fails.append(f"checkpoint {k:02d}: slice_path escapes the seat dir")
            except Exception:
                pass
            sb = sidecar.read_bytes()
            if _sha12_bytes(sb) != sha:
                fails.append(f"checkpoint {k:02d}: sidecar sha {_sha12_bytes(sb)} != "
                             f"INDEX/note sha {sha} (sha chain — sidecar sha tamper)")
            if fm.get("slice_bytes") != len(sb):
                fails.append(f"checkpoint {k:02d}: slice_bytes {fm.get('slice_bytes')} != "
                             f"sidecar bytes {len(sb)}")
        st = fm.get("engraphis_status")
        if sandbox_only:
            if st != "sandbox-only":
                fails.append(f"checkpoint {k:02d}: pre-grant charge but note status "
                             f"{st!r} != sandbox-only (capture-only law)")
        elif not (st in ALLOWED_ENGRAPHIS or str(st).startswith(("down:", "unknown-op:"))):
            fails.append(f"checkpoint {k:02d}: engraphis_status {st!r} outside the "
                         f"named-posture set")
        if not str(r.get("writer") or "").startswith("agy-mev-bridge:"):
            fails.append(f"checkpoint {k:02d}: INDEX writer {r.get('writer')!r} violates "
                         f"the writer carrier law")
        if f"checkpoint {k:02d}" not in log_txt:
            fails.append(f"checkpoint {k:02d}: Task A heading missing from log.md")
        if note.stem not in log_txt:
            fails.append(f"checkpoint {k:02d}: log.md record wikilink for {note.stem} missing")

    for p in seat_dir.glob("*.slice.jsonl"):
        if p.name not in ref_sidecars:
            fails.append(f"orphan sidecar {p.name} (no note references it — leak law)")

    anchor = seat_dir / "launch-ledger.sha256_12"
    if anchor.is_file():
        if oct(os.stat(anchor).st_mode & 0o777) != "0o444":
            fails.append("launch anchor not write-once 0444")
        try:
            a_sha = anchor.read_text().split()[0]
            pinned_shas = {_sha12_bytes(x["bytes"]) for x in sessions}
            if a_sha not in pinned_shas:
                fails.append(f"launch anchor sha {a_sha} names no pinned transcript (R-H)")
        except Exception as exc:
            fails.append(f"launch anchor unparseable: {type(exc).__name__}: {exc}")
    else:
        fails.append("launch anchor missing (write-once launch law)")

    if cursor.get("checkpoint") != total_expected:
        fails.append(f"cursor checkpoint {cursor.get('checkpoint')} != growth-derived "
                     f"{total_expected} (cursor law)")
    if cursor.get("basis") != basis:
        fails.append(f"cursor basis {cursor.get('basis')} != {basis}")
    if cursor.get("last_error"):
        fails.append(f"cursor last_error named: {cursor.get('last_error')}")

    summary = (f"gate[duty-b]: seat={cfg['seat']}; pinned={len(rows)} sessions; "
               f"registry growth={total_growth}; growth-derived checkpoints={total_expected}; "
               f"INDEX rows={len(irows)}; notes verified={len(notes_seen)}; "
               f"posture={'sandbox-only' if sandbox_only else 'grant-active'}")
    return fails, summary


def _find_mirror_entry(mirror_lines: list, sid: str, k: int):
    for l in sorted(mirror_lines, key=lambda x: x.get("ts") or 0):
        if l.get("session_id") != sid:
            continue
        for e in (l.get("mirror") or {}).get("crossings") or []:
            if e.get("checkpoint") == k:
                return l, e
    return None, None


# ── CLI ──────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="agy_check_bridge",
        description="Mechanical gate for agy-mev-bridge (read-only; recomputes "
                    "from the transcript via the seam; tamper FAILs loudly).")
    sub = ap.add_subparsers(dest="mode", required=True)
    p1 = sub.add_parser("duty-b", help="verify a seat's 75k state records")
    p1.add_argument("--config", required=True)
    p1.add_argument("--seat-dir", default=None)
    p2 = sub.add_parser("cadence", help="verify a session's eviction cadence ledger")
    p2.add_argument("--config", required=True)
    p2.add_argument("--sid", required=True)
    p2.add_argument("--transcript", required=True)
    a = ap.parse_args(argv)
    try:
        cfg = B.load_config(a.config)
    except B.ConfigError as exc:
        print(f"CONFIG-ERROR: {exc}")
        return 2
    prog = _bootstrap_program(cfg)
    try:
        if a.mode == "duty-b":
            seat_dir = (Path(a.seat_dir).expanduser() if a.seat_dir else
                        Path(cfg["obsidian_root"]).expanduser() / "log" / "seat-state" /
                        cfg["seat"])
            if not seat_dir.is_dir():
                print(f"FAIL: seat dir missing: {seat_dir}")
                return 1
            fails, summary = gate_duty_b(cfg, seat_dir, prog)
        else:
            fails, summary = gate_cadence(cfg, a.sid, Path(a.transcript), prog)
    except ag_transcript.TranscriptError as exc:
        print(f"FAIL: fail-closed transcript read: {exc}")
        return 1
    print(summary)
    for f in fails:
        print("FAIL:", f)
    if fails:
        print(f"FAIL: {a.mode} gate found {len(fails)} defect(s) — named above")
        return 1
    print(f"PASS: {a.mode} gate satisfied as measured (recomputed from the "
          f"transcript via the seam; read-only)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
