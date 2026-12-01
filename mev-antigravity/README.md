# mev-antigravity

An Antigravity plugin that runs a **rolling micro-eviction cadence** and a
**75k seat-state mirror** over Antigravity conversation transcripts — by
*bridging into* an external `micro-eviction` program rather than forking it.

The plugin registers one `Stop` lifecycle hook. At every execution-loop
termination the hook detaches a worker that reads the session transcript
read-only, feeds it to the frozen cadence machinery, and records fire evidence
and state notes. It never rewrites the transcript, never weakens the cadence
rules, and never fabricates a compaction schema.

---

## Architecture — "bridge, not fork"

One worker, two duties, two triggers:

| Duty | Trigger | What it does |
|------|---------|--------------|
| **C — cadence** | `Stop` (default) or `watcher` | Runs the frozen `micro-eviction` rolling cadence (`extract_slices -> capture_slice`) over the Antigravity transcript. The T>=6 turn gate, breaker, cursor and grant law live inside the program and are reused verbatim — the bridge only constructs and calls. |
| **B — 75k mirror** | same worker | Computes 75k seat-state crossings from the merged main + referenced-sub-agent reading series, writing a legible STATE note, a content-addressed slice sidecar, an INDEX row and a `log.md` entry. |

Design discipline carried through every code path:

- **Single-flight** per session (non-blocking `flock` on a per-session lock file).
- **Off-switches** for both duties (see below). Both off => zero writes, not even telemetry.
- **Grant-gated staging.** The grant is read *directly* from a charge document
  (`authorization.live_grant(charge_path)`), never from a standing stamp and
  never from an ambient posture environment variable. Before a grant the worker
  runs **capture-only** (`sandbox-only`, zero staged writes).
- **Never-construct-a-writer.** The memory writer is an injected `service_factory`
  seam. When it is `None` (or config leaves it `null`) the worker reports
  `not-bound` and builds no writer, even under an active grant.
- **Read-only transcripts.** `ag_transcript.py` opens transcripts read-only and
  never touches their mtime or inode.
- **Structured sub-agent detection.** A session is treated as a child only when a
  parent transcript references it through a structured `invoke_subagent`
  tool-call or a subagent tool-result. A session id that merely appears in prose
  never creates a false parent/child link.

The transcript adapter maps Antigravity's `transcript_full.jsonl` step records
(`USER_INPUT`, `PLANNER_RESPONSE`, `GENERIC`, `SYSTEM_MESSAGE`) onto the store
shapes the cadence program expects, and computes the **inclusive** token basis
(`input_tokens + cache_read_tokens`) so the 75k math sees the true context size.

---

## Prerequisites

- **Python 3.10+** (stdlib only for the hook trigger).
- **Antigravity CLI or IDE** (`agy`), with the plugin system enabled.
- The external **`micro-eviction` cadence package** (provides `micro_eviction.*`
  and the frozen cadence program).
- Optional: an **Engraphis** runtime, reachable through an injected
  `service_factory`, if you want staged memory writes (Duty C / Duty B staging).

The bridge scripts resolve their siblings from their own location, so the
`scripts/` directory can be relocated as a unit.

---

## Installation

1. Copy this repository into the Antigravity plugin directory:

   ```sh
   cp -r mev-antigravity ~/.gemini/config/plugins/mev-antigravity
   ```

2. Validate the plugin structure:

   ```sh
   agy plugin validate ~/.gemini/config/plugins/mev-antigravity --strict
   ```

   Expect a clean pass with one `hooks` component detected.

3. Enable it explicitly (shipped `disabled: true`):

   ```sh
   agy plugin enable mev-antigravity
   ```

4. Copy `config/agy-mev-bridge.sample.json` to a real config location and edit
   the paths (see **Configuration**).

> The plugin ships **disabled** on purpose. Nothing runs until you configure a
> bridge config *and* enable the plugin.

---

## Configuration

The worker requires a JSON config (there are no silent defaults — a missing or
unparseable config exits non-zero and writes nothing).

Config resolution precedence:

1. `AGY_MEV_BRIDGE_CONFIG` (explicit path, highest priority)
2. `<workspace>/.agents/agy-mev-bridge.json`
3. `~/.gemini/config/agy-mev-bridge.json`

Start from `config/agy-mev-bridge.sample.json`. It uses placeholder paths
(`~/mev-bridge/ledgers`, `/path/to/micro-eviction`, `~/.gemini/antigravity*/brain`,
`~/.engraphis/memory.db`, …). Key fields:

| Key | Meaning |
|-----|---------|
| `seat` | Seat label used for state directories. |
| `ledger_dir` | Where per-session ledgers, locks and fire logs are written. |
| `obsidian_root` / `vault_log` | Vault root and the rolling `log.md`. |
| `fire_log` / `seat_fire_log` | Fire-evidence JSONL targets. |
| `charge_path` | The charge document the grant is read from. |
| `campaign_root` / `micro_eviction_root` | Location of the `micro-eviction` program. |
| `tools_root` | Directory holding the seat-state writer module. |
| `brain_roots` | Antigravity brain directories to scan for sessions. |
| `engraphis_db` | Memory DB path used by staging. |
| `service_factory` | Injected writer seam. **`null` by default** (safe pre-grant). Set to `"mev_activation"` to opt into the packaged memory runtime. |

