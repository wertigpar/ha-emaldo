"""Vendor app-version gate notices (app 3.0.1 alignment).

Kept free of Home Assistant imports so it can be unit-tested directly.

The vendor publishes its minimum app version through
``/domain/getappversionstate/``. Nothing in our request path sends the reported
app version, so the gate is advisory for this integration: we log it and never
block setup on it.
"""

from __future__ import annotations

from typing import Any


def version_notice(info: dict[str, Any] | None) -> str | None:
    """Return a warning line for the vendor version gate, or None."""
    if not isinstance(info, dict):
        return None
    latest = info.get("version")
    if not isinstance(latest, str) or not latest:
        return None
    if info.get("must") == 1:
        return (
            "Emaldo app version gate: the vendor marks %s as mandatory — "
            "handshakes may stop working for older clients; update "
            "DEFAULT_APP_VERSION (integration reports it only in this check)"
            % latest
        )
    if info.get("up_to_date") is False:
        return (
            "Emaldo app version gate: reporting an older version than the "
            "vendor's latest (%s); not mandatory yet" % latest
        )
    return None
