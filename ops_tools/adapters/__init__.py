"""Read-only built-in tool adapters.

Every adapter returns a small, explicitly shaped payload.  Full model rows are
never returned: that keeps output schemas strict, prevents accidental secret
disclosure and avoids coupling the intelligence layer to storage internals.
"""
