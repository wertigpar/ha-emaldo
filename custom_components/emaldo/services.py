"""Service handlers for Emaldo override commands."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv

from .emaldo_lib.const import (
    SLOT_NO_OVERRIDE,
    DEFAULT_MARKER_HIGH,
    DEFAULT_MARKER_LOW,
    encode_override_action,
    valid_marker_pair,
)
from .emaldo_lib.e2e import (
    EV_MODE_SCHEDULED,
    RESERVE_MODE_SCHEDULED,
    SCHEDULE_ACTIONS,
    SLOT_NEITHER,
    describe_slot,
    encode_schedule_day,
    read_reserve_mode_config,
    set_ev_charging_mode_smart,
    set_reserve_mode,
)
from .emaldo_lib.exceptions import (
    EmaldoAuthError,
    EmaldoConnectionError,
    EmaldoE2EError,
)

from .cloud_export import EXPORT_DIR, build_export, write_export
from .const import DOMAIN
from .parallel_guard import cached_range_markers, log_parallel_schedule_notice

_LOGGER = logging.getLogger(__name__)

# Valid action names for set_slot_range
VALID_ACTIONS = [
    "charge-low",
    "charge-high",
    "charge-100",
    "idle",
    "discharge-low",
    "discharge-high",
    "clear",
]

SERVICE_SET_SLOT_RANGE = "set_slot_range"
SERVICE_APPLY_BULK_SCHEDULE = "apply_bulk_schedule"
SERVICE_RESET_TO_INTERNAL = "reset_to_internal"
SERVICE_REFRESH_SCHEDULE = "refresh_schedule"
SERVICE_SET_EV_SCHEDULE = "set_ev_schedule"
SERVICE_BACKFILL_SOLAR = "backfill_solar"
SERVICE_SET_BATTERY_RANGE = "set_battery_range"
SERVICE_SET_SCHEDULED_MODE = "set_scheduled_mode"
SERVICE_EXPORT_CLOUD_IDENTITY = "export_cloud_identity"

# Shared by set_ev_schedule and set_scheduled_mode: lists of hour integers 0-23
# when the feature is active. Empty list or omitted key means "no hours selected".
_SCHEMA_HOUR_LISTS = {
    vol.Optional("weekdays", default=list): vol.All(
        [vol.All(int, vol.Range(min=0, max=23))],
    ),
    vol.Optional("weekend", default=list): vol.All(
        [vol.All(int, vol.Range(min=0, max=23))],
    ),
}


def _hours_to_slots(hours: list[int]) -> list[int]:
    """Expand a list of hour integers 0-23 into 24 per-hour 0/1 flags.

    For set_ev_schedule, whose hours are packed into a bitmap where 1 simply means
    "active". Scheduled mode does not use this: an hour there carries a target
    percentage, so it goes through encode_schedule_day instead.
    """
    slots = [0] * 24
    for h in hours:
        slots[h] = 1
    return slots


SCHEMA_SET_BATTERY_RANGE = vol.Schema(
    {
        vol.Required("smart_pct"): vol.All(int, vol.Range(min=0, max=100)),
        vol.Required("emergency_pct"): vol.All(int, vol.Range(min=0, max=100)),
        vol.Optional("enable", default=True): cv.boolean,
        vol.Optional("device_id"): cv.string,
    }
)

# An hour is either one of the named actions or an int: positive charges up to
# N%, negative discharges down to N%. Named actions follow the battery range,
# which matters because that range changes.
_SLOT_ACTION = vol.Any(
    vol.In(SCHEDULE_ACTIONS),
    vol.All(vol.Coerce(int), vol.Range(min=-100, max=100)),
)

#: ``{hour: action}``. YAML gives string keys, so coerce.
_SCHEMA_HOUR_ACTIONS = vol.Schema(
    {vol.All(vol.Coerce(int), vol.Range(min=0, max=23)): _SLOT_ACTION}
)

SCHEMA_SET_SCHEDULED_MODE = vol.Schema(
    {
        # One action per hour, so discharge and per-hour targets are
        # expressible. The device stores a target percentage per hour, not a
        # flag. Hours left out are "neither".
        vol.Optional("weekday_hours"): _SCHEMA_HOUR_ACTIONS,
        vol.Optional("weekend_hours"): _SCHEMA_HOUR_ACTIONS,

        # Deliberately no defaults: omitted means "leave the battery range as it
        # is", which the handler resolves by reading the device. Defaulting here
        # would silently reset a range the user set via set_battery_range, because
        # smart/emergency ride along on every 0x19 write.
        vol.Optional("smart_pct"): vol.All(int, vol.Range(min=0, max=100)),
        vol.Optional("emergency_pct"): vol.All(int, vol.Range(min=0, max=100)),

        # With sync on the device discards the weekend array entirely and the app
        # derives the weekend from the weekday. Verified live.
        vol.Optional("sync", default=True): cv.boolean,
        vol.Optional("device_id"): cv.string,
    }
)

SCHEMA_SET_SLOT_RANGE = vol.Schema(
    {
        vol.Required("start_time"): cv.string,
        vol.Required("end_time"): cv.string,
        vol.Required("action"): vol.In(VALID_ACTIONS),
        vol.Optional("high_marker"): vol.All(
            int, vol.Range(min=1, max=100)
        ),
        vol.Optional("low_marker"): vol.All(
            int, vol.Range(min=1, max=100)
        ),
        vol.Optional("battery_range_override"): cv.boolean,
        vol.Optional("device_id"): cv.string,
    }
)

SCHEMA_APPLY_BULK_SCHEDULE = vol.Schema(
    {
        vol.Required("slots"): vol.All(
            [vol.All(int, vol.Range(min=0, max=255))],
            vol.Length(min=96, max=96),
        ),
        vol.Optional("high_marker"): vol.All(
            int, vol.Range(min=1, max=100)
        ),
        vol.Optional("low_marker"): vol.All(
            int, vol.Range(min=1, max=100)
        ),
        vol.Optional("battery_range_override"): cv.boolean,
        vol.Optional("device_id"): cv.string,
    }
)

SCHEMA_SET_EV_SCHEDULE = vol.Schema(
    {
        **_SCHEMA_HOUR_LISTS,
        vol.Optional("sync", default=False): cv.boolean,
        vol.Optional("device_id"): cv.string,
    }
)

SCHEMA_EXPORT_CLOUD_IDENTITY = vol.Schema(
    {
        vol.Optional("device_id"): cv.string,
    }
)

SCHEMA_BACKFILL_SOLAR = vol.Schema(
    {
        vol.Optional("days", default=30): vol.All(
            int, vol.Range(min=1, max=90)
        ),
        vol.Optional("device_id"): cv.string,
    }
)

SCHEMA_RESET_TO_INTERNAL = vol.Schema(
    {
        vol.Optional("start_time"): cv.string,
        vol.Optional("end_time"): cv.string,
        vol.Optional("all", default=False): cv.boolean,
        vol.Optional("high_marker"): vol.All(
            int, vol.Range(min=1, max=100)
        ),
        vol.Optional("low_marker"): vol.All(
            int, vol.Range(min=1, max=100)
        ),
        vol.Optional("battery_range_override"): cv.boolean,
        vol.Optional("device_id"): cv.string,
    }
)

SCHEMA_REFRESH_SCHEDULE = vol.Schema(
    {
        vol.Optional("device_id"): cv.string,
    }
)


def _solar_row_total_w(entry: list[Any]) -> float:
        """Return total solar power (W) for one mppt-v2 row.

        Expected modern shape:
            [minute_offset, string1_W, string2_W, string3_W, third_party_W, state]
        Legacy fallback:
            [minute_offset, total_or_single_channel_W]
        """
        if len(entry) >= 5:
                return entry[1] + entry[2] + entry[3] + entry[4]
        if len(entry) >= 2:
                return entry[1]
        return 0


def _time_to_slot(time_val) -> int:
    """Convert time to slot index (0-95). Accepts HH:MM string or datetime.time."""
    import datetime
    if isinstance(time_val, datetime.time):
        h, m = time_val.hour, time_val.minute
    else:
        time_str = str(time_val).strip()
        parts = time_str.split(":")
        if len(parts) < 2:
            raise vol.Invalid(f"Invalid time format: {time_str!r}, expected HH:MM")
        h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise vol.Invalid(f"Invalid time: {h}:{m}")
    return (h * 60 + m) // 15


def _iter_device_sets(entry_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return device coordinator sets for one config entry."""
    return entry_data.get("devices") or [entry_data]


