"""ag_transcript — read-only Antigravity transcript store adapter.

Maps an Antigravity conversation transcript (`.system_generated/logs/
transcript_full.jsonl`, or its compact sibling `transcript.jsonl`) onto the
Hermes store shapes that `micro_eviction.source.load_turns` and
`micro_eviction.partition.load_messages` return, so the frozen cadence pipeline
(`VaultHook -> extract_slices -> capture_slice`) runs VERBATIM over Antigravity
sessions. Strictly read-only: the transcript is never opened for write; its
mtime and inode are never touched.

Transcript step records (protojson, observed at disk — Phase-0(a) fixtures):
  USER_INPUT       source=USER_EXPLICIT  content="<USER_REQUEST>...<ADDITIONAL_\
                   METADATA>...<USER_SETTINGS_CHANGE>..."  (a REAL user turn)
  PLANNER_RESPONSE source=MODEL          {content?, thinking?, tool_calls?,
                                          input_tokens, cache_read_tokens,
                                          output_tokens, model, step_index}
  GENERIC          source=MODEL          tool-result carrier (content)
  SYSTEM_MESSAGE   source=SYSTEM         system notification (content, e.g. task
                                          notices) — NEVER a turn

Frozen mapping law:
  * Integer ids assigned 1..N in file order over step records only.
  * Real user turns: USER_INPUT with <USER_REQUEST> unwrapped, metadata
    envelopes stripped, `<`-injection guard (a bare `</USER_REQUEST>` injection
    cannot pass for a human turn) -> turns.
  * PLANNER_RESPONSE final assistant reply is field `content` (Phase-0(a) lock,
    fixture f9a52989...); `response` is kept only as an inert fallback.
  * PLANNER_RESPONSE -> canonical message row rendering thinking / tool_calls /
    final content (bounded TEXT_BOUND_CHARS); GENERIC -> tool_result carrier;
    SYSTEM_MESSAGE -> notification carrier. None of these count as turns.
  * Compaction/summary: there is NO observed compaction carrier on host (the
    positive mapping is an OPEN DEFERRAL). Any step whose type
    names a compaction/summary/truncation is FAIL-CLOSED with TranscriptError —
    the adapter never guesses a compaction schema.
  * Token basis (Duty B): inclusive_inputTokens = input_tokens +
    cache_read_tokens (the cache-split law, Plan §3.3). Missing `input_tokens`
    on a PLANNER_RESPONSE fails closed naming the field; never fabricated.

Per-fire memoization keys on (resolved_path, st_mtime_ns, st_size) so one
VaultHook fire reads the file ONCE across its separate load_turns /
load_messages calls.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

TEXT_BOUND_CHARS = 100_000

# Envelope tags emitted by Antigravity around a human request.
_USER_REQUEST_OPEN = "<USER_REQUEST>"
_USER_REQUEST_CLOSE = "</USER_REQUEST>"
# Metadata envelopes that must never count as user content.
_METADATA_TAGS = ("ADDITIONAL_METADATA", "USER_SETTINGS_CHANGE")

# Any step type naming compaction/summary/truncation is fail-closed (G3 open
# deferral: zero guessed compaction schema). Matched case-insensitively as a
# substring so an unknown `*_COMPACT*` / `*_SUMMARY*` / `*TRUNC*` variant cannot
# slip through silently.
_COMPACTION_KEYWORDS = ("COMPACT", "SUMMARY", "TRUNC")


class TranscriptError(RuntimeError):
    """Loud fail-closed refusal (missing file, unreadable boundary, unmapped
    compaction/summary step, missing token field)."""


def _epoch(ts) -> float:
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _bound(s: str, limit: int = TEXT_BOUND_CHARS) -> str:
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n[truncated at {limit} chars by ag_transcript adapter]"


def _is_compaction_type(step_type) -> bool:
    t = str(step_type or "").upper()
    return any(k in t for k in _COMPACTION_KEYWORDS)


# ── user-turn extraction (metadata envelope stripping + < injection guard) ───

def _strip_metadata_envelopes(text: str) -> str:
    """Remove <ADDITIONAL_METADATA>…</…> and <USER_SETTINGS_CHANGE>…</…> blocks.

    These are system-authored envelopes appended to a USER_INPUT payload; they
    are not human text and must never be counted as turn content. Removed by a
    simple balanced-tag scan (the tags do not nest in Antigravity output)."""
    out = text
    for tag in _METADATA_TAGS:
        open_t = f"<{tag}>"
        close_t = f"</{tag}>"
        while True:
            i = out.find(open_t)
            if i < 0:
                break
            j = out.find(close_t, i + len(open_t))
            if j < 0:
                # unterminated envelope: drop from the open tag to end
                out = out[:i]
                break
            out = out[:i] + out[j + len(close_t):]
    return out


def _user_text(content) -> str:
    """Real human turn text from a USER_INPUT payload.

    Unwraps `<USER_REQUEST>…</USER_REQUEST>`, strips metadata envelopes, and
    applies the `<`-injection guard: text that still begins with `<` after
    unwrapping is an injected/system artefact, NOT a human turn -> "".
    """
    if not isinstance(content, str):
        return ""
    text = content
    i = text.find(_USER_REQUEST_OPEN)
    if i >= 0:
        j = text.find(_USER_REQUEST_CLOSE, i + len(_USER_REQUEST_OPEN))
        if j >= 0:
            text = text[i + len(_USER_REQUEST_OPEN):j]
        else:
            text = text[i + len(_USER_REQUEST_OPEN):]
    text = _strip_metadata_envelopes(text).strip()
    if not text or text.startswith("<"):
        return ""
    return text


# ── content rendering (Hermes exchange-text parity) ──────────────────────────

def _render_tool_calls(tool_calls) -> str:
    parts = []
    for tc in tool_calls or []:
        if not isinstance(tc, dict):
            continue
        name = tc.get("name")
        args = tc.get("args")
        try:
            arg_s = json.dumps(args, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            arg_s = str(args)
        parts.append(f"tool_use {name}: {_bound(arg_s)}")
    return "\n".join(parts)


def _render_planner(step: dict) -> str:
    """PLANNER_RESPONSE -> exchange text: thinking, tool_calls, final reply."""
    parts = []
    thinking = step.get("thinking")
    if isinstance(thinking, str) and thinking:
        parts.append("thinking: " + _bound(thinking))
    tc = _render_tool_calls(step.get("tool_calls"))
    if tc:
        parts.append(tc)
    # final assistant reply: `content` is the locked field; `response` is inert
    # fallback only when `content` is absent entirely.
    if "content" in step and step.get("content") is not None:
        reply = str(step.get("content"))
    else:
        reply = str(step.get("response") or "")
    if reply:
        parts.append(_bound(reply))
    return "\n".join(parts)


def _render_generic(step: dict) -> str:
    return "tool_result: " + _bound(str(step.get("content") or ""))


def _render_system(step: dict) -> str:
    return "system: " + _bound(str(step.get("content") or ""))


# ── per-fire read memo ───────────────────────────────────────────────────────
# Keyed on (resolved_path, mtime_ns, size): one fire = one atomic file read
# across VaultHook's separate load_turns / load_messages calls; a changed file
# (growth, new step) re-reads. Callers treat the returned doc as read-only.

_CACHE: dict[str, tuple] = {}


def transcript_identity(transcript_path, session_id: str = "") -> str:
    """The stable per-session identity for a transcript path.

    Antigravity's real layout is `<brain>/<conversationId>/.system_generated/
    logs/transcript_full.jsonl`, so the stable id is the conversationId (the
    brain-directory name), NOT the file stem (`transcript_full` would collide
    across every session). When the path is the real layout, return the
    conversationId; otherwise return the supplied session_id (fixtures/tests),
    else the file stem. The probe delegates to this one helper so the pin
    registry, the INDEX `session_uuid`, and the gate all agree by construction.
    """
    p = Path(transcript_path).resolve()
    parts = p.parts
    for marker in (".system_generated",):
        if marker in parts:
            i = parts.index(marker)
            if i >= 1:
                return parts[i - 1]
    return str(session_id) if session_id else p.stem


def last_assistant_text(window_bytes: bytes) -> str:
    """Last non-whitespace assistant reply inside a transcript byte window.

    Antigravity emits `PLANNER_RESPONSE` rows carrying the assistant text in
    `content` (with `response` and `thinking` as inert fallbacks), NOT Command
    Code's `{"type": "message", "message": {"role": "assistant"}}` shape that
    `cc_seat_state.last_assistant_text` parses. Reading the window through the
    Command Code parser therefore always yields "" for Antigravity sessions and
    every Duty B STATE note carried an empty TODO trail (defect D6).

    Selection law: the LAST row whose `content`/`response`/`thinking` is a
    non-whitespace string wins; earlier rows are superseded. Whitespace-only
    replies are skipped in selection (cc_seat_state parity) but the stored text
    stays verbatim. Malformed lines are ignored, never fatal.
    """
    tail = ""
    for line in window_bytes.splitlines():
        try:
            step = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(step, dict) or step.get("type") != "PLANNER_RESPONSE":
            continue
        for field in ("content", "response", "thinking"):
            val = step.get(field)
            if isinstance(val, str) and val.strip():
                tail = val
                break
    return tail


def resolve_transcript(transcript_path) -> Path:
    """Prefer the sibling `transcript_full.jsonl` when present and readable.

    Handles both real Antigravity layout (`transcript.jsonl` /
    `transcript_full.jsonl` bare names) and prefixed fixture names
    (`X.transcript.jsonl` / `X.transcript_full.jsonl`). The sibling is chosen
    only when it exists as a regular file; otherwise the given path stands."""
    p = Path(transcript_path)
    if p.name.endswith("transcript_full.jsonl"):
        return p
    if p.name.endswith("transcript.jsonl"):
        sib = p.with_name(p.name[: -len("transcript.jsonl")] + "transcript_full.jsonl")
        if sib.is_file() and sib != p:
            return sib
    return p


def load_store(session_id: str, db_path) -> dict:
    """Full Antigravity store read (memoized per fire cycle). See _CACHE law."""
    path = resolve_transcript(db_path)
    st = path.stat()
    key = str(path)
    hit = _CACHE.get(key)
    if hit and hit[0] == (st.st_mtime_ns, st.st_size):
        return hit[1]
    doc = _load_store_uncached(session_id, path)
    _CACHE.clear()
    _CACHE[key] = ((st.st_mtime_ns, st.st_size), doc)
    return doc


def _load_store_uncached(session_id: str, path: Path) -> dict:
    """Full read: canonical Hermes rows + bridge structures. Read-only open."""
    if not path.is_file():
        raise TranscriptError(f"transcript not found: {path}")

    messages: list[dict] = []
    turns: list[dict] = []
    texts: dict[int, str] = {}
    readings: list[dict] = []
    malformed = 0
    next_id = 0
    last_assistant = ""
    subagent_tool_uses = 0
    model = None
    line_end_offsets: list[int] = []
    unknown_types: list[str] = []

    # Read bytes once, decode per line, track end offsets (read-only).
    with open(path, "rb") as f:
        off = 0
        raw_lines = f.readlines()
    for raw in raw_lines:
        off += len(raw)
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            step = json.loads(line)
        except ValueError:
            malformed += 1
            continue
        stype = step.get("type")
        # FAIL-CLOSED on any compaction/summary/truncation step type (G3 open
        # deferral posture: zero guessed compaction schema).
        if _is_compaction_type(stype):
            raise TranscriptError(
                f"unrecognized compaction/summary step type {stype!r} "
                f"(step_index={step.get('step_index')}) — G3 mapping is an OPEN "
                f"DEFERRAL; ag_transcript fails closed rather than guess a schema")
        if stype not in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "SYSTEM_MESSAGE"):
            # Unknown non-compaction step: do not consume an id, but record the
            # type per Plan 002 §3.2 so an unmapped-but-harmless step is never
            # silently invisible.
            unknown_types.append(str(stype))
            continue

        next_id += 1
        ts = _epoch(step.get("created_at"))
        line_end_offsets.append(off)

        # Canonical row-state flag: a step carrying an explicit boolean
        # ``active: false`` has LEFT the active context window (canonical
        # Hermes active=0 row). It is NOT a compaction boundary (csum stays 0);
        # the frozen delta-eviction path consumes it as such. Real Antigravity
        # transcripts carry no such field (all rows stay active), so this never
        # alters their mapping; synthetic G2 fixtures use it to encode
        # "left the active window" without inventing a compaction schema.
        active = 0 if step.get("active") is False else 1

        if stype == "USER_INPUT":
            content = _user_text(step.get("content"))
            messages.append({"id": next_id, "content": content,
                             "active": active, "compacted": 0, "csum": 0})
            texts[next_id] = content
            if content:
                turns.append({"msg_id": next_id, "ts": ts, "text": content})
            continue

        if stype == "PLANNER_RESPONSE":
            content = _render_planner(step)
            messages.append({"id": next_id, "content": content,
                             "active": active, "compacted": 0, "csum": 0})
            texts[next_id] = content
            last_assistant = content
            if step.get("model"):
                model = step.get("model")
            for tc in step.get("tool_calls") or []:
                if isinstance(tc, dict) and str(tc.get("name") or "").lower() in (
                        "invoke_subagent", "subagent", "agent", "task"):
                    subagent_tool_uses += 1
            if "input_tokens" not in step or step.get("input_tokens") is None:
                raise TranscriptError(
                    "PLANNER_RESPONSE.input_tokens missing "
                    f"(step_index={step.get('step_index')}) — inclusive token "
                    "basis is unmeasurable; fail-closed, never fabricated")
            readings.append({
                "ts": ts,
                "step_index": step.get("step_index"),
                "model": step.get("model"),
                "line_end_offset": off,
                "inputTokens": int(step.get("input_tokens") or 0),
                "outputTokens": int(step.get("output_tokens") or 0),
                "cacheReadTokens": int(step.get("cache_read_tokens") or 0),
                "cacheWriteTokens": 0,
                "cost_usd": None,
            })
            continue

        if stype == "GENERIC":
            content = _render_generic(step)
            messages.append({"id": next_id, "content": content,
                             "active": active, "compacted": 0, "csum": 0})
            texts[next_id] = content
            continue

        # SYSTEM_MESSAGE
        content = _render_system(step)
        messages.append({"id": next_id, "content": content,
                         "active": active, "compacted": 0, "csum": 0})
        texts[next_id] = content

    return {
        "session_id": session_id,
        "transcript_path": str(path),
        "messages": messages,
        "turns": turns,
        "texts": texts,
        "readings": readings,
        "meta": {},
        "entry_count": next_id,
        "malformed_lines": malformed,
        "last_assistant": last_assistant,
        "subagent_tool_uses": subagent_tool_uses,
        "model": model,
        "unknown_types": unknown_types,
    }


# ── Duty B inclusive token basis ─────────────────────────────────────────────

def inclusive_series(doc: dict) -> list[dict]:
    """Duty B reading series on the inclusive basis.

    ``inputTokens`` is set to the INCLUSIVE value (input_tokens +
    cache_read_tokens) so the frozen seat75k / cc_seat_state math — which reads
    ``reading["inputTokens"]`` as the cache-inclusive context size (Hermes
    parity) — operates on the correct number. The full decomposition is kept
    alongside (basis string "inclusive-inputTokens")."""
    out = []
    for r in doc["readings"]:
        inc = r["inputTokens"] + (r["cacheReadTokens"] or 0)
        out.append({
            "ts": r["ts"],
            "step_index": r["step_index"],
            "model": r["model"],
            "line_end_offset": r["line_end_offset"],
            "inputTokens": inc,
            "inclusive_inputTokens": inc,
            "fresh_input_tokens": r["inputTokens"],
            "cacheReadTokens": r["cacheReadTokens"],
            "outputTokens": r["outputTokens"],
            "cacheWriteTokens": r["cacheWriteTokens"],
            "cost_usd": r["cost_usd"],
            "basis": "inclusive-inputTokens",
        })
    return out


def inclusive_token_trace(session_id: str, db_path) -> list[int]:
    """The inclusive_inputTokens values in reading order (G3 reproduction)."""
    return [r["inclusive_inputTokens"] for r in inclusive_series(load_store(session_id, db_path))]


# ── store_dispatch adapter surface (exact Hermes shapes) ─────────────────────

def load_turns(session_id: str, db_path) -> list[dict]:
    """Real user turns: [{msg_id, ts, text}] — source.load_turns parity."""
    return [{"msg_id": t["msg_id"], "ts": t["ts"], "text": t["text"]}
            for t in load_store(session_id, db_path)["turns"]]


def load_messages(session_id: str, db_path) -> list[dict]:
    """Canonical message rows: [{id, content, active, compacted, csum}]."""
    return load_store(session_id, db_path)["messages"]
