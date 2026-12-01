"""Minimal stand-in for the external micro-eviction cadence package.

The real micro-eviction program is a separate install-time dependency; when it
is not present the bridge package's own test suite must still run hermetically.
These shims implement ONLY the narrow surface agy_mev_bridge/_check_bridge touch
at import and fire time. They do not re-implement the frozen slicing law.
"""