def _get_entry_data(hass: HomeAssistant) -> dict[str, Any]:
    """Return only config-entry data dicts, excluding internal metadata keys starting with '_'.

    Internal keys like ``_device_sessions`` and ``_home_secrets`` are
    stored at the same level as entry data in ``hass.data[DOMAIN]``. All
    iteration over config entries must filter them out to avoid ``KeyError``
    crashes and false-positive warnings.
    """
    return {
        k: v
        for k, v in hass.data.get(DOMAIN, {}).items()
        if not k.startswith("_")
    }


def _get_target_set(
    hass: HomeAssistant,
    *,
    coordinator_key: str,
    device_id: str | None,
) -> dict[str, Any]:
    """Return selected device set or the primary set when device_id is omitted."""
    entries = _get_entry_data(hass)
    if not entries:
        raise ValueError("No Emaldo integration configured")

    if not device_id:
        entry_data = next(iter(entries.values()))
        result = _iter_device_sets(entry_data)[0]
        _LOGGER.debug(
            "_get_target_set: device_id=None, entry_ids=%s, item_keys=%s, has_schedule=%s",
            list(entries), list(result.keys()), "schedule" in result,
        )
        return result

    for entry_data in entries.values():
        for item in _iter_device_sets(entry_data):
            coord = item[coordinator_key]
            if getattr(coord, "device_id", None) == device_id:
                return item

    raise ValueError(f"No Emaldo device found for device_id={device_id!r}")


def _get_coordinator_and_client(
    hass: HomeAssistant,
    *,
    coordinator_key: str = "schedule",
    device_id: str | None = None,
):
    """Get selected coordinator and an authenticated client."""
    target_set = _get_target_set(
        hass,
        coordinator_key=coordinator_key,
        device_id=device_id,
    )
    _LOGGER.debug(
        "_get_coordinator_and_client: key=%s, device_id=%s, target_set_keys=%s, type=%s",
        coordinator_key, device_id, list(target_set.keys()), type(target_set).__name__,
    )
    schedule_coord = target_set[coordinator_key]
    try:
        client = schedule_coord._ensure_client()
    except Exception:
        # Session may be stale — force re-login
        schedule_coord._reset_client()
        client = schedule_coord._ensure_client()
    return schedule_coord, client


def _marker_key(overrides: dict) -> tuple[int, int, bool]:
    """Comparable (high, low, enable) header of an overrides dict."""
    return (
        int(overrides["high_marker"]),
        int(overrides["low_marker"]),
        bool(overrides.get("battery_range_override", False)),
    )


def _confirmed_fresh_markers(
    current: dict | None,
    cached: dict | None,
    reread,
) -> dict | None:
    """Return the fresh read when it may replace the cached markers.

    The cached snapshot is up to one poll interval old, so a Battery Range
    change made in the Emaldo app in that window would be reverted by the
    next override write. A fresh read that differs from the snapshot is
    accepted only when a second read returns the same header: a single
    garbage (but parse-valid) frame still never reaches a write (#72).
    """
    if not current or current is cached:
        return None  # no fresh read (the caller fell back to the snapshot)
    if not cached or cached.get("high_marker") is None \
            or cached.get("low_marker") is None:
        return None  # nothing to compare against; normal fallback applies
    try:
        key = _marker_key(current)
        if not valid_marker_pair(key[1], key[0]) or key == _marker_key(cached):
            return None
        second = reread()
        if second and _marker_key(second) == key:
            _LOGGER.info(
                "Battery Range changed on the device (high=%d%%, low=%d%%); "
                "using it instead of the cached markers",
                key[0], key[1],
            )
            return current
    except (EmaldoE2EError, EmaldoConnectionError, KeyError, TypeError,
            ValueError):
        return None
    _LOGGER.debug(
        "Fresh override markers %s not confirmed by a second read; "
        "keeping the cached markers", key,
    )
    return None


def _resolve_markers(
    coord,
    current: dict | None,
    high: int | None,
    low: int | None,
    bro: bool | None,
    *,
    reread=None,
) -> tuple[int, int, bool]:
    """Resolve omitted override markers for a write (#72).

    Priority: caller-supplied values → a fresh read confirmed by a second
    read (``reread``) → the coordinator's last validated snapshot → the
    fresh read → hard-coded defaults. An unconfirmed fresh read is only
    consulted when the snapshot has no markers, because echoing a read's
    markers straight back into a write lets a garbage (but parse-valid)
    frame silently rewrite the battery reserve range on the next override.

    When the caller supplies only one marker and it conflicts with the
    resolved other one, the resolved one is moved to keep ``low <= high``;
    otherwise the payload would be refused and the write lost.
    """
    cached = None
    if coord is not None and coord.data:
        cached = coord.data.get("overrides")
    high_supplied, low_supplied = high is not None, low is not None
    if reread is not None and (high is None or low is None or bro is None):
        confirmed = _confirmed_fresh_markers(current, cached, reread)
        if confirmed is not None:
            cached = confirmed
    if high is None:
        if cached and cached.get("high_marker") is not None:
            high = int(cached["high_marker"])
        elif current:
            high = int(current["high_marker"])
        else:
            high = DEFAULT_MARKER_HIGH
    if low is None:
        if cached and cached.get("low_marker") is not None:
            low = int(cached["low_marker"])
        elif current:
            low = int(current["low_marker"])
        else:
            low = DEFAULT_MARKER_LOW
    if bro is None:
        if cached and cached.get("battery_range_override") is not None:
            bro = bool(cached["battery_range_override"])
        elif current:
            bro = bool(current.get("battery_range_override", False))
        else:
            bro = False
    if high < low and high_supplied != low_supplied:
        if low_supplied:
            _LOGGER.warning(
                "Requested low marker %d%% is above the device's high marker "
                "%d%%; raising the high marker to match", low, high,
            )
            high = low
        else:
            _LOGGER.warning(
                "Requested high marker %d%% is below the device's low marker "
                "%d%%; lowering the low marker to match", high, low,
            )
            low = high
    return high, low, bro


