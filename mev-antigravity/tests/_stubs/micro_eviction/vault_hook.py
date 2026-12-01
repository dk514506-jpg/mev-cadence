"""VaultHook seam shim (structural only).

This is NOT a reimplementation of the frozen slicing law. It exists so the
bridge worker can be constructed and its wiring (construct-and-call, writer /
mechanism stamping) exercised hermetically when the real micro-eviction package
is not installed. The report shape mirrors the fields the bridge reads.
"""
from __future__ import annotations

CADENCE_START_TURN = 6


class VaultHook:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def on_sync_turn(self, user_content, assistant_content, session_id=None):
        return {
            "budget": 0,
            "fallback_rate": 0.0,
            "breaker": {"open": False},
            "write_accounting": {"write": 0, "skip": 0, "hold": 0},
            "injection_budget_chars": 0,
            "support_basis": "shim",
            "fired": False,
            "evicted": False,
            "event": "noop",
            "reason": "below-cadence-threshold",
            "turn_ordinal": 0,
            "slices": [],
            "records_total": 0,
            "staged_writes": 0,
        }
