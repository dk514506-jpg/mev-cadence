"""Store-dispatch shim: the additive .jsonl seam registration surface."""
from __future__ import annotations

_REGISTRY: dict = {}


def register(ext: str, *, load_turns=None, load_messages=None) -> None:
    _REGISTRY[ext] = {"load_turns": load_turns, "load_messages": load_messages}


def get(ext: str):
    return _REGISTRY.get(ext)