async def async_handle_set_slot_range(hass: HomeAssistant, call: ServiceCall) -> None:
    """Handle the set_slot_range service call."""
    device_id = call.data.get("device_id")
    start_slot = _time_to_slot(call.data["start_time"])
    end_slot = _time_to_slot(call.data["end_time"])
    action = call.data["action"]
    high = call.data.get("high_marker")
    low = call.data.get("low_marker")
    bro = call.data.get("battery_range_override")

    # Read current overrides, then patch the range
    def _do_override():
        nonlocal high, low, bro
        last_err = None
        last_reason = None
        slots = None
        coord = None
        for attempt in range(3):
            try:
                coord, client = _get_coordinator_and_client(
                    hass, coordinator_key="schedule", device_id=device_id
                )
                hid, did, model = coord.home_id, coord.device_id, coord.device_model
                log_parallel_schedule_notice(coord, _LOGGER)

                current = client.get_overrides(hid, did, model)
                if current is None and coord.data:
                    current = coord.data.get("overrides")

                # Resolve omitted header fields — cache wins over the fresh
                # read so a garbage frame never gets echoed back as a write
                # (#72).
                high, low, bro = _resolve_markers(
                    coord, current, high, low, bro,
                    reread=lambda: client.get_overrides(hid, did, model),
                )

                slot_value = encode_override_action(action, low, high)

                if current:
                    slots = list(current["slots"])
                else:
                    slots = [SLOT_NO_OVERRIDE] * 96

                for i in range(start_slot, min(end_slot, 96)):
                    slots[i] = slot_value

                rt = _get_target_set(
                    hass, coordinator_key="schedule", device_id=device_id,
                )["realtime"]
                if rt._send_override_via_stream(
                    bytes(slots), high_marker=high, low_marker=low,
                    battery_range_override=bro,
                ):
                    _LOGGER.info(
                        "Override set: slots %d-%d = %s", start_slot, end_slot, action
                    )
                    return True
                # Transient relay/device rejection (e.g. status 21204) — reset
                # the session and retry.
                last_reason = rt.stats_override_last_result.get(
                    "failure_reason"
                )
                _LOGGER.debug(
                    "Override not applied (attempt %d/3, reason=%s), retrying",
                    attempt + 1, last_reason,
                )
                coord._reset_client()
            except EmaldoAuthError as err:
                last_err = err
                _LOGGER.debug(
                    "Session expired setting override (attempt %d/3), "
                    "re-authenticating", attempt + 1
                )
                if coord is not None:
                    coord._reset_client()
            except (EmaldoE2EError, EmaldoConnectionError) as err:
                last_err = err
                _LOGGER.debug(
                    "Transient E2E error setting override (attempt %d/3): %s",
                    attempt + 1, err
                )
                if coord is not None:
                    coord._reset_client()
            if attempt < 2:
                time.sleep(1)
        _LOGGER.error(
            "Failed to set override after 3 attempts: %s%s",
            last_err,
            f" (reason={last_reason})" if last_err is None else "",
        )
        # Legacy one-shot fallback (#47 Option C)
        if slots is not None:
            try:
                fb_coord, fb_client = _get_coordinator_and_client(
                    hass, coordinator_key="schedule", device_id=device_id,
                )
                if fb_client.set_override(
                    fb_coord.home_id, fb_coord.device_id, fb_coord.device_model,
                    bytes(slots), high_marker=high, low_marker=low,
                    battery_range_override=bro,
                ):
                    _LOGGER.info("Override set via legacy one-shot fallback")
                    return True
            except Exception:
                _LOGGER.debug("Legacy one-shot fallback also failed")
        return False

    await hass.async_add_executor_job(_do_override)

    # Refresh schedule data
    if device_id:
        target_set = _get_target_set(
            hass, coordinator_key="schedule", device_id=device_id
        )
        await target_set["schedule"].async_request_refresh()
    else:
        entries = _get_entry_data(hass)
        for entry_data in entries.values():
            for item in _iter_device_sets(entry_data):
                sched = item.get("schedule")
                if sched is not None:
                    await sched.async_request_refresh()


