"""The Emaldo Battery integration."""

from __future__ import annotations

import logging
import time as _time
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryNotReady
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    DOMAIN,
    CONF_HOME_ID,
    CONF_DEVICE_ID,
    CONF_UID_BASE,
    CONF_APP_ID,
    CONF_APP_SECRET,
    CONF_APP_VERSION,
    DEFAULT_APP_ID,
    DEFAULT_APP_SECRET,
    DEFAULT_APP_VERSION,
)
from .coordinator import EmaldoCoordinator, EmaldoRealtimeCoordinator
from .emaldo_lib.const import set_params
from .schedule_coordinator import EmaldoScheduleCoordinator
from .shared_client import async_acquire_shared_client, async_release_shared_client
from .services import async_register_services, async_unregister_services
from .storm_state import HomeStormState
from .uid_base import (
    UID_BASE_HOME,
    UID_BASE_DEVICE,
    derive_uid_base,
    first_valid_device,
    has_legacy_uid,
    legacy_mode,
)
from .version_notice import migrated_app_version, version_notice

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BUTTON,
    Platform.SWITCH,
    Platform.SENSOR,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.TIME,
]


def async_get_storm_state(hass: HomeAssistant, home_id: str) -> HomeStormState:
    """Return (creating if needed) the per-home storm-state holder.

    Lifetime = hass.data[DOMAIN]; cleared only by an HA restart or entry
    unload when the last entry serving that home goes away. Shared across
    config entries on the same home_id (21204 storm fix, Phase 0).
    """
    return hass.data.setdefault(DOMAIN, {}).setdefault(
        "_storm_state", {}
    ).setdefault(home_id, HomeStormState(home_id))


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate config entries to newer schema versions."""
    if entry.version < 2:
        migrated = dict(entry.data)
        migrated.setdefault(CONF_APP_ID, DEFAULT_APP_ID)
        migrated.setdefault(CONF_APP_SECRET, DEFAULT_APP_SECRET)
        migrated.setdefault(CONF_APP_VERSION, DEFAULT_APP_VERSION)
        hass.config_entries.async_update_entry(entry, data=migrated, version=2)

    if entry.version < 3:
        # v3 stamps the one-time sticky UID-scheme marker (#73). Derive it from
        # this entry's OWN entity registry first: legacy home_id-prefixed uids
        # present -> keep "home" (existing entity set stays stable); else the
        # entry was born after #68 -> "device". Runs before any platform set-up
        # and before the options-update listener is registered, so writing the
        # entry here cannot re-trigger a reload.
        ent_reg = er.async_get(hass)
        home_id = entry.data.get(CONF_HOME_ID, "")
        existing_uids = {
            e.unique_id
            for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        }
        migrated = dict(entry.data)
        if CONF_UID_BASE not in migrated:
            migrated[CONF_UID_BASE] = derive_uid_base(existing_uids, home_id)
        hass.config_entries.async_update_entry(entry, data=migrated, version=3)

    if entry.version < 4:
        # v4 refreshes the reported app version to the current vendor release.
        # Only values that are known stale defaults are rewritten, so a
        # deliberately pinned version survives the migration.
        migrated = dict(entry.data)
        refreshed = migrated_app_version(
            migrated.get(CONF_APP_VERSION), DEFAULT_APP_VERSION
        )
        if refreshed is not None:
            migrated[CONF_APP_VERSION] = refreshed
        hass.config_entries.async_update_entry(entry, data=migrated, version=4)

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Emaldo from a config entry."""
    _LOGGER.debug(
        "Setting up Emaldo config entry: entry_id=%s home_id=%s pinned_device_id=%s",
        entry.entry_id,
        entry.data.get(CONF_HOME_ID),
        entry.data.get(CONF_DEVICE_ID),
    )
    shared_client = async_acquire_shared_client(hass, entry)

    # ONE-TIME app-identity write, done here by the entry that owns the
    # credentials and before any coordinator / E2E work begins.
    # emaldo_lib's E2E packet builders (build_alive_packet /
    # build_heartbeat_packet / build_wake_packet / build_subscription_packet)
    # still read the app id from emaldo_lib.const module globals, and read them
    # WITHOUT the lock from executor threads. That global write must therefore
    # happen exactly once, never per coordinator cycle — otherwise it is a data
    # race across HA's executor pool.
    # RULE: one app-id tuple per HA process. Entries sharing a process must use
    # the same app identity; last setup wins. Multi-app-tuple installs are out
    # of scope by design, not a pending defect: the constraint would only lift
    # by threading app_id / app_secret / app_version through every packet
    # builder and the login path, and that rework is not planned.
    # The tuple is the shared client's own (built by _shared_client_key from
    # CONF_APP_ID / CONF_APP_SECRET / CONF_APP_VERSION plus the component
    # defaults) — the same one EmaldoClient is constructed with.
    with shared_client._lock:  # noqa: SLF001 - serialize against ensure_client()
        set_params(
            shared_client.app_id,
            shared_client.app_secret,
            shared_client.app_version,
        )

    try:
        power_coordinator = EmaldoCoordinator(hass, entry, shared_client)
        await power_coordinator.async_config_entry_first_refresh()

        # Op-A (#73): the primary slot must carry a usable non-empty device id.
        # The backend can return unprovisioned id-less modules first, and a
        # polluted entry can pin one ("" persisted) — which would leave the
        # primary on a fallback (home_id) identity. Rebind to the first valid
        # device and persist, or fail setup if none exists.
        if not power_coordinator.device_id:
            _LOGGER.warning(
                "Emaldo device binding missing/invalid for entry %s — "
                "rebinding primary to first provisioned device",
                entry.entry_id,
            )

            def _list_devices() -> list[dict]:
                client = power_coordinator._ensure_client()  # noqa: SLF001
                return client.list_devices(entry.data[CONF_HOME_ID])

            discovered_devices = await hass.async_add_executor_job(_list_devices)
            rebound = first_valid_device(discovered_devices)
            if rebound is None:
                raise ConfigEntryNotReady(
                    "No provisioned Emaldo device found for the primary slot"
                )
            power_coordinator._device_id = rebound["id"]  # noqa: SLF001
            power_coordinator._model = rebound.get("model")  # noqa: SLF001
            power_coordinator._device_name = rebound.get(  # noqa: SLF001
                "name", rebound["id"]
            )
            await power_coordinator._async_persist_device_binding()  # noqa: SLF001
            _LOGGER.info(
                "Emaldo primary rebound to device id=%s model=%s (#73)",
                rebound["id"],
                rebound.get("model"),
            )

        # App-version gate visibility (app 3.0.1): advisory only. Our request
        # envelope never carries the reported version, so the vendor gate can
        # be observed but not enforced against us. Never block setup on it.
        def _fetch_version_state() -> dict | None:
            try:
                client = power_coordinator._ensure_client()  # noqa: SLF001
                return client.check_version()
            except Exception:  # noqa: BLE001 - best effort only
                return None

        async def _check_app_version() -> None:
            info = await hass.async_add_executor_job(_fetch_version_state)
            notice = version_notice(info)
            if notice:
                _LOGGER.warning(notice)

        entry.async_create_background_task(
            hass, _check_app_version(), f"{DOMAIN}_version_check"
        )

        selected_device_id = entry.data.get(CONF_DEVICE_ID)
        devices_to_setup: list[dict[str, str | None]] = [
            {
                "id": power_coordinator.device_id,
                "model": power_coordinator.device_model,
                "name": power_coordinator.device_name,
            }
        ]

        if not selected_device_id:
            def _list_devices() -> list[dict]:
                client = power_coordinator._ensure_client()  # noqa: SLF001
                return client.list_devices(entry.data[CONF_HOME_ID])

            discovered_devices = await hass.async_add_executor_job(_list_devices)
            seen_ids = {power_coordinator.device_id}
            for device in discovered_devices:
                did = str(device.get("id", "")) or None
                if did is None or did in seen_ids:
                    continue
                devices_to_setup.append(
                    {
                        "id": did,
                        "model": device.get("model"),
                        "name": device.get("name", did),
                    }
                )
                seen_ids.add(did)

            _LOGGER.debug(
                "Emaldo config entry discovered %d device coordinator set(s): %s",
                len(devices_to_setup),
                [device.get("id") for device in devices_to_setup],
            )

        coordinator_sets: list[dict[str, object]] = []

        # Sticky UID-scheme marker (#73): "home" = entry born under the legacy
        # home_id-based uid scheme, "device" = entry created after #73. Stamped
        # by the config flow / migration — never re-derived here. Entity
        # registry inspection is retained only as a defensive tripwire (WARN):
        # a marker drift is observed and logged, never silently corrected.
        ent_reg = er.async_get(hass)
        home_id = entry.data[CONF_HOME_ID]
        existing_uids = {
            e.unique_id
            for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        }
        legacy_uid_count = sum(
            has_legacy_uid(uid, home_id) for uid in existing_uids
        )
        uid_base = entry.data.get(CONF_UID_BASE)
        if uid_base is None:
            # No marker: entry was created before v3 but never migrated (e.g.
            # import/export). Single defensive WARN-only derivation.
            uid_base = derive_uid_base(existing_uids, home_id)
            _LOGGER.warning(
                "Emaldo entry %s missing uid_base marker; derived=%s "
                "(%d legacy uids) — not persisted here, reconfigure to fix (#73)",
                entry.entry_id,
                uid_base,
                legacy_uid_count,
            )
        elif derive_uid_base(existing_uids, home_id) != uid_base:
            _LOGGER.warning(
                "Emaldo uid_base drift entry=%s marker=%s registry-derived=%s "
                "legacy=%d — keeping marker (#73)",
                entry.entry_id,
                uid_base,
                derive_uid_base(existing_uids, home_id),
                legacy_uid_count,
            )

        for i, device in enumerate(devices_to_setup):
            # Deterministic per-home primary: first device_id encountered wins.
            # Sequential HA config-entry setup guarantees first entry = first
            # device registered per home (#47 Option C).
            _ptracker = hass.data.setdefault(DOMAIN, {}).setdefault(
                "_home_primaries", {}
            )
            _ptracker.setdefault(home_id, device["id"])
            is_primary = _ptracker[home_id] == device["id"]
            if i == 0:
                power = power_coordinator
                setattr(
                    power,
                    "_legacy_uid_mode",
                    legacy_mode(uid_base, is_primary=is_primary),
                )
            else:
                power = EmaldoCoordinator(
                    hass,
                    entry,
                    shared_client,
                    device_id=device["id"],
                    device_model=device["model"],
                    device_name=device["name"],
                    persist_device_binding=False,
                )
                setattr(power, "_legacy_uid_mode", False)
                await power.async_config_entry_first_refresh()

            realtime = EmaldoRealtimeCoordinator(hass, entry, power, is_primary=is_primary)
            setattr(realtime, "_legacy_uid_mode", getattr(power, "_legacy_uid_mode", False))
            setattr(realtime, "_boot_ts", _time.time())
            _prev_path = hass.config.path(
                f".storage/emaldo_session_{device.get('id') or 'unknown'}.json"
            )

            def _read_session(path: str) -> dict | None:
                import json as _json

                try:
                    with open(path, encoding="utf-8") as fh:
                        return _json.load(fh)
                except (OSError, ValueError):
                    return None

            setattr(
                realtime,
                "_prev_session",
                await hass.async_add_executor_job(_read_session, _prev_path),
            )
            _prev_sess = getattr(realtime, "_prev_session", None)
            if isinstance(_prev_sess, dict) and _prev_sess.get("shutdown_ts"):
                _LOGGER.info(
                    "EMALDO_DEBUG[prev_session_loaded] boot %s: prior shutdown "
                    "at %s stale_at_shutdown=%ss total_polls=%s stall_active=%s "
                    "legacy_fallback=%s",
                    device["id"],
                    _prev_sess.get("shutdown_ts"),
                    _prev_sess.get("stale_at_shutdown_s"),
                    _prev_sess.get("total_polls"),
                    _prev_sess.get("stall_active"),
                    _prev_sess.get("legacy_fallback_active"),
                )
            _LOGGER.info(
                "[Setup] device %s (%d/%d): realtime coordinator is_primary=%s",
                device["id"], i + 1, len(devices_to_setup), is_primary,
            )
            # Start the realtime coordinator in the background. Its E2E UDP
            # handshake can block for several seconds (or retry) and must not
            # delay HA bootstrap. Failures are non-fatal — sensors fall back to
            # the slower REST power data until the next successful refresh.
            entry.async_create_background_task(
                hass,
                _background_first_refresh(realtime, "realtime"),
                f"{DOMAIN}_realtime_first_refresh",
            )

            schedule = EmaldoScheduleCoordinator(hass, entry, power)
            setattr(schedule, "_legacy_uid_mode", getattr(power, "_legacy_uid_mode", False))
            # Schedule first refresh is also best-effort; the E2E override read
            # in particular can stall. Start it in the background and set up
            # the time-based listeners immediately so scheduling works.
            entry.async_create_background_task(
                hass,
                _background_first_refresh(schedule, "schedule"),
                f"{DOMAIN}_schedule_first_refresh",
            )
            schedule.async_setup_listeners()

            coordinator_sets.append(
                {
                    "power": power,
                    "realtime": realtime,
                    "schedule": schedule,
                }
            )

        primary = coordinator_sets[0]
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "power": primary["power"],
            "realtime": primary["realtime"],
            "schedule": primary["schedule"],
            "devices": coordinator_sets,
        }
    except Exception:
        async_release_shared_client(hass, entry)
        raise

    entry.async_on_unload(
        entry.add_update_listener(_async_options_updated)
    )

    async def _async_close_sessions_on_stop(_event: Any) -> None:
        """Close persistent E2E sessions early during HA shutdown (#46).

        The config entry only unloads late in the shutdown sequence, so
        without this the realtime coordinator's background stream receiver and
        keepalive threads stay blocked in ``recvfrom()`` on the open socket and
        HA reports them as "still running after final writes". Closing the
        sessions when ``EVENT_HOMEASSISTANT_STOP`` fires interrupts the socket
        reads promptly. ``async_shutdown`` is idempotent, so the later unload
        call is a harmless no-op.
        """
        data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if not data:
            return
        for item in data.get("devices") or [data]:
            item["schedule"].async_shutdown()
            await item["realtime"].async_shutdown()

    entry.async_on_unload(
        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, _async_close_sessions_on_stop
        )
    )

    # #70: Non-primary cabinets (dual-cabinet installs) kept home_id-based
    # unique IDs from legacy setups after #68 switched fan-out devices to
    # device-scoped UIDs. Registry entries from before the update survive
    # unchanged while the new scheme registers duplicates. Rename the
    # legacy entries to the device-scoped scheme before platforms run so
    # existing entity_ids, history and dashboards are preserved. The
    # duplicate entry holding the new UID (created by #68 with no history)
    # is removed first to avoid a UID collision.
    if uid_base == UID_BASE_HOME:
        _home_primaries = hass.data.setdefault(DOMAIN, {}).setdefault(
            "_home_primaries", {}
        )
        primary_device_id = _home_primaries.get(home_id)
        for _dev in coordinator_sets:
            _power = _dev["power"]
            _did = _power.device_id
            if not _did or _did == primary_device_id:
                continue
            _prefix = f"{home_id}_"
            for _reg in list(
                er.async_entries_for_config_entry(ent_reg, entry.entry_id)
            ):
                _uid = _reg.unique_id
                if not _uid or not _uid.startswith(_prefix):
                    continue
                if _uid.startswith(f"{_did}_"):
                    continue  # already migrated
                _suffix = _uid[len(_prefix):]
                _new_uid = f"{_did}_{_suffix}"
                _dup = next(
                    (
                        r
                        for r in ent_reg.entities.values()
                        if r.unique_id == _new_uid
                        and r.config_entry_id == entry.entry_id
                    ),
                    None,
                )
                if _dup is not None and _dup.entity_id != _reg.entity_id:
                    ent_reg.async_remove_entity(_dup.entity_id)
                    _LOGGER.info(
                        "Emaldo #70: removed duplicate entity %s (UID %s)",
                        _dup.entity_id,
                        _new_uid,
                    )
                _LOGGER.info(
                    "Emaldo #70: migrating unique_id %s -> %s (entity %s)",
                    _uid,
                    _new_uid,
                    _reg.entity_id,
                )
                ent_reg.async_update_entity(_reg.entity_id, new_unique_id=_new_uid)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    async_register_services(hass)
    return True


