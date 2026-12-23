"""DataUpdateCoordinators for Emaldo.

Two coordinators:
* :class:`EmaldoCoordinator` â€” slow REST + battery details (60s interval)
* :class:`EmaldoRealtimeCoordinator` â€” fast E2E power flow via a persistent
  UDP session (10s interval).
"""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta
import errno
import functools
import logging
import struct
import threading
import time
from typing import Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .emaldo_lib import (
    EmaldoClient,
    EmaldoAuthError,
    EmaldoConnectionError,
    EmaldoE2ESessionExpired,
    PersistentE2ESession,
)
from .emaldo_lib.exceptions import EmaldoE2EError
from .emaldo_lib.e2e import (
    build_override_payload,
    build_subscription_packet,
    clustering_io_state_to_power_flow,
    decrypt_response,
    generate_nonce,
    get_power_flow_sanity_drops,
    _run_session,
    parse_ev_charging_info,
    set_ev_charging_mode_smart,
    set_ev_charging_mode_instant,
    EV_MODE_INSTANT_FULL,
    EV_MODE_INSTANT_FIXED,
    _EV_TYPE_GET_STATE,
    _SELLING_PROTECTION_SET_TYPE,
    _VIRTUALPOWERPLANT_SET_TYPE,
    _build_vpp_payload,
    read_battery_info as _standalone_read_battery_info,
    read_power_flow as _standalone_read_power_flow,
)

from .const import (
    DOMAIN,
    CONF_HOME_ID,
    CONF_DEVICE_ID,
    CONF_DEVICE_MODEL,
    CONF_DEVICE_NAME,
    DEFAULT_SCAN_INTERVAL,
    REALTIME_SCAN_INTERVAL,
    KEEPALIVE_INTERVAL,
    REALTIME_STREAM_MODE,
    CONF_REALTIME_STREAM_MODE,
    REALTIME_SUCCESS_WINDOW,
    RESUBSCRIBE_INTERVAL,
    STREAM_STALE_AFTER,
    STREAM_FRAME_GAP_RESUBSCRIBE,
    STREAM_MIN_RESUBSCRIBE_GAP,
    STREAM_LONG_STALL_RECONNECT,
    STREAM_STALL_FULL_RESET_SECONDS,
    STREAM_FIRST_FRAME_WAIT,
)
from .emaldo_lib.const import DEFAULT_MARKER_HIGH, DEFAULT_MARKER_LOW
from .parallel_guard import count_home_units, is_parallel_home
from .realtime_sanity import (
    REALTIME_POWER_ABS_MAX_W,
    get_invalid_realtime_power_channels,
)
from .shared_client import SharedEmaldoClient
from .storm_state import stall_reset_needs_fresh_creds

_LOGGER = logging.getLogger(__name__)

# beta49 (#77): the 0x49 clustering reading describes the whole cluster, so all
# config entries belonging to one home share a single cache. Exactly one unit
# per home fills it each cycle; the others read it instead of sending their own
# 0x49 probe (only the master answers, so a slave probe is pure stream traffic).
# value: {"flow": dict, "state": dict | None, "flow_at": float, "device_id": str}
_CLUSTERING_HOME_STATE: dict[str, dict] = {}



def parse_grid_rewards(raw: Any) -> dict[str, Any] | None:
    """Turn a ``get_fcr`` result into Grid Rewards values in major units.

    Returns None when the summary carries no ``total_ar`` (nothing to show).
    Amounts come in minor units (1/100 of the currency).
    """
    if not isinstance(raw, dict) or raw.get("total_ar") is None:
        return None

    def major(key: str) -> float | None:
        value = raw.get(key)
        if value is None:
            return None
        try:
            return round(float(value) / 100, 2)
        except (TypeError, ValueError):
            return None

    total = major("total_ar")
    if total is None:
        return None
    return {
        "total": total,
        "this_month": major("monthly_pr"),
        "last_month": major("last_monthly_pr"),
        "today": major("daily_pr"),
        "currency": raw.get("currency") or None,
        "model_type": raw.get("last_month_model_type") or None,
    }


class EmaldoCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Slow coordinator for REST battery/power data (60s)."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        shared_client: SharedEmaldoClient,
        *,
        device_id: str | None = None,
        device_model: str | None = None,
        device_name: str | None = None,
        persist_device_binding: bool = True,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self._entry = entry
        self._shared_client = shared_client
        self._device_id: str | None = device_id or entry.data.get(CONF_DEVICE_ID)
        self._model: str | None = device_model or entry.data.get(CONF_DEVICE_MODEL)
        self._device_name: str | None = device_name or entry.data.get(CONF_DEVICE_NAME)
        self._persist_device_binding = persist_device_binding
        self._emergency_charge_active: bool = False
        self._emergency_charge_start_t: object = None  # datetime.time | None
        self._emergency_charge_end_t: object = None    # datetime.time | None
        # Absolute window sent with the last ON command (unix seconds).  The
        # device stops charging on its own at ``end``, so the switch state has
        # to expire locally - there is no read-back command for it (#79).
        self._emergency_charge_start_unix: int | None = None
        self._emergency_charge_end_unix: int | None = None
        # Persisted so a restart in the middle of a session keeps the switch
        # on (and an expired window is dropped at startup).
        self._emergency_store: Store = Store(
            hass, 1, f"emaldo_emergency_charge_{entry.entry_id}"
        )
        self._emergency_cache_loaded: bool = False
        self._ev_poll_counter: int = 0
        # Facility ID (GSRN) numbers from the balance-contract info â€” fetched
        # exactly once at integration start (values are static once registered;
        # no per-poll API load). On a failed fetch (e.g. internet outage at
        # startup) fall back to the last-known values persisted via a Store.
        self._contract: dict = {}
        self._contract_fetch_started: bool = False
        self._contract_store: Store = Store(
            hass, 1, f"emaldo_facility_id_{entry.entry_id}"
        )
        # Grid Rewards (balancing income) from the FCR revenue summary — the
        # same totals the app shows on its Grid Rewards page. Home-level and
        # slow-moving, so fetched at most once an hour; the last-known values
        # are persisted so the sensors keep their value and unit across a
        # restart or a failed fetch.
        self._grid_rewards: dict = {}
        self._grid_rewards_loaded: bool = False
        self._grid_rewards_next_fetch: float = 0.0
        self._grid_rewards_store: Store = Store(
            hass, 1, f"emaldo_grid_rewards_{entry.entry_id}"
        )
        self._dual_power_fail_count: int = 0
        self._dual_power_fail_since: float | None = None
        self._dual_power_last_log: float = 0.0
        # Multi-unit ("parallel") support. The master unit of a home is
        # identified by the backend; see client.get_master_bmt().
        self._master_bmt: dict | None = None
        self._home_dual_power_open: bool | None = None
        # Outcome of the last master-BMT lookup: "pending" | "ok" |
        # "no_master" | "failed", plus the failure text when it failed.
        self._master_bmt_status: str = "pending"
        self._master_bmt_error: str | None = None
        self._rest_fail_count: int = 0
        self._rest_fail_since: float | None = None
        self._rest_last_log: float = 0.0

    @property
    def home_id(self) -> str:
        """Return the configured home ID."""
        return self._entry.data[CONF_HOME_ID]

    @property
    def device_id(self) -> str | None:
        """Return the discovered device ID."""
        return self._device_id

    @property
    def device_model(self) -> str | None:
        """Return the discovered device model."""
        return self._model

    @property
    def device_name(self) -> str | None:
        """Return the discovered device name."""
        return self._device_name

    @property
    def master_bmt(self) -> dict | None:
        """Master-unit info for this home, or *None* when not yet known.

        Populated from the backend's master-BMT lookup. The dict carries
        ``id``, ``model``, ``name``, ``group_id``, ``bmt_models`` and
        ``unit_count``.
        """
        return self._master_bmt

    @property
    def master_bmt_status(self) -> str:
        """Outcome of the last master-BMT lookup.

        One of "pending", "ok", "no_master" or "failed". "no_master" means
        the backend answered that this home has no master unit assigned,
        which is the normal answer for a home that is not configured as a
        multi-unit install.
        """
        return self._master_bmt_status

    @property
    def master_bmt_error(self) -> str | None:
        """Failure text of the last master-BMT lookup, or *None*."""
        return self._master_bmt_error

    @property
    def is_multi_unit(self) -> bool:
        """True when this home runs more than one unit ("parallel" install).

        The backend's own ``unit_count`` is not trusted on its own: a verified
        two-unit home reported ``unit_count`` 1 while naming a master (#88).
        A home therefore counts as multi-unit when the backend says so *or*
        when HA itself sees several units sharing this home's id.

        A missing master keeps this *False*: the backend names no master for a
        home it does not consider multi-unit, so a stale second entry cannot
        flip this on.
        """
        hass = getattr(self, "hass", None)
        data = getattr(hass, "data", None)
        domain_data = data.get(DOMAIN) if isinstance(data, dict) else None
        return is_parallel_home(self._master_bmt, domain_data, self.home_id)

    @property
    def is_master_device(self) -> bool:
        """True when this device is the home's master unit."""
        info = self._master_bmt
        if not info:
            return False
        master_id = info.get("id")
        return bool(master_id) and master_id == self._device_id

    def _aggregate_stats_enabled(self) -> bool:
        """Whether home-aggregated master statistics may be read.

        Disabled. ``/bmt/master/stats/...`` is dormant in the official app
        (no caller found in 3.0.x), its column semantics were never verified,
        and reading it has taken out sensors on both kinds of install: the
        master's battery/SoC sensors on a parallel home (#88) and every
        daily-statistics sensor on a single-unit home that the bogus
        ``bmt_models``-derived ``unit_count`` made look parallel (#94, 404s).
        Keep the per-unit ``/bmt/stats/...`` requests until those endpoints
        have been verified live; the data-plane route for them is already in
        ``DP_ENDPOINTS``.
        """
        return False

    @property
    def home_dual_power_open(self) -> bool | None:
        """Home-level dual-power state, or *None* when unknown/unavailable."""
        return self._home_dual_power_open

    def _reset_client(self) -> None:
        """Invalidate the shared REST client so the next request re-authenticates."""
        self._shared_client.reset()

    def _reset_client_auth(self) -> None:
        """Drop only the REST session/token; keep E2E caches and storm guards."""
        self._shared_client.reset_auth()

    def _ensure_client(self) -> EmaldoClient:
        """Create and authenticate the client if needed."""
        # 21204 storm guard (Phase 2.3): inject the per-home storm-state
        # resolver into the shared client so EmaldoClient's rotation guards
        # (_may_rotate_device/_forced_refresh_count) see the SAME holder that
        # the E2E session and stall-reset logic use. Lazy import sidesteps the
        # __init__ -> coordinator import cycle (same pattern as _ensure_session).
        if getattr(self._shared_client, "storm_state_provider", None) is None:
            from . import async_get_storm_state  # noqa: PLC0415

            self._shared_client.storm_state_provider = (
                lambda hid: async_get_storm_state(self.hass, hid)
            )
        client = self._shared_client.ensure_client()

        if self._device_id is None:
            did, model, name = client.find_device(self.home_id)
            self._device_id = did
            self._model = model
            self._device_name = name
        elif self._model is None or self._device_name is None:
            devices = client.list_devices(self.home_id)
            selected = next(
                (d for d in devices if str(d.get("id", "")) == self._device_id),
                None,
            )
            if selected is not None:
                self._model = selected.get("model")
                self._device_name = selected.get("name", self._device_id)
            else:
                _LOGGER.warning(
                    "Configured device_id %s not found in home %s, falling back to first discovered device",
                    self._device_id,
                    self.home_id,
                )
                did, model, name = client.find_device(self.home_id)
                self._device_id = did
                self._model = model
                self._device_name = name

        return client

    def _on_rest_recovered(self) -> None:
        """Reset REST failure counters and log recovery after outages."""
        if self._rest_fail_count > 0:
            _LOGGER.info(
                "REST data fetch recovered after %d consecutive connection failure(s)",
                self._rest_fail_count,
            )
        self._rest_fail_count = 0
        self._rest_fail_since = None
        self._rest_last_log = 0.0

    def _fallback_to_last_data_on_rest_failure(
        self, err: EmaldoConnectionError
    ) -> dict[str, Any] | None:
        """Return last known data on transient REST failures when available."""
        if self.data is None:
            return None

        import time as _time
        now = _time.time()
        if self._rest_fail_count == 0:
            self._rest_fail_since = now
        self._rest_fail_count += 1

        fail_dur = now - (self._rest_fail_since or now)
        if self._rest_fail_count == 1:
            _LOGGER.warning(
                "REST fetch failed (%s); keeping previous data",
                err,
            )
            self._rest_last_log = now
        elif fail_dur >= 3600 and now - self._rest_last_log >= 3600:
            _LOGGER.error(
                "REST fetch has failed for >%.0fh; keeping previous data (latest: %s)",
                fail_dur / 3600,
                err,
            )
            self._rest_last_log = now
        elif now - self._rest_last_log >= 600:
            _LOGGER.warning(
                "REST fetch still failing (%d consecutive); keeping previous data",
                self._rest_fail_count,
            )
            self._rest_last_log = now

        return self.data

    async def _async_persist_device_binding(self) -> None:
        """Persist resolved device binding into config entry data."""
        if not self._persist_device_binding:
            return
        if self._device_id is None or self._model is None:
            return

        current = self._entry.data
        if (
            current.get(CONF_DEVICE_ID) == self._device_id
            and current.get(CONF_DEVICE_MODEL) == self._model
            and current.get(CONF_DEVICE_NAME) == self._device_name
        ):
            return

        updated = dict(current)
        updated[CONF_DEVICE_ID] = self._device_id
        updated[CONF_DEVICE_MODEL] = self._model
        updated[CONF_DEVICE_NAME] = self._device_name or self._device_id
        self.hass.config_entries.async_update_entry(self._entry, data=updated)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch battery + power data from the REST API."""
        client: EmaldoClient | None = None
        for attempt in range(2):
            try:
                client = await self.hass.async_add_executor_job(self._ensure_client)
                await self._async_persist_device_binding()
                # Home-aggregated master stats (/bmt/master/stats/...): the
                # official app never calls them and they 404 / break sensors
                # on live installs (#88, #94). Disabled until verified; see
                # _aggregate_stats_enabled().
                agg = self._aggregate_stats_enabled()
                battery = await self.hass.async_add_executor_job(
                    functools.partial(
                        client.get_battery,
                        self.home_id,
                        self._device_id,
                        self._model,
                        master=agg,
                    )
                )
                power = await self.hass.async_add_executor_job(
                    functools.partial(
                        client.get_power,
                        self.home_id,
                        self._device_id,
                        self._model,
                        master=agg,
                    )
                )
                break
            except EmaldoAuthError:
                self._reset_client()
                if attempt == 0:
                    _LOGGER.debug("Session expired, re-authenticating")
                    continue
                raise UpdateFailed("Authentication failed after retry") from None
            except EmaldoConnectionError as err:
                if attempt == 0:
                    _LOGGER.debug(
                        "REST connection error on attempt %d/2, retrying once: %s",
                        attempt + 1,
                        err,
                    )
                    # Recreate Session/connection pool in case a stale socket caused the drop.
                    self._reset_client()
                    await asyncio.sleep(1)
                    continue
                if (fallback := self._fallback_to_last_data_on_rest_failure(err)) is not None:
                    return fallback
                raise UpdateFailed(f"Connection error: {err}") from err
            except Exception as err:
                raise UpdateFailed(f"Error fetching Emaldo data: {err}") from err

        self._on_rest_recovered()

        # Multi-unit ("parallel") support: master-BMT lookup and the
        # home-level dual-power state. Both probes are best-effort and
        # cached client-side (300 s per home), so a failure must never break
        # the update -- the stored values stay *None*.
        try:
            self._master_bmt = await self.hass.async_add_executor_job(
                client.get_master_bmt, self.home_id
            )
            if client is not None:
                self._master_bmt_status = client.master_bmt_status(self.home_id)
                self._master_bmt_error = client.master_bmt_error(self.home_id)
        except Exception as err:
            _LOGGER.debug("Master BMT lookup failed: %s", err)
            self._master_bmt = None
            self._master_bmt_status = "failed"
            self._master_bmt_error = str(err)

        if self._device_id:
            try:
                self._home_dual_power_open = await self.hass.async_add_executor_job(
                    client.get_is_home_dual_power_open,
                    self.home_id,
                    self._device_id,
                )
            except Exception as err:
                _LOGGER.debug("Home dual-power state fetch failed: %s", err)
                self._home_dual_power_open = None
        else:
            self._home_dual_power_open = None

        # Solar MPPT stats â€” best-effort, not all devices have solar
        solar = None
        try:
            solar = await self.hass.async_add_executor_job(
                client.get_solar, self.home_id, self._device_id, self._model
            )
        except Exception as err:
            _LOGGER.debug("Solar stats fetch failed: %s", err)

        # EV charging mode + schedule â€” best-effort, only Power Core
        # hardware (with EV charger) exposes these commands. Errors are
        # swallowed so a device without EV support doesn't break the
        # whole coordinator refresh.
        # Throttle to every 5th poll (~5 min) to avoid opening a competing
        # UDP session on every 60s cycle.
        ev = self.data.get("ev") if self.data else None
        self._ev_poll_counter += 1
        if self._ev_poll_counter >= 5:
            self._ev_poll_counter = 0
            try:
                ev = await self.hass.async_add_executor_job(
                    self._read_ev_state
                )
            except Exception as err:
                _LOGGER.debug("EV state fetch failed: %s", err)

        import time as _time
        # Facility ID (GSRN) â€” one-shot fetch, only on the first update
        # (integration start). CRITICAL deviation from upstream beta27: NO
        # per-poll counter, no 5th-poll throttle; exactly one attempt per HA
        # run. On failure serve the last-known value if available.
        if not self._contract_fetch_started:
            self._contract_fetch_started = True
            await self._load_contract_cache()
            try:
                contract = await self.hass.async_add_executor_job(
                    client.get_contract, self.home_id
                )
                contract_data: dict = (contract or {}).get("data") or {}
                if contract_data:
                    self._contract = {
                        "consumption_meter": contract_data.get(
                            "consumption_meter"
                        ),
                        "production_meter": contract_data.get(
                            "production_meter"
                        ),
                    }
                    await self._save_contract_cache()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Balance contract fetch failed: %s", err)
        # Grid Rewards: at most once an hour, best-effort.
        await self._async_refresh_grid_rewards(client)
        # Emergency charge window â€” one-shot restore at integration start so
        # a restart in the middle of a session keeps the switch on (#79).
        if not self._emergency_cache_loaded:
            self._emergency_cache_loaded = True
            await self._load_emergency_charge_cache()
        dp_ok = (
            battery.get("dual_power") is not None
            or power.get("dual_power") is not None
        )
        if not dp_ok:
            now = _time.time()
            if self._dual_power_fail_count == 0:
                self._dual_power_fail_since = now
            self._dual_power_fail_count += 1
            fail_dur = now - (self._dual_power_fail_since or now)
            if self._dual_power_fail_count == 1:
                _LOGGER.debug("is-dual-power-open unreachable (first occurrence)")
            elif fail_dur >= 3600 and now - self._dual_power_last_log >= 3600:
                _LOGGER.error(
                    "is-dual-power-open has been unreachable for >%.0fh",
                    fail_dur / 3600,
                )
                self._dual_power_last_log = now
            elif self._dual_power_fail_count == 2 or now - self._dual_power_last_log >= 600:
                _LOGGER.warning(
                    "is-dual-power-open unreachable (attempt %d)",
                    self._dual_power_fail_count,
                )
                self._dual_power_last_log = now
        else:
            if self._dual_power_fail_count > 1:
                _LOGGER.info(
                    "is-dual-power-open recovered after %d consecutive failures",
                    self._dual_power_fail_count,
                )
            self._dual_power_fail_count = 0
            self._dual_power_fail_since = None
            self._dual_power_last_log = 0.0

        return {
            "battery": battery,
            "power": power,
            "solar": solar,
            "ev": ev,
            "emergency_charge_active": self.emergency_charge_active_now(),
            "emergency_charge_start_t": self._emergency_charge_start_t,
            "emergency_charge_end_t": self._emergency_charge_end_t,
            "emergency_charge_start_unix": self._emergency_charge_start_unix,
            "emergency_charge_end_unix": self._emergency_charge_end_unix,
            "contract": self._contract,
            "grid_rewards": self._grid_rewards,
        }

    #: Seconds between two Grid Rewards fetches.
    _GRID_REWARDS_INTERVAL_S = 3600

    async def _async_refresh_grid_rewards(self, client: EmaldoClient) -> None:
        """Fetch the Grid Rewards summary when it is due; keep the last values.

        ``get_fcr`` returns amounts in minor units (1/100 of ``currency``):
        ``total_ar`` is the total income paid so far (the app's *Total
        Income*), ``monthly_pr`` / ``last_monthly_pr`` the estimate for this
        and the previous month and ``daily_pr`` the estimate for today.
        """
        if not self._grid_rewards_loaded:
            self._grid_rewards_loaded = True
            try:
                stored = await self._grid_rewards_store.async_load()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Grid Rewards cache load failed: %s", err)
                stored = None
            if isinstance(stored, dict) and stored:
                self._grid_rewards = stored
        now = time.monotonic()
        if now < self._grid_rewards_next_fetch:
            return
        self._grid_rewards_next_fetch = now + self._GRID_REWARDS_INTERVAL_S
        try:
            raw = await self.hass.async_add_executor_job(
                client.get_fcr, self.home_id
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Grid Rewards fetch failed: %s", err)
            return
        parsed = parse_grid_rewards(raw)
        if parsed is None:
            _LOGGER.debug("Grid Rewards summary had no total: %s", raw)
            return
        parsed["fetched_at"] = datetime.now().astimezone().isoformat(
            timespec="seconds"
        )
        self._grid_rewards = parsed
        try:
            await self._grid_rewards_store.async_save(parsed)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Grid Rewards cache save failed: %s", err)

    async def _load_contract_cache(self) -> None:
        """Load the last-known Facility ID (GSRN) values from storage."""
        try:
            stored = await self._contract_store.async_load()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Facility-ID cache load failed: %s", err)
            return
        if isinstance(stored, dict) and stored:
            self._contract = stored
            _LOGGER.debug(
                "Facility-ID cache loaded: consumption=%s production=%s",
                stored.get("consumption_meter"),
                stored.get("production_meter"),
            )

    async def _save_contract_cache(self) -> None:
        """Persist the latest Facility ID (GSRN) values."""
        try:
            await self._contract_store.async_save(self._contract)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Facility-ID cache save failed: %s", err)

    async def _load_emergency_charge_cache(self) -> None:
        """Restore the armed emergency-charge window after a restart."""
        import time as _time
        try:
            stored = await self._emergency_store.async_load()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Emergency-charge cache load failed: %s", err)
            return
        if not isinstance(stored, dict):
            return
        start_unix = stored.get("start_unix")
        end_unix = stored.get("end_unix")
        if not isinstance(end_unix, int):
            return
        if end_unix < int(_time.time()):
            _LOGGER.debug(
                "[EmergencyCharge] stored window already ended at %d, dropped",
                end_unix,
            )
            return
        self._emergency_charge_active = True
        self._emergency_charge_start_unix = (
            start_unix if isinstance(start_unix, int) else None
        )
        self._emergency_charge_end_unix = end_unix
        _LOGGER.debug(
            "[EmergencyCharge] session restored start=%s end=%d",
            self._emergency_charge_start_unix,
            end_unix,
        )

    async def _save_emergency_charge_cache(self) -> None:
        """Persist the armed window, or clear it when no session is armed."""
        payload: dict[str, int | None] = {}
        if (
            self._emergency_charge_active
            and self._emergency_charge_end_unix is not None
        ):
            payload = {
                "start_unix": self._emergency_charge_start_unix,
                "end_unix": self._emergency_charge_end_unix,
            }
        try:
            await self._emergency_store.async_save(payload)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Emergency-charge cache save failed: %s", err)

    def _read_ev_state(self) -> dict | None:
        """Read EV charging mode (wire 0x20) and schedule (wire 0x21).

        Runs synchronously in the executor. Returns a dict with keys
        ``mode``, ``fixed_kwh``, ``fixed_full_kwh``, ``price_percent``,
        ``weekdays`` (list of 24 ints), ``weekend`` (list of 24 ints),
        and ``sync`` (int), or *None* if the device doesn't support EV
        commands / both reads failed.
        """
        client = self._ensure_client()
        creds = client.get_e2e_credentials(self.home_id, self._device_id, self._model)

        # 1) Current mode + fixed values (0x20 â†’ 6 bytes)
        session_nonce = generate_nonce()
        mode_pkt = build_subscription_packet(
            creds, _EV_TYPE_GET_STATE, session_nonce, payload=b"",
        )
        mode_results = _run_session(
            creds, [("Read EV mode", mode_pkt)], timeout=3.0,
        )
        _, mode_resp = mode_results[0]
        mode_info = None
        if mode_resp is not None:
            mode_dec = decrypt_response(
                mode_resp, creds["chat_secret"],
                payload_validator=lambda p: len(p) == 6,
            )
            mode_info = parse_ev_charging_info(mode_dec)

        if mode_info is None:
            return None

        # 2) Schedule bitmaps (0x21 â†’ 7 bytes)
        sched_nonce = generate_nonce()
        sched_pkt = build_subscription_packet(
            creds, 0x21, sched_nonce, payload=b"",
        )
        sched_results = _run_session(
            creds, [("Read EV schedule", sched_pkt)], timeout=3.0,
        )
        _, sched_resp = sched_results[0]
        weekdays = [0] * 24
        weekend = [0] * 24
        sync_flag = 0
        if sched_resp is not None:
            sched_dec = decrypt_response(
                sched_resp, creds["chat_secret"],
                payload_validator=lambda p: len(p) >= 7,
            )
            if sched_dec is not None and len(sched_dec) >= 7:
                # Bytes 0..2 = weekdays bitmap, 3..5 = weekend, 6 = sync
                def _unpack(bs: bytes) -> list[int]:
                    return [(b >> i) & 1 for b in bs for i in range(8)]
                weekdays = _unpack(sched_dec[0:3])
                weekend = _unpack(sched_dec[3:6])
                sync_flag = sched_dec[6]

        return {
            **mode_info,
            "weekdays": weekdays,
            "weekend": weekend,
            "sync": sync_flag,
        }

    def _write_ev_mode(self, mode: int, fixed_kwh: int = 0) -> bool:
        """Write EV charging mode via E2E (synchronous, call via executor).

        Modes 1-3 are Smart sub-modes; 4-5 are Instant sub-modes.
        Returns True if the device acknowledged the write.
        """
        client = self._ensure_client()
        creds = client.get_e2e_credentials(self.home_id, self._device_id, self._model)
        if mode in (1, 2, 3):
            return set_ev_charging_mode_smart(creds, mode)
        if mode in (EV_MODE_INSTANT_FULL, EV_MODE_INSTANT_FIXED):
            return set_ev_charging_mode_instant(creds, mode, fixed_kwh=fixed_kwh)
        raise ValueError(f"Unknown EV mode: {mode}")

    def emergency_charge_active_now(self, now: float | None = None) -> bool:
        """Return True while an emergency charge session is really running.

        The device stops charging by itself when the window sent with the ON
        command expires, but it exposes no read-back for that session, so the
        window has to be evaluated locally.  Mirrors the Emaldo app, which
        treats the session as active only while ``on`` is set *and* the
        current time is inside ``startTime`` .. ``endTime``.  Without a known
        window the optimistic boolean is returned unchanged.

        ``now`` is an injectable unix timestamp (tests only).
        """
        import time as _time
        if not self._emergency_charge_active:
            return False
        end_unix = self._emergency_charge_end_unix
        if end_unix is None:
            return True
        current = _time.time() if now is None else now
        start_unix = self._emergency_charge_start_unix
        if start_unix is not None and current < start_unix:
            return False
        return current <= end_unix

    def _send_emergency_charge_via_stream(
        self, payload: bytes, label: str,
    ) -> bool:
        """Send E2E command on the persistent stream socket.

        Ensures the stream session exists (creates if needed) and sends the
        command through it, avoiding the second-socket conflict entirely.

        Returns True if relay acknowledged, False otherwise.
        """
        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
            if not entry_data:
                return False
            for item in entry_data.get("devices", [entry_data]):
                if item.get("power") is self:
                    rt = item.get("realtime")
                    if rt is None:
                        return False
                    session = rt._ensure_session()  # noqa: SLF001
                    client = self._ensure_client()
                    own_creds = client.get_e2e_credentials(
                        self.home_id, self._device_id, self._model,
                    )
                    resp = session.send_command_for_creds(0x01, payload, own_creds)
                    if resp is None:
                        _LOGGER.debug(
                            "[EmergencyCharge] %s stream cmd: timeout / no response "
                            "device=%s is_primary=%s",
                            label, self._device_id, getattr(rt, "_is_primary", True),
                        )
                        return False
                    if b"CONN_NOT_ESTABLISHED" in resp:
                        _LOGGER.debug(
                            "[EmergencyCharge] %s stream cmd: CONN_NOT_ESTABLISHED "
                            "device=%s is_primary=%s",
                            label, self._device_id, getattr(rt, "_is_primary", True),
                        )
                        return False
                    _LOGGER.debug(
                        "[EmergencyCharge] %s stream cmd: OK resp_len=%s "
                        "device=%s is_primary=%s",
                        label, len(resp), self._device_id,
                        getattr(rt, "_is_primary", True),
                    )
                    return True
        except Exception:
            _LOGGER.debug(
                "[EmergencyCharge] %s stream cmd: exception", label, exc_info=True,
            )
        return False

    def _write_emergency_charge_on(
        self, start_unix: int | None = None, end_unix: int | None = None
    ) -> None:
        """Start emergency charge via the persistent stream E2E session.

        If *start_unix* is None the device starts immediately (now).
        If *end_unix* is None the fallback is 1 hour from now.

        Attempt 0: stream path.  Attempt 1: standalone legacy command with
        fresh credentials (bypasses broken stream, #47).
        """
        import time as _time
        if start_unix is None:
            start_unix = int(_time.time())
        if end_unix is None:
            end_unix = start_unix + 3600
        payload = struct.pack("<BII", 1, start_unix, end_unix)
        _LOGGER.debug(
            "[EmergencyCharge] _write_emergency_charge_on start=%d end=%d device=%s",
            start_unix, end_unix, self._device_id,
        )
        client = self._ensure_client()
        for attempt in range(2):
            try:
                if attempt == 1:
                    _LOGGER.debug(
                        "[EmergencyCharge] ON retry via legacy standalone command"
                    )
                    ok = client.emergency_charge_window(
                        self.home_id, self._device_id, self._model,
                        start_unix=start_unix, end_unix=end_unix,
                    )
                else:
                    ok = self._send_emergency_charge_via_stream(payload, "ON")
                if not ok:
                    raise EmaldoE2ESessionExpired(
                        "Emergency charge ON rejected by relay"
                    )
                self._emergency_charge_active = True
                self._emergency_charge_start_unix = start_unix
                self._emergency_charge_end_unix = end_unix
                _LOGGER.debug(
                    "[EmergencyCharge] session window armed start=%d end=%d",
                    start_unix, end_unix,
                )
                return
            except EmaldoE2ESessionExpired:
                self._close_realtime_session()
                client.invalidate_e2e_session(
                    self.home_id, self._device_id, self._model
                )
                if attempt == 1:
                    raise
            except EmaldoAuthError:
                self._reset_client_auth()
                client = self._ensure_client()
                if attempt == 1:
                    raise

    def _write_emergency_charge_off(self) -> None:
        """Cancel active emergency charge.

        Attempt 0: stream path.  Attempt 1: standalone legacy command with
        fresh credentials (bypasses broken stream, #47).
        """
        payload = bytes(9)
        _LOGGER.debug(
            "[EmergencyCharge] _write_emergency_charge_off device=%s",
            self._device_id,
        )
        client = self._ensure_client()
        for attempt in range(2):
            try:
                if attempt == 1:
                    _LOGGER.debug(
                        "[EmergencyCharge] OFF retry via legacy standalone command"
                    )
                    ok = client.emergency_charge_off(
                        self.home_id, self._device_id, self._model,
                    )
                else:
                    ok = self._send_emergency_charge_via_stream(payload, "OFF")
                if not ok:
                    raise EmaldoE2ESessionExpired(
                        "Emergency charge OFF rejected by relay"
                    )
                self._emergency_charge_active = False
                self._emergency_charge_start_unix = None
                self._emergency_charge_end_unix = None
                return
            except EmaldoE2ESessionExpired:
                self._close_realtime_session()
                client.invalidate_e2e_session(
                    self.home_id, self._device_id, self._model
                )
                if attempt == 1:
                    raise
            except EmaldoAuthError:
                self._reset_client_auth()
                client = self._ensure_client()
                if attempt == 1:
                    raise

    def _close_realtime_session(self) -> None:
        """Close paired realtime coordinator's E2E stream session.

        Used after a stream-path command failure to force the next
        ``_ensure_session()`` call to create a fresh session (with a new
        handshake and potentially fresh credentials).  The coroutine is closed
        here only when scheduling itself failed, so it never fires a
        "was never awaited" warning on that path.
        """
        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
            if not entry_data:
                return
            for item in entry_data.get("devices", [entry_data]):
                if item.get("power") is self:
                    realtime = item.get("realtime")
                    if realtime is not None:
                        coro = realtime._close_session()
                        try:
                            future = asyncio.run_coroutine_threadsafe(
                                coro, self.hass.loop
                            )
                        except Exception:
                            coro.close()
                            raise
                        try:
                            future.result(timeout=5)
                        except Exception:
                            _LOGGER.debug(
                                "Failed to close paired stream session",
                                exc_info=True,
                            )
                    return
        except Exception:
            _LOGGER.debug("Failed to close paired stream session", exc_info=True)


class EmaldoRealtimeCoordinator(DataUpdateCoordinator[dict[str, Any] | None]):
    """Fast coordinator for E2E real-time power flow (10s).

    Uses :class:`PersistentE2ESession` to keep a UDP socket open across polls,
    reducing latency from ~500ms to ~85ms per read. A background task sends
    keepalive messages every 7 seconds to prevent the relay server from
    dropping the session (relay TTL ~10 s).
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        parent: EmaldoCoordinator,
        *,
        is_primary: bool = True,
    ) -> None:
        """Initialize the realtime coordinator.

        Args:
            hass: Home Assistant instance.
            entry: Config entry.
            parent: The slow :class:`EmaldoCoordinator` â€” used to share the
                authenticated REST client and device discovery.
            is_primary: ``True`` (default) means this coordinator owns the
                session (sends keepalive, reconnects on expiry). ``False`` â€”
                secondary device shares the primary's session via
                :meth:`PersistentE2ESession.read_power_flow_for_creds` and
                never sends ``Alive(home)`` (#47 multi-device collision fix).
        """
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_realtime",
            update_interval=timedelta(seconds=REALTIME_SCAN_INTERVAL),
        )
        self._entry = entry
        self._parent = parent
        self._is_primary = is_primary
        # Realtime transport mode is per-entry (default from const). Some
        # networks drop the device-initiated push datagrams the stream model
        # needs; those users can select the poll model in the options flow (#41).
        self._stream_mode: bool = bool(
            entry.options.get(CONF_REALTIME_STREAM_MODE, REALTIME_STREAM_MODE)
        )
        self._session: PersistentE2ESession | None = None
        # Serializes peak-shaving 0x58 pair-writes (two number entities share
        # one payload; RLock so _set_peak_shaving_reserve can re-enter the
        # nested pair-write without deadlocking).
        self._peak_shaving_lock = threading.RLock()
        # 21204 storm guard (Phase 2.4/2.5): per-home storm-state holder,
        # seeded lazily in _ensure_session once per stream-mode run. The
        # fall-back paths (_stall_reset_polls/_live_stream_diag) treat None
        # as "no holder seeded" and use the static defaults.
        self._storm_state: Any | None = None
        self._session_binding: tuple[str, str, str] | None = None
        self._unregister_home_secret: Callable[[], None] | None = None
        self._keepalive_task: asyncio.Task | None = None
        self._empty_reads: int = 0
        self._consecutive_read_errors: int = 0
        self._read_errors_since: float | None = None
        self._read_errors_last_log: float | None = None
        self._consecutive_reconnects: int = 0
        self._episode_drops: int = 0
        # Set when a session teardown follows a confirmed failure (empty-read
        # stall, undecryptable responses). The next `_ensure_session` then pulls
        # genuinely fresh E2E credentials instead of reusing the shared 10-min
        # cache, matching beta9's implicit "fresh e2e_login on every reconnect".
        self._needs_fresh_creds: bool = False
        # Consecutive poll-mode reads where the relay answered but nothing could
        # be decrypted/parsed (the stale-`chat_secret` signature). Distinct from
        # empty reads (no response at all).
        self._undecryptable_streak: int = 0
        # Frozen snapshot of key counters captured the moment a stall begins
        # (recent success rate first hits 0), preserved for after-the-fact
        # diagnosis since users report long after the stall started.
        self._stall_active: bool = False
        self._stall_snapshot: dict | None = None
        self._stall_onset_monotonic: float = 0.0
        # Consecutive stream-mode full-reset escalations without a successful
        # read in between. Repeated resets indicate the device-push frames
        # aren't reaching Home Assistant â€” either a deviceâ†’relay failure
        # (drain_packets>0, frames=0) or a network limitation (no traffic at
        # all). Used to emit a one-time "switch to poll mode" recommendation
        # with the correct classification (#41, #47, #61).
        self._consecutive_stream_stall_resets: int = 0
        self._stream_poll_mode_hint_logged: bool = False
        self._regulate_frequency: dict | None = None
        # Last master 0x49 clustering-iostate probe (#77 parallel homes).
        self._last_clustering_read_monotonic: float = 0.0
        # Last successful 0x49 flow, reused while the 0x30 frame stays empty so
        # the sensors do not flap back to 0 W between probes (#77).
        self._clustering_overlay: tuple[dict, dict | None] | None = None
        self._clustering_overlay_monotonic: float = 0.0
        self._clustering_cached_polls: int = 0
        self._clustering_diag: dict = {}
        # Why the 0x49 probe is allowed on this device ("master" / "home_units")
        # or None when it is disabled. Exposed as a diagnostic attribute.
        self._clustering_gate_reason: str | None = None
        # Seed so the first successful poll triggers an auxiliary-state read
        # immediately, regardless of the (mode-dependent) cadence below.
        self._balancing_poll_counter: int = (
            self._BALANCING_POLL_INTERVAL_STREAM
            if self._stream_mode
            else self._BALANCING_POLL_INTERVAL
        ) - 1
        self._battery_modules_poll_counter: int = 59  # trigger on first successful poll
        self._battery_modules: list[dict] = []
        # Currently-running battery module scan task (if any). The 0x06 scan
        # probes up to 13 cabinet slots and can take tens of seconds; running
        # it in the background keeps `_async_update_data` from blocking, so the
        # first power-flow reading reaches sensors immediately.
        self._battery_scan_task: asyncio.Task | None = None
        # Modules keyed by scan slot index so each physical cabinet slot keeps
        # a stable HA sensor even when modules respond in different orders or
        # some slots are temporarily silent (#23).
        self._battery_module_slots: dict[int, dict] = {}
        # Accessory state (Fans Pack 01-03 + Water Sensor) read via the
        # 0x0E/0x0D/0x04 one-shot accessory session (see
        # ``emaldo_lib.e2e.read_accessories``). Refreshed as a background task
        # on the same pattern as the battery-module scan so the scans never
        # hold the realtime session lock.
        self._accessories: dict = {}
        # Accessory state (Fans Pack + Water Sensor) is polled every 10
        # successful realtime reads (~100 s). The counter starts at 9 so the
        # scan fires on the FIRST poll after startup (no 100 s wait for the
        # values to appear), then repeats as a safety net: accessory values
        # are static between fan spin-up/down and leak events, but a scan can
        # abort (transient E2E failure) and the once-only model would then
        # leave the sensors unknown until a restart. Periodic re-scan keeps
        # them recoverable without adding meaningful API load.
        self._accessories_poll_counter: int = 9  # trigger on first successful poll
        self._accessories_scan_task: asyncio.Task | None = None
        # Full-cabinet discovery flag: after the first successful scan,
        # subsequent scans re-probe only known slots (fast re-scan).
        # Hardware add/remove requires integration restart â€” no periodic
        # full rescan is performed.
        self._battery_startup_full_done: bool = False
        self._battery_store: Store = Store(
            hass, 1, f"emaldo_battery_modules_{entry.entry_id}"
        )
        self._battery_cache_loaded: bool = False
        # -- Stats for diagnostic sensor --
        self.stats_total_polls: int = 0
        self.stats_successful_polls: int = 0
        # Rolling success window (beta13e): outcome (True/False) of the most
        # recent polls, used for a "recent" success rate that recovers after an
        # outage instead of being permanently dragged down like the cumulative
        # rate. The previous poll's outcome is finalised at the top of the next
        # poll (a one-poll lag, negligible for a 240-sample window).
        self._recent_poll_outcomes: deque[bool] = deque(
            maxlen=REALTIME_SUCCESS_WINDOW
        )
        self._recent_window_prev_success: int = 0
        self.stats_empty_reads: int = 0
        self.stats_reconnects: int = 0
        self.stats_keepalive_failures: int = 0
        self.stats_reconnect_probes: int = 0
        self.stats_reconnects_avoided: int = 0
        self.stats_last_success: float | None = None
        self.stats_last_failure: float | None = None
        self.stats_last_read_error: str | None = None
        self.stats_last_reconnect: float | None = None
        self.stats_last_reconnect_reason: str | None = None
        self.stats_reconnect_reasons: dict[str, int] = {
            "auth_expired": 0,
            "read_error": 0,
            "empty_reads": 0,
            "invalid_payload": 0,
            "poll_stall_reset": 0,
            "stream_stall_reset": 0,
            "keepalive_session_expired_21204": 0,
            "keepalive_closed": 0,
            "keepalive_exception": 0,
            "keepalive_response_timeout": 0,
            "keepalive_other": 0,
        }
        self.stats_keepalive_failures_session_expired: int = 0
        self.stats_keepalive_failures_closed: int = 0
        self.stats_keepalive_failures_exception: int = 0
        self.stats_keepalive_failures_other: int = 0
        self.stats_keepalive_failures_response_timeout: int = 0
        # Lifetime count of poll-mode reads where the relay answered but the
        # payload could not be decrypted/parsed (stale-secret signature).
        self.stats_undecryptable_polls: int = 0
        # Outcome of the most recent session handshake (ok/no_response/21204).
        self.stats_last_handshake_response: str | None = None
        self.stats_e2e_rtt_last_ms: float | None = None
        self.stats_e2e_rtt_min_ms: float | None = None
        self.stats_e2e_rtt_max_ms: float | None = None
        self.stats_e2e_rtt_total_ms: float = 0.0
        self.stats_e2e_rtt_samples: int = 0
        self.stats_empty_reconnect_deferrals_healthy_keepalive: int = 0
        self.stats_powerflow_initial_timeouts: int = 0
        self.stats_powerflow_initial_session_expired: int = 0
        self.stats_powerflow_initial_nonmatching: int = 0
        self.stats_powerflow_drain_packets_seen: int = 0
        self.stats_powerflow_drain_regfreq_hits: int = 0
        self.stats_powerflow_drain_powerflow_hits: int = 0
        self.stats_powerflow_drain_session_expired: int = 0
        self.stats_powerflow_drain_timeouts: int = 0
        self.stats_powerflow_drain_exhausted: int = 0
        self.stats_powerflow_sanity_drops: int = 0
        self._last_powerflow_sanity_drops: int = 0
        self.stats_powerflow_last_diag: dict[str, int | bool] = {}
        # -- Cumulative subscribe-and-stream counters (survive reconnects) --
        self.stats_stream_frames_total: int = 0
        self.stats_stream_resubscribes_total: int = 0
        self.stats_stream_reconnects_total: int = 0
        # Cumulative reconnect-reason breakdown, mirroring stats_stream_reconnects_total
        # so the diagnostic sensor compares like-for-like (the per-session reasons dict
        # in stream_diagnostics() resets on every session recreation, while the
        # reconnect *count* is accumulated across sessions â€” #47 beta16h-C4).
        self.stats_stream_reconnect_reasons: dict[str, int] = {}
        self.stats_stream_last_reconnect_reason: str | None = None
        # Cumulative drained-datagram breakdown (beta16k), split into three
        # scopes and accumulated cross-session (same delta pattern as the
        # reconnect reasons above) so the sensor shows lifetime totals, not just
        # the current session's (which resets on every rebuild):
        #   * stats_stream_keepalive_acks  â€” benign relay presence/keepalive
        #     chatter (alive/notice/srv/SERVER). Expected, ignore.
        #   * stats_stream_relay_status    â€” decrypted benign relay status/ACK
        #     pushes ({status_json, control_text}). Expected, ignore.
        #   * stats_stream_drain_unparsed(+_categories) â€” frames we genuinely
        #     could not parse ({binary, undecryptable}). undecryptable > 0 is the
        #     only value that indicates a real decrypt problem.
        self.stats_stream_keepalive_acks: int = 0
        self.stats_stream_relay_status: dict[str, int] = {}
        self.stats_stream_drain_unparsed_categories: dict[str, int] = {}
        self.stats_stream_drain_unparsed: int = 0
        self._last_stream_frames_seen: int = 0
        self._last_stream_resubs_seen: int = 0
        self._last_stream_reconnects_seen: int = 0
        self._last_stream_reasons_seen: dict[str, int] = {}
        self._last_stream_keepalive_acks_seen: int = 0
        self._last_stream_relay_status_seen: dict[str, int] = {}
        self._last_stream_drain_categories_seen: dict[str, int] = {}
        # Latest stream diagnostics snapshot (reconnect-reason breakdown etc.)
        self._stream_diag: dict = {}
        # Diagnostic info collected by executor thread, logged from main thread
        self._e2e_diag: str = "(not yet called)"
        self._last_keepalive_success: float | None = None
        self._empty_reconnect_deferral_streak: int = 0
        #: Set to ``True`` once the very first successful E2E read completes.
        #: Entities use this to suppress state writes during the initial
        #: handshake/reconnect phase, preventing a flash of "unavailable" over
        #: previously restored sensor values on HA restart.
        self._successful_first_refresh: bool = False
        # -- Legacy (beta9-style) fallback -----------------------------------
        # When the persistent-session model cannot recover on a network (the
        # stream/poll full-reset escalations keep firing with no successful read
        # in between), fall back to the beta9 read model: a fresh UDP socket +
        # full handshake + single 0x30 read per poll, no persistent session.
        # Both #41 and #47 reporters confirm beta9 is stable on their networks
        # while the persistent model yields zero usable frames even after full
        # client resets. Latched until the integration is reloaded.
        self._legacy_fallback_active: bool = False
        # Full-reset escalations (stream_stall_reset / poll_stall_reset) since
        # the last successful read. Any successful read resets this to 0.
        self._stall_resets_without_success: int = 0
        # Outcome of the most recent session-routed override (type 0x1A) write,
        # or *None* if none attempted yet.  Set by :meth:`_send_override_via_stream`.
        self.stats_override_last_result: dict | None = None

    # -- Proxy properties so sensors can share one class across coordinators --

    @property
    def home_id(self) -> str:
        return self._parent.home_id

    @property
    def device_id(self) -> str | None:
        return self._parent.device_id

    @property
    def device_model(self) -> str | None:
        return self._parent.device_model

    @property
    def device_name(self) -> str | None:
        return self._parent.device_name

    async def async_shutdown(self) -> None:
        """Cancel keepalive, battery scan and close the UDP session."""
        _LOGGER.info(
            "Emaldo realtime coordinator shutdown: total_polls=%s "
            "successful=%s stall_active=%s legacy_fallback_active=%s "
            "last_success=%s",
            self.stats_total_polls,
            self.stats_successful_polls,
            self._stall_active,
            self._legacy_fallback_active,
            getattr(self, "stats_last_success", None),
        )
        # Session telemetry persisted for the next boot (reboot-resolution
        # correlation: did shutdown state get fixed by a restart, or was the
        # outage external?). Written here â€” NOT in __init__.py unload â€” because
        # HA core stop does not call async_unload_entry, so unload-only writes
        # silently miss every restart. <__init__.py> unload additionally
        # re-writes the same summary (idempotent overwrite).
        self._prev_session_summary = {
            "total_polls": self.stats_total_polls,
            "successful_polls": self.stats_successful_polls,
            "stall_active": self._stall_active,
            "legacy_fallback_active": self._legacy_fallback_active,
            "last_success": getattr(self, "stats_last_success", None),
        }
        try:
            _dev = (
                getattr(getattr(self, "_parent", None), "device_id", None)
                or "unknown"
            )
            _p = self.hass.config.path(f".storage/emaldo_session_{_dev}.json")
            import time as _tm

            _dup = dict(self._prev_session_summary)
            _dup["shutdown_ts"] = (
                datetime.now().astimezone().isoformat(timespec="seconds")
            )
            _ls = _dup.get("last_success")
            _dup["stale_at_shutdown_s"] = (
                round(_tm.time() - _ls, 1) if _ls else None
            )

            def _write_session(path: str, payload: dict) -> None:
                import json as _json

                with open(path, "w", encoding="utf-8") as _fh:
                    _json.dump(payload, _fh, indent=2)

            # The write is blocking, so it runs in the executor, not on the
            # loop â€” same pattern as __init__.py's _write_session. Exceptions
            # raised here are still covered by the guard below, which now
            # covers a failure raised *inside the executor thread* instead of
            # one raised inline.
            #
            # Deliberately NOT widened: asyncio.CancelledError (a BaseException,
            # so this guard never covered it) keeps propagating â€” swallowing it
            # would suppress the caller's cancellation and let a cancelled
            # shutdown keep running past its await. A closed-loop RuntimeError
            # is not special-cased either: the session close further below is
            # an executor job too and would raise the same error unguarded, so
            # guarding only this call would be false assurance.
            await self.hass.async_add_executor_job(_write_session, _p, _dup)
            _LOGGER.info(
                "EMALDO_DEBUG[prev_session_persist] written %s (stale=%s)",
                _p,
                _dup.get("stale_at_shutdown_s"),
            )
        except (OSError, ValueError) as _exc:  # never break shutdown
            _LOGGER.warning("Emaldo session telemetry persist failed: %s", _exc)
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            try:
                await self._keepalive_task
            except (asyncio.CancelledError, Exception):
                pass
            self._keepalive_task = None
        if self._battery_scan_task is not None:
            self._battery_scan_task.cancel()
            try:
                await self._battery_scan_task
            except (asyncio.CancelledError, Exception):
                pass
            self._battery_scan_task = None
        if self._accessories_scan_task is not None:
            self._accessories_scan_task.cancel()
            try:
                await self._accessories_scan_task
            except (asyncio.CancelledError, Exception):
                pass
            self._accessories_scan_task = None
        if self._session is not None:
            _LOGGER.debug(
                "Shutdown: closing E2E session for device %s",
                self.device_id,
            )
            await self.hass.async_add_executor_job(self._session.close)
            self._pop_device_session()
            self._invalidate_session_ref()

    def _invalidate_session_ref(self) -> None:
        """Drop local references to the active E2E session and binding."""
        # Fold the outgoing session's reconnect reasons into the cumulative
        # totals before the per-session dict is lost (the new session starts
        # empty). Guards against a None session (e.g. double-invalidate).
        if self._session is not None:
            self._merge_stream_reasons(self._session)
            self._last_stream_reasons_seen = {}
            self._last_stream_keepalive_acks_seen = 0
            self._last_stream_relay_status_seen = {}
            self._last_stream_drain_categories_seen = {}
        self._session = None
        self._session_binding = None
        # Unregister home secret rotation callback so old session is not
        # re-keyed after replacement (#47).
        if self._unregister_home_secret is not None:
            try:
                self._unregister_home_secret()
            except Exception:  # noqa: BLE001
                pass
            self._unregister_home_secret = None
        # Restart per-session stream counter tracking from zero so the next
        # session's counters accumulate correctly into the cumulative totals.
        self._last_stream_frames_seen = 0
        self._last_stream_resubs_seen = 0
        self._last_stream_reconnects_seen = 0

    # -- Per-device E2E sessions + home-secret coordination (Option C) ------ #

    @property
    def _device_session_key(self) -> tuple:
        return (self._parent.home_id, self._parent._device_id)

    def _get_device_session(self) -> PersistentE2ESession | None:
        """Return this device's E2E session, or *None*."""
        return self.hass.data.get(DOMAIN, {}).get(
            "_device_sessions", {}
        ).get(self._device_session_key)

    def _set_device_session(self, session: PersistentE2ESession) -> None:
        """Store this device's E2E session."""
        self.hass.data.setdefault(DOMAIN, {}).setdefault(
            "_device_sessions", {}
        )[self._device_session_key] = session

    def _pop_device_session(self) -> PersistentE2ESession | None:
        """Remove and return this device's E2E session."""
        sessions = self.hass.data.get(DOMAIN, {}).get("_device_sessions", {})
        return sessions.pop(self._device_session_key, None)

    # ----------------------------------------------------------------------- #

    def _ensure_session(self) -> PersistentE2ESession:
        """Return this device's E2E session.

        Each device creates its own persistent UDP socket (established as
        itself via ``Alive(home)`` + ``Alive(device)`` + â€¦).  The primary
        device also publishes the current ``home_end_secret`` to a shared
        home-level dict so secondary devices use the same (non-rotated)
        home secret â€” preventing the 21204 ping-pong (#47 Option C).
        """
        dev_session = self._get_device_session()
        if dev_session is not None and not dev_session.closed:
            self._session = dev_session
            return dev_session

        # Close stale local reference if any
        if self._session is not None and not self._session.closed:
            try:
                self._session.close()
            except Exception:  # noqa: BLE001
                pass
            self._invalidate_session_ref()

        client = self._parent._ensure_client()  # noqa: SLF001
        home_id = self._parent.home_id
        device_id = self._parent._device_id  # noqa: SLF001
        model = self._parent._model  # noqa: SLF001
        if device_id is None or model is None:
            raise UpdateFailed("Device not yet discovered")

        binding = (home_id, device_id, model)

        creds = client.get_e2e_credentials(
            home_id, device_id, model, force_refresh=self._needs_fresh_creds,
            allow_home_refresh=self._is_primary,
        )
        if self._needs_fresh_creds:
            _LOGGER.info(
                "E2E session rebuild after failure â€” forced fresh credentials"
            )
        self._needs_fresh_creds = False

        # Primary publishes home secret proactively at session creation,
        # so the shared dict is populated before secondary's _ensure_session
        # runs (#47 Phase 4).
        if self._is_primary:
            self.hass.data.setdefault(DOMAIN, {}).setdefault(
                "_home_secrets", {}
            )[home_id] = {
                "home_end_secret": creds.get("home_end_secret", ""),
                "home_chat_secret": creds.get("home_chat_secret", ""),
            }

        # For secondary: override home secret from primary-managed shared dict
        if not self._is_primary:
            home_secrets = self.hass.data.get(DOMAIN, {}).get(
                "_home_secrets", {}
            ).get(home_id, {})
            if home_secrets:
                creds["home_end_secret"] = home_secrets.get(
                    "home_end_secret", creds["home_end_secret"]
                )
                creds["home_chat_secret"] = home_secrets.get(
                    "home_chat_secret", creds["home_chat_secret"]
                )

        PersistentE2ESession.register_device_key(
            home_id, device_id, creds["chat_secret"]
        )
        _LOGGER.debug(
            "E2E session host: %s (device=%s is_primary=%s)",
            creds.get("host", "(default)"), device_id, self._is_primary,
        )

        def _creds_provider(*, force_refresh: bool = False) -> dict:
            try:
                new_creds = self._parent._ensure_client().get_e2e_credentials(
                    home_id, device_id, model, force_refresh=force_refresh,
                    allow_home_refresh=self._is_primary,
                )
            except EmaldoAuthError:
                self._parent._reset_client()
                new_creds = self._parent._ensure_client().get_e2e_credentials(
                    home_id, device_id, model, force_refresh=True,
                    allow_home_refresh=self._is_primary,
                )
            # Primary publishes home secret to shared dict after each refresh
            if self._is_primary:
                self.hass.data.setdefault(DOMAIN, {}).setdefault(
                    "_home_secrets", {}
                )[home_id] = {
                    "home_end_secret": new_creds.get("home_end_secret", ""),
                    "home_chat_secret": new_creds.get("home_chat_secret", ""),
                }
            else:
                # Secondary overrides home secret from primary's published value
                home_secrets = self.hass.data.get(DOMAIN, {}).get(
                    "_home_secrets", {}
                ).get(home_id, {})
                if home_secrets:
                    new_creds["home_end_secret"] = home_secrets.get(
                        "home_end_secret", new_creds["home_end_secret"]
                    )
                    new_creds["home_chat_secret"] = home_secrets.get(
                        "home_chat_secret", new_creds["home_chat_secret"]
                    )
            return new_creds

        self._session = PersistentE2ESession(
            creds,
            home_id=home_id,
            log=lambda msg: _LOGGER.debug("[E2E] %s", msg),
            creds_provider=_creds_provider,
        )
        self._session.connect()
        _session = self._session  # local ref for thread safety
        # Guard against a None session here: _invalidate_session_ref sets
        # self._session = None during teardown, and if _ensure_session races
        # with that, reading .last_handshake_response raises
        # AttributeError: 'NoneType' object has no attribute ... (#61 beta24).
        if _session is not None:
            self.stats_last_handshake_response = _session.last_handshake_response
        self._set_device_session(_session)
        self._session_binding = binding

        # Home secret rotation callback â€” primary publishes after rotation
        _s = self._session
        self._unregister_home_secret = client.register_home_secret_callback(
            self._parent.home_id,
            lambda home_data, s=_s: (
                s.rekey_home(home_data) if s is not None and not s.closed else None
            ),
        )

        if self._stream_mode:
            # Lazy import: sidesteps the __init__ -> coordinator import cycle.
            from . import async_get_storm_state  # noqa: PLC0415

            _storm_state = async_get_storm_state(self.hass, self._parent.home_id)
            self._storm_state = _storm_state
            self._session.start_stream(
                resubscribe_interval=RESUBSCRIBE_INTERVAL,
                keepalive_interval=KEEPALIVE_INTERVAL,
                frame_gap_resubscribe=STREAM_FRAME_GAP_RESUBSCRIBE,
                min_resubscribe_gap=STREAM_MIN_RESUBSCRIBE_GAP,
                stale_after=STREAM_STALE_AFTER,
                long_stall=STREAM_LONG_STALL_RECONNECT,
                storm_state=_storm_state,
            )
            import time as _time
            _first_frame_deadline = _time.perf_counter() + STREAM_FIRST_FRAME_WAIT
            _session = self._session
            # Guard: the session can be invalidated (rotate/reset ->
            # _invalidate_session_ref sets self._session = None) between the
            # stream-mode check above and here. Without this, the frame-wait
            # loop calls None.get_latest_power_flow() -> AttributeError, which
            # surfaces as a spurious read_error reconnect. Return the (None)
            # session so the caller's normal re-create path handles it.
            if _session is None:
                return self._session
            while _time.perf_counter() < _first_frame_deadline:
                if (
                    _session.get_latest_power_flow(max_age=STREAM_STALE_AFTER)
                    is not None
                ):
                    break
                _time.sleep(0.2)
        return self._session

    def _send_override_via_stream(
        self,
        slot_values: bytes,
        *,
        high_marker: int = DEFAULT_MARKER_HIGH,
        low_marker: int = DEFAULT_MARKER_LOW,
        battery_range_override: bool = False,
    ) -> bool:
        """Send override slots on persistent session socket (type 0x1A).

        Uses the existing E2E session instead of opening a competing one-shot
        UDP socket, avoiding the ``Alive(home)`` collision that caused the
        relay to reject commands with ``CONN_NOT_ESTABLISHED``.

        Returns True if the relay acknowledged the override, False otherwise.
        """
        try:
            session = self._ensure_session()
            client = self._parent._ensure_client()
            own_creds = client.get_e2e_credentials(
                self._parent.home_id,
                self._parent._device_id,  # noqa: SLF001
                self._parent._model,  # noqa: SLF001
            )
            payload = build_override_payload(
                high_marker=high_marker, low_marker=low_marker,
                battery_range_override=battery_range_override,
                slot_values=slot_values,
            )
            # Fix B (beta16k): close the cross-thread TOCTOU. Between
            # _ensure_session()'s `closed` check and the send below, the
            # session's socket can be torn down concurrently by another thread
            # â€” the stream reconnect thread (primary) or the home-secret
            # rekey_home callback fired after a primary rotation (any device in
            # a multi-unit home). Sending on that dead fd raises
            # OSError(EBADF). Re-check `closed` immediately before the send; if
            # the session was invalidated under us, treat it as a transient
            # "session rebuilding" condition and let the caller (services.py)
            # retry rather than sending on a dead socket. No re-acquire loop â€”
            # a single deterministic bail-out keeps this safe during a mass
            # rekey across many units.
            if session.closed:
                _LOGGER.debug(
                    "[Override] stream cmd: session rebuilding (closed before "
                    "send) device=%s is_primary=%s",
                    self._parent._device_id, self._is_primary,
                )
                self.stats_override_last_result = {
                    "success": False, "failure_reason": "conn_not_established",
                }
                self._pop_device_session()
                self._invalidate_session_ref()
                self._needs_fresh_creds = True
                return False
            resp = session.send_command_for_creds(0x1A, payload, own_creds)
            if resp is None:
                _LOGGER.debug(
                    "[Override] stream cmd: timeout/no-response "
                    "device=%s is_primary=%s",
                    self._parent._device_id, self._is_primary,
                )
                self.stats_override_last_result = {
                    "success": False, "failure_reason": "timeout",
                }
                session.close()
                self._pop_device_session()
                self._invalidate_session_ref()
                self._needs_fresh_creds = True
                return False
            if b"CONN_NOT_ESTABLISHED" in resp:
                _LOGGER.debug(
                    "[Override] stream cmd: CONN_NOT_ESTABLISHED "
                    "device=%s is_primary=%s",
                    self._parent._device_id, self._is_primary,
                )
                self.stats_override_last_result = {
                    "success": False, "failure_reason": "conn_not_established",
                }
                session.close()
                self._pop_device_session()
                self._invalidate_session_ref()
                self._needs_fresh_creds = True
                return False
            _LOGGER.debug(
                "[Override] stream cmd: OK resp_len=%s "
                "device=%s is_primary=%s",
                len(resp), self._parent._device_id, self._is_primary,
            )
            self.stats_override_last_result = {
                "success": True, "failure_reason": None,
            }
            return True
        except OSError as exc:
            # Fix A (beta16k): a bare socket error here is almost always the
            # benign cross-thread teardown race â€” the session's fd was closed by
            # the stream reconnect thread or a rekey_home callback between our
            # `closed` re-check and recvfrom, surfacing as EBADF (Errno 9). This
            # is transient and retryable, not a bug: log it quietly (no
            # Traceback) and classify it like CONN_NOT_ESTABLISHED so
            # services.py retries on a freshly rebuilt session. Any *other*
            # OSError (real network fault) is re-raised into the generic
            # handler below so it is still surfaced with a full Traceback.
            if exc.errno == errno.EBADF:
                _LOGGER.debug(
                    "[Override] stream cmd: session socket closed mid-send "
                    "(EBADF, benign reconnect race) device=%s is_primary=%s",
                    self._parent._device_id, self._is_primary,
                )
                self.stats_override_last_result = {
                    "success": False, "failure_reason": "conn_not_established",
                }
                self._pop_device_session()
                self._invalidate_session_ref()
                self._needs_fresh_creds = True
                return False
            _LOGGER.debug(
                "[Override] stream cmd: OSError device=%s",
                self._parent._device_id, exc_info=True,
            )
            self.stats_override_last_result = {
                "success": False, "failure_reason": "exception",
            }
            return False
        except Exception:
            _LOGGER.debug(
                "[Override] stream cmd: exception device=%s",
                self._parent._device_id, exc_info=True,
            )
            self.stats_override_last_result = {
                "success": False, "failure_reason": "exception",
            }
            return False

    def _read_power_flow(
        self, newer_than: float | None = None,
    ) -> dict | None:
        """Synchronous helper that runs in the executor."""
        if self._legacy_fallback_active:
            if not self._is_primary:
                # Secondary cannot use legacy fallback (would send
                # Alive(home) and collide with primary session).
                return None
            # Persistent/stream session gave up on this network â€” use the
            # beta9-style one-shot read model (see _read_power_flow_legacy).
            return self._read_power_flow_legacy()
        session = self._ensure_session()
        # _ensure_session returns None when the session was invalidated
        # (rotate/reset) during its own first-frame wait (coordinator.py:1060).
        # Treat that as "not ready yet" â€” let the normal re-create path on the
        # next poll handle it instead of dereferencing None below and surfacing
        # a spurious AttributeError read_error reconnect.
        if session is None:
            return None
        # Register this device's chat_secret in the session's cross-device
        # key registry so the stream drain loop can decrypt packets from
        # other devices on the same home (#47 beta15f). The creds call is
        # a no-op cache lookup (no API call) when the TTL is fresh.
        if self.device_id and self.device_id not in PersistentE2ESession._device_key_registry.get(self.home_id, {}):  # noqa: SLF001
            try:
                _client = self._parent._ensure_client()  # noqa: SLF001
                _creds = _client.get_e2e_credentials(
                    self.home_id, self.device_id, self.device_model,
                )
                PersistentE2ESession.register_device_key(
                    self.home_id, self.device_id, _creds["chat_secret"],
                )
            except Exception:  # noqa: BLE001 â€” best-effort; stream works without alt keys
                _LOGGER.debug("Failed to register device key for cross-device decryption")
        if self._is_primary and self._stream_mode:
            # Stream mode: the background receiver keeps the freshest frame
            # cached. Just read it; the subscribe/keepalive/reconnect work is
            # all handled by the stream thread.
            data = session.get_latest_power_flow(
                max_age=STREAM_STALE_AFTER, device_id=self.device_id,
                min_recv_monotonic=newer_than,
            )
            self._accumulate_stream_stats(session)
            # Sample RTT here too: stream mode returns before the legacy RTT
            # block below, so without this the cumulative e2e_rtt_* stats stay
            # empty even though the session measures RTT on every _send_raw
            # (handshake/keepalive/command) (#47 beta16h-C4 RTT gap).
            self._sample_session_rtt(session)
            self._stream_diag = session.stream_diagnostics()
            self._e2e_diag = (
                f"stream frames={self.stats_stream_frames_total} "
                f"resubs={self.stats_stream_resubscribes_total} "
                f"reconnects={self.stats_stream_reconnects_total} "
                f"pkts={self._stream_diag.get('drain_packets')} "
                f"unparsed={self._stream_diag.get('drain_unparsed')} "
                f"last_reason={self._stream_diag.get('last_reconnect_reason')} "
                f"creds_refresh={self._stream_diag.get('creds_refresh_queued')} "
                f"result={'data' if data else 'None'} "
                f"stall_ivl={self._stall_reset_interval_s()}s "
                f"storm_active={self._storm_state_active()}"
            )
            if data is None and session.closed:
                self._invalidate_session_ref()
                return data
            return self._merge_clustering_io_state(session, data)
        # Collect diagnostic info â€” will be logged from main thread in _async_update_data
        self._e2e_diag = f"host={session._creds.get('host','?')} has_log={session._log is not None} closed={session.closed}"
        data = session.read_power_flow()
        self._e2e_diag += f" result={'data' if data else 'None'}"
        diag = session.last_power_flow_diag
        self.stats_powerflow_last_diag = diag
        self.stats_powerflow_initial_timeouts += int(diag.get("initial_timeout", 0))
        self.stats_powerflow_initial_session_expired += int(
            diag.get("initial_session_expired", 0)
        )
        self.stats_powerflow_initial_nonmatching += int(
            diag.get("initial_nonmatching", 0)
        )
        self.stats_powerflow_drain_packets_seen += int(
            diag.get("drain_packets_seen", 0)
        )
        self.stats_powerflow_drain_regfreq_hits += int(
            diag.get("drain_regfreq_hits", 0)
        )
        self.stats_powerflow_drain_powerflow_hits += int(
            diag.get("drain_powerflow_hits", 0)
        )
        self.stats_powerflow_drain_session_expired += int(
            diag.get("drain_session_expired", 0)
        )
        self.stats_powerflow_drain_timeouts += int(
            diag.get("drain_timeout", 0)
        )
        self.stats_powerflow_drain_exhausted += int(
            diag.get("drain_exhausted", 0)
        )
        self._sample_session_rtt(session)
        cur = get_power_flow_sanity_drops()
        delta = cur - self._last_powerflow_sanity_drops
        if delta > 0:
            self.stats_powerflow_sanity_drops += delta
        self._last_powerflow_sanity_drops = cur
        if data is None and session.closed:
            # Session died mid-read - force recreation on next call
            self._invalidate_session_ref()
            return data
        return self._merge_clustering_io_state(session, data)

    _CLUSTERING_PROBE_INTERVAL_S = 30.0
    # A successful 0x49 read is reused for this long.  Must exceed the probe
    # interval so a steady parallel home never falls back to the empty 0x30
    # frame between probes, but stay short enough to notice a silent master.
    _CLUSTERING_OVERLAY_TTL_S = 180.0

    def _home_unit_count(self) -> int:
        """Return how many units HA sees for this home across all entries.

        Delegates to :func:`parallel_guard.count_home_units` so the probe gate
        and ``EmaldoCoordinator.is_multi_unit`` can never disagree about what a
        parallel home is. It must work even when the backend refuses to name a
        master (``masterBmtId is null``).
        """
        try:
            hass = getattr(self, "hass", None)
            hass_data = getattr(hass, "data", None)
            domain_data = (
                hass_data.get(DOMAIN) if isinstance(hass_data, dict) else None
            )
            return count_home_units(domain_data, self._parent.home_id)
        except Exception:  # noqa: BLE001 - diagnostics only
            return 1

    def _clustering_probe_reason(self) -> str | None:
        """Return why the 0x49 probe is allowed here, or None when it is not.

        ``master``: the backend named this device the master unit (the
        originally shipped beta46 gate).

        ``home_units``: HA sees two or more units sharing this ``home_id``
        while the backend names no master at all. Parallel-capable homes in
        that half-paired state still answer 0x49 on their real master, and
        without the probe every unit stays at 0 W (#77).
        """
        try:
            multi = self._parent.is_multi_unit
            is_master = self._parent.is_master_device
        except Exception:  # noqa: BLE001 - property access is best-effort
            multi = False
            is_master = False
        if multi and is_master:
            return "master"
        try:
            if self._home_unit_count() > 1:
                return "home_units"
        except Exception:  # noqa: BLE001 - diagnostics only
            return None
        return None

    def _clustering_home_key(self) -> str:
        """Key for the home-scoped 0x49 cache; falls back to the device id."""
        try:
            home_id = self._parent.home_id
        except Exception:  # noqa: BLE001 - entry may lack a home id
            home_id = None
        if home_id:
            return str(home_id)
        return str(getattr(self._parent, "_device_id", "home"))

    def _merge_clustering_io_state(
        self, session: PersistentE2ESession, data: dict | None,
    ) -> dict | None:
        """Overlay master 0x49 values on parallel homes (#77).

        On a parallel home the 0x30 frame is a per-slave placeholder: the
        battery and PV channels arrive as literal zeros even while the master
        reports real power. The official app does not rely on 0x30 there by
        reading ``get_clustering_iostate`` (cmd 0x49) from the master instead.
        Probe it only when the 0x30 frame looks empty, at most every
        ``_CLUSTERING_PROBE_INTERVAL_S`` seconds, and never on single-unit
        homes. The probe is allowed when the backend named this device the
        master, or - since the backend often refuses to name one even on a
        parallel home - when HA itself sees several units for this home.

        ``battery_w``, ``solar_w`` and ``soc`` are always overlaid. ``grid_w``
        is overlaid only when the 0x49 sample carries a real grid measurement
        (a meter reading, or the inverter flow when no meter is fitted): a
        plugged-in meter that reports 0 W / 0 W would otherwise erase the live
        grid value from 0x30 (#77).
        """
        # Resolve the gate first so the reason is reported even on polls that
        # carry no frame at all (that is exactly the case worth diagnosing).
        reason = self._clustering_probe_reason()
        if reason != self._clustering_gate_reason:
            # Log only on change: the gate is polled every few seconds, but a
            # user-supplied log must show whether beta47 is even running and
            # why the probe is armed or not (#77).
            _LOGGER.info(
                "[#77] clustering probe gate=%s device=%s units=%s "
                "multi_unit=%s master=%s",
                reason, self._parent._device_id,  # noqa: SLF001
                self._home_unit_count(),
                getattr(self._parent, "is_multi_unit", None),
                getattr(self._parent, "is_master_device", None),
            )
        self._clustering_gate_reason = reason
        if data is None:
            return data
        if reason is None:
            self._clustering_overlay = None
            return data
        if data.get("battery_w") not in (0, None) or data.get("solar_w") not in (0, None):
            # The 0x30 frame carries real values, so it wins and any cached
            # overlay is dropped: the home is no longer emitting placeholders.
            self._clustering_overlay = None
            _CLUSTERING_HOME_STATE.pop(self._clustering_home_key(), None)
            return data

        now = time.monotonic()
        device_id = self._parent._device_id  # noqa: SLF001
        shared = _CLUSTERING_HOME_STATE.setdefault(self._clustering_home_key(), {})
        leader = shared.get("device_id")
        flow = shared.get("flow")
        state = shared.get("state")
        flow_at = shared.get("flow_at", 0.0)
        cache_fresh = (
            flow is not None
            and now - flow_at <= self._CLUSTERING_OVERLAY_TTL_S
        )
        applied = "cached" if cache_fresh else None
        # One prober per home: whoever filled a still-valid cache keeps
        # refreshing it; everyone else just reads it. When the cache expires
        # any unit may probe, so an offline master never wedges the home.
        may_probe = cache_fresh is False or leader is None or leader == device_id
        if may_probe and (
            now - self._last_clustering_read_monotonic >= self._CLUSTERING_PROBE_INTERVAL_S
        ):
            self._last_clustering_read_monotonic = now
            probed_flow = None
            probed_state = None
            try:
                probed_state = session.read_clustering_io_state()
                if probed_state is not None:
                    probed_flow = clustering_io_state_to_power_flow(probed_state)
            except Exception as err:  # noqa: BLE001 - never break the poll path
                self._clustering_diag = {
                    "result": "error", "error": str(err), "at": now,
                    "gate": reason, "device_id": device_id, "leader": leader,
                    "applied": "cached" if cache_fresh else None,
                }
                _LOGGER.debug("[#77] clustering iostate probe failed: %s", err)
                if not cache_fresh:
                    return data
                applied = "cached"
            if probed_flow is not None:
                flow, state, flow_at = probed_flow, probed_state, now
                leader = device_id
                shared.update({
                    "flow": flow,
                    "state": state,
                    "flow_at": now,
                    "device_id": device_id,
                })
                applied = "fresh"
                self._clustering_cached_polls = 0
                self._clustering_diag = {
                    "result": "ok",
                    "at": now,
                    "gate": reason,
                    "device_id": device_id,
                    "leader": device_id,
                    "battery_w": flow["battery_w"],
                    "solar_w": flow["solar_w"],
                    "grid_w": flow["grid_w"],
                    "grid_applied": bool(flow.get("grid_measured", True)),
                    "soc": flow["soc"],
                    "bsensor_valid": flow["bsensor_valid"],
                    "applied": applied,
                }
                _LOGGER.debug(
                    "[#77] clustering overlay (%s) battery=%sW solar=%sW "
                    "grid=%sW%s soc=%s%%",
                    reason, flow["battery_w"], flow["solar_w"], flow["grid_w"],
                    "" if flow.get("grid_measured", True) else " (meter silent)",
                    flow["soc"],
                )
            elif probed_state is None and not cache_fresh:
                self._clustering_diag = {
                    "result": "empty", "at": now, "gate": reason,
                    "device_id": device_id, "leader": leader,
                }
                return data
            elif not cache_fresh:
                # Probe errored with nothing cached: nothing to publish.
                return data

        if flow is None:
            return data
        self._clustering_overlay = (flow, state)
        self._clustering_overlay_monotonic = flow_at

        merged = dict(data)
        merged["battery_w"] = flow["battery_w"]
        merged["solar_w"] = flow["solar_w"]
        # The 0x49 grid value is only usable when it is a real measurement.
        # A plugged-in meter that reads 0 W / 0 W says nothing about the grid,
        # and overwriting the 0x30 value there erased a live grid reading for
        # the whole discharge window (#77).
        grid_applied = bool(flow.get("grid_measured", True))
        if grid_applied:
            merged["grid_w"] = flow["grid_w"]
        merged["soc"] = flow["soc"]
        merged["power_flow_source"] = (
            "clustering" if applied == "fresh" else "clustering_cached"
        )
        merged["clustering_io_state"] = state
        if applied == "cached":
            self._clustering_cached_polls += 1
            self._clustering_diag = {
                **self._clustering_diag,
                "result": self._clustering_diag.get("result", "cached"),
                "at": flow_at,
                "gate": reason,
                "device_id": device_id,
                "leader": leader,
                "battery_w": flow["battery_w"],
                "solar_w": flow["solar_w"],
                "grid_w": flow["grid_w"],
                "grid_applied": grid_applied,
                "soc": flow["soc"],
                "bsensor_valid": flow["bsensor_valid"],
                "applied": "cached",
                "cached_polls": self._clustering_cached_polls,
            }
        return merged

    def _accumulate_stream_stats(self, session: PersistentE2ESession) -> None:
        """Roll per-session stream counters into cumulative coordinator totals.

        The session's ``_stream_*`` counters reset to 0 whenever the session is
        rebuilt (reconnect / rebind). Tracking the last-seen value and adding
        deltas â€” or the full value after a reset â€” keeps the diagnostic totals
        monotonic across the whole integration lifetime.
        """
        for cur, last_attr, total_attr in (
            (session._stream_frames_received, "_last_stream_frames_seen", "stats_stream_frames_total"),  # noqa: SLF001
            (session._stream_resubscribes, "_last_stream_resubs_seen", "stats_stream_resubscribes_total"),  # noqa: SLF001
            (session._stream_reconnects, "_last_stream_reconnects_seen", "stats_stream_reconnects_total"),  # noqa: SLF001
        ):
            last = getattr(self, last_attr)
            if cur >= last:
                setattr(self, total_attr, getattr(self, total_attr) + (cur - last))
            else:
                # Counter reset (new session object) â€” add the new value whole.
                setattr(self, total_attr, getattr(self, total_attr) + cur)
            setattr(self, last_attr, cur)
        # Carry the per-session reconnect-reason breakdown into the cumulative
        # totals (delta vs last poll) so stream_reconnect_reasons stays in
        # lockstep with stream_reconnects across session recreations.
        self._merge_stream_reasons(session)

    def _merge_stream_reasons(self, session: PersistentE2ESession) -> None:
        """Fold the session's per-session reason counts into the cumulative totals.

        Uses a per-key delta against ``_last_stream_reasons_seen`` so repeated
        polls within one session do not double-count. On session recreation the
        caller resets ``_last_stream_reasons_seen`` to ``{}`` so the fresh (empty)
        session produces zero deltas.
        """
        cur = getattr(session, "_stream_reconnect_reasons", {}) or {}
        last = self._last_stream_reasons_seen
        for key, val in cur.items():
            delta = val - last.get(key, 0)
            if delta > 0:
                self.stats_stream_reconnect_reasons[key] = (
                    self.stats_stream_reconnect_reasons.get(key, 0) + delta
                )
        last_reason = getattr(session, "_stream_last_reconnect_reason", None)
        if last_reason is not None:
            self.stats_stream_last_reconnect_reason = last_reason
        self._last_stream_reasons_seen = dict(cur)
        # Fold the drained-datagram counts using the same delta pattern (beta16k)
        # so lifetime totals survive session recreation. Three separate scopes:
        # keepalive_acks (int), relay_status (dict), drain_unparsed (dict).
        cur_ka = int(getattr(session, "_stream_keepalive_acks", 0) or 0)
        ka_delta = cur_ka - self._last_stream_keepalive_acks_seen
        if ka_delta > 0:
            self.stats_stream_keepalive_acks += ka_delta
        self._last_stream_keepalive_acks_seen = cur_ka

        cur_rs = getattr(session, "_stream_relay_status", {}) or {}
        last_rs = self._last_stream_relay_status_seen
        for key, val in cur_rs.items():
            delta = val - last_rs.get(key, 0)
            if delta > 0:
                self.stats_stream_relay_status[key] = (
                    self.stats_stream_relay_status.get(key, 0) + delta
                )
        self._last_stream_relay_status_seen = dict(cur_rs)

        cur_cats = getattr(session, "_stream_drain_unparsed_categories", {}) or {}
        last_cats = self._last_stream_drain_categories_seen
        for key, val in cur_cats.items():
            delta = val - last_cats.get(key, 0)
            if delta > 0:
                self.stats_stream_drain_unparsed_categories[key] = (
                    self.stats_stream_drain_unparsed_categories.get(key, 0) + delta
                )
                self.stats_stream_drain_unparsed += delta
        self._last_stream_drain_categories_seen = dict(cur_cats)

    def _sample_session_rtt(self, session: PersistentE2ESession) -> None:
        """Fold the session's latest UDP RTT into the cumulative RTT stats.

        The session measures RTT on every ``_send_raw`` exchange (handshake,
        keepalive, command). In stream mode the periodic poll reads a cached
        frame and returns before the legacy RTT-sampling block, so sample it
        here too. No packets are sent and no protocol behavior changes â€” this
        only copies an already-computed side effect (#47 beta16h-C4 RTT gap).
        """
        rtt_ms = session.last_rtt_ms
        if rtt_ms is None:
            return
        # Ignore implausible samples. A UDP round-trip to the relay is always
        # tens of ms (every observed sample is 50-120 ms); anything < 1 ms is a
        # measurement artifact (clock granularity on a cached/local path, or a
        # sub-millisecond positive value that would round to 0.0 and corrupt the
        # min stat). Reject so stats_e2e_rtt_min_ms stays truthful.
        if rtt_ms < 1.0:
            return
        self.stats_e2e_rtt_last_ms = round(rtt_ms, 1)
        self.stats_e2e_rtt_total_ms += rtt_ms
        self.stats_e2e_rtt_samples += 1
        if self.stats_e2e_rtt_min_ms is None or rtt_ms < self.stats_e2e_rtt_min_ms:
            self.stats_e2e_rtt_min_ms = rtt_ms
        if self.stats_e2e_rtt_max_ms is None or rtt_ms > self.stats_e2e_rtt_max_ms:
            self.stats_e2e_rtt_max_ms = rtt_ms

    def _record_reconnect(self, reason: str, ts: float) -> None:
        """Record a reconnect/reset event with a classified root cause."""
        self.stats_reconnects += 1
        self.stats_last_reconnect = ts
        self.stats_last_reconnect_reason = reason
        self.stats_reconnect_reasons[reason] = (
            self.stats_reconnect_reasons.get(reason, 0) + 1
        )

    def _maybe_update_stall_snapshot(self) -> None:
        """Freeze diagnostics the moment the recent window goes fully cold.

        Users report stalls hours after they begin, by which point the live
        counters have moved on. Capturing a one-shot snapshot at stall onset
        preserves the state that actually matters for diagnosis. The snapshot is
        re-armed once a successful poll re-warms the rolling window.
        """
        import time as _time
        window = self._recent_poll_outcomes
        min_samples = min(REALTIME_SUCCESS_WINDOW, 12)
        recent_cold = len(window) >= min_samples and not any(window)
        if recent_cold and not self._stall_active:
            self._stall_active = True
            self._stall_snapshot = self._build_stall_snapshot()
            self._stall_onset_monotonic = _time.monotonic()
            _LOGGER.warning(
                "E2E realtime stall detected (no successful poll in the last %d "
                "polls) â€” snapshot captured for diagnostics: %s",
                len(window),
                self._stall_snapshot,
            )
        elif any(window):
            self._stall_active = False
            if self._stall_snapshot is not None:
                _LOGGER.info(
                    "E2E realtime stall resolved after %.0fs (snapshot was "
                    "captured at onset for diagnostics)",
                    _time.monotonic() - self._stall_onset_monotonic,
                )
                self._stall_snapshot = None

    def _storm_state_active(self) -> bool:
        """True when the per-home storm-state holder is seeded (stream mode)."""
        return getattr(self, "_storm_state", None) is not None

    def _stall_reset_interval_s(self) -> int:
        """Stall-reset interval driving the empty-read threshold (Phase 2.5).

        Laddered by the storm-state holder: repeated frameless stalls raise
        the interval (120 -> 300 -> 900 s). Falls back to the static const
        when no holder is seeded.
        """
        ss = getattr(self, "_storm_state", None)
        return ss.reset_interval() if ss is not None else STREAM_STALL_FULL_RESET_SECONDS

    def _stall_reset_polls(self) -> int:
        """Consecutive empty-read threshold before a full stall reset (2.5)."""
        return max(1, round(self._stall_reset_interval_s() / REALTIME_SCAN_INTERVAL))

    async def _live_stream_diag(self) -> dict:
        """Fresh receiver diagnostics; falls back to the cached snapshot.

        Session methods are executor-bound (receiver thread), so the live
        read must hop threads. Any failure degrades to the cached dict â€”
        the stall gate must never raise.
        """
        session = getattr(self, "_session", None)
        if session is not None and not session.closed:
            try:
                live = await self.hass.async_add_executor_job(
                    session.stream_diagnostics
                )
                if live:
                    self._stream_diag = dict(live)
            except Exception:  # noqa: BLE001 â€” gate must never break recovery
                pass
        return dict(self._stream_diag or {})

    def _build_stall_snapshot(self) -> dict[str, Any]:
        """Assemble the diagnostic snapshot recorded at stall onset."""
        return {
            "captured": datetime.now().astimezone().isoformat(timespec="seconds"),
            "stream_mode": self._stream_mode,
            "total_polls": self.stats_total_polls,
            "successful_polls": self.stats_successful_polls,
            "empty_reads_lifetime": self.stats_empty_reads,
            "consecutive_reconnects": self._consecutive_reconnects,
            "reconnects_lifetime": self.stats_reconnects,
            "undecryptable_streak": self._undecryptable_streak,
            "undecryptable_polls_lifetime": self.stats_undecryptable_polls,
            "last_reconnect_reason": self.stats_last_reconnect_reason,
            "last_read_error": self.stats_last_read_error,
            "last_handshake_response": self.stats_last_handshake_response,
            "powerflow_last_diag": dict(self.stats_powerflow_last_diag),
            "stream_diag": dict(self._stream_diag) if self._stream_mode else None,
            "stall_reset_interval_s": self._stall_reset_interval_s(),
            "storm_active": self._storm_state_active(),
            "e2e_rtt_last_ms": self.stats_e2e_rtt_last_ms,
        }

    #: After a write, poll the device's reported state until a frame received
    #: AFTER the command (the ``newer_than`` gate in ``_write_verified``) shows
    #: the requested value. A single 1s wait read a pre-command streamed
    #: power-flow frame â€” the relay/device applies mode changes with internal
    #: latency (observed: the official app also lags) and the cached frame can
    #: be up to STREAM_STALE_AFTER seconds old, so confirmation falsely failed
    #: and the caller (e.g. Battery Optimizer) re-fired the command in a loop
    #: (#61 PV timing analysis). Poll every ``_WRITE_VERIFY_POLL_S`` up to
    #: ``_WRITE_VERIFY_MAX_WAIT_S`` total.
    _WRITE_VERIFY_POLL_S = 1.0
    _WRITE_VERIFY_MAX_WAIT_S = 20.0
    _WRITE_VERIFY_MAX_POLLS = 20

    def _write_verified(
        self,
        write_fn: Callable[..., None],
        read_fn: Callable[..., dict | None],
        result_key: str,
        expected: Any,
        label: str,
    ) -> Any:
        """Write a command and confirm the device actually applied it (#51, #61).

        Several switch commands were previously fire-and-forget: once the write
        returned without raising, the caller assumed success â€” even though a
        command can be transmitted successfully and still never take effect on
        the device. This retries the write+read-back cycle and logs a warning
        instead of silently reporting success when it never converges.

        The write is retried across ``_WRITE_VERIFY_MAX_POLLS`` attempts: a
        single command can be dropped or ignored by the device on the first
        try (UDP / relay unreliability), so re-sending on every attempt is what
        lets confirmation converge. After each write we wait
        ``_WRITE_VERIFY_POLL_S`` and read back the live device state; if it
        matches ``expected`` we return, otherwise we retry. This is the beta25
        retry model, restored after beta26's read-only poll regressed
        confirmation for every verified switch write (#61).

        Returns the last confirmed value (which may differ from ``expected``), or
        ``None`` if no read ever succeeded, so callers can reflect the real
        device state instead of assuming the write worked.
        """
        import time

        confirmed_value = None
        # Retry the full write+read-back cycle. beta26 removed this retry and
        # only polled reads behind a fresh-frame gate (calling
        # read_fn(newer_than=...), which only _read_power_flow accepts â€” the
        # other three verified switches would have raised). The first 0x41 send
        # is sometimes dropped by the relay, so without the retry the device
        # never re-received the command and confirmation never converged.
        # Restore the working beta25 model.
        for attempt in range(self._WRITE_VERIFY_MAX_POLLS):
            write_fn()
            time.sleep(self._WRITE_VERIFY_POLL_S)
            confirmed = read_fn()
            if confirmed is not None:
                confirmed_value = confirmed.get(result_key)
                if confirmed_value == expected:
                    return confirmed_value
            if attempt < self._WRITE_VERIFY_MAX_POLLS - 1:
                _LOGGER.debug(
                    "%s not yet confirmed (attempt %d/%d, target=%s, read=%s)",
                    label, attempt + 1, self._WRITE_VERIFY_MAX_POLLS,
                    expected, confirmed_value,
                )
        _LOGGER.warning(
            "%s command was not confirmed by the device after %d attempts "
            "(target=%s, last confirmed=%s)",
            label, self._WRITE_VERIFY_MAX_POLLS, expected, confirmed_value,
        )
        return confirmed_value

    def _write_thirdparty_pv(self, enabled: bool) -> None:
        """Send SET_THIRDPARTYPV_ON (0x41) via the existing persistent session.

        Routing the command through the active session socket avoids the
        conflict that would arise from opening a second socket with
        ``_run_session`` while the keepalive loop is running.

        On auth or session expiry the client and session are reset and the
        command is retried once with fresh credentials.
        """
        payload = bytes([0x01 if enabled else 0x00])
        for attempt in range(2):
            try:
                session = self._ensure_session()
                cl = self._parent._ensure_client()
                own_creds = cl.get_e2e_credentials(
                    self._parent.home_id, self._parent._device_id,
                    self._parent._model,
                )
                session.send_command_for_creds(0x41, payload, own_creds)
                return
            except EmaldoAuthError:
                # REST token expired â€” force full re-login on next _ensure_session
                self._parent._reset_client()  # noqa: SLF001
                self._invalidate_session_ref()
                if attempt == 1:
                    raise
            except EmaldoE2EError:
                # UDP session closed/expired â€” drop it so _ensure_session reconnects
                self._invalidate_session_ref()
                if attempt == 1:
                    raise

    def _write_thirdparty_pv_verified(self, enabled: bool) -> Any:
        """Write third-party PV state and confirm the device applied it (#51).

        ``_read_power_flow`` decodes ``thirdparty_pv_on`` from the regular
        realtime power-flow packet, so it doubles as a fresh confirmation
        read with no separate device query needed.
        """
        return self._write_verified(
            lambda: self._write_thirdparty_pv(enabled),
            self._read_power_flow,
            "thirdparty_pv_on",
            enabled,
            "Third-party PV",
        )

    def _write_sell_back_to_grid(self, enabled: bool) -> None:
        """Enable or disable grid export (sell-back to grid) via set_virtualpowerplant.

        Uses ``set_virtualpowerplant`` (type 0x05).  The APK dispatcher
        (case 47) includes the account user-id in the payload when the user is
        logged in; the device firmware uses it for VPP authorisation.
        Payload: ``[on(1B), len(1B), user_id_utf8(N B)]`` when user_id is
        available, or ``[on(1B)]`` only as a fallback.
        """
        for attempt in range(2):
            try:
                session = self._ensure_session()
                cl = self._parent._ensure_client()
                own_creds = cl.get_e2e_credentials(
                    self._parent.home_id, self._parent._device_id,
                    self._parent._model,
                )
                user_id: str = own_creds.get("user_id", "")
                payload = _build_vpp_payload(enabled, user_id)
                session.send_command_for_creds(_VIRTUALPOWERPLANT_SET_TYPE, payload, own_creds)
                return
            except EmaldoAuthError:
                self._parent._reset_client()  # noqa: SLF001
                self._invalidate_session_ref()
                if attempt == 1:
                    raise
            except EmaldoE2EError:
                self._invalidate_session_ref()
                if attempt == 1:
                    raise

    def _read_virtualpowerplant(
        self, newer_than: float | None = None,
    ) -> dict | None:
        """Read sell-back-to-grid state (0x06) via the persistent session.

        ``newer_than`` is accepted for parity with ``_read_power_flow`` (the
        write-verify path passes it) but ignored here: this is a direct device
        query returning authoritative current state, not a cached frame.
        """
        session = self._ensure_session()
        return session.read_virtualpowerplant()

    def _write_sell_back_to_grid_verified(self, enabled: bool) -> Any:
        """Write sell-back-to-grid state and confirm the device applied it (#51)."""
        return self._write_verified(
            lambda: self._write_sell_back_to_grid(enabled),
            self._read_virtualpowerplant,
            "sell_back_to_grid_on",
            enabled,
            "Sell-back-to-grid",
        )

    def _write_sell_limit(self, enabled: bool, threshold: int) -> None:
        """Set sell-limit protection (set_sellingprotection, type 0x5E).

        Args:
            enabled:   True = sell limit active; False = no limit.
            threshold: Daily limit in kWh/day (1-300).
        """
        payload = struct.pack("<BI", 0x01 if enabled else 0x00, max(0, threshold))
        for attempt in range(2):
            try:
                session = self._ensure_session()
                cl = self._parent._ensure_client()
                own_creds = cl.get_e2e_credentials(
                    self._parent.home_id, self._parent._device_id,
                    self._parent._model,
                )
                session.send_command_for_creds(_SELLING_PROTECTION_SET_TYPE, payload, own_creds)
                return
            except EmaldoAuthError:
                self._parent._reset_client()  # noqa: SLF001
                self._invalidate_session_ref()
                if attempt == 1:
                    raise
            except EmaldoE2EError:
                self._invalidate_session_ref()
                if attempt == 1:
                    raise

    def _read_sell_limit(self) -> dict | None:
        """Read sell-limit (selling protection) state via the persistent session."""
        session = self._ensure_session()
        return session.read_selling_protection()

    def _write_sell_limit_verified(self, enabled: bool, threshold: int) -> Any:
        """Write sell-limit state and confirm the device applied it (#51)."""
        return self._write_verified(
            lambda: self._write_sell_limit(enabled, threshold),
            self._read_sell_limit,
            "selling_protection_on",
            enabled,
            "Sell limit",
        )

    def _write_manual_selling(self, on: bool, target_kwh: int) -> None:
        """Enable or disable manual energy selling (type 0x80).

        Args:
            on:         True = start selling; False = stop selling.
            target_kwh: Target energy to sell in kWh (integer, ignored when off).
        """
        payload = struct.pack("<BIB", 1 if on else 0, max(0, target_kwh), 0)
        for attempt in range(2):
            try:
                session = self._ensure_session()
                cl = self._parent._ensure_client()
                own_creds = cl.get_e2e_credentials(
                    self._parent.home_id, self._parent._device_id,
                    self._parent._model,
                )
                session.send_command_for_creds(0x80, payload, own_creds)
                return
            except EmaldoAuthError:
                self._parent._reset_client()  # noqa: SLF001
                self._invalidate_session_ref()
                if attempt == 1:
                    raise
            except EmaldoE2EError:
                self._invalidate_session_ref()
                if attempt == 1:
                    raise

    def _read_manual_selling(self) -> dict | None:
        """Read manual-selling state (0x81) via the persistent session."""
        session = self._ensure_session()
        return session.read_manual_selling()

    def _write_manual_selling_verified(self, on: bool, target_kwh: int) -> Any:
        """Write manual-selling state and confirm the device applied it (#58)."""
        return self._write_verified(
            lambda: self._write_manual_selling(on, target_kwh),
            self._read_manual_selling,
            "enabled",
            on,
            "Manual selling",
        )

    def _read_peak_shaving(self) -> dict | None:
        """Read peak-shaving config + schedule via the persistent session."""
        session = self._ensure_session()
        return session.read_peak_shaving()

    def _write_peak_shaving_toggle(self, enabled: bool) -> None:
        """Toggle peak shaving on or off (0x57)."""
        for attempt in range(2):
            try:
                session = self._ensure_session()
                cl = self._parent._ensure_client()
                own_creds = cl.get_e2e_credentials(
                    self._parent.home_id, self._parent._device_id,
                    self._parent._model,
                )
                session.send_command_for_creds(
                    0x57, bytes([0x01 if enabled else 0x00]), own_creds,
                )
                return
            except EmaldoAuthError:
                self._parent._reset_client()  # noqa: SLF001
                self._invalidate_session_ref()
                if attempt == 1:
                    raise
            except EmaldoE2EError:
                self._invalidate_session_ref()
                if attempt == 1:
                    raise

    def _write_peak_shaving_toggle_verified(self, enabled: bool) -> Any:
        """Toggle peak shaving and confirm the device applied it."""
        return self._write_verified(
            lambda: self._write_peak_shaving_toggle(enabled),
            lambda: (self._read_peak_shaving() or {}).get("config"),
            "enabled",
            enabled,
            "Peak shaving toggle",
        )

    def _write_peak_shaving_points(
        self, peak_reserve_pct: int, ups_reserve_pct: int,
    ) -> None:
        """Set peak shaving reserve percentages (0x58, both fields in one payload)."""
        for attempt in range(2):
            try:
                session = self._ensure_session()
                cl = self._parent._ensure_client()
                own_creds = cl.get_e2e_credentials(
                    self._parent.home_id, self._parent._device_id,
                    self._parent._model,
                )
                session.send_command_for_creds(
                    0x58, bytes([peak_reserve_pct, ups_reserve_pct]), own_creds,
                )
                return
            except EmaldoAuthError:
                self._parent._reset_client()  # noqa: SLF001
                self._invalidate_session_ref()
                if attempt == 1:
                    raise
            except EmaldoE2EError:
                self._invalidate_session_ref()
                if attempt == 1:
                    raise

    def _write_peak_shaving_points_verified(
        self, peak_reserve_pct: int, ups_reserve_pct: int,
    ) -> Any:
        """Write both peak-shaving reserve percentages and confirm the device applied BOTH (pair-write)."""
        import time

        with self._peak_shaving_lock:
            cfg = None
            for attempt in range(self._WRITE_VERIFY_MAX_POLLS):
                self._write_peak_shaving_points(peak_reserve_pct, ups_reserve_pct)
                time.sleep(self._WRITE_VERIFY_POLL_S)
                confirmed = self._read_peak_shaving()
                if confirmed is not None:
                    cfg = confirmed.get("config")
                    if cfg is not None and (
                        cfg.get("peak_reserve_pct") == peak_reserve_pct
                        and cfg.get("ups_reserve_pct") == ups_reserve_pct
                    ):
                        return cfg
                if attempt < self._WRITE_VERIFY_MAX_POLLS - 1:
                    _LOGGER.debug(
                        "Peak shaving points not yet confirmed (attempt %d/%d, "
                        "target_peak=%s target_ups=%s read=%s)",
                        attempt + 1, self._WRITE_VERIFY_MAX_POLLS,
                        peak_reserve_pct, ups_reserve_pct, cfg,
                    )
            _LOGGER.warning(
                "Peak shaving points were not confirmed by the device after %d "
                "attempts (target_peak=%s target_ups=%s, last=%s)",
                self._WRITE_VERIFY_MAX_POLLS, peak_reserve_pct, ups_reserve_pct,
                cfg,
            )
            return cfg

    def _set_peak_shaving_reserve(
        self, *, peak_reserve_pct: int | None = None,
        ups_reserve_pct: int | None = None,
    ) -> dict | None:
        """Read-modify-write one peak-shaving reserve field under the pair-write lock.

        Both fields share a single 0x58 payload, so a number-entity write of one
        field must merge with the device's CURRENT other field before sending â€”
        otherwise a concurrent or stale write would clobber it. The fresh read
        happens inside ``_peak_shaving_lock`` (RLock), then the nested
        ``_write_peak_shaving_points_verified`` re-enters the same lock. Returns
        the confirmed config dict, or None if no read succeeded.
        """
        with self._peak_shaving_lock:
            current = self._read_peak_shaving()
            current_cfg = None
            if current is not None:
                current_cfg = current.get("config")
            if peak_reserve_pct is None:
                peak_reserve_pct = (
                    current_cfg.get("peak_reserve_pct") if current_cfg else None
                )
            if ups_reserve_pct is None:
                ups_reserve_pct = (
                    current_cfg.get("ups_reserve_pct") if current_cfg else None
                )
            if peak_reserve_pct is None or ups_reserve_pct is None:
                _LOGGER.warning(
                    "Peak shaving reserve write skipped: no fresh config read "
                    "(peak=%s ups=%s)", peak_reserve_pct, ups_reserve_pct,
                )
                return current_cfg
            return self._write_peak_shaving_points_verified(
                peak_reserve_pct, ups_reserve_pct,
            )

    def _read_battery_info_standalone(
        self, *, slots: list[int] | None = None,
    ) -> list[dict]:
        """Read per-module battery info on a throwaway one-shot E2E session.

        The 0x06 scan probes up to 13 cabinet slots, each with its own
        request/response round trip.  Running it on the persistent realtime
        socket would hold the session lock for tens of seconds, starving the
        keepalive task (7 s) and letting the relay drop the realtime session
        (#37).  Opening a dedicated socket that is torn down immediately after
        the scan keeps the realtime session healthy.

        Args:
            slots: When given, probe exactly these cabinet slot indices (fast
                re-scan of known slots). When ``None``, full cabinet discovery.
        """
        client = self._parent._ensure_client()  # noqa: SLF001 - intended
        home_id = self._parent.home_id
        device_id = self._parent._device_id  # noqa: SLF001
        model = self._parent._model  # noqa: SLF001
        if device_id is None or model is None:
            return self._battery_modules

        import time as _time
        # Serial -> slot map from prior scans so a stray late datagram (a module
        # whose rightful slot timed out this round) cannot be misassigned to the
        # slot it leaked into (#44).
        known_serial_slots = {
            m["serial"]: slot
            for slot, m in self._battery_module_slots.items()
            if m.get("serial")
        }
        for attempt in range(2):
            try:
                creds = client.get_e2e_credentials(
                    home_id, device_id, model, force_refresh=(attempt > 0)
                )
                return _standalone_read_battery_info(
                    creds,
                    slots=slots,
                    known_serial_slots=known_serial_slots,
                    log=lambda msg: _LOGGER.debug("[E2E battery] %s", msg),
                )
            except EmaldoAuthError:
                # Token/session may have expired between polls.
                self._parent._reset_client()  # noqa: SLF001
                if attempt == 0:
                    continue
                raise
            except EmaldoConnectionError:
                # Short cloud/API disconnect â€” rebuild client once and retry.
                self._parent._reset_client_auth()  # noqa: SLF001
                if attempt == 0:
                    _time.sleep(1)
                    continue
                raise

        return self._battery_modules

    #: Tolerate this many consecutive empty reads before surfacing unavailable.
    _MAX_EMPTY_READS = 3
    #: In stream mode, after this many consecutive empty reads (no fresh frame)
    #: the in-thread reconnect is presumed wedged (e.g. a dead shared REST token
    #: after a cloud outage). Escalate to a full REST-client reset + session
    #: rebuild so recovery does not depend on an HA restart (beta13g).
    _STREAM_STALL_RESET_POLLS = max(
        1, STREAM_STALL_FULL_RESET_SECONDS // REALTIME_SCAN_INTERVAL
    )
    #: After this many consecutive stream full-reset escalations with no
    #: successful read in between, the device-push frames are almost certainly
    #: being dropped by the network â€” recommend poll mode once (#41, #47).
    _STREAM_STALL_POLL_HINT_RESETS = 3
    #: Auxiliary-state (balancing / VPP / sell-limit / manual-selling) poll
    #: cadence, counted in successful power-flow reads. In STREAM mode these
    #: reads share the session socket with the background receiver: each one
    #: briefly holds the session lock and can consume/discard buffered 0x30
    #: push frames, so they run 4x less often to minimise contention with the
    #: stream (all four states are slow-changing / user-toggled). Poll mode is
    #: single-threaded with no receiver to starve, so it keeps the tighter
    #: cadence.
    _BALANCING_POLL_INTERVAL = 6
    _BALANCING_POLL_INTERVAL_STREAM = 24
    #: After this many consecutive reconnect cycles with no recovery, switch from
    #: WARNING to DEBUG to avoid flooding the log during persistent failures.
    _WARN_RECONNECT_THRESHOLD = 3
    #: Max times to defer reconnect on empty reads while keepalive remains healthy.
    _MAX_EMPTY_RECONNECT_DEFERRALS = 3
    #: Poll mode: after this many consecutive empty-read reconnect cycles with no
    #: recovery, escalate to a full REST-client reset + fresh-credential session
    #: rebuild (the poll-mode counterpart of stream mode's stall reset). Without
    #: this, poll-mode reconnects only reuse the cached 10-min credentials and a
    #: dead relay binding can wedge indefinitely until an HA restart (#41).
    _POLL_STALL_RESET_RECONNECTS = 3
    #: Poll mode: after this many consecutive reads where the relay answered but
    #: nothing could be decrypted (stale-`chat_secret` signature), force a fresh
    #: re-login + session rebuild.
    _UNDECRYPTABLE_RESET_STREAK = 6

    #: After this many consecutive full-reset escalations (stream_stall_reset or
    #: poll_stall_reset) without a single successful read in between, the
    #: persistent-session model has failed to recover on this network. Latch
    #: into the beta9-style legacy read model (fresh socket + handshake + one
    #: 0x30 read per poll), which both #41 and #47 reporters confirm is stable.
    _LEGACY_FALLBACK_RESETS = 3

    async def _async_final_probe_before_reconnect(self) -> dict[str, Any] | None:
        """Perform one last direct power-flow read before tearing down session.

        Some relays occasionally miss one poll burst and immediately recover on
        the next request. A final probe reduces unnecessary reconnect churn.
        """
        self.stats_reconnect_probes += 1
        try:
            data = await self.hass.async_add_executor_job(self._read_power_flow)
            _LOGGER.debug("[E2E diag] final-probe %s", self._e2e_diag)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("E2E final probe before reconnect failed: %s", err)
            return None
        if data is None:
            return None
        invalid_channels = get_invalid_realtime_power_channels(data)
        if invalid_channels:
            _LOGGER.warning(
                "E2E final probe rejected by sanity filter (channels=%s, abs_max_w=%d)",
                ",".join(invalid_channels),
                REALTIME_POWER_ABS_MAX_W,
            )
            return None
        self.stats_reconnects_avoided += 1
        _LOGGER.info(
            "E2E final probe succeeded after empty reads; keeping session "
            "(reconnects avoided: %d)",
            self.stats_reconnects_avoided,
        )
        return data

    def _keep_last_or_fail(self) -> dict[str, Any] | None:
        """Return last-known data, or raise UpdateFailed if none ever arrived.

        Keeping the previous values visible is correct once the session has
        produced at least one good read â€” a transient gap must not blank the
        sensors. But when NO successful read has ever happened and the failures
        have passed the tolerance threshold, returning ``None`` silently marks
        the coordinator update as successful, so HA reports the integration as
        healthy while every entity is unavailable (#47, and the method's own
        docstring already promises to surface this). Raise instead so HA shows
        the real state and keeps retrying.
        """
        if (
            self.data is None
            and not self._successful_first_refresh
            and max(self._empty_reads, self._consecutive_read_errors)
            >= self._MAX_EMPTY_READS
        ):
            raise UpdateFailed(
                "No realtime E2E data received yet â€” the device's power-flow "
                "frames are not reaching Home Assistant"
            )
        return self.data

    def _register_stall_reset_and_maybe_fallback(self) -> None:
        """Count a full-reset escalation; latch legacy fallback if they persist.

        Both ``stream_stall_reset`` and ``poll_stall_reset`` call this after a
        full REST-client reset + session rebuild. When the persistent-session
        model has been fully reset ``_LEGACY_FALLBACK_RESETS`` times with no
        successful read in between, it cannot recover on this network. Latch
        into the beta9-style one-shot read model (fresh socket + handshake +
        single 0x30 read per poll), which both #41 and #47 reporters confirm is
        stable where the persistent/stream session yields no usable frames. The
        counter resets to 0 on any successful read.
        """
        if self._legacy_fallback_active:
            return
        self._stall_resets_without_success += 1
        if self._stall_resets_without_success >= self._LEGACY_FALLBACK_RESETS:
            self._legacy_fallback_active = True
            _LOGGER.warning(
                "E2E persistent session failed to recover after %d full resets "
                "with no successful read â€” switching to legacy compatibility "
                "reads (beta9 model: fresh handshake + single read per poll). "
                "This traverses networks where the persistent/stream session "
                "cannot; it stays active until the integration is reloaded "
                "(#41, #47).",
                self._stall_resets_without_success,
            )

    def _read_power_flow_legacy(self) -> dict | None:
        """beta9-style one-shot read: fresh socket + handshake + single 0x30.

        Runs in the executor. Uses the shared cached E2E credentials; on a
        ``None`` result it retries once with a forced fresh login (rotating
        home + device secrets), mirroring beta9's fresh-login-after-failure
        without hammering the REST API on every poll.
        """
        client = self._parent._ensure_client()  # noqa: SLF001 - intended
        home_id = self._parent.home_id
        device_id = self._parent._device_id  # noqa: SLF001
        model = self._parent._model  # noqa: SLF001
        if device_id is None or model is None:
            raise UpdateFailed("Device not yet discovered")

        creds = client.get_e2e_credentials(home_id, device_id, model)
        data = _standalone_read_power_flow(
            creds, log=lambda msg: _LOGGER.debug("[E2E legacy] %s", msg)
        )
        if data is None:
            creds = client.get_e2e_credentials(
                home_id, device_id, model, force_refresh=True
            )
            data = _standalone_read_power_flow(
                creds, log=lambda msg: _LOGGER.debug("[E2E legacy] %s", msg)
            )
        self._e2e_diag = f"legacy result={'data' if data else 'None'}"
        return data

    async def _async_update_data(self) -> dict[str, Any] | None:
        """Fetch realtime power flow via the persistent E2E session.

        Single empty reads are tolerated (the previous value is kept in
        ``self.data``). After ``_MAX_EMPTY_READS`` consecutive failures the
        session is torn down and the coordinator raises UpdateFailed so HA
        surfaces the issue.
        """
        import time as _time
        # Finalise the PREVIOUS poll's outcome into the rolling window now that
        # it is settled (it succeeded iff stats_successful_polls advanced since
        # we last looked). One-poll lag is fine for the rolling rate.
        if self.stats_total_polls > 0:
            self._recent_poll_outcomes.append(
                self.stats_successful_polls > self._recent_window_prev_success
            )
        self._recent_window_prev_success = self.stats_successful_polls
        self.stats_total_polls += 1
        _now_poll = _time.monotonic()
        if getattr(self, "_poll_cycle_prev_ts", None) is not None:
            _cycle_s = _now_poll - self._poll_cycle_prev_ts
            if _cycle_s > 30.0:
                _LOGGER.warning(
                    "E2E realtime poll cycle took %.1fs (expected <= ~%.0fs) â€” "
                    "checking for executor hang / blocked socket",
                    _cycle_s,
                    self.update_interval.total_seconds(),
                )
        self._poll_cycle_prev_ts = _now_poll
        self._maybe_update_stall_snapshot()
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "EMALDO_DEBUG[realtime_poll_start] poll #%d first_successful_refresh=%s "
                "data_is_none=%s last_update_success=%s",
                self.stats_total_polls,
                self._successful_first_refresh,
                self.data is None,
                self.last_update_success,
            )

        try:
            data = await self.hass.async_add_executor_job(self._read_power_flow)
            _LOGGER.debug("[E2E diag] %s", self._e2e_diag)
            # Stream mode returns from _read_power_flow before the poll-mode
            # success path, so without this the stale clock (stats_last_success,
            # 28s) freezes the moment stream mode is entered and the sensor
            # reports stale even while frames flow at 0.4s (#47 lot-of-stale).
            if self._stream_mode:
                # Advance on ANY fresh frame across devices: the frame-age
                # reference is the newest per-device frame, but
                # _read_power_flow returns only THIS device's frame, so a
                # secondary unit would otherwise see a live frame from the
                # primary and still be marked stale (#47 false stale).
                _frame_age = (self._stream_diag or {}).get(
                    "stream_last_frame_age_s"
                )
                if _frame_age is not None and _frame_age < STREAM_STALE_AFTER:
                    self.stats_last_success = _time.time()
        except EmaldoAuthError as err:
            # Token expired â€” force REST re-login and E2E reconnect.
            # This is self-healing (next poll re-logins automatically), so log at INFO.
            self._parent._reset_client()  # noqa: SLF001
            await self._close_session()
            self._empty_reads = 0
            self._consecutive_reconnects += 1
            self.stats_last_failure = _time.time()
            self._record_reconnect("auth_expired", self.stats_last_failure)
            _LOGGER.info("E2E auth expired, will re-login on next poll: %s", err)
            return self._keep_last_or_fail()  # keep last known values visible
        except Exception as err:
            await self._close_session()
            self._empty_reads = 0
            self._consecutive_read_errors += 1
            self.stats_last_failure = _time.time()
            self.stats_last_read_error = f"{type(err).__name__}: {err}"
            reconnect_reason = (
                "keepalive_session_expired_21204"
                if isinstance(err, EmaldoE2ESessionExpired)
                else "read_error"
            )
            self._record_reconnect(reconnect_reason, self.stats_last_failure)
            if self._consecutive_read_errors == 1:
                self._read_errors_since = _time.time()
                self._read_errors_last_log = None
            if self._consecutive_read_errors >= self._MAX_EMPTY_READS:
                now = _time.time()
                persist_dur = now - (self._read_errors_since or now)
                if persist_dur >= 60 and (
                    self._read_errors_last_log is None
                    or now - self._read_errors_last_log >= 300
                ):
                    # Transient backend/network blips self-heal on the next
                    # poll; only escalate once the outage persists ~1 min and
                    # then re-warn at most every 5 min.
                    _LOGGER.warning(
                        "E2E power flow read failed %d times consecutively "
                        "for %.0fs: %s",
                        self._consecutive_read_errors, persist_dur, err,
                    )
                    self._read_errors_last_log = now
                elif self._read_errors_last_log is None:
                    _LOGGER.info(
                        "E2E power flow read failed %d times consecutively: %s",
                        self._consecutive_read_errors, err,
                    )
            else:
                _LOGGER.debug(
                    "E2E power flow read failed (attempt %d/%d): %s",
                    self._consecutive_read_errors, self._MAX_EMPTY_READS, err,
                )
            return self._keep_last_or_fail()  # keep last known values visible

        # Ensure keepalive task is running. Created as a config-entry
        # background task (not hass.async_create_task) so HA's bootstrap does
        # not wait for this long-running loop during the "Wrapping up" phase,
        # which would otherwise delay "Home Assistant has started".
        # In stream mode the persistent session's background receiver thread
        # owns the keepalive cadence, so the asyncio loop is not needed.
        if self._is_primary and not self._stream_mode and (
            self._keepalive_task is None or self._keepalive_task.done()
        ):
            self._keepalive_task = self._entry.async_create_background_task(
                self.hass, self._keepalive_loop(), name=f"{DOMAIN}_keepalive"
            )

        if data is None:
            self._empty_reads += 1
            self.stats_empty_reads += 1
            self.stats_last_failure = _time.time()
            if self._stream_mode:
                # The background stream thread owns all recovery (adaptive
                # resubscribe, 21204 reconnect, long-stall watchdog). Tearing
                # the session down here would force a fresh e2e_login +
                # handshake and re-incur the device's slow stream startup,
                # amplifying a brief frame gap into a 20-30 s outage. Keep the
                # last values visible and let the thread self-heal in place.
                #
                # Escalation (beta13g): the in-thread reconnect refreshes creds
                # via the shared client. If a cloud outage (api.emaldo.com is
                # flaky ~01:00-02:00) leaves the shared REST token dead, every
                # re-handshake keeps using stale creds and the stream wedges
                # indefinitely (long_stall storm, frames frozen, 0% until an HA
                # restart). After a prolonged stall, do the full recovery the
                # stream path otherwise never reaches: reset the REST client
                # (clean re-login) and rebuild the session from scratch.
                if self._empty_reads >= self._stall_reset_polls():
                    # 21204 storm gate (2.5): read the receiver's LIVE drain
                    # diagnostics before rebuilding. A frameless stall with a
                    # decrypt-failure signature / relay logout means the chat
                    # secret is being rejected â€” force fresh credentials on the
                    # next handshake instead of resetting into the same dead
                    # binding. Plain empty-stall resets keep the cached creds
                    # (the 2.2 client cooldown still throttles any rotation).
                    _live_diag = await self._live_stream_diag()
                    if stall_reset_needs_fresh_creds(_live_diag):
                        self._needs_fresh_creds = True
                    if self._storm_state is not None:
                        self._storm_state.note_frameless_reset()
                    _LOGGER.warning(
                        "E2E stream wedged: no fresh frame for %d consecutive "
                        "polls (~%ds) â€” in-place reconnect not recovering; "
                        "resetting REST client and rebuilding session "
                        "(stream_diag=%s, fresh_creds=%s)",
                        self._empty_reads,
                        self._empty_reads * REALTIME_SCAN_INTERVAL,
                        _live_diag,
                        self._needs_fresh_creds,
                    )
                    self._parent._reset_client_auth()  # noqa: SLF001 - clean re-login
                    await self._close_session()  # full rebuild on next poll
                    self._empty_reads = 0
                    self._consecutive_reconnects += 1
                    self._consecutive_stream_stall_resets += 1
                    self._record_reconnect("stream_stall_reset", _time.time())
                    self._register_stall_reset_and_maybe_fallback()
                    if (
                        self._consecutive_stream_stall_resets
                        >= self._STREAM_STALL_POLL_HINT_RESETS
                        and not self._stream_poll_mode_hint_logged
                    ):
                        self._stream_poll_mode_hint_logged = True
                        # Classify the stall from the stream diagnostics rather
                        # than assuming a NAT/firewall drop. drain_packets counts
                        # datagrams the receiver actually pulled off the socket;
                        # drain_unparsed counts those it could not decrypt/parse.
                        _sd = self._stream_diag or {}
                        _pkts = int(_sd.get("drain_packets", 0) or 0)
                        _unparsed = int(_sd.get("drain_unparsed", 0) or 0)
                        _frames = int(_sd.get("frames", 0) or 0)
                        if _pkts > 0 and _unparsed >= max(1, _pkts - 1):
                            _LOGGER.warning(
                                "E2E realtime stream has stalled and been "
                                "force-reset %d times without recovering. The "
                                "relay IS delivering packets (%d seen, %d "
                                "undecryptable) but none can be decrypted â€” this "
                                "is a credential/decryption failure, not a "
                                "network drop, so switching to poll mode may not "
                                "help. Please report this log on the issue "
                                "tracker (#41, #47).",
                                self._consecutive_stream_stall_resets,
                                _pkts,
                                _unparsed,
                            )
                        elif _pkts > 0 and _frames == 0:
                            _LOGGER.warning(
                                "E2E realtime stream has stalled and been "
                                "force-reset %d times without recovering â€” the "
                                "relay is delivering packets (%d seen) but the "
                                "device's push frames (%d) are not arriving. "
                                "This is a deviceâ†’relay issue, not a network "
                                "drop on the HA side. Turning OFF 'Realtime "
                                "stream mode' under Settings â†’ Devices & "
                                "services â†’ Emaldo Battery â†’ Configure is "
                                "recommended (#41, #47, #61).",
                                self._consecutive_stream_stall_resets,
                                _pkts,
                                _frames,
                            )
                        else:
                            _LOGGER.warning(
                                "E2E realtime stream has stalled and been "
                                "force-reset %d times without recovering â€” no "
                                "relay traffic reaching Home Assistant (likely "
                                "NAT/firewall/CGNAT). Turn OFF 'Realtime stream "
                                "mode' under Settings â†’ Devices & services â†’ "
                                "Emaldo Battery â†’ Configure to use the poll "
                                "model, which traverses NAT reliably "
                                "(#41, #47).",
                                self._consecutive_stream_stall_resets,
                            )
                    return self._keep_last_or_fail()
                _LOGGER.debug(
                    "E2E stream: no fresh frame (empty #%d) â€” keeping last "
                    "values, stream thread self-heals",
                    self._empty_reads,
                )
                return self._keep_last_or_fail()
            # Poll mode only past this point (stream mode returned above).
            # Classify the failure: did the relay stay silent (a true empty
            # read), or answer with something we could not decrypt/parse? The
            # latter is the stale-`chat_secret` signature and warrants a forced
            # re-login rather than an endless reuse of the cached credentials.
            _pf_diag = self.stats_powerflow_last_diag or {}
            received_but_unparsed = bool(
                _pf_diag.get("initial_timeout", 0) == 0
                and _pf_diag.get("initial_session_expired", 0) == 0
                and _pf_diag.get("drain_session_expired", 0) == 0
                and _pf_diag.get("drain_powerflow_hits", 0) == 0
                and (
                    _pf_diag.get("initial_nonmatching", 0)
                    or _pf_diag.get("drain_packets_seen", 0)
                )
            )
            if received_but_unparsed:
                self._undecryptable_streak += 1
                self.stats_undecryptable_polls += 1
                if self._undecryptable_streak == self._UNDECRYPTABLE_RESET_STREAK:
                    _LOGGER.warning(
                        "E2E power flow: relay responded but no frame was "
                        "decryptable for %d consecutive polls â€” credentials "
                        "likely stale; will force a fresh re-login "
                        "(powerflow_diag=%s)",
                        self._undecryptable_streak,
                        _pf_diag,
                    )
            else:
                self._undecryptable_streak = 0
            if self._empty_reads >= self._MAX_EMPTY_READS:
                keepalive_recently_ok = (
                    self._last_keepalive_success is not None
                    and (self.stats_last_failure - self._last_keepalive_success)
                    <= (KEEPALIVE_INTERVAL * 2.5)
                )
                if (
                    keepalive_recently_ok
                    and self._consecutive_read_errors == 0
                    and self._empty_reconnect_deferral_streak
                    < self._MAX_EMPTY_RECONNECT_DEFERRALS
                ):
                    self._empty_reconnect_deferral_streak += 1
                    self.stats_empty_reconnect_deferrals_healthy_keepalive += 1
                    _LOGGER.info(
                        "E2E empty reads reached reconnect threshold, but keepalive is healthy "
                        "(%d/%d deferrals) â€” deferring reconnect",
                        self._empty_reconnect_deferral_streak,
                        self._MAX_EMPTY_RECONNECT_DEFERRALS,
                    )
                    return self._keep_last_or_fail()
                if (probe_data := await self._async_final_probe_before_reconnect()) is not None:
                    data = probe_data
                    self._empty_reads = 0
                    self._empty_reconnect_deferral_streak = 0
                    self._undecryptable_streak = 0
                else:
                    self._consecutive_reconnects += 1
                    self._episode_drops += 1
                    self._empty_reconnect_deferral_streak = 0
                    # Escalation (poll-mode counterpart of stream_stall_reset):
                    # after repeated reconnect cycles that never recover, or a
                    # run of undecryptable responses, a plain session teardown
                    # keeps reusing the cached credentials / dead relay binding.
                    # Reset the REST client and force fresh credentials so the
                    # next rebuild re-registers from scratch (#41). Fire only on
                    # the threshold and then periodically to avoid hammering the
                    # cloud API every poll during a sustained outage.
                    full_reset = (
                        (
                            self._consecutive_reconnects
                            >= self._POLL_STALL_RESET_RECONNECTS
                            and self._consecutive_reconnects
                            % self._POLL_STALL_RESET_RECONNECTS
                            == 0
                        )
                        or self._undecryptable_streak
                        >= self._UNDECRYPTABLE_RESET_STREAK
                    )
                    if full_reset:
                        # 21204 storm gate (2.5), poll-mode counterpart: rotate
                        # credentials only on real decrypt evidence â€” an
                        # undecryptable response streak (existing threshold) or
                        # the stream drain signature. Reconnect-only stalls keep
                        # cached creds; the session rebuild alone recovers them.
                        _live_diag = await self._live_stream_diag()
                        if stall_reset_needs_fresh_creds(_live_diag) or (
                            self._undecryptable_streak
                            >= self._UNDECRYPTABLE_RESET_STREAK
                        ):
                            self._needs_fresh_creds = True
                        if self._storm_state is not None:
                            self._storm_state.note_frameless_reset()
                        _LOGGER.warning(
                            "E2E poll stall: %d reconnect cycles without recovery "
                            "(undecryptable_streak=%d) â€” resetting REST client and "
                            "rebuilding session with fresh credentials "
                            "(powerflow_diag=%s)",
                            self._consecutive_reconnects,
                            self._undecryptable_streak,
                            self.stats_powerflow_last_diag,
                        )
                        self._parent._reset_client_auth()  # noqa: SLF001 - clean re-login
                        self._undecryptable_streak = 0
                        self._record_reconnect("poll_stall_reset", _time.time())
                        self._register_stall_reset_and_maybe_fallback()
                        await self._close_session()
                        self._empty_reads = 0
                        return self._keep_last_or_fail()  # keep last known values visible
                    self._record_reconnect("empty_reads", _time.time())
                    if self._consecutive_reconnects <= self._WARN_RECONNECT_THRESHOLD:
                        # Session expiry is normal relay behaviour â€” always INFO unless persistent
                        _LOGGER.info(
                            "E2E power flow: %d consecutive empty reads, reconnecting "
                            "(episode drops: %d, reconnects: %d since start)",
                            self._empty_reads,
                            self._episode_drops,
                            self.stats_reconnects,
                        )
                    elif self._consecutive_reconnects == self._WARN_RECONNECT_THRESHOLD + 1:
                        _LOGGER.warning(
                            "E2E power flow: persistent connection failure after %d reconnect "
                            "cycles â€” suppressing further reconnect warnings (episode drops: %d). "
                            "Check device/relay connectivity.",
                            self._consecutive_reconnects - 1,
                            self._episode_drops,
                        )
                    else:
                        _LOGGER.debug(
                            "E2E power flow: empty reads, reconnecting "
                            "(episode drops: %d, reconnects: %d since start)",
                            self._episode_drops,
                            self.stats_reconnects,
                        )
                    await self._close_session()
                    self._empty_reads = 0
                    return self._keep_last_or_fail()  # keep last known values visible
                # fall through and process recovered probe_data as a normal success
            # Keep previous data visible to sensors
            _LOGGER.info(
                "E2E power flow empty read %d/%d, keeping previous values",
                self._empty_reads, self._MAX_EMPTY_READS,
            )
            return self._keep_last_or_fail()

        invalid_channels = get_invalid_realtime_power_channels(data)
        if invalid_channels:
            self._empty_reads += 1
            self.stats_last_failure = _time.time()
            _LOGGER.warning(
                "E2E power flow rejected by sanity filter (channels=%s, abs_max_w=%d) "
                "â€” keeping previous values",
                ",".join(invalid_channels),
                REALTIME_POWER_ABS_MAX_W,
            )
            if not self._stream_mode and self._empty_reads >= self._MAX_EMPTY_READS:
                self._consecutive_reconnects += 1
                self._record_reconnect("invalid_payload", _time.time())
                self._empty_reconnect_deferral_streak = 0
                await self._close_session()
                self._empty_reads = 0
            return self._keep_last_or_fail()

        self._empty_reads = 0
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _pf = {k: data.get(k) for k in ("battery_w", "solar_w", "grid_w", "soc") if k in data}
            _LOGGER.debug("[PowerFlow] %s", _pf)
        if self._consecutive_reconnects > 0:
            _LOGGER.info(
                "E2E power flow recovered after %d reconnect cycles (episode drops: %d)",
                self._consecutive_reconnects,
                self._episode_drops,
            )
        self._consecutive_reconnects = 0
        # A clean read ends the current failure episode: reset the per-episode
        # drop tally so warning messages report only the next outage's drops.
        # stats_empty_reads stays monotonic for the diagnostic sensor.
        self._episode_drops = 0
        if self._consecutive_read_errors >= self._MAX_EMPTY_READS:
            _LOGGER.info(
                "E2E power flow recovered after %d consecutive errors",
                self._consecutive_read_errors,
            )
        self._consecutive_read_errors = 0
        self._read_errors_since = None
        self._read_errors_last_log = None
        self._empty_reconnect_deferral_streak = 0
        self._undecryptable_streak = 0
        if (
            self._consecutive_stream_stall_resets > 0
            or self._stall_resets_without_success > 0
        ):
            _LOGGER.warning(
                "E2E realtime recovered after %d stream stall resets / %d full "
                "resets without a successful read (legacy_fallback_active=%s)",
                self._consecutive_stream_stall_resets,
                self._stall_resets_without_success,
                self._legacy_fallback_active,
            )
        self._consecutive_stream_stall_resets = 0
        # A successful read means the current transport is working, so clear the
        # legacy-fallback escalation counter (Fix E). Note: once
        # ``_legacy_fallback_active`` latches it stays until reload â€” a working
        # legacy read must not silently flip back to the persistent model.
        self._stall_resets_without_success = 0
        self.stats_successful_polls += 1
        self.stats_last_success = _time.time()
        was_first = not self._successful_first_refresh
        self._successful_first_refresh = True
        if was_first:
            _LOGGER.info(
                "EMALDO_DEBUG[first_successful_refresh] realtime coordinator got its "
                "first valid E2E read â€” entities will now start writing state"
            )
            _boot_ts = getattr(self, "_boot_ts", None)
            if _boot_ts is not None:
                _LOGGER.info(
                    "EMALDO_DEBUG[boot_first_success] boot -> first valid E2E "
                    "read in %.1fs",
                    _time.time() - _boot_ts,
                )
            _prev = getattr(self, "_prev_session", None)
            if isinstance(_prev, dict) and _prev.get("shutdown_ts"):
                _LOGGER.info(
                    "EMALDO_DEBUG[prev_session] prior session: shutdown at %s, "
                    "stale_at_shutdown=%ss, total_polls=%s, stall_active=%s, "
                    "legacy_fallback=%s",
                    _prev.get("shutdown_ts"),
                    _prev.get("stale_at_shutdown_s"),
                    _prev.get("total_polls"),
                    _prev.get("stall_active"),
                    _prev.get("legacy_fallback_active"),
                )

        # Poll balancing state periodically using the same session. This avoids
        # opening a competing UDP socket from the slow coordinator. The cadence
        # is looser in stream mode to reduce contention with the background
        # stream receiver (see _BALANCING_POLL_INTERVAL* for the rationale).
        self._balancing_poll_counter += 1
        _balancing_interval = (
            self._BALANCING_POLL_INTERVAL_STREAM
            if self._stream_mode
            else self._BALANCING_POLL_INTERVAL
        )
        if self._balancing_poll_counter >= _balancing_interval:
            self._balancing_poll_counter = 0
            try:
                rf = await self.hass.async_add_executor_job(
                    self._session.read_regulate_frequency_state
                )
                # APK analysis (zd/j.java class y): device always responds
                # with the actual state (0=Idle, 1=OnHold, 2+=active).
                # None means the query itself failed (session/timeout), so
                # keep the last known value rather than falsely reporting idle.
                if rf is not None:
                    self._regulate_frequency = rf
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Regulate frequency state read failed: %s", err)
                # Keep the last known value so the sensor doesn't flicker to unknown
                # on a transient failure.

            # Poll virtual power plant (sell-back to grid) state alongside balancing (~60s).
            try:
                vpp = await self.hass.async_add_executor_job(
                    self._read_virtualpowerplant
                )
                if vpp is not None:
                    data["sell_back_to_grid_on"] = vpp["sell_back_to_grid_on"]
                elif self.data and "sell_back_to_grid_on" in self.data:
                    data["sell_back_to_grid_on"] = self.data["sell_back_to_grid_on"]
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Virtual power plant state read failed: %s", err)
                if self.data and "sell_back_to_grid_on" in self.data:
                    data["sell_back_to_grid_on"] = self.data["sell_back_to_grid_on"]

            # Poll sell-limit (selling protection) state alongside balancing (~60s).
            try:
                sl = await self.hass.async_add_executor_job(self._read_sell_limit)
                if sl is not None:
                    data["sell_limit_on"] = sl["selling_protection_on"]
                    data["sell_limit_threshold"] = sl["threshold_kwh"]
                elif self.data:
                    for _k in ("sell_limit_on", "sell_limit_threshold"):
                        if _k in self.data:
                            data[_k] = self.data[_k]
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Sell limit state read failed: %s", err)
                if self.data:
                    for _k in ("sell_limit_on", "sell_limit_threshold"):
                        if _k in self.data:
                            data[_k] = self.data[_k]

            # Poll manual selling state alongside balancing (~60s).
            # ``manual_selling_intended_target`` holds the user's pending target
            # set via the NumberEntity. Polling must never overwrite it with the
            # firmware-reported value before a selling session actually starts,
            # otherwise the requested amount is silently replaced (#42).
            _MS_KEYS = (
                "manual_selling_on",
                "manual_selling_target_kwh",
                "manual_selling_sold_kwh",
                "manual_selling_intended_target",
            )
            try:
                ms = await self.hass.async_add_executor_job(self._read_manual_selling)
                if ms is not None:
                    data["manual_selling_on"] = ms["enabled"]
                    data["manual_selling_target_kwh"] = ms["target_energy_kwh"]
                    data["manual_selling_sold_kwh"] = ms["sold_so_far_kwh"]
                    # Preserve the pending intended target until a session is
                    # active; once selling starts the firmware value is
                    # authoritative and the intent is dropped.
                    intended = (self.data or {}).get("manual_selling_intended_target")
                    if intended is not None and not ms["enabled"]:
                        data["manual_selling_intended_target"] = intended
                elif self.data:
                    for _k in _MS_KEYS:
                        if _k in self.data:
                            data[_k] = self.data[_k]
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Manual selling state read failed: %s", err)
                if self.data:
                    for _k in _MS_KEYS:
                        if _k in self.data:
                            data[_k] = self.data[_k]

            # Poll peak-shaving state alongside balancing (~60s): config (0x5B)
            # + schedule (0x5C) via the persistent session.
            _PS_KEYS = (
                "peak_shaving_on",
                "peak_shaving_peak_reserve_pct",
                "peak_shaving_ups_reserve_pct",
                "peak_shaving_redundancy",
                "peak_shaving_schedule_id",
                "peak_shaving_all_day",
                "peak_shaving_start_time",
                "peak_shaving_end_time",
                "peak_shaving_repeat_days",
                "peak_shaving_min_peak_power_w",
                "peak_shaving_created_ts",
            )
            try:
                ps = await self.hass.async_add_executor_job(self._read_peak_shaving)
                if ps is not None:
                    cfg = ps.get("config")
                    if cfg is not None:
                        data["peak_shaving_on"] = cfg.get("enabled")
                        data["peak_shaving_peak_reserve_pct"] = cfg.get("peak_reserve_pct")
                        data["peak_shaving_ups_reserve_pct"] = cfg.get("ups_reserve_pct")
                        data["peak_shaving_redundancy"] = cfg.get("redundancy")
                    sched = ps.get("schedule")
                    if sched is not None:
                        for src_key, dst_key in (
                            ("schedule_id", "peak_shaving_schedule_id"),
                            ("all_day", "peak_shaving_all_day"),
                            ("start_time", "peak_shaving_start_time"),
                            ("end_time", "peak_shaving_end_time"),
                            ("repeat_days", "peak_shaving_repeat_days"),
                            ("min_peak_power_w", "peak_shaving_min_peak_power_w"),
                            ("created_ts", "peak_shaving_created_ts"),
                        ):
                            if src_key in sched:
                                data[dst_key] = sched[src_key]
                # read_peak_shaving always returns a dict (e2e.py); config and/or
                # schedule are None on timeout/parse failure. Back-fill any PS key
                # this read did not produce from the previously-known data, so an
                # empty or partial read never strips the sensor values between
                # successful polls.
                if self.data:
                    for _k in _PS_KEYS:
                        if _k not in data and _k in self.data:
                            data[_k] = self.data[_k]
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Peak shaving state read failed: %s", err)
                if self.data:
                    for _k in _PS_KEYS:
                        if _k in self.data:
                            data[_k] = self.data[_k]
        elif self.data:
            # Preserve previously-polled state-machine keys on cycles where the
            # balancing/PS/sell-limit/manual-selling poll does not run. `data` is
            # a fresh power-flow dict every cycle, so without this forward-copy
            # the keys would vanish and their sensors would flicker to unknown
            # between polls (peak-shaving sensor #47-style).
            for _k in ("sell_back_to_grid_on", "sell_limit_on", "sell_limit_threshold"):
                if _k in self.data:
                    data[_k] = self.data[_k]
            for _k in (
                "manual_selling_on",
                "manual_selling_target_kwh",
                "manual_selling_sold_kwh",
                "manual_selling_intended_target",
            ):
                if _k in self.data:
                    data[_k] = self.data[_k]
            for _k in (
                "peak_shaving_on",
                "peak_shaving_peak_reserve_pct",
                "peak_shaving_ups_reserve_pct",
                "peak_shaving_redundancy",
                "peak_shaving_schedule_id",
                "peak_shaving_all_day",
                "peak_shaving_start_time",
                "peak_shaving_end_time",
                "peak_shaving_repeat_days",
                "peak_shaving_min_peak_power_w",
                "peak_shaving_created_ts",
            ):
                if _k in self.data:
                    data[_k] = self.data[_k]

        # Poll per-module battery info every 60 successful reads (~10 min).
        # Runs on a dedicated one-shot E2E session, NOT the persistent realtime
        # socket: the 0x06 scan probes up to 13 cabinet slots and would hold
        # the realtime session lock for tens of seconds, starving the keepalive
        # task and letting the relay drop the realtime session (#37).
        #
        # The scan is dispatched as a BACKGROUND task rather than awaited here,
        # because a cold-start scan can take ~50 s and would otherwise delay
        # the first power-flow reading from reaching sensors (the coordinator
        # cannot notify listeners until `_async_update_data` returns). The scan
        # updates `_battery_modules`/`_battery_module_slots` and notifies
        # listeners itself once it finishes.
        self._battery_modules_poll_counter += 1
        if self._battery_modules_poll_counter >= 60:
            self._battery_modules_poll_counter = 0
            # Don't start a new scan while one is already running.
            if self._battery_scan_task is None or self._battery_scan_task.done():
                # Background task (not hass.async_create_task) so a cold-start
                # scan never blocks HA bootstrap's "Wrapping up" phase.
                self._battery_scan_task = self._entry.async_create_background_task(
                    self.hass,
                    self._async_scan_battery_modules(),
                    name=f"{DOMAIN}_battery_scan",
                )

        # Poll accessory state (Fans Pack + Water Sensor) every 10 successful
        # reads (~100 s). Accessory values change slowly (fan spin-up/down,
        # water leak events), so a modest cadence keeps the extra one-shot
        # E2E session (~5 request/response rounds) negligible.
        self._accessories_poll_counter += 1
        if self._accessories_poll_counter >= 10:
            self._accessories_poll_counter = 0
            if self._accessories_scan_task is None or self._accessories_scan_task.done():
                self._accessories_scan_task = self._entry.async_create_background_task(
                    self.hass,
                    self._async_scan_accessories(),
                    name=f"{DOMAIN}_accessories_scan",
                )

        data["battery_modules"] = self._battery_modules
        data["battery_module_slots"] = self._battery_module_slots
        data["accessories"] = self._accessories

        return data

    async def _async_scan_battery_modules(self) -> None:
        """Run the 0x06 battery-module scan off the realtime poll path.

        Updates ``_battery_modules`` / ``_battery_module_slots`` and notifies
        listeners so the per-slot battery sensors pick up new data without
        blocking a realtime power-flow refresh.
        """
        try:
            cached_count = len(self._battery_modules)
            # Full discovery on first successful scan; fast re-scan of known
            # slots thereafter.  Hardware add/remove requires integration
            # restart â€” no periodic full rescan is performed.
            slots = (
                None
                if not self._battery_startup_full_done
                else sorted(self._battery_module_slots.keys())
            )
            scan_label = "full" if slots is None else f"re-scan slots={slots}"
            _LOGGER.debug(
                "Battery module info poll starting (%s): device_id=%s "
                "model=%s cached_modules=%d",
                scan_label,
                self.device_id,
                self.device_model,
                cached_count,
            )
            modules = await self.hass.async_add_executor_job(
                functools.partial(self._read_battery_info_standalone, slots=slots)
            )
            returned_count = len(modules or [])
            returned_serials = [m.get("serial") for m in modules or []]
            _LOGGER.debug(
                "Battery module info poll returned %d modules: serials=%s",
                returned_count,
                returned_serials,
            )
            if modules:
                self._battery_modules = modules
                self._battery_startup_full_done = True
                # Map each responding module to its physical scan slot so
                # sensors stay tied to cabinet positions, not to serials or
                # response order (#23).
                for m in modules:
                    slot = m.get("scan_index")
                    if slot is not None:
                        self._battery_module_slots[slot] = m
                # Propagate to the coordinator's current data dict so the
                # immediate listener notification below reflects the new
                # modules (otherwise per-slot sensors would lag one poll).
                if isinstance(self.data, dict):
                    self.data["battery_modules"] = self._battery_modules
                    self.data["battery_module_slots"] = self._battery_module_slots
                # Persist for next startup.
                await self._save_battery_cache()
            else:
                _LOGGER.debug(
                    "Battery module info poll returned no modules; retaining cached_modules=%d",
                    cached_count,
                )
                # Re-arm so the next successful poll retries the scan instead
                # of waiting the full 60-poll gate with stale/empty data.
                self._battery_modules_poll_counter = 59
            # Notify listeners so battery-module sensors reflect the new data.
            self.async_update_listeners()
        except EmaldoConnectionError as err:
            # Expected transient cloud/API failure path; keep cached modules.
            _LOGGER.debug(
                "Battery module info poll skipped due to transient connection error; "
                "retaining cached modules: %s",
                err,
            )
            # Re-arm so the next successful poll retries the scan.  The
            # cadence stays safe: still gated by 60-poll (~10 min) intervals
            # on recovered polls â€” this only avoids the extra-long wait when
            # the cold-start scan fails during a rejection storm.
            self._battery_modules_poll_counter = 59
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Battery module info read failed: %s", err, exc_info=True)
            self._battery_modules_poll_counter = 59

    def _read_accessories_standalone(self) -> dict | None:
        """Read accessory state (fans + water sensor) over the persistent session.

        Option A (2026): runs on the realtime session socket under per-probe
        lock instead of a throwaway one-shot UDP session â€” the one-shot Alive
        superseded the realtime session and caused 21204 expiry storms on the
        stream.
        """
        session = self._session
        if session is None or session.closed:
            return None
        # Every Emaldo device is three-phase â€” always 3 inverters (fans).
        inverters = 3
        return session.read_accessories_state(inverters=inverters)

    async def _async_scan_accessories(self) -> None:
        """Run the 0x0E/0x0D/0x04 accessory scan off the realtime poll path.

        Updates ``_accessories`` and notifies listeners so the Fan Pack and
        Water Sensor sensors pick up new data without blocking a realtime
        power-flow refresh.
        """
        try:
            accessories = await self.hass.async_add_executor_job(
                self._read_accessories_standalone
            )
            if accessories:
                self._accessories = accessories
                if isinstance(self.data, dict):
                    self.data["accessories"] = self._accessories
                _LOGGER.debug(
                    "Accessory state poll: cabinet_count=%s cabinet=%s inverters=%s",
                    accessories.get("cabinet_count"),
                    accessories.get("cabinet"),
                    sorted(accessories.get("inverters", {})),
                )
                # Register Water Sensors for any ADDITIONAL cabinets beyond the
                # first (multi-cabinet installs, issue #63). Cabinet 0 is
                # created at sensor setup; this adds cabinet 1+ on discovery.
                # ``water_async_add``/``water_cabinets_created`` live on the
                # per-device item (set in sensor.async_setup_entry), so find the
                # item whose realtime coordinator *is* this one â€” looking up the
                # entry-level dict by entry_id returns None, which silently
                # skipped registration (fixed here).
                #
                # PHANTOM-GUARD (issue #63): a cabinet that physically holds a
                # battery module reports its 0-based ``cabinet_index`` (parsed
                # in ``parse_battery_data``). The relay reuses real cabinet 0's
                # data (version, water/smoke/fan, index) when echoing phantom
                # cabinet indices, so the accessory ``cabinet_count`` alone
                # cannot distinguish a real second cabinet from a phantom one.
                # A battery module CAN: only cabinets that actually hold a
                # battery module may receive a Water Sensor. This is the single
                # un-spoofable ground truth in the protocol. If no battery
                # modules have been scanned yet (cold start), the set is empty
                # and no extra cabinets are created until a battery scan lands;
                # that is the safe default (never create a phantom).
                battery_cabinets = {
                    m.get("cabinet_index")
                    for m in self._battery_module_slots.values()
                    if isinstance(m.get("cabinet_index"), int)
                }
                relay_cabinets = set(accessories.get("cabinets", {}).keys())
                confirmed_cabinets = battery_cabinets & relay_cabinets
                # Cabinet 0 is created at setup and needs no confirmation; only
                # N>0 (a genuine second+ cabinet) requires battery proof.
                confirmed_cabinets.discard(0)
                confirmed_cabinets.discard(None)
                if confirmed_cabinets:
                    entry_data = self.hass.data.get(DOMAIN, {}).get(
                        self._entry.entry_id
                    )
                    item = next(
                        (
                            i
                            for i in (entry_data or {}).get("devices", [])
                            if i.get("realtime") is self
                        ),
                        None,
                    )
                    add_cb = item.get("water_async_add") if item else None
                    created = item.get("water_cabinets_created") if item else None
                    if add_cb is not None and created is not None:
                        from .sensor import add_water_sensors_for_cabinets

                        add_water_sensors_for_cabinets(
                            self, confirmed_cabinets, add_cb, created
                        )
            else:
                _LOGGER.debug(
                    "Accessory state poll returned no data; retaining previous state"
                )
                # Re-arm so the next successful poll retries the scan.
                self._accessories_poll_counter = 9
            self.async_update_listeners()
        except EmaldoConnectionError as err:
            _LOGGER.debug(
                "Accessory state poll skipped due to transient connection error; "
                "retaining previous state: %s",
                err,
            )
            # Re-arm so the next successful poll retries the scan.  Same
            # safety note as battery modules: the 10-poll (~100 s) cadence
            # on recovered polls prevents backend hammering.
            self._accessories_poll_counter = 9
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Accessory state read failed: %s", err, exc_info=True)
            self._accessories_poll_counter = 9

    async def _save_battery_cache(self) -> None:
        """Persist battery module data for next startup.

        Payload is versioned so a schema change can be detected on load.
        Called from (and awaited by) the background scan, so the write is
        complete before the scan finishes rather than racing its own
        lifecycle; ``Store.async_save`` offloads the disk work to an executor,
        so awaiting it here is cheap.  A failed save must never break the scan.
        """
        try:
            await self._battery_store.async_save(
                {
                    "version": 1,
                    "modules": self._battery_modules,
                    "slots": self._battery_module_slots,
                }
            )
        except Exception as err:  # noqa: BLE001 - storage must never break scan
            _LOGGER.debug("Battery cache save failed: %s", err, exc_info=True)

    async def _load_battery_cache(self) -> None:
        """Load persisted battery module data at startup.

        Populates ``_battery_modules`` / ``_battery_module_slots`` (and the
        coordinator data dict when present) so per-slot battery sensors can be
        created at startup instead of waiting for the first live 0x06 scan.  A
        loaded cache also marks full-cabinet discovery as done â€” the first scan
        after restart is a fast re-scan of known slots.  Empty/corrupt cache â†’
        empty state, never crashes.
        """
        if self._battery_cache_loaded:
            return
        try:
            stored = await self._battery_store.async_load()
        except Exception as err:  # noqa: BLE001 - cached data is best-effort
            _LOGGER.debug("Battery cache load failed: %s", err, exc_info=True)
            return
        if not isinstance(stored, dict):
            return
        modules = stored.get("modules")
        slots_raw = stored.get("slots")
        if not isinstance(modules, list) or not isinstance(slots_raw, dict):
            return
        modules = [m for m in modules if isinstance(m, dict)]
        slots: dict[int, dict] = {}
        for slot, module in slots_raw.items():
            if isinstance(module, dict):
                try:
                    slots[int(slot)] = module
                except (TypeError, ValueError):
                    continue
        self._battery_modules = modules
        self._battery_module_slots = slots
        self._battery_cache_loaded = True
        if self._battery_modules or self._battery_module_slots:
            if isinstance(self.data, dict):
                self.data["battery_modules"] = self._battery_modules
                self.data["battery_module_slots"] = self._battery_module_slots
        # Persisted cache is fallback only â€” startup always does full
        # discovery (_battery_startup_full_done stays False).
        _LOGGER.debug(
            "Battery cache loaded: %d modules, %d known slots",
            len(self._battery_modules),
            len(self._battery_module_slots),
        )

    async def async_config_entry_first_refresh(self) -> dict[str, Any] | None:
        """Load the persisted battery cache before the first live refresh.

        Both run inside the startup path (background first refresh from the
        entry setup), so the cache is available before sensor platform setup
        reads the coordinator's data â€” battery module entities appear at
        startup and a cold-start scan failure falls back to the cached list.
        """
        await self._load_battery_cache()
        return await super().async_config_entry_first_refresh()

    @property
    def regulate_frequency(self) -> dict | None:
        """Return the last known grid frequency regulation state, or None."""
        return self._regulate_frequency

    async def _close_session(self) -> None:
        """Close the current session (if any).

        For non-primary coordinators this is a no-op â€” they share the
        primary's session and must not close it.
        """
        if self._session is not None:
            _LOGGER.debug(
                "Closing E2E session for device %s",
                self.device_id,
            )
            try:
                await self.hass.async_add_executor_job(self._session.close)
            except Exception:  # noqa: BLE001
                pass
            self._pop_device_session()
            self._invalidate_session_ref()

    async def _keepalive_loop(self) -> None:
        """Periodically send alive+heartbeat to keep the relay session alive."""
        import time as _time
        fail_count = 0
        try:
            while True:
                await asyncio.sleep(KEEPALIVE_INTERVAL)
                if self._session is None or self._session.closed:
                    return
                try:
                    ok = await self.hass.async_add_executor_job(self._session.keepalive)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Keepalive error: %s", err)
                    ok = False
                if ok:
                    fail_count = 0
                    self._last_keepalive_success = _time.time()
                else:
                    fail_count += 1
                    self.stats_keepalive_failures += 1
                    reason = "other"
                    if self._session is not None:
                        reason = self._session.last_keepalive_failure_reason or "other"
                    if reason == "session_expired_21204":
                        self.stats_keepalive_failures_session_expired += 1
                    elif reason == "closed":
                        self.stats_keepalive_failures_closed += 1
                    elif reason == "exception":
                        self.stats_keepalive_failures_exception += 1
                    elif reason == "response_timeout":
                        self.stats_keepalive_failures_response_timeout += 1
                    else:
                        self.stats_keepalive_failures_other += 1
                    _LOGGER.info(
                        "Keepalive fail #%d (total keepalive failures: %d, reason=%s)",
                        fail_count,
                        self.stats_keepalive_failures,
                        reason,
                    )
                    if fail_count >= 2:
                        # Two consecutive keepalive failures just mean the
                        # relay session has expired; closing and letting the
                        # next poll re-handshake is the designed recovery path.
                        _LOGGER.info(
                            "Keepalive failed twice, closing session for reconnect"
                        )
                        reconnect_reason = (
                            f"keepalive_{reason}"
                            if reason
                            in {
                                "session_expired_21204",
                                "closed",
                                "exception",
                                "response_timeout",
                            }
                            else "keepalive_other"
                        )
                        self._record_reconnect(reconnect_reason, _time.time())
                        await self._close_session()
                        return
        except asyncio.CancelledError:
            pass