async def async_handle_apply_bulk_schedule(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any] | None:
    """Handle the apply_bulk_schedule service call.

    When the caller asks for a response, returns ``{"success",
    "failure_reason", "high_marker", "low_marker"}`` so it can tell an
    accepted schedule from a lost one and see the markers that were sent.
    """
    device_id = call.data.get("device_id")
    slot_values = call.data["slots"]
    high = call.data.get("high_marker")
    low = call.data.get("low_marker")
    bro = call.data.get("battery_range_override")
    outcome: dict[str, Any] = {"failure_reason": None}
    _LOGGER.debug(
        "apply_bulk_schedule called: device_id=%s, data_keys=%s",
        device_id, list(call.data.keys()),
    )

    def _do_bulk():
        nonlocal high, low, bro
        last_err = None
        last_reason = None
        coord = None
        for attempt in range(3):
            try:
                coord, client = _get_coordinator_and_client(
                    hass, coordinator_key="schedule", device_id=device_id
                )
                hid, did, model = coord.home_id, coord.device_id, coord.device_model
                log_parallel_schedule_notice(coord, _LOGGER)

                # Resolve omitted header fields — cache wins over the fresh
                # read so a garbage frame never gets echoed back as a write
                # (#72).
                current = client.get_overrides(hid, did, model)
                if current is None and coord.data:
                    current = coord.data.get("overrides")
                high, low, bro = _resolve_markers(
                    coord, current, high, low, bro,
                    reread=lambda: client.get_overrides(hid, did, model),
                )

                rt = _get_target_set(
                    hass, coordinator_key="schedule", device_id=device_id,
                )["realtime"]
                if rt._send_override_via_stream(
                    bytes(slot_values), high_marker=high, low_marker=low,
                    battery_range_override=bro,
                ):
                    _LOGGER.info(
                        "Bulk override applied (%d slots)", len(slot_values)
                    )
                    return True
                # Transient relay/device rejection (e.g. status 21204) — reset
                # the session and retry.
                last_reason = rt.stats_override_last_result.get(
                    "failure_reason"
                )
                _LOGGER.debug(
                    "Bulk override not applied (attempt %d/3, reason=%s), "
                    "retrying",
                    attempt + 1, last_reason,
                )
                coord._reset_client()
            except EmaldoAuthError as err:
                last_err = err
                _LOGGER.debug(
                    "Session expired applying bulk override (attempt %d/3), "
                    "re-authenticating", attempt + 1
                )
                if coord is not None: coord._reset_client()
            except (EmaldoE2EError, EmaldoConnectionError) as err:
                last_err = err
                _LOGGER.debug(
                    "Transient E2E error applying bulk override "
                    "(attempt %d/3): %s", attempt + 1, err
                )
                if coord is not None: coord._reset_client()
            if attempt < 2:
                time.sleep(1)
        # Legacy one-shot fallback (#47 Option C)
        try:
            fb_coord, fb_client = _get_coordinator_and_client(
                hass, coordinator_key="schedule", device_id=device_id,
            )
            if fb_client.set_override(
                fb_coord.home_id, fb_coord.device_id, fb_coord.device_model,
                bytes(slot_values), high_marker=high, low_marker=low,
                battery_range_override=bro,
            ):
                _LOGGER.info(
                    "Bulk override retries failed (%s%s); applied via "
                    "legacy one-shot fallback",
                    last_err,
                    f" (reason={last_reason})" if last_err is None else "",
                )
                return True
        except Exception:
            _LOGGER.debug("Legacy one-shot fallback also failed")
        _LOGGER.error(
            "Failed to apply bulk override after 3 attempts: %s%s",
            last_err,
            f" (reason={last_reason})" if last_err is None else "",
        )
        outcome["failure_reason"] = (
            f"{type(last_err).__name__}: {last_err}"
            if last_err is not None
            else (last_reason or "unknown")
        )
        return False

    ok = bool(await hass.async_add_executor_job(_do_bulk))

    # Refresh schedule data after applying overrides
    if device_id:
        target_set = _get_target_set(
            hass, coordinator_key="schedule", device_id=device_id
        )
        await target_set["schedule"].async_request_refresh()
    else:
        entries = _get_entry_data(hass)
        for entry_data in entries.values():
            for item in _iter_device_sets(entry_data):
                sched = item.get("schedule")
                if sched is not None:
                    await sched.async_request_refresh()
                else:
                    _LOGGER.warning(
                        "apply_bulk_schedule: item missing 'schedule' key! "
                        "item_keys=%s entry_keys=%s",
                        list(item.keys()), list(entry_data.keys()),
                    )

    if not call.return_response:
        return None
    return {
        "success": ok,
        "failure_reason": None if ok else outcome["failure_reason"],
        "high_marker": high,
        "low_marker": low,
    }


def _reset_one_device(
    hass: HomeAssistant,
    *,
    device_id: str,
    reset_all: bool,
    start_time: str | None,
    end_time: str | None,
    high: int | None,
    low: int | None,
    bro: bool | None,
) -> dict:
    """Reset overrides on a single device (runs in executor).

    Returns a result dict so callers can surface per-device status instead of
    fire-and-forget (beta16o): the previous code gave the caller no feedback,
    so a recurring trigger (automation / repeated button) kept re-firing while
    the E2E stream was in a 21204 death cycle, producing staggered, repeated
    resets that looked like "command didn't take effect". See #47 / JanBaecklund
    beta16n field log.

    On success the override is read back (``get_overrides``) and compared to
    the intended slots, so a relay ACK that didn't actually clear state is
    caught and reported as a failure.
    """
    last_err = None
    last_reason = None
    slots = None
    slot_bytes = None
    for attempt in range(3):
        try:
            coord, client = _get_coordinator_and_client(
                hass, coordinator_key="schedule", device_id=device_id
            )
            hid, did, model = coord.home_id, coord.device_id, coord.device_model

            if reset_all:
                # Resolve omitted header fields — cache wins over the fresh
                # read so a garbage frame never gets echoed back as a write
                # (#72).
                current = client.get_overrides(hid, did, model)
                if current is None and coord.data:
                    current = coord.data.get("overrides")
                high, low, bro = _resolve_markers(
                    coord, current, high, low, bro,
                    reread=lambda: client.get_overrides(hid, did, model),
                )

                slot_bytes = bytes([SLOT_NO_OVERRIDE] * 96)
                rt = _get_target_set(
                    hass, coordinator_key="schedule", device_id=device_id,
                )["realtime"]
                if rt._send_override_via_stream(
                    slot_bytes,
                    high_marker=high, low_marker=low,
                    battery_range_override=bro,
                ):
                    _LOGGER.info(
                        "All overrides reset to internal (device=%s)", did
                    )
                    if _override_readback_ok(client, hid, did, model, slot_bytes):
                        return {
                            "device_id": did, "success": True, "reason": None,
                        }
                    last_reason = "readback_mismatch"
                    _LOGGER.debug(
                        "Reset-all ACK but readback mismatch (attempt %d/3), "
                        "retrying device=%s", attempt + 1, did
                    )
                    coord._reset_client()
                else:
                    last_reason = rt.stats_override_last_result.get(
                        "failure_reason"
                    )
                    _LOGGER.debug(
                        "Reset-all not applied (attempt %d/3, reason=%s), "
                        "retrying device=%s", attempt + 1, last_reason, did
                    )
                    coord._reset_client()
            else:
                # Partial reset — read current, clear the range
                start_slot = _time_to_slot(start_time)
                end_slot = _time_to_slot(end_time)

                current = client.get_overrides(hid, did, model)
                if current is None and coord.data:
                    current = coord.data.get("overrides")
                if current:
                    slots = list(current["slots"])
                else:
                    slots = [SLOT_NO_OVERRIDE] * 96

                # Resolve omitted header fields — cache wins over the fresh
                # read so a garbage frame never gets echoed back as a write
                # (#72).
                high, low, bro = _resolve_markers(
                    coord, current, high, low, bro,
                    reread=lambda: client.get_overrides(hid, did, model),
                )

                for i in range(start_slot, min(end_slot, 96)):
                    slots[i] = SLOT_NO_OVERRIDE

                slot_bytes = bytes(slots)
                rt = _get_target_set(
                    hass, coordinator_key="schedule", device_id=device_id,
                )["realtime"]
                if rt._send_override_via_stream(
                    slot_bytes, high_marker=high, low_marker=low,
                    battery_range_override=bro,
                ):
                    _LOGGER.info(
                        "Overrides reset: slots %d-%d (device=%s)",
                        start_slot, end_slot, did,
                    )
                    if _override_readback_ok(client, hid, did, model, slot_bytes):
                        return {
                            "device_id": did, "success": True, "reason": None,
                        }
                    last_reason = "readback_mismatch"
                    _LOGGER.debug(
                        "Partial reset ACK but readback mismatch (attempt %d/3), "
                        "retrying device=%s", attempt + 1, did
                    )
                    coord._reset_client()
                else:
                    last_reason = rt.stats_override_last_result.get(
                        "failure_reason"
                    )
                    _LOGGER.debug(
                        "Partial reset not applied (attempt %d/3, reason=%s), "
                        "retrying device=%s", attempt + 1, last_reason, did
                    )
                    coord._reset_client()
        except EmaldoAuthError as err:
            last_err = err
            _LOGGER.debug(
                "Session expired resetting overrides (attempt %d/3), "
                "re-authenticating device=%s", attempt + 1, device_id
            )
            coord._reset_client()
        except (EmaldoE2EError, EmaldoConnectionError) as err:
            last_err = err
            _LOGGER.debug(
                "Transient E2E error resetting overrides (attempt %d/3): %s "
                "device=%s", attempt + 1, err, device_id
            )
            coord._reset_client()
        if attempt < 2:
            time.sleep(1)
    _LOGGER.error(
        "Failed to reset overrides after 3 attempts (device=%s): %s%s",
        device_id, last_err,
        f" (reason={last_reason})" if last_err is None else "",
    )
    # Legacy one-shot fallback (#47 Option C)
    if slot_bytes is not None:
        try:
            fb_coord, fb_client = _get_coordinator_and_client(
                hass, coordinator_key="schedule", device_id=device_id
            )
            if fb_client.set_override(
                fb_coord.home_id, fb_coord.device_id, fb_coord.device_model,
                slot_bytes, high_marker=high, low_marker=low,
                battery_range_override=bro,
            ):
                _LOGGER.info(
                    "Overrides reset via legacy one-shot fallback (device=%s)",
                    device_id,
                )
                return {"device_id": device_id, "success": True, "reason": None}
        except Exception:
            _LOGGER.debug("Legacy one-shot fallback also failed (device=%s)", device_id)
    return {
        "device_id": device_id,
        "success": False,
        "reason": last_reason or str(last_err) if last_err else "unknown",
    }