async def _background_first_refresh(
    coordinator: DataUpdateCoordinator[Any],
    name: str,
) -> None:
    """Run a coordinator's first refresh without blocking config entry setup.

    Exceptions are swallowed so a transient E2E/REST failure during startup
    does not fail the whole integration setup.
    """
    _LOGGER.debug(
        "EMALDO_DEBUG[background_first_refresh_start] name=%s "
        "last_update_success=%s",
        name,
        getattr(coordinator, "last_update_success", "n/a"),
    )
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:  # noqa: BLE001
        _LOGGER.debug(
            "%s first refresh failed in background", name, exc_info=True
        )
    _LOGGER.debug(
        "EMALDO_DEBUG[background_first_refresh_done] name=%s "
        "last_update_success=%s data_is_none=%s",
        name,
        getattr(coordinator, "last_update_success", "n/a"),
        coordinator.data is None,
    )


async def _async_options_updated(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Handle options update — restart schedule listeners."""
    data = hass.data[DOMAIN].get(entry.entry_id)
    if not data:
        return
    devices = data.get("devices") or [data]
    # A realtime-mode change (stream <-> poll, #41) alters how the realtime
    # coordinator is built, so it only takes effect on a full entry reload.
    from .const import CONF_REALTIME_STREAM_MODE, REALTIME_STREAM_MODE

    desired_stream_mode = bool(
        entry.options.get(CONF_REALTIME_STREAM_MODE, REALTIME_STREAM_MODE)
    )
    for item in devices:
        realtime = item.get("realtime")
        if realtime is not None and getattr(
            realtime, "_stream_mode", REALTIME_STREAM_MODE
        ) != desired_stream_mode:
            await hass.config_entries.async_reload(entry.entry_id)
            return

    for item in devices:
        schedule_coordinator: EmaldoScheduleCoordinator = item["schedule"]
        schedule_coordinator.async_setup_listeners()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        data = hass.data[DOMAIN].pop(entry.entry_id)
        devices = data.get("devices") or [data]
        for item in devices:
            item["schedule"].async_shutdown()
            await item["realtime"].async_shutdown()
            _summary = getattr(item["realtime"], "_prev_session_summary", None)
            if isinstance(_summary, dict):
                _device_id = item.get("id") or "unknown"
                _path = hass.config.path(f".storage/emaldo_session_{_device_id}.json")
                _summary["shutdown_ts"] = (
                    datetime.now().astimezone().isoformat(timespec="seconds")
                )
                _summary["stale_at_shutdown_s"] = (
                    round(_time.time() - (_summary.get("last_success") or _time.time()), 1)
                    if _summary.get("last_success")
                    else None
                )

                def _write_session(path: str, summary: dict) -> None:
                    import json as _json

                    with open(path, "w", encoding="utf-8") as fh:
                        _json.dump(summary, fh, indent=2)

                await hass.async_add_executor_job(
                    _write_session, _path, dict(_summary)
                )
                _LOGGER.info(
                    "EMALDO_DEBUG[prev_session_persist] written %s (stale=%s)",
                    _path,
                    _summary.get("stale_at_shutdown_s"),
                )
        async_release_shared_client(hass, entry)
        # Per-home storm-state holders (21204 storm fix, Phase 0) are shared
        # across config entries on the same home_id. Pop them only when no
        # other loaded entry still serves that home.
        _storm_state = hass.data.get(DOMAIN, {}).get("_storm_state")
        if _storm_state:
            for item in devices:
                _realtime = item.get("realtime")
                if _realtime is None:
                    continue
                _home_id = getattr(_realtime, "home_id", None)
                if _home_id is None or _home_id not in _storm_state:
                    continue
                if not any(
                    _other_data.get("devices")
                    and any(
                        getattr(_dev.get("realtime"), "home_id", None) == _home_id
                        for _dev in _other_data["devices"]
                    )
                    for _key, _other_data in hass.data.get(DOMAIN, {}).items()
                    if isinstance(_other_data, dict) and _key != entry.entry_id
                ):
                    _storm_state.pop(_home_id, None)
        if not hass.data[DOMAIN]:
            async_unregister_services(hass)
    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Return whether this device entry may be removed from the registry.

    Emaldo registers devices purely through entity ``DeviceInfo`` blocks and
    keeps no per-device state keyed on the device identifier. HA core already
    blocks removal while a device still owns live entities, so returning True
    here is safe: stale entries with zero entities can be cleaned up.
    """
    return True