The sample sets `"service_factory": null`, `"mev_vault_hook_off": false`, and
`"agy_seat75k_off": false`.

---

## Off-switches

Both duties can be disabled independently, by environment variable or config key:

| Duty | Environment | Config key |
|------|-------------|------------|
| C — cadence | `MEV_VAULT_HOOK_OFF=1` | `"mev_vault_hook_off": true` |
| B — 75k mirror | `AGY_SEAT75K_OFF=1` | `"agy_seat75k_off": true` |

With **both** engaged the worker writes nothing at all. With one engaged, the
other duty still runs and the disabled duty is named `off-switch` in the fire
record.

---

## Grant-gated staging posture

The worker's posture is one of:

- **`sandbox-only`** — no grant found. Capture-only: zero staged writes.
- **`not-bound`** — grant found but `service_factory` is `None`. The worker
  refuses to build a writer; zero staged writes. It never self-constructs a
  writer, even under an active grant.
- **`active`** — grant found and a `service_factory` is injected. Staged writes
  go to the configured staging workspace with `trusted=False`.
- **`bound-dry-run`** — reported only by `--dry-run` under an active grant when
  a `service_factory` is injected or configured as `"mev_activation"`. The
  dry-run never *invokes* the factory: zero subprocess spawns and zero DB opens,
  it only computes postures and pending counts.

The posture is derived strictly from the charge document through
`live_grant(charge_path)`. An ambient environment flag cannot promote a session.

### Opt-in `service_factory` binding

By default `config/agy-mev-bridge.sample.json` ships `"service_factory": null`,
and a `null` (or omitted) value never resolves or constructs a writer. To bind
the packaged memory runtime, set:

```json
"service_factory": "mev_activation"
```

When (and only when) `service_factory` is `"mev_activation"` **and** the run is
not `--dry-run`, the worker resolves the runtime, pins its DB path from the
bridge config's `engraphis_db`, and constructs the service. Every constructed
service is closed in a `finally:` block on worker exit (best-effort teardown) so
no long-lived memory-worker subprocess is leaked after a fire. `--dry-run` never
resolves or constructs the service.

Staged writes preserve the charge's `trusted=False` provenance: at the client
seam the worker rewrites `agent` / `intent_api` ingest sources to a bridge-owned
source label so the runtime's provenance pass does not auto-promote them to
`trusted=True` before an explicit trust-flip promotion.

### I3 single-owner rule — this plugin never declares `induction.ownership`

Ownership of a memory workspace is an **external runtime** concern (Engraphis /
the seat-state writer), not a plugin concern. `mev-antigravity` therefore
**never declares `induction.ownership`** in any config, manifest, or script.
Ownership is supplied, if at all, through the injected `ownership_fn` seam at
runtime. This keeps a single owner of the declaration and avoids two writers
disagreeing about who owns a workspace. (This paragraph is explanatory prose
only; no `induction` / `ownership` key appears in any shipped config or
manifest.)

---

## Verification

Read-only mechanical gate (recomputes expected artifacts from the transcript via
the seam and compares against disk — every defect is named):

```sh
python3 scripts/agy_check_bridge.py cadence --config <cfg> --sid <id> --transcript <path>
python3 scripts/agy_check_bridge.py duty-b  --config <cfg>
```

Exit `0` = pass, `1` = a named invariant is broken, `2` = invalid config.

Hermetic test suite:

```sh
cd /tmp && env -u PYTHONPATH pytest /path/to/mev-antigravity/tests -q
```

The suite is self-contained: it uses synthetic fixtures plus minimal in-tree
stubs for the external `micro-eviction` / seat-state modules, so it needs no
live install.

---

## Known limitations

- **Compaction mapping is an open deferral.** There is no finalized Antigravity
  compaction schema, so any step type naming a compaction / summary / truncation
  is **fail-closed** with a `TranscriptError`. The adapter never guesses a
  schema; it stops and names the field rather than silently mis-mapping.
- **Missing `input_tokens` fails closed.** A `PLANNER_RESPONSE` without
  `input_tokens` raises rather than fabricating a token count.
- **Sub-agent attribution is reference-based.** Only child sessions explicitly
  referenced by a parent through a structured `invoke_subagent` / subagent
  tool-result are rolled up; a spawning tool-call with no discoverable child is
  reported as `main-only-gap-named`, never guessed. Prose mentions of a session
  id never create a false parent/child link.

---

## Disabling / rollback

```sh
agy plugin disable mev-antigravity
```

For a lighter-touch stop without unloading the plugin, engage the off-switches
above (`MEV_VAULT_HOOK_OFF` / `AGY_SEAT75K_OFF`, or the matching config keys).
Disabling the plugin stops new fires; existing ledgers, sidecars and state notes
remain on disk and readable.

---

## License

MIT — see [LICENSE](LICENSE).