def _override_readback_ok(
    client, home_id: str, device_id: str, model: str, expected: bytes
) -> bool:
    """Confirm the relay accepted the override by reading it back.

    Best-effort: a read failure is treated as "unknown" (True) so a flaky
    read can never mask a successful write — we only FAIL the write when the
    relay clearly reports a different state than we sent.
    """
    try:
        current = client.get_overrides(home_id, device_id, model)
    except Exception:
        return True
    if not current:
        return True
    sent = list(expected)
    got = current.get("slots")
    if got is None:
        return True
    return all(g == s for g, s in zip(got, sent))


async def async_handle_reset_to_internal(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the reset_to_internal service call.

    Returns per-device status (beta16o): when called without ``device_id`` it
    resets every device and logs a summary + raises a persistent notification
    on any failure, so a caller can see the result instead of blind re-firing.
    """
    device_id = call.data.get("device_id")
    reset_all = call.data.get("all", False)
    start_time = call.data.get("start_time")
    end_time = call.data.get("end_time")
    # If no time range given, reset all
    if not start_time and not end_time:
        reset_all = True
    high = call.data.get("high_marker")
    low = call.data.get("low_marker")
    bro = call.data.get("battery_range_override")

    if device_id:
        def _reset_job():
            return _reset_one_device(
                hass,
                device_id=device_id,
                reset_all=reset_all,
                start_time=start_time,
                end_time=end_time,
                high=high,
                low=low,
                bro=bro,
            )

        result = await hass.async_add_executor_job(_reset_job)
        results = [result]
        target_set = _get_target_set(
            hass, coordinator_key="schedule", device_id=device_id
        )
        await target_set["schedule"].async_request_refresh()
    else:
        results = []
        entries = _get_entry_data(hass)
        for entry_data in entries.values():
            for item in _iter_device_sets(entry_data):
                did = item.get("device_id") or (
                    item.get("realtime")._parent._device_id  # noqa: SLF001
                    if item.get("realtime") else None
                )
                if did is None:
                    continue

                def _reset_job():
                    return _reset_one_device(
                        hass,
                        device_id=did,
                        reset_all=reset_all,
                        start_time=start_time,
                        end_time=end_time,
                        high=high,
                        low=low,
                        bro=bro,
                    )

                res = await hass.async_add_executor_job(_reset_job)
                results.append(res)
                sched = item.get("schedule")
                if sched is not None:
                    await sched.async_request_refresh()

    failed = [r for r in results if not r["success"]]
    if failed:
        summary = "; ".join(
            f"{r['device_id']}: {r['reason']}" for r in failed
        )
        _LOGGER.warning("reset_to_internal partial failure: %s", summary)
        try:
            hass.components.persistent_notification.async_create(
                f"Emaldo 'reset to AI' did not complete on all devices:\n"
                f"{summary}\n\nThe E2E stream may be recovering from a "
                f"session reset (21204). Retry once the connection is stable.",
                title="Emaldo: reset to AI partially failed",
                notification_id="emaldo_reset_to_internal_partial",
            )
        except Exception:
            _LOGGER.debug("Could not raise persistent notification")
    else:
        _LOGGER.info(
            "reset_to_internal completed for %d device(s)", len(results)
        )


async def async_handle_refresh_schedule(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the refresh_schedule service call."""
    device_id = call.data.get("device_id")
    if device_id:
        target_set = _get_target_set(
            hass, coordinator_key="schedule", device_id=device_id
        )
        _LOGGER.info("Manual schedule refresh requested for device_id=%s", device_id)
        await target_set["schedule"].async_request_refresh()
        return

    entries = _get_entry_data(hass)
    for entry_data in entries.values():
        for item in _iter_device_sets(entry_data):
            _LOGGER.info("Manual schedule refresh requested")
            sched = item.get("schedule")
            if sched is not None:
                await sched.async_request_refresh()


async def async_handle_set_ev_schedule(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the set_ev_schedule service call.

    Sets the EV charger's weekday and weekend hour schedule (when
    charging is allowed). This switches the device into
    ``EV_MODE_SCHEDULED`` and writes the 24h×2 hour bitmaps via the
    ``SET_EV_CHARGING_MODE`` command (wire 0x22, 9-byte payload).

    Input lists are hours 0-23 — e.g. ``[6, 7, 22, 23]`` enables
    charging 06:00-08:00 and 22:00-00:00. Empty lists disable all hours
    for that day type (which effectively means "never charge on that
    day"; prefer picking a different mode instead).
    """
    weekday_hours = call.data.get("weekdays", [])
    weekend_hours = call.data.get("weekend", [])
    sync = call.data.get("sync", False)
    device_id = call.data.get("device_id")

    weekdays = _hours_to_slots(weekday_hours)
    weekend = _hours_to_slots(weekend_hours)

    def _do_set():
        power_coord, client = _get_coordinator_and_client(
            hass, coordinator_key="power", device_id=device_id
        )
        for attempt in range(2):
            try:
                creds = client.e2e_login(
                    power_coord.home_id,
                    power_coord.device_id,
                    power_coord.device_model,
                )
                return set_ev_charging_mode_smart(
                    creds, EV_MODE_SCHEDULED,
                    weekdays=weekdays, weekend=weekend, sync=sync,
                )
            except EmaldoAuthError:
                if attempt == 0:
                    _LOGGER.debug("Session expired, re-authenticating")
                    power_coord._reset_client()  # noqa: SLF001
                else:
                    raise

    ok = await hass.async_add_executor_job(_do_set)
    if ok:
        _LOGGER.info(
            "EV schedule applied: weekdays=%s, weekend=%s, sync=%s",
            weekday_hours, weekend_hours, sync,
        )
    else:
        _LOGGER.warning("EV schedule write was not acknowledged")

    # Refresh the slow coordinator so the new schedule is reflected in
    # the select / number / sensor entities.
    if device_id:
        target_set = _get_target_set(
            hass, coordinator_key="power", device_id=device_id
        )
        await target_set["power"].async_request_refresh()
    else:
        entries = _get_entry_data(hass)
        for entry_data in entries.values():
            for item in _iter_device_sets(entry_data):
                await item["power"].async_request_refresh()


async def async_handle_export_cloud_identity(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any]:
    """Write the battery's cloud-issued identity to a private file (see cloud_export).

    Uses the credentials the integration already holds, so it never logs in
    again and never rotates the chat secret of the live session. Returns the
    path of the file; the secrets themselves are never logged.
    """
    from homeassistant.components import persistent_notification
    from homeassistant.loader import async_get_integration

    schedule_coord, client = await hass.async_add_executor_job(
        lambda: _get_coordinator_and_client(
            hass, coordinator_key="schedule", device_id=call.data.get("device_id")
        )
    )
    home_id = schedule_coord.home_id
    device_id = schedule_coord.device_id
    model = schedule_coord.device_model
    if not device_id or not model:
        raise ValueError("The Emaldo device is not known yet; try again after the first update")
    integration = await async_get_integration(hass, DOMAIN)

    def _collect() -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        creds = client.get_e2e_credentials(home_id, device_id, model)
        device: dict[str, Any] = {}
        try:
            device = next(
                (d for d in client.list_devices(home_id) if d.get("id") == device_id), {}
            )
        except (EmaldoAuthError, EmaldoConnectionError) as err:
            _LOGGER.warning("Export: device record not read (%s)", err)
        versions: list[dict[str, Any]] = []
        try:
            result = client.api_request(
                "/bmt/get-latest-ver-url/",
                json_data={"types": ["iot"], "id": device_id, "model": model},
            ).get("Result") or {}
            versions = result.get("versions") or []
        except (EmaldoAuthError, EmaldoConnectionError) as err:
            _LOGGER.warning("Export: firmware versions not read (%s)", err)
        if not device:
            device = {"id": device_id, "model": model, "name": schedule_coord.device_name or ""}
        return creds, device, versions

    creds, device, versions = await hass.async_add_executor_job(_collect)
    document = build_export(
        creds,
        device,
        home_id,
        versions,
        exported_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        integration_version=str(integration.version),
    )
    path = await hass.async_add_executor_job(
        write_export, hass.config.path(EXPORT_DIR), device_id, document
    )
    _LOGGER.info("Emaldo cloud identity exported to %s", path)
    persistent_notification.async_create(
        hass,
        (
            f"The cloud identity of **{device.get('name') or device_id}** was saved to "
            f"`{path}`.\n\nThe file holds secrets that let anyone with network access "
            "talk to the battery as your account. It is included in Home Assistant "
            "backups. Keep a copy somewhere private (a password manager), and do not "
            "share or commit it."
        ),
        title="Emaldo: cloud identity exported",
        notification_id=f"{DOMAIN}_cloud_identity_{device_id}",
    )
    return {"path": path}


async def async_handle_backfill_solar(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Backfill solar energy statistics from Emaldo API history.

    Fetches up to 90 days of 5-min MPPT data using negative offsets,
    aggregates to hourly statistics, and imports them via
    async_add_external_statistics so they appear in the Energy Dashboard.

    To avoid double-counting, the backfill finds the earliest date the
    live solar_energy_today sensor has statistics for and only imports
    days before that. Any previous backfill data is cleared first.
    """
    from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
    from homeassistant.components.recorder.statistics import (
        async_add_external_statistics,
    )
    from homeassistant.components.recorder import get_instance

    days = call.data.get("days", 30)
    device_id = call.data.get("device_id")
    statistic_id = f"{DOMAIN}:solar_energy_backfill"

    # Find cutoff: earliest date the live solar_energy_today sensor
    # has state history, so we don't overlap with real data.
    cutoff_date = None
    try:
        for state in hass.states.async_all("sensor"):
            if "solar_energy_today" in state.entity_id:
                # Check entity registry for when it was added,
                # or use the entity's first recorded state.
                from homeassistant.components.recorder.history import (
                    get_significant_states,
                )
                now = datetime.now(timezone.utc)
                start = now - timedelta(days=days + 1)
                history = await get_instance(hass).async_add_executor_job(
                    get_significant_states,
                    hass, start, now, [state.entity_id],
                )
                if history.get(state.entity_id):
                    first_ts = history[state.entity_id][0].last_changed
                    cutoff_date = first_ts.date()
                    _LOGGER.info(
                        "Backfill solar: live sensor %s first seen %s, "
                        "will only backfill before that date",
                        state.entity_id, cutoff_date,
                    )
                break
    except Exception:
        _LOGGER.debug("Backfill: could not determine live sensor cutoff", exc_info=True)

    # Clear previous backfill data
    try:
        recorder_instance = get_instance(hass)
        # Try the available clear API
        try:
            from homeassistant.components.recorder.statistics import (
                clear_statistics,
            )
            await recorder_instance.async_add_executor_job(
                clear_statistics, recorder_instance, [statistic_id]
            )
        except ImportError:
            from homeassistant.components.recorder.statistics import (
                async_clear_statistics,
            )
            async_clear_statistics(recorder_instance, [statistic_id])
        _LOGGER.info("Backfill solar: cleared previous backfill data")
    except Exception:
        _LOGGER.debug(
            "Backfill: no previous data to clear or clear not available",
            exc_info=True,
        )

    # Get client
    power_coord, _ = _get_coordinator_and_client(
        hass, coordinator_key="power", device_id=device_id
    )

    today = datetime.now().date()

    def _fetch_history():
        client = power_coord._ensure_client()  # noqa: SLF001
        hid = power_coord.home_id
        did = power_coord.device_id
        model = power_coord.device_model

        all_days = {}
        for day_offset in range(-1, -days, -1):  # skip today (offset=0)
            day_date = today + timedelta(days=day_offset)
            # Stop if we'd overlap with live sensor data
            if cutoff_date and day_date >= cutoff_date:
                _LOGGER.debug(
                    "Backfill: skipping %s (live sensor has data)", day_date
                )
                continue
            try:
                result = client.get_solar(hid, did, model, offset=day_offset)
                data = result.get("data", [])
                start_time = result.get("start_time", 0)
                tz_name = result.get("timezone", "Europe/Helsinki")
                if data:
                    all_days[day_offset] = {
                        "data": data,
                        "start_time": start_time,
                        "timezone": tz_name,
                    }
                    total_w = sum(_solar_row_total_w(e) for e in data)
                    kwh = total_w * 5 / 60 / 1000
                    _LOGGER.info(
                        "Backfill solar: %s (offset=%d), %d pts, %.1f kWh",
                        day_date, day_offset, len(data), kwh,
                    )
            except Exception:
                _LOGGER.exception("Backfill: failed to fetch offset=%d", day_offset)
        return all_days

    _LOGGER.info("Backfill solar: fetching up to %d days of history...", days)
    all_days = await hass.async_add_executor_job(_fetch_history)

    if not all_days:
        _LOGGER.warning("Backfill solar: no data to import (all days overlap with live sensor)")
        return

    # Aggregate to hourly statistics
    import zoneinfo

    hourly_stats: list[StatisticData] = []
    cumulative_kwh = 0.0

    for day_offset in sorted(all_days.keys()):
        day_data = all_days[day_offset]
        day_entries = day_data["data"]
        start_time = day_data["start_time"]
        tz_name = day_data["timezone"]

        # Group by hour
        hourly_wh: dict[int, float] = {}
        for entry in day_entries:
            minute_offset = entry[0]
            total_w = _solar_row_total_w(entry)
            wh = total_w * 5 / 60  # 5-min interval → Wh
            hour = minute_offset // 60
            hourly_wh[hour] = hourly_wh.get(hour, 0) + wh

        day_start = datetime.fromtimestamp(start_time, tz=timezone.utc)
        for hour in sorted(hourly_wh.keys()):
            if hour > 23:
                continue
            kwh = hourly_wh[hour] / 1000
            cumulative_kwh += kwh
            hour_start = day_start.replace(
                hour=hour, minute=0, second=0, microsecond=0
            )
            hourly_stats.append(
                StatisticData(
                    start=hour_start,
                    state=cumulative_kwh,
                    sum=cumulative_kwh,
                )
            )

    if not hourly_stats:
        _LOGGER.warning("Backfill solar: no hourly stats to import")
        return

    metadata = StatisticMetaData(
        has_mean=False,
        has_sum=True,
        name="Solar energy (backfill)",
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_of_measurement="kWh",
    )

    first_date = (today + timedelta(days=min(all_days.keys()))).isoformat()
    last_date = (today + timedelta(days=max(all_days.keys()))).isoformat()
    _LOGGER.info(
        "Backfill solar: importing %d hourly stats, %s to %s (%.1f kWh)",
        len(hourly_stats), first_date, last_date, cumulative_kwh,
    )
    async_add_external_statistics(hass, metadata, hourly_stats)
    _LOGGER.info("Backfill solar: done")


async def async_handle_set_battery_range(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the set_battery_range service call.

    Writes the AI Battery Range — the SoC band the AI must operate within.
    Mirrors the app's "Save Battery Range" save: clears all 96 per-15-min
    slot overrides to 0x80 and sets byte 2 = 1 ("override mode active") when
    ``enable`` is True.
    """
    smart = call.data["smart_pct"]
    emergency = call.data["emergency_pct"]
    enable = call.data.get("enable", True)
    device_id = call.data.get("device_id")
    if smart < emergency:
        raise vol.Invalid("smart_pct must be >= emergency_pct")

    def _do_write():
        for attempt in range(2):
            try:
                coord, client = _get_coordinator_and_client(
                    hass, coordinator_key="schedule", device_id=device_id
                )
                hid, did, model = coord.home_id, coord.device_id, coord.device_model
                ov = (coord.data or {}).get("overrides") or {}
                cached_slots = bytes(ov["slots"]) if ov.get("slots") else None
                ok = client.set_battery_range(
                    hid, did, model,
                    smart_pct=smart, emergency_pct=emergency, enable=enable,
                    slot_values=cached_slots,
                )
                if ok:
                    _LOGGER.info(
                        "Battery Range set: %d-%d%% (override=%s)",
                        emergency, smart, enable,
                    )
                return ok
            except EmaldoAuthError:
                if attempt == 0:
                    _LOGGER.debug("Session expired, re-authenticating")
                    coord._reset_client()
                else:
                    raise

    await hass.async_add_executor_job(_do_write)

    if device_id:
        target_set = _get_target_set(
            hass, coordinator_key="schedule", device_id=device_id
        )
        await target_set["schedule"].async_request_refresh()
    else:
        entries = _get_entry_data(hass)
        for entry_data in entries.values():
            for item in _iter_device_sets(entry_data):
                sched = item.get("schedule")
                if sched is not None:
                    await sched.async_request_refresh()


async def async_handle_set_scheduled_mode(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Handle the set_scheduled_mode service call.

    Switches the battery to Scheduled mode and writes the hourly schedule via E2E
    opcode 0x19.

    Preferred input is ``weekday_hours`` / ``weekend_hours``, an ``{hour: action}``
    mapping. An hour is a target, not a flag, so the actions are:

        neither, charge_to_emergency, charge_to_smart, charge_to_full,
        discharge_to_smart, discharge_to_emergency

    or an int - positive charges up to N%, negative discharges down to N%. Hours
    left out are "neither".

    ``smart_pct``/``emergency_pct`` are optional: omit them to leave the battery
    range untouched. They cannot be skipped on the wire - opcode 0x19 carries them
    in bytes 2-3 on every write - so an omitted value is resolved by reading the
    device first.

    Note ``sync``: with it on, the device discards the weekend array and the app
    shows the weekday schedule for both. Pass ``sync: false`` to set the weekend
    independently.
    """
    smart = call.data.get("smart_pct")
    emergency = call.data.get("emergency_pct")
    sync = call.data.get("sync", True)
    device_id = call.data.get("device_id")

    weekday_actions = call.data.get("weekday_hours") or {}
    weekend_actions = call.data.get("weekend_hours") or {}

    # Filled in by _do_set: the range actually written, and the encoded hours, so
    # the log line below describes what went on the wire instead of re-deriving it.
    written: dict[str, Any] = {}

    def _do_set():
        power_coord, client = _get_coordinator_and_client(
            hass, coordinator_key="power", device_id=device_id
        )
        for attempt in range(2):
            try:
                creds = client.e2e_login(
                    power_coord.home_id,
                    power_coord.device_id,
                    power_coord.device_model,
                )
                log_parallel_schedule_notice(power_coord, _LOGGER)
                write_smart, write_emergency = smart, emergency
                if write_smart is None or write_emergency is None:
                    # The range must come from 0x5B. It is carried in bytes 2-3 of
                    # every 0x19 write, so an omitted value has to be resolved
                    # rather than defaulted - defaulting would overwrite whatever
                    # the user set via set_battery_range.
                    current = read_reserve_mode_config(creds)
                    if current is None:
                        # 0x5B does not always answer (issue #88: it answered on
                        # the same home minutes later). The 0x1B snapshot already
                        # holds the pair, and it is what set_battery_range wrote,
                        # so use it instead of failing the call.
                        cached = cached_range_markers(power_coord)
                        if cached is not None:
                            _LOGGER.info(
                                "0x5B did not answer; using cached battery "
                                "range (emergency=%d%%, smart=%d%%)",
                                cached[0], cached[1],
                            )
                            current = {
                                "smart": cached[1],
                                "emergency": cached[0],
                            }
                    if current is None:
                        raise EmaldoE2EError(
                            "Could not read the current battery range (opcode 0x5B) "
                            "and no cached range is available, so "
                            "set_scheduled_mode would have to guess it. Pass "
                            "smart_pct and emergency_pct explicitly, or call "
                            "set_battery_range first."
                        )
                    if write_smart is None:
                        write_smart = current["smart"]
                    if write_emergency is None:
                        write_emergency = current["emergency"]

                # Encode only now. charge_to_smart must resolve against the range
                # being written in THIS command, not whatever the device held
                # before: a call that changes the range and uses symbolic targets
                # would otherwise encode against the old one.
                weekday_slots = encode_schedule_day(
                    weekday_actions, write_smart, write_emergency
                )
                weekend_slots = encode_schedule_day(
                    weekend_actions, write_smart, write_emergency
                )

                written.update(
                    smart=write_smart,
                    emergency=write_emergency,
                    weekday_slots=weekday_slots,
                    weekend_slots=weekend_slots,
                )
                return set_reserve_mode(
                    creds, RESERVE_MODE_SCHEDULED,
                    weekday_slots=weekday_slots,
                    weekend_slots=weekend_slots,
                    smart_pct=write_smart, emergency_pct=write_emergency,
                    sync=sync,
                )
            except EmaldoAuthError:
                if attempt == 0:
                    _LOGGER.debug("Session expired, re-authenticating")
                    power_coord._reset_client()  # noqa: SLF001
                else:
                    raise

    ok = await hass.async_add_executor_job(_do_set)
    if ok:
        write_smart = written["smart"]
        write_emergency = written["emergency"]

        def _describe(slots: list[int]) -> dict[int, str]:
            return {
                hour: describe_slot(raw, write_smart, write_emergency)
                for hour, raw in enumerate(slots)
                if raw != SLOT_NEITHER
            }

        weekday_desc = _describe(written["weekday_slots"])
        weekend_desc = (
            "mirrored from weekday (sync on)"
            if sync
            else _describe(written["weekend_slots"])
        )
        _LOGGER.info(
            "Scheduled mode set: smart=%d%%, emergency=%d%%, sync=%s, weekday=%s, weekend=%s",
            write_smart, write_emergency, sync, weekday_desc, weekend_desc,
        )
    else:
        _LOGGER.warning("Scheduled mode write was not acknowledged")

    # Refresh the schedule coordinator so the new plan reaches the sensors.
    if device_id:
        target_set = _get_target_set(
            hass, coordinator_key="schedule", device_id=device_id
        )
        await target_set["schedule"].async_request_refresh()
    else:
        for entry_data in _get_entry_data(hass).values():
            for item in _iter_device_sets(entry_data):
                sched = item.get("schedule")
                if sched is not None:
                    await sched.async_request_refresh()


def async_register_services(hass: HomeAssistant) -> None:
    """Register Emaldo services."""
    if hass.services.has_service(DOMAIN, SERVICE_SET_SLOT_RANGE):
        return  # Already registered

    async def handle_set_slot_range(call: ServiceCall) -> None:
        await async_handle_set_slot_range(hass, call)

    async def handle_apply_bulk_schedule(
        call: ServiceCall,
    ) -> dict[str, Any] | None:
        return await async_handle_apply_bulk_schedule(hass, call)

    async def handle_reset_to_internal(call: ServiceCall) -> None:
        await async_handle_reset_to_internal(hass, call)

    async def handle_refresh_schedule(call: ServiceCall) -> None:
        await async_handle_refresh_schedule(hass, call)

    async def handle_set_ev_schedule(call: ServiceCall) -> None:
        await async_handle_set_ev_schedule(hass, call)

    async def handle_backfill_solar(call: ServiceCall) -> None:
        await async_handle_backfill_solar(hass, call)

    async def handle_set_battery_range(call: ServiceCall) -> None:
        await async_handle_set_battery_range(hass, call)

    async def handle_set_scheduled_mode(call: ServiceCall) -> None:
        await async_handle_set_scheduled_mode(hass, call)

    async def handle_export_cloud_identity(call: ServiceCall) -> dict[str, Any]:
        return await async_handle_export_cloud_identity(hass, call)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_SLOT_RANGE,
        handle_set_slot_range,
        schema=SCHEMA_SET_SLOT_RANGE,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_APPLY_BULK_SCHEDULE,
        handle_apply_bulk_schedule,
        schema=SCHEMA_APPLY_BULK_SCHEDULE,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RESET_TO_INTERNAL,
        handle_reset_to_internal,
        schema=SCHEMA_RESET_TO_INTERNAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_SCHEDULE,
        handle_refresh_schedule,
        schema=SCHEMA_REFRESH_SCHEDULE,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_EV_SCHEDULE,
        handle_set_ev_schedule,
        schema=SCHEMA_SET_EV_SCHEDULE,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_BACKFILL_SOLAR,
        handle_backfill_solar,
        schema=SCHEMA_BACKFILL_SOLAR,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_BATTERY_RANGE,
        handle_set_battery_range,
        schema=SCHEMA_SET_BATTERY_RANGE,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_SCHEDULED_MODE,
        handle_set_scheduled_mode,
        schema=SCHEMA_SET_SCHEDULED_MODE,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_EXPORT_CLOUD_IDENTITY,
        handle_export_cloud_identity,
        schema=SCHEMA_EXPORT_CLOUD_IDENTITY,
        supports_response=SupportsResponse.OPTIONAL,
    )


def async_unregister_services(hass: HomeAssistant) -> None:
    """Unregister Emaldo services if no entries remain."""
    if not hass.data.get(DOMAIN):
        hass.services.async_remove(DOMAIN, SERVICE_SET_SLOT_RANGE)
        hass.services.async_remove(DOMAIN, SERVICE_APPLY_BULK_SCHEDULE)
        hass.services.async_remove(DOMAIN, SERVICE_RESET_TO_INTERNAL)
        hass.services.async_remove(DOMAIN, SERVICE_REFRESH_SCHEDULE)
        hass.services.async_remove(DOMAIN, SERVICE_SET_EV_SCHEDULE)
        hass.services.async_remove(DOMAIN, SERVICE_BACKFILL_SOLAR)
        hass.services.async_remove(DOMAIN, SERVICE_SET_BATTERY_RANGE)
        hass.services.async_remove(DOMAIN, SERVICE_SET_SCHEDULED_MODE)
        hass.services.async_remove(DOMAIN, SERVICE_EXPORT_CLOUD_IDENTITY)
