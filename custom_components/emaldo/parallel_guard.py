"""Parallel-home ("multi-unit") helpers — issue #88.

Deliberately free of Home Assistant imports so the detection logic and the
schedule guards can be tested without the HA runtime, and so the coordinator
can import this during setup without pulling extra modules in.

Two concerns live here because they answer the same question from opposite
sides: *is this home a parallel install*, and *what must a schedule write say
about it*.
"""

from __future__ import annotations

from typing import Any

from .emaldo_lib.const import valid_marker_pair


def count_home_units(domain_data: Any, home_id: str | None) -> int:
    """Return how many units HA sees for *home_id* across all entries.

    *domain_data* is ``hass.data["emaldo"]``. Mirrors
    ``EmaldoParallelStatusSensor._home_unit_count``; used as the parallel-home
    signal when the backend under-reports ``unit_count`` (issue #88: a verified
    two-unit home reported ``unit_count`` 1 while naming a master), so it must
    never raise and must treat anything unreadable as one unit.
    """
    if not isinstance(domain_data, dict) or home_id is None:
        return 1
    total = 0
    for value in domain_data.values():
        if not isinstance(value, dict) or "devices" not in value:
            continue
        devs = value.get("devices") or []
        if not devs:
            continue
        first_dev = devs[0] or {}
        power = first_dev.get("power")
        if getattr(power, "home_id", None) == home_id:
            total += len(devs)
    return max(total, 1)


def is_parallel_home(
    master_bmt: dict | None, domain_data: Any, home_id: str | None
) -> bool:
    """Return True when this home runs more than one unit.

    The backend's ``unit_count`` is deliberately **not** consulted. It is
    ``len(bmt_models)`` from the master-BMT answer, which counts battery
    modules rather than units: a single-unit Power Core with three
    BK-CL015 modules reported 3 (#94), while a two-unit home whose units
    share a model reported 1 (#88). The only reliable unit count is the
    number of units HA has for this home.

    ``master_bmt`` stays the gate — a home the backend names no master for is
    never treated as parallel, so a stale second config entry cannot flip
    this on.
    """
    if not master_bmt:
        return False
    try:
        return count_home_units(domain_data, home_id) > 1
    except Exception:  # noqa: BLE001 - detection must never break a poll
        return False


def cached_range_markers(coord: Any) -> tuple[int, int] | None:
    """Return the coordinator's last-known ``(emergency, smart)`` range markers.

    ``set_scheduled_mode`` must put a smart/emergency pair on the wire even
    when the caller omits them, because opcode 0x19 always carries both. The
    0x5B read is the preferred source, but it does not always answer (issue
    #88: it answered on the same home minutes later), so fall back to the
    markers the integration already holds from the 0x1B override snapshot
    instead of refusing to write. Returns *None* when the snapshot holds no
    usable pair — guessing could silently move the user's reserve band.
    """
    ov = (getattr(coord, "data", None) or {}).get("overrides") or {}
    low = ov.get("low_marker")
    high = ov.get("high_marker")
    if low is None or high is None:
        return None
    try:
        low_i, high_i = int(low), int(high)
    except (TypeError, ValueError):
        return None
    if not valid_marker_pair(low_i, high_i):
        return None
    return low_i, high_i


def parallel_schedule_warning(coord: Any) -> str | None:
    """Return the parallel-home limitation text, or *None* on a single unit.

    Schedule writes go out per device (0x1A / 0x19). On a parallel home the
    cluster master re-applies its own family plan afterwards, so the relay
    accepts the write and the app still shows AI mode (issue #88).
    Cluster-scoped writes are not implemented, so say so at write time rather
    than let the user conclude the call was ignored.
    """
    parent = getattr(coord, "_parent", None) or coord
    try:
        multi = bool(getattr(parent, "is_multi_unit", False))
    except Exception:  # noqa: BLE001 - never block a write on a probe
        multi = False
    if not multi:
        return None
    device_id = getattr(coord, "device_id", None) or getattr(
        parent, "device_id", "?"
    )
    return (
        "Parallel home (#88): this schedule was written for device %s only. "
        "The cluster master may re-apply the family plan, so the Emaldo app "
        "can still show AI mode. Cluster-scoped schedule writes are not "
        "supported yet." % (device_id,)
    )


def log_parallel_schedule_notice(coord: Any, logger: Any) -> None:
    """Log the parallel-home limitation once for this write, if it applies.

    Logged at INFO: the per-device write is the documented, expected behaviour
    until cluster-scoped writes exist, so it must not be raised as a fault.
    """
    msg = parallel_schedule_warning(coord)
    if msg:
        logger.info("%s", msg)
