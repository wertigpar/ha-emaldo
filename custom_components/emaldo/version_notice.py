"""Vendor app-version gate notices (app 3.0.1 alignment).

Kept free of Home Assistant imports so it can be unit-tested directly.

The vendor publishes its minimum app version through
``/domain/getappversionstate/``. Nothing in our request path sends the reported
app version, so the gate is advisory for this integration: we log it and never
block setup on it.
"""

from __future__ import annotations

from typing import Any


# App versions that were shipped as the integration default at some point.
# The config-entry v4 migration rewrites only these, so a deliberately pinned
# version survives the upgrade.
STALE_APP_VERSIONS = frozenset(
    {
        "2.8.1",
        "2.8.2",
        "2.8.3",
        "2.8.4",
        "2.8.5",
        "2.8.6",
        "2.8.7",
        "2.8.8",
        "3.0.0",
    }
)


def migrated_app_version(value: str | None, current: str) -> str | None:
    """Return the version to store during migration, or None to keep it."""
    if value is not None and value in STALE_APP_VERSIONS:
        return current
    return None


def version_notice(info: Any) -> str | None:
    """Return a warning line for the vendor version gate, or None."""
    if not isinstance(info, dict):
        return None
    latest = info.get("version")
    if not isinstance(latest, str) or not latest:
        return None
    try:
        must = int(info.get("must") or 0)
    except (TypeError, ValueError):
        must = 0
    if must == 1:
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
