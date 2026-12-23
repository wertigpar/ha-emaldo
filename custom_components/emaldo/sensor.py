"""Sensor platform for Emaldo integration."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .emaldo_lib.const import (
    SLOT_NO_OVERRIDE,
    DEFAULT_MARKER_HIGH,
    DEFAULT_MARKER_LOW,
    decode_slot_action,
)

from .const import (
    DOMAIN,
    EV_UNSUPPORTED_MODELS,
    PV_UNSUPPORTED_MODELS,
    STREAM_STALE_AFTER,
)
from .coordinator import EmaldoCoordinator, EmaldoRealtimeCoordinator
from .schedule_coordinator import EmaldoScheduleCoordinator

_LOGGER = logging.getLogger(__name__)


def _uid_base(coordinator: Any) -> str:
    """Return stable UID base (legacy for primary, device-scoped for fan-out)."""
    if getattr(coordinator, "_legacy_uid_mode", False):
        return coordinator.home_id
    return coordinator.device_id or coordinator.home_id


# -- Value extraction functions --


def _battery_soc(data: dict[str, Any]) -> float | None:
    level_data = data.get("battery", {}).get("power_level", {})
    if not isinstance(level_data, dict):
        return None
    entries = level_data.get("data", [])
    for e in reversed(entries):
        if len(e) >= 2:
            return float(e[1])
    return None


def _battery_charged_today(data: dict[str, Any]) -> float | None:
    """Total battery charge energy today in kWh.

    The ``/bmt/stats/battery-v2/day/`` response has at least 6 columns:
    [minute_offset, discharge_W, charge_main_W, charge_aux_W, charge_ac_W, state].

    For **Power Core** (internal MPPT solar):
      col 2 = solar MPPT → battery DC charge
      col 3 = grid → battery AC charge
      col 4 = 0 (unused, no separate AC-bus channel)

    For **Power Store** (external/third-party solar inverter on the AC bus):
      col 2 = 0 (no internal MPPT)
      col 3 = grid-direct battery charge only
      col 4 = solar-sourced AC-bus battery charge (this is the missing energy)

    Summing cols 2 + 3 + 4 is safe for both models: Power Core sees col 4 = 0,
    while Power Store gets the full AC-bus charge included.
    """
    bat_data = data.get("battery", {}).get("battery", {})
    if not isinstance(bat_data, dict):
        return None
    entries = bat_data.get("data", [])
    if not entries:
        return 0.0
    total = sum(
        e[2] + e[3] + (e[4] if len(e) > 4 else 0)
        for e in entries
        if len(e) >= 4
    )
    return round(total * 5 / 60 / 1000, 2)


def _battery_discharged_today(data: dict[str, Any]) -> float | None:
    bat_data = data.get("battery", {}).get("battery", {})
    if not isinstance(bat_data, dict):
        return None
    entries = bat_data.get("data", [])
    if not entries:
        return 0.0
    total = sum(e[1] for e in entries if len(e) >= 2)
    return round(total * 5 / 60 / 1000, 2)


def _sum_series(series: dict | None, column: int, interval_min: int = 5) -> float | None:
    """Sum a column from a 5-minute-interval power series and return kWh."""
    if not isinstance(series, dict):
        return None
    entries = series.get("data", [])
    if not entries:
        # Around day rollover the API may briefly return an empty list before
        # the first sample lands. For daily totals this represents 0 kWh.
        return 0.0
    total = sum(e[column] for e in entries if len(e) > column)
    return round(total * interval_min / 60 / 1000, 3)


# Per the ``/bmt/stats/mppt-v2/day/`` layout (confirmed against the v1
# ``/bmt/stats/mppt/day/`` documentation and the official-app MPPT A/B/C
# breakdown), each 5-minute row is:
#   [minute_offset, string_1_W, string_2_W, string_3_W, pv_total_W, state]
# Only models with integrated MPPT (Power Core) populate these columns;
# on other models the series is all zeros.
_MPPT_STRING_COLUMNS = (1, 2, 3)


def _solar_series_entries(data: dict[str, Any]) -> list | None:
    """Return the raw mppt-v2 data rows, or None if unavailable."""
    solar_resp = data.get("solar")
    if not isinstance(solar_resp, dict):
        return None
    series = solar_resp.get("mppt") if "mppt" in solar_resp else solar_resp
    if not isinstance(series, dict):
        return None
    entries = series.get("data")
    if entries is None:
        return None
    if isinstance(entries, list):
        return entries
    return None


def _solar_string_energy_today(data: dict[str, Any], column: int) -> float | None:
    """Energy produced today by a single MPPT string (kWh)."""
    entries = _solar_series_entries(data)
    if entries is None:
        return None
    if not entries:
        return 0.0
    total = sum(e[column] for e in entries if len(e) > column)
    return round(total * 5 / 60 / 1000, 3)


def _solar_row_components_w(entry: list[Any]) -> tuple[float, float]:
        """Return (total_w, third_party_w) for one mppt-v2 row.

        Expected modern row shape:
            [minute_offset, string1_W, string2_W, string3_W, third_party_W, state]

        Legacy fallback row shape:
            [minute_offset, total_or_single_channel_W]
        """
        if len(entry) >= 5:
                string_total = sum(entry[col] for col in _MPPT_STRING_COLUMNS if len(entry) > col)
                third_party = entry[4]
                return string_total + third_party, third_party
        if len(entry) >= 2:
                return entry[1], 0
        return 0, 0


def _solar_energy_today(data: dict[str, Any]) -> float | None:
    """Total solar energy produced today (kWh).

    The mppt-v2 payload can include both integrated MPPT strings and external
    third-party PV input. For the true total we sum string1+string2+string3
    plus third-party column 4, with a legacy fallback to column 1 on older
    single-channel rows.
    """
    entries = _solar_series_entries(data)
    if entries is None:
        return None
    if not entries:
        return 0.0
    total = sum(_solar_row_components_w(e)[0] for e in entries)
    return round(total * 5 / 60 / 1000, 3)


def _thirdparty_solar_energy_today(data: dict[str, Any]) -> float | None:
    """Third-party-only solar energy produced today (kWh)."""
    entries = _solar_series_entries(data)
    if entries is None:
        return None
    if not entries:
        return 0.0
    total = sum(_solar_row_components_w(e)[1] for e in entries)
    return round(total * 5 / 60 / 1000, 3)


def _grid_import_components(
    data: dict[str, Any],
) -> tuple[float | None, float | None]:
    """Return today's grid import split as (smart, emergency) kWh.

    The grid stats endpoint with ``get_real=True`` returns 13 columns per row:
    ``[time_offset, smart_import_W, emergency_import_W, export_W, ...]``.
    The official app draws these as two stacked "Imported" series ("Smart
    Imported" = col 1, "Emergency Imported" = col 2), so the true daily
    grid-import total is the sum of both columns (#60).
    """
    grid_resp = data.get("power", {}).get("grid")
    smart = _sum_series(grid_resp, column=1)
    emergency = _sum_series(grid_resp, column=2)
    return smart, emergency


def _grid_import_today(data: dict[str, Any]) -> float | None:
    """Total grid import energy today (smart + emergency, cols 1 + 2)."""
    smart, emergency = _grid_import_components(data)
    if smart is None and emergency is None:
        return None
    return round((smart or 0.0) + (emergency or 0.0), 3)


def _grid_import_attrs(data: dict[str, Any]) -> dict[str, Any]:
    """Attribute split of today's grid import (smart vs emergency, kWh)."""
    smart, emergency = _grid_import_components(data)
    return {
        "smart_import_today": smart,
        "emergency_import_today": emergency,
    }


def _grid_export_today(data: dict[str, Any]) -> float | None:
    """Total grid export energy today (col[3] of grid stats with get_real)."""
    grid_resp = data.get("power", {}).get("grid")
    return _sum_series(grid_resp, column=3)


def _load_energy_today(data: dict[str, Any]) -> float | None:
    """Total property load energy today (col[2] of usage stats)."""
    usage_resp = data.get("power", {}).get("usage")
    return _sum_series(usage_resp, column=2)


def _battery_power(data: dict[str, Any]) -> float | None:
    """Battery power in W — HA Energy Dashboard "Standard" convention.

    HA is house-centric: positive = flowing *into* the house, so positive
    means the battery is *discharging* (feeding home) and negative means
    *charging*. The Emaldo wire value already matches this, so we pass it
    through unchanged. Users can select "Standard" in the Energy Dashboard
    battery setup without needing the "Inverted" option.
    """
    if isinstance(data, dict):
        return data.get("battery_w")
    return None


def _grid_power(data: dict[str, Any]) -> float | None:
    """Grid power in W — HA convention: positive = importing, negative = exporting.

    The Emaldo wire value already matches this convention.
    """
    if isinstance(data, dict):
        return data.get("grid_w")
    return None


def _dual_power(data: dict[str, Any]) -> float | None:
    """Home consumption in W — HA convention: positive = consuming.

    The Emaldo wire value reports consumption as negative (a sink from the
    home node's POV). We flip it so the sensor reads as a positive load.
    """
    if isinstance(data, dict):
        w = data.get("dual_power_w")
        return -w if w is not None else None
    return None


def _solar_power(data: dict[str, Any]) -> float | None:
    """Solar PV power in W (Power Core only)."""
    if isinstance(data, dict):
        return data.get("solar_w")
    return None


def _car_charge_power(data: dict[str, Any]) -> float | None:
    """EV charger power in W — positive = charging the car (Power Core only).

    The Emaldo wire value reports EV load as negative (a sink from the home
    node's POV). We flip it so the sensor reads as a positive load, matching
    the Consumption sensor convention and user expectations for "car charge
    power" (0 = idle, positive = drawing power).
    """
    if isinstance(data, dict):
        w = data.get("ev_w")
        return -w if w is not None else None
    return None


def _addition_load_power(data: dict[str, Any]) -> float | None:
    """Additional household load in W — positive = consuming.

    The Emaldo wire value reports load as negative (a sink from the home
    node's POV). We flip it so the sensor reads as a positive load, matching
    the Consumption/Car-charge convention.
    """
    if isinstance(data, dict):
        w = data.get("addition_load_w")
        return -w if w is not None else None
    return None


def _other_load_power(data: dict[str, Any]) -> float | None:
    """Other household load in W — positive = consuming.

    Same sign convention as the additional-load sensor (wire reports load as
    a negative sink; flipped to a positive load for HA).
    """
    if isinstance(data, dict):
        w = data.get("other_load_w")
        return -w if w is not None else None
    return None


def _facility_consumption(data: dict[str, Any]) -> str | None:
    """Facility ID - Consumption (GSRN) from the balance-contract info."""
    value = (data.get("contract") or {}).get("consumption_meter")
    return value or None


def _facility_production(data: dict[str, Any]) -> str | None:
    """Facility ID - Production (GSRN) from the balance-contract info."""
    value = (data.get("contract") or {}).get("production_meter")
    return value or None


def _grid_rewards_value(key: str) -> Callable[[dict[str, Any]], float | None]:
    """Value function for one Grid Rewards amount (major currency units)."""

    def value(data: dict[str, Any]) -> float | None:
        return (data.get("grid_rewards") or {}).get(key)

    return value


def _grid_rewards_currency(data: dict[str, Any]) -> str | None:
    """Currency of the Grid Rewards amounts, as reported by the backend."""
    return (data.get("grid_rewards") or {}).get("currency")


def _grid_rewards_attrs(data: dict[str, Any]) -> dict[str, Any]:
    """Attributes of the Grid Rewards total: today's estimate and the source."""
    rewards = data.get("grid_rewards") or {}
    return {
        "today_estimate": rewards.get("today"),
        "model_type": rewards.get("model_type"),
        "fetched_at": rewards.get("fetched_at"),
    }


def _water_sensor_state(data: dict[str, Any], cabinet_index: int = 0) -> str | None:
    """Cabinet water sensor state ('dry'/'wet', or None when unread).

    Protocol: ``get_cabinet_state`` (E2E type 0x0D) byte 0 — mapped to the
    app's ``Mcu.Cabinet.CabinetWaterState`` codes by
    ``emaldo_lib.e2e.parse_cabinet_state`` (1 = valid/dry, 2 = exception/wet).
    ``cabinet_index`` selects which cabinet (0 = first) for multi-cabinet
    installs.
    """
    accessories = data.get("accessories") or {}
    cabinets = accessories.get("cabinets") or {}
    cabinet = cabinets.get(cabinet_index) or (
        accessories.get("cabinet") if cabinet_index == 0 else None
    ) or {}
    water = cabinet.get("water")
    if water is None:
        return None
    return {1: "dry", 2: "wet"}.get(water, "unknown")


def _fan_pack_state(data: dict[str, Any], index: int) -> str | None:
    """Fan Pack state ('stopped'/'running'/'fault', or None when unread).

    Protocol: ``get_inverter_info`` (E2E type 0x04) — fan state byte mapped
    to ``Mcu.Inverter.InverterFanState`` codes (1 = STOP, 2 = RUNNING) plus
    the ``InverterSystemException`` Fan (13) bit from the system-exceptions
    bitmap, exactly like the app's Accessories screen.
    """
    inverters = (data.get("accessories") or {}).get("inverters") or {}
    info = inverters.get(index)
    if not info:
        return None
    if 13 in (info.get("system_exceptions") or []):
        return "fault"
    fan = info.get("fan_state")
    if fan is None:
        return None
    return {1: "stopped", 2: "running"}.get(fan, "unknown")


# -- Sensor descriptions --


@dataclass(frozen=True, kw_only=True)
class EmaldoSensorEntityDescription(SensorEntityDescription):
    """Describe an Emaldo sensor."""

    value_fn: Callable[[dict[str, Any]], Any]
    attrs_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # Unit read from the data (e.g. the currency of a monetary sensor);
    # overrides native_unit_of_measurement when set.
    unit_fn: Callable[[dict[str, Any]], str | None] | None = None
    # A running total that never resets (state_class TOTAL without the
    # daily last_reset the energy totals use).
    lifetime_total: bool = False


# Sensors that read from the slow REST coordinator (battery + energy totals)
REST_SENSOR_DESCRIPTIONS: tuple[EmaldoSensorEntityDescription, ...] = (
    EmaldoSensorEntityDescription(
        key="battery_soc",
        translation_key="battery_soc",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_battery_soc,
    ),
    EmaldoSensorEntityDescription(
        key="battery_charged_today",
        translation_key="battery_charged_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        value_fn=_battery_charged_today,
    ),
    EmaldoSensorEntityDescription(
        key="battery_discharged_today",
        translation_key="battery_discharged_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        value_fn=_battery_discharged_today,
    ),
    EmaldoSensorEntityDescription(
        key="solar_energy_today",
        translation_key="solar_energy_today",
        icon="mdi:solar-power",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        value_fn=_solar_energy_today,
    ),
    EmaldoSensorEntityDescription(
        key="thirdparty_solar_energy_today",
        translation_key="thirdparty_solar_energy_today",
        icon="mdi:solar-power-variant",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        value_fn=_thirdparty_solar_energy_today,
    ),
    EmaldoSensorEntityDescription(
        key="grid_import_today",
        translation_key="grid_import_today",
        icon="mdi:transmission-tower-import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        value_fn=_grid_import_today,
        attrs_fn=_grid_import_attrs,
    ),
    EmaldoSensorEntityDescription(
        key="grid_export_today",
        translation_key="grid_export_today",
        icon="mdi:transmission-tower-export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        value_fn=_grid_export_today,
    ),
    EmaldoSensorEntityDescription(
        key="load_energy_today",
        translation_key="load_energy_today",
        icon="mdi:home-lightning-bolt",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        value_fn=_load_energy_today,
    ),
    EmaldoSensorEntityDescription(
        key="facility_id_consumption",
        translation_key="facility_id_consumption",
        icon="mdi:transmission-tower-import",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_facility_consumption,
    ),
    EmaldoSensorEntityDescription(
        key="facility_id_production",
        translation_key="facility_id_production",
        icon="mdi:solar-power",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_facility_production,
    ),
)

# Grid Rewards (balancing income) — home-level amounts from the FCR revenue
# summary, the same figures as the app's Grid Rewards page. Created once per
# home (on the first device), refreshed at most once an hour.
GRID_REWARDS_DESCRIPTIONS: tuple[EmaldoSensorEntityDescription, ...] = (
    EmaldoSensorEntityDescription(
        key="grid_rewards_total",
        translation_key="grid_rewards_total",
        icon="mdi:cash-plus",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        value_fn=_grid_rewards_value("total"),
        unit_fn=_grid_rewards_currency,
        attrs_fn=_grid_rewards_attrs,
        lifetime_total=True,
    ),
    EmaldoSensorEntityDescription(
        key="grid_rewards_this_month",
        translation_key="grid_rewards_this_month",
        icon="mdi:cash-clock",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        value_fn=_grid_rewards_value("this_month"),
        unit_fn=_grid_rewards_currency,
    ),
    EmaldoSensorEntityDescription(
        key="grid_rewards_last_month",
        translation_key="grid_rewards_last_month",
        icon="mdi:cash-clock",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        value_fn=_grid_rewards_value("last_month"),
        unit_fn=_grid_rewards_currency,
    ),
)

# Per-string solar energy sensors — only meaningful on models with integrated
# MPPT (Power Core). Each reads one string column from the mppt-v2 series.
PV_STRING_ENERGY_DESCRIPTIONS: tuple[EmaldoSensorEntityDescription, ...] = tuple(
    EmaldoSensorEntityDescription(
        key=f"solar_string_{n}_energy_today",
        translation_key=f"solar_string_{n}_energy_today",
        icon="mdi:solar-power-variant",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        value_fn=(lambda d, col=col: _solar_string_energy_today(d, col)),
    )
    for n, col in enumerate(_MPPT_STRING_COLUMNS, start=1)
)

# Sensors that read from the fast E2E realtime coordinator (power flow)
REALTIME_SENSOR_DESCRIPTIONS: tuple[EmaldoSensorEntityDescription, ...] = (
    EmaldoSensorEntityDescription(
        key="battery_power",
        translation_key="battery_power",
        icon="mdi:battery-charging",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_battery_power,
    ),
    EmaldoSensorEntityDescription(
        key="grid_power",
        translation_key="grid_power",
        icon="mdi:transmission-tower",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_grid_power,
    ),
    EmaldoSensorEntityDescription(
        key="dual_power",
        translation_key="dual_power",
        icon="mdi:home-lightning-bolt",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_dual_power,
    ),
    EmaldoSensorEntityDescription(
        key="addition_load_power",
        translation_key="addition_load_power",
        icon="mdi:home-lightning-bolt",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_addition_load_power,
    ),
    EmaldoSensorEntityDescription(
        key="other_load_power",
        translation_key="other_load_power",
        icon="mdi:home-lightning-bolt",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_other_load_power,
    ),
)

# Solar PV sensor — available on models with integrated MPPT (e.g. PC1, PC3)
PV_REALTIME_DESCRIPTIONS: tuple[EmaldoSensorEntityDescription, ...] = (
    EmaldoSensorEntityDescription(
        key="solar_power",
        translation_key="solar_power",
        icon="mdi:solar-power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_solar_power,
    ),
)

# EV charger sensor — available on models with integrated EV charger (e.g. PC1, PC3)
EV_REALTIME_DESCRIPTIONS: tuple[EmaldoSensorEntityDescription, ...] = (
    EmaldoSensorEntityDescription(
        key="car_charge_power",
        translation_key="car_charge_power",
        icon="mdi:car-electric",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_car_charge_power,
    ),
)

# PowerStation accessory sensors (Fans Pack 01-03 + Water Sensor).
#
# State comes from the one-shot accessory E2E session (types 0x0E/0x0D/0x04,
# see ``emaldo_lib.e2e.read_accessories``), matching the app's Accessories
# screen: one Water Sensor per battery cabinet and one "Fans Pack" per inverter
# phase. Multi-cabinet installs get a Water Sensor per cabinet — cabinet 0 is
# created at setup, additional cabinets are added dynamically once the
# accessory scan reports ``cabinet_count > 1`` (see
# ``add_water_sensors_for_cabinets``).
WATER_SENSOR_MAX_CABINETS = 4  # sane upper bound on battery cabinets per device


def _water_sensor_description(cabinet_index: int) -> EmaldoSensorEntityDescription:
    """Build a Water Sensor description for *cabinet_index* (0 = first)."""
    key = "water_sensor" if cabinet_index <= 0 else f"water_sensor_{cabinet_index + 1}"
    return EmaldoSensorEntityDescription(
        key=key,
        translation_key=key,
        icon="mdi:water-alert",
        device_class=SensorDeviceClass.ENUM,
        options=["dry", "wet", "unknown"],
        value_fn=(lambda d, cidx=cabinet_index: _water_sensor_state(d, cidx)),
    )


WATER_SENSOR_DESCRIPTION = _water_sensor_description(0)


def add_water_sensors_for_cabinets(
    realtime_coordinator: EmaldoRealtimeCoordinator,
    cabinet_indices: Iterable[int],
    async_add_entities: AddEntitiesCallback,
    created: set[int],
) -> None:
    """Create + register Water Sensors for confirmed extra cabinets.

    Called from the realtime coordinator once an accessory scan reveals
    cabinets beyond the first *and* the cabinets are corroborated by
    battery-module ground truth (a real extra cabinet must physically hold a
    battery module). ``cabinet_indices`` is the set of 0-based cabinet indices
    (excluding 0, which is created at setup) that are confirmed to exist.
    ``created`` tracks which cabinet indices already have an entity so each is
    added exactly once. Cabinet 0 is never created here.
    """
    for cidx in cabinet_indices:
        if cidx <= 0 or cidx >= WATER_SENSOR_MAX_CABINETS:
            continue
        if cidx in created:
            continue
        async_add_entities([EmaldoSensor(realtime_coordinator, _water_sensor_description(cidx))])
        created.add(cidx)

FAN_PACK_DESCRIPTIONS: tuple[EmaldoSensorEntityDescription, ...] = tuple(
    EmaldoSensorEntityDescription(
        key=f"fan_pack_{n:02d}",
        translation_key=f"fan_pack_{n:02d}",
        icon="mdi:fan",
        device_class=SensorDeviceClass.ENUM,
        options=["stopped", "running", "fault", "unknown"],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=(lambda d, idx=n - 1: _fan_pack_state(d, idx)),
    )
    for n in range(1, 4)
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Emaldo sensors from a config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = []

    # Number of devices configured for this home — the authoritative
    # multi-unit ("parallel") signal, independent of what the backend reports.
    _unit_count = len(data.get("devices") or [data])

    for index, item in enumerate(data.get("devices") or [data]):
        coordinator: EmaldoCoordinator = item["power"]
        realtime_coordinator: EmaldoRealtimeCoordinator = item["realtime"]
        schedule_coordinator: EmaldoScheduleCoordinator = item["schedule"]

        entities.extend(
            EmaldoSensor(coordinator, description)
            for description in REST_SENSOR_DESCRIPTIONS
        )
        # Grid Rewards are per home: one set, on the first device.
        if index == 0:
            entities.extend(
                EmaldoSensor(coordinator, description)
                for description in GRID_REWARDS_DESCRIPTIONS
            )

        # Real-time power sensors come from the E2E coordinator
        entities.extend(
            EmaldoSensor(realtime_coordinator, description)
            for description in REALTIME_SENSOR_DESCRIPTIONS
        )

        # Solar PV and EV charger sensors — created only for models that support them
        model = coordinator.device_model or ""
        if model not in PV_UNSUPPORTED_MODELS:
            entities.extend(
                EmaldoSensor(realtime_coordinator, desc)
                for desc in PV_REALTIME_DESCRIPTIONS
            )
            # Per-string solar energy (from the slow REST mppt-v2 series)
            entities.extend(
                EmaldoSensor(coordinator, desc)
                for desc in PV_STRING_ENERGY_DESCRIPTIONS
            )
        if model not in EV_UNSUPPORTED_MODELS:
            entities.extend(
                EmaldoSensor(realtime_coordinator, desc)
                for desc in EV_REALTIME_DESCRIPTIONS
            )

        # PowerStation accessories: Water Sensor (cabinet 0) + one Fans Pack
        # per inverter phase (always 3 — every Emaldo device is three-phase).
        # States stay "unknown" until the first accessory scan completes.
        # Extra Water Sensors for cabinet 1+ are added dynamically by the
        # realtime coordinator once the accessory scan reports cabinet_count > 1.
        entities.append(
            EmaldoSensor(realtime_coordinator, WATER_SENSOR_DESCRIPTION)
        )
        fan_count = 3
        entities.extend(
            EmaldoSensor(realtime_coordinator, desc)
            for desc in FAN_PACK_DESCRIPTIONS[:fan_count]
        )

        # Stash the entity-adder + a per-device "which water cabinets exist"
        # set so the realtime coordinator can register additional Water
        # Sensors when a multi-cabinet install is discovered.
        item["water_async_add"] = async_add_entities
        item.setdefault("water_cabinets_created", {0})

        # Diagnostic: realtime connection status
        entities.append(EmaldoRealtimeStatusSensor(realtime_coordinator))
        # Diagnostic: this device's role in a multi-unit ("parallel") home
        entities.append(EmaldoParallelStatusSensor(coordinator, _unit_count))
        entities.append(EmaldoPeakShavingSensor(realtime_coordinator))
        entities.append(EmaldoBalancingStateSensor(realtime_coordinator))
        entities.append(EmaldoBatteryTotalEnergySensor(realtime_coordinator))

        entities.append(EmaldoPlanSourceSensor(schedule_coordinator))
        entities.append(EmaldoActiveModeSensor(schedule_coordinator))
        entities.append(EmaldoScheduleChartSensor(schedule_coordinator))
    _LOGGER.debug(
        "EMALDO_DEBUG[platform_setup] about to async_add_entities count=%d "
        "realtime_last_update_success=%s realtime_first_successful_refresh=%s "
        "realtime_data_is_none=%s",
        len(entities),
        getattr(realtime_coordinator, "last_update_success", "n/a"),
        getattr(realtime_coordinator, "_successful_first_refresh", "n/a"),
        realtime_coordinator.data is None,
    )
    async_add_entities(entities)

    # Per-module battery sensors — one sensor per physical cabinet slot.
    # Sensors are keyed by scan slot index, not serial, so a module that is
    # temporarily silent or responds in a different order does not create new
    # entities or shift "Module N" labels (#23).
    for item in data.get("devices") or [data]:
        realtime_coordinator: EmaldoRealtimeCoordinator = item["realtime"]
        _registered_module_slots: set[int] = set()

        def _maybe_add_battery_modules(
            realtime: EmaldoRealtimeCoordinator = realtime_coordinator,
            registered: set[int] = _registered_module_slots,
        ) -> None:
            slots = (realtime.data or {}).get("battery_module_slots") or {}
            new_entities: list[SensorEntity] = []
            ent_reg = er.async_get(hass)
            base = _uid_base(realtime)

            # Discover slot indices that the entity registry already knows from
            # a prior successful scan.  On a cold restart during a relay
            # rejection storm the live battery-module scan may fail, leaving
            # `slots` empty, but entities registered in a previous run still
            # exist in the registry with unique_ids of the form
            # "<base>_module_slot_<N>_<metric>".  We re-create sensors for
            # those slots so they can serve restored readings immediately
            # instead of appearing absent/unavailable until the scan succeeds.
            registry_slot_pattern = re.compile(
                rf"^{re.escape(base)}_module_slot_(\d+)_"
            )
            registry_known_slots: set[int] = set()
            for reg_entry in ent_reg.entities.values():
                if reg_entry.domain != DOMAIN or reg_entry.config_entry_id != entry.entry_id:
                    continue
                m = registry_slot_pattern.match(reg_entry.unique_id)
                if m is not None:
                    registry_known_slots.add(int(m.group(1)))

            for slot_index in sorted(set(slots) | registry_known_slots):
                if slot_index in registered:
                    continue
                registered.add(slot_index)
                is_registry_known = slot_index not in slots
                if is_registry_known:
                    _LOGGER.debug(
                        "Battery module slot %d registry-derived, pending live scan",
                        slot_index,
                    )
                # Migrate pre-beta12a serial-based unique_ids to the slot-based
                # scheme so existing entities keep their history/dashboards
                # instead of being recreated (#43). The serial->slot mapping is
                # only known after a live scan, which is why this runs here
                # rather than in async_migrate_entry.
                serial = (slots.get(slot_index) or {}).get("serial")
                for metric in _BATTERY_MODULE_METRIC_CONFIG:
                    if serial:
                        old_uid = f"{base}_module_{serial}_{metric}"
                        new_uid = f"{base}_module_slot_{slot_index}_{metric}"
                        old_eid = ent_reg.async_get_entity_id("sensor", DOMAIN, old_uid)
                        if old_eid is not None and (
                            ent_reg.async_get_entity_id("sensor", DOMAIN, new_uid) is None
                        ):
                            ent_reg.async_update_entity(old_eid, new_unique_id=new_uid)
                    new_entities.append(
                        EmaldoBatteryModuleSensor(realtime, slot_index, metric)
                    )
            if new_entities:
                async_add_entities(new_entities)

        entry.async_on_unload(
            realtime_coordinator.async_add_listener(_maybe_add_battery_modules)
        )
        _maybe_add_battery_modules()  # Handle case where data is already available


class _RealtimeRestoreSensor(RestoreSensor):
    """Mixin for realtime E2E sensors that restores the previous reading.

    On HA restart the E2E handshake (plus any relay reconnect) can take
    ~15-20 s. Without a value to fall back on, these sensors would report
    ``unavailable`` for that whole window. We restore the last persisted
    native value and serve it until the first successful E2E read lands, so
    the entity stays available and simply shows its previous reading during
    the cold-start window.
    """

    _restored_native_value: Any = None
    _restored_unit: str | None = None

    async def async_added_to_hass(self) -> None:
        """Load the last persisted native value for the cold-start fallback."""
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            self._restored_native_value = last.native_value
        if last is not None:
            self._restored_unit = last.native_unit_of_measurement

    def _cold_start_value(self) -> Any:
        """Return the restored reading before the first E2E read completes."""
        coordinator = self.coordinator
        if isinstance(coordinator, EmaldoRealtimeCoordinator) and not getattr(
            coordinator, "_successful_first_refresh", False
        ):
            return self._restored_native_value
        return None


class EmaldoSensor(_RealtimeRestoreSensor, CoordinatorEntity[EmaldoCoordinator]):
    """Representation of an Emaldo sensor."""

    entity_description: EmaldoSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EmaldoCoordinator,
        description: EmaldoSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{_uid_base(coordinator)}_{description.key}"
        self._last_valid_native_value: float | None = None

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, coordinator.home_id)}
            if not (coordinator := self.coordinator).device_id
            else {(DOMAIN, coordinator.device_id)},
            name=coordinator.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=coordinator.device_model,
        )

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        if self.coordinator.data is None:
            val = self._cold_start_value()
            if val is not None:
                self._last_valid_native_value = val
            return val
        value = self.entity_description.value_fn(self.coordinator.data)
        if value is not None:
            self._last_valid_native_value = value
            return value
        # Hold the last valid reading when a refresh produced no value.
        # Slow REST sensors: everything except daily totals. Realtime
        # sensors: only ENUM descriptions (Fans Pack / Water Sensor) — a
        # missed one-shot accessory probe must not flip the sensor to
        # unknown, the state simply carries over until the next scan.
        # Realtime power/energy readings intentionally do NOT hold stale
        # values: a stale watt reading is misleading, unknown is correct.
        coordinator_is_slow = isinstance(self.coordinator, EmaldoCoordinator)
        coordinator_is_realtime_enum = (
            isinstance(self.coordinator, EmaldoRealtimeCoordinator)
            and self.entity_description.device_class == SensorDeviceClass.ENUM
        )
        if (
            (coordinator_is_slow or coordinator_is_realtime_enum)
            and (
                self.entity_description.state_class != SensorStateClass.TOTAL
                or self.entity_description.lifetime_total
            )
            and self.coordinator.last_update_success
            and self._last_valid_native_value is not None
        ):
            return self._last_valid_native_value
        return None

    @property
    def last_reset(self) -> datetime | None:
        """Return midnight (local) for daily-total sensors; None for others."""
        if (
            self.entity_description.state_class == SensorStateClass.TOTAL
            and not self.entity_description.lifetime_total
        ):
            return dt_util.start_of_local_day()
        return None

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit, from the data when the description reads it there."""
        unit_fn = self.entity_description.unit_fn
        if unit_fn is None:
            return super().native_unit_of_measurement
        data = self.coordinator.data
        unit = unit_fn(data) if data else None
        return unit or self._restored_unit

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra attributes from the description's attrs_fn (if any)."""
        if self.coordinator.data is None:
            return None
        attrs_fn = self.entity_description.attrs_fn
        if attrs_fn is None:
            return None
        return attrs_fn(self.coordinator.data)


# -- Helper to compute current slot index --


def _current_slot_index(schedule: dict[str, Any]) -> int | None:
    """Return the current 0-based slot index, or None if unavailable."""
    from zoneinfo import ZoneInfo

    start_time = schedule.get("start_time", 0)
    gap = schedule.get("gap", 15)
    tz_name = schedule.get("timezone", "UTC")
    if not start_time:
        return None
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("UTC")

    now = datetime.now(tz)
    day_start = datetime.fromtimestamp(start_time, tz)
    elapsed = (now - day_start).total_seconds()
    if elapsed < 0:
        return None
    return int(elapsed / (gap * 60))


# -- Schedule-based sensors --


class EmaldoPlanSourceSensor(
    CoordinatorEntity[EmaldoScheduleCoordinator], SensorEntity
):
    """Reports whether the current slot is 'Internal' or 'Override'."""

    _attr_has_entity_name = True
    _attr_translation_key = "plan_source"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["Internal", "Override"]

    def __init__(self, coordinator: EmaldoScheduleCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{_uid_base(coordinator)}_plan_source"

    @property
    def device_info(self) -> DeviceInfo:
        c = self.coordinator
        return DeviceInfo(
            identifiers={(DOMAIN, c.device_id or c.home_id)},
            name=c.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=c.device_model,
        )

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        schedule = self.coordinator.data.get("schedule") or {}
        overrides_data = self.coordinator.data.get("overrides") or {}
        override_slots = overrides_data.get("slots", []) if overrides_data else []

        idx = _current_slot_index(schedule)
        if idx is None:
            return None

        # E2E rolling model: current slot is always in the "today" portion
        tod = idx % 96
        if tod < len(override_slots) and override_slots[tod] != SLOT_NO_OVERRIDE:
            return "Override"
        return "Internal"


class EmaldoActiveModeSensor(
    CoordinatorEntity[EmaldoScheduleCoordinator], SensorEntity
):
    """Reports the effective mode of the current time slot."""

    _attr_has_entity_name = True
    _attr_translation_key = "active_mode"

    def __init__(self, coordinator: EmaldoScheduleCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{_uid_base(coordinator)}_active_mode"

    @property
    def device_info(self) -> DeviceInfo:
        c = self.coordinator
        return DeviceInfo(
            identifiers={(DOMAIN, c.device_id or c.home_id)},
            name=c.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=c.device_model,
        )

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        schedule = self.coordinator.data.get("schedule") or {}
        overrides_data = self.coordinator.data.get("overrides") or {}
        override_slots = overrides_data.get("slots", []) if overrides_data else []
        high = overrides_data.get("high_marker", DEFAULT_MARKER_HIGH) if overrides_data else DEFAULT_MARKER_HIGH
        low = overrides_data.get("low_marker", DEFAULT_MARKER_LOW) if overrides_data else DEFAULT_MARKER_LOW

        slots = schedule.get("hope_charge_discharges", [])
        idx = _current_slot_index(schedule)
        if idx is None:
            return None

        # E2E rolling model: use time-of-day for override lookup
        tod = idx % 96
        if tod < len(override_slots):
            ov = override_slots[tod]
            if ov != SLOT_NO_OVERRIDE:
                return decode_slot_action(ov, low, high)

        # Fall back to schedule
        if idx < len(slots):
            value = slots[idx]
            if value == 100:
                return "Charge"
            elif value < 0:
                return "Discharge"
            else:
                return "Idle"

        return None


def _schedule_slot_to_numeric(value: int) -> int:
    """Convert a schedule slot value to numeric: 1=charge, -1=discharge, 0=idle."""
    if value == 100:
        return 1
    elif value < 0:
        return -1
    return 0


def _override_slot_to_numeric(value: int) -> int:
    """Convert an override slot value to numeric: 1=charge, -1=discharge, 0=idle."""
    if value == SLOT_NO_OVERRIDE:
        return 0  # not overridden, handled separately
    if value == 0:
        return 0  # idle
    if 1 <= value <= 100:
        return 1  # charge
    if value > 128:
        return -1  # discharge
    return 0


class EmaldoScheduleChartSensor(
    CoordinatorEntity[EmaldoScheduleCoordinator], SensorEntity
):
    """Sensor that exposes the full schedule as chartable attributes.

    State: numeric mode of the current slot (1=charge, -1=discharge, 0=idle).
    Attributes:
      - schedule: list of {t, mode, state, price, solar, source} dicts for
        charting, with overrides applied (source="override" on overridden
        slots).
      - ai_raw: the original AI/base schedule (hope_charge_discharges) BEFORE
        overrides are applied (#64). Same {t, mode} shape as schedule slots.
      - overrides: list of {t, mode} dicts for today's overrides
    """

    _attr_has_entity_name = True
    _attr_translation_key = "schedule_chart"
    _attr_icon = "mdi:chart-timeline-variant"
    # Both time-series attrs are large and only change on schedule refresh;
    # keep them out of the recorder (mirrors `schedule`).
    _unrecorded_attributes = frozenset({"schedule", "ai_raw"})

    def __init__(self, coordinator: EmaldoScheduleCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{_uid_base(coordinator)}_schedule_chart"

    @property
    def device_info(self) -> DeviceInfo:
        c = self.coordinator
        return DeviceInfo(
            identifiers={(DOMAIN, c.device_id or c.home_id)},
            name=c.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=c.device_model,
        )

    @property
    def native_value(self) -> int | None:
        """Current slot's numeric mode."""
        if self.coordinator.data is None:
            return None
        schedule = self.coordinator.data.get("schedule") or {}
        overrides_data = self.coordinator.data.get("overrides") or {}
        override_slots = overrides_data.get("slots", []) if overrides_data else []
        slots = schedule.get("hope_charge_discharges", [])
        idx = _current_slot_index(schedule)
        if idx is None:
            return None

        # E2E rolling model: current slot is always in the "today" portion
        tod = idx % 96
        if tod < len(override_slots):
            ov = override_slots[tod]
            if ov != SLOT_NO_OVERRIDE:
                return _override_slot_to_numeric(ov)

        if idx < len(slots):
            return _schedule_slot_to_numeric(slots[idx])
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose schedule data as attributes for chart cards.

        Uses compact format (HH:MM times, short keys) to stay within
        the HA recorder 16 KB attribute limit.
        """
        if self.coordinator.data is None:
            return None

        from zoneinfo import ZoneInfo

        schedule = self.coordinator.data.get("schedule") or {}
        overrides_data = self.coordinator.data.get("overrides") or {}

        slots = schedule.get("hope_charge_discharges", [])
        prices = schedule.get("market_prices", [])
        solar = schedule.get("forecast_solars", [])
        start_time = schedule.get("start_time", 0)
        gap = schedule.get("gap", 15)
        tz_name = schedule.get("timezone", "UTC")

        if not slots or not start_time:
            return None

        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = ZoneInfo("UTC")

        day_start = datetime.fromtimestamp(start_time, tz)

        # Build override lookup
        override_slots_list = overrides_data.get("slots", []) if overrides_data else []

        # Current time-of-day slot for rolling model interpretation
        now_slot_idx = _current_slot_index(schedule)
        now_tod = (now_slot_idx % 96) if now_slot_idx is not None else 0

        # Build schedule time series with full keys for dashboard compatibility
        _MODE_LABELS = {1: "Charge", -1: "Discharge", 0: "Idle"}
        sched_data = []
        for i, value in enumerate(slots):
            slot_time = day_start + timedelta(minutes=i * gap)

            is_overridden = False
            ovr_mode = 0
            if override_slots_list:
                if i < 96:
                    if i >= now_tod and i < len(override_slots_list):
                        ov = override_slots_list[i]
                        if ov != SLOT_NO_OVERRIDE:
                            is_overridden = True
                            ovr_mode = _override_slot_to_numeric(ov)
                else:
                    tomorrow_tod = i - 96
                    if tomorrow_tod < now_tod and tomorrow_tod < len(override_slots_list):
                        ov = override_slots_list[tomorrow_tod]
                        if ov != SLOT_NO_OVERRIDE:
                            is_overridden = True
                            ovr_mode = _override_slot_to_numeric(ov)

            mode = ovr_mode if is_overridden else _schedule_slot_to_numeric(value)
            sched_data.append({
                "t": slot_time.isoformat(),
                "mode": mode,
                "state": _MODE_LABELS[mode],
                "price": round((prices[i] if i < len(prices) else 0) * 100, 2),
                "solar": solar[i] if solar and i < len(solar) and solar[i] else 0,
                "source": "override" if is_overridden else "internal",
            })

        # Raw AI/base schedule before overrides, exposed separately so
        # callers can read the original plan independently of overrides (#64).
        ai_raw = []
        for i, value in enumerate(slots):
            slot_time = day_start + timedelta(minutes=i * gap)
            ai_raw.append({
                "t": int(slot_time.timestamp()),
                "mode": _schedule_slot_to_numeric(value),
            })

        return {
            "start_date": day_start.date().isoformat(),
            "schedule": sched_data,
            "ai_raw": ai_raw,
            "slot_count": len(slots),
            "gap_minutes": gap,
        }


class EmaldoBalancingStateSensor(
    _RealtimeRestoreSensor, CoordinatorEntity[EmaldoRealtimeCoordinator]
):
    """Reports the real-time grid frequency regulation (balancing) state."""

    _attr_has_entity_name = True
    _attr_translation_key = "balancing_state"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        "idle",
        "pre_balancing",
        "fcr_n",
        "fcr_d_up",
        "fcr_d_down",
        "fcr_d_up_down",
        "mfrr_up",
        "mfrr_down",
        "balancing_failed",
    ]
    _attr_icon = "mdi:sine-wave"

    def __init__(self, coordinator: EmaldoRealtimeCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{_uid_base(coordinator)}_balancing_state"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.device_id or self.coordinator.home_id)},
            name=self.coordinator.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=self.coordinator.device_model,
        )

    @property
    def native_value(self) -> str | None:
        rf = self.coordinator.regulate_frequency
        display = rf.get("display") if isinstance(rf, dict) else None
        return display if display is not None else self._cold_start_value()


class EmaldoRealtimeStatusSensor(SensorEntity):
    """Diagnostic sensor showing E2E realtime connection health."""

    _attr_has_entity_name = True
    _attr_translation_key = "realtime_connection"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:lan-connect"

    def __init__(self, coordinator) -> None:
        """Initialize the diagnostic sensor."""
        self._coordinator = coordinator
        self._attr_unique_id = f"{_uid_base(coordinator)}_realtime_status"

    async def async_added_to_hass(self) -> None:
        """Register for coordinator updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._coordinator.async_add_listener(self._handle_coordinator_update)
        )

    def _handle_coordinator_update(self) -> None:
        """Update state when coordinator refreshes."""
        self.async_write_ha_state()

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._coordinator.home_id)}
            if not self._coordinator.device_id
            else {(DOMAIN, self._coordinator.device_id)},
            name=self._coordinator.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=self._coordinator.device_model,
        )

    @property
    def native_value(self) -> str:
        """Return current connection state.

        Three states (issue #49):
        - ``connected``: last poll succeeded and a fresh frame arrived recently.
        - ``stale``: last poll "succeeded" but no fresh frame has arrived within
          ``STREAM_STALE_AFTER`` (e.g. the inverter/relay stopped pushing data —
          the integration deliberately keeps showing the last-known values, so
          the dashboard stays populated during a brief gap). This is the state
          the reporter expected to see when their inverter was off for 15 min.
        - ``reconnecting``: the transport actually failed (UpdateFailed raised).
        """
        c = self._coordinator
        if not c.last_update_success:
            return "reconnecting"
        if (
            c.stats_last_success is not None
            and (time.time() - c.stats_last_success) > STREAM_STALE_AFTER
        ):
            return "stale"
        return "connected"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return statistics about the realtime connection."""
        import datetime
        c = self._coordinator

        def _to_iso(ts: float | None) -> str | None:
            if ts is None:
                return None
            return datetime.datetime.fromtimestamp(ts).isoformat()

        success_rate = None
        if c.stats_total_polls > 0:
            success_rate = round(
                100.0 * c.stats_successful_polls / c.stats_total_polls, 1
            )

        # Rolling success rate over the most recent polls (beta13e). Unlike the
        # cumulative rate above, this recovers after an outage clears.
        recent_outcomes = getattr(c, "_recent_poll_outcomes", None)
        success_rate_recent = None
        recent_window_size = 0
        if recent_outcomes:
            recent_window_size = len(recent_outcomes)
            success_rate_recent = round(
                100.0 * sum(recent_outcomes) / recent_window_size, 1
            )

        avg_rtt = None
        if c.stats_e2e_rtt_samples > 0:
            avg_rtt = round(c.stats_e2e_rtt_total_ms / c.stats_e2e_rtt_samples, 1)

        reconnect_reasons = {
            key: value for key, value in c.stats_reconnect_reasons.items() if value > 0
        }

        # Subscribe-and-stream counters (beta13d). Cumulative totals survive
        # session reconnects; the live values reflect the current session only.
        stream_attrs: dict[str, Any] = {}
        if getattr(c, "stats_stream_resubscribes_total", 0) or getattr(
            c, "stats_stream_frames_total", 0
        ):
            stream_attrs["stream_mode"] = getattr(c, "_stream_mode", True)
            stream_attrs["stream_frames_received"] = c.stats_stream_frames_total
            stream_attrs["stream_resubscribes"] = c.stats_stream_resubscribes_total
            stream_attrs["stream_reconnects"] = c.stats_stream_reconnects_total
            stream_diag = getattr(c, "_stream_diag", None) or {}
            stream_attrs["stream_drain_packets"] = stream_diag.get("drain_packets")
            # Drained non-power-flow datagrams, split into three scopes (beta16k),
            # all cumulative across sessions:
            #   * stream_keepalive_acks — benign relay presence/keepalive chatter
            #     (alive/notice/srv/SERVER). Expected; the bulk of drain traffic.
            #   * stream_relay_status — decrypted benign relay status/ACK pushes
            #     ({status_json, control_text}). Expected.
            #   * stream_drain_unparsed (+ _categories) — frames we genuinely
            #     could NOT parse ({binary, undecryptable}). undecryptable > 0 is
            #     the only value that indicates a real decrypt problem.
            stream_attrs["stream_keepalive_acks"] = getattr(
                c, "stats_stream_keepalive_acks", 0
            )
            stream_attrs["stream_relay_status"] = {
                k: v
                for k, v in getattr(c, "stats_stream_relay_status", {}).items()
                if v > 0
            }
            # Cumulative (lifetime) unparsed total; equals the sum of the category
            # breakdown below. Per-session value lives in
            # stream_diagnostics["drain_unparsed"].
            stream_attrs["stream_drain_unparsed"] = c.stats_stream_drain_unparsed
            stream_attrs["stream_drain_unparsed_categories"] = {
                k: v
                for k, v in getattr(
                    c, "stats_stream_drain_unparsed_categories", {}
                ).items()
                if v > 0
            }
            stream_attrs["stream_last_reconnect_reason"] = getattr(
                c, "stats_stream_last_reconnect_reason", None
            )
            stream_attrs["stream_reconnect_reasons"] = {
                k: v
                for k, v in getattr(
                    c, "stats_stream_reconnect_reasons", {}
                ).items()
                if v > 0
            }
            # Last-event recency (beta32 instrumentation). None = never seen
            # in the current session; numeric = seconds since the event type
            # last fired. Frame age uses the newest per-device power-flow
            # frame, matching the long-stall watchdog reference.
            stream_attrs["stream_last_frame_age_s"] = stream_diag.get(
                "stream_last_frame_age_s"
            )
            stream_attrs["stream_last_ack_age_s"] = stream_diag.get(
                "stream_last_ack_age_s"
            )
            stream_attrs["stream_last_relay_status_age_s"] = stream_diag.get(
                "stream_last_relay_status_age_s"
            )
            stream_attrs["stream_last_subscribe_age_s"] = stream_diag.get(
                "stream_last_subscribe_age_s"
            )
            session = getattr(c, "_session", None)
            if session is not None and getattr(session, "streaming", False):
                stream_attrs["stream_frames_received_session"] = getattr(
                    session, "_stream_frames_received", None
                )

        # Power-flow frame validity (#77). A channel reading exactly 0 W is
        # indistinguishable from a channel the backend did not populate, so
        # the frame's own validity flags are surfaced together with the list
        # of channels that came back as exactly zero. That lets a user tell
        # "the inverter reported 0 W" apart from "the backend did not fill
        # this channel in the last frame".
        data = c.data or {}
        zero_channels = [
            name
            for name, key in (
                ("battery", "battery_w"),
                ("solar", "solar_w"),
                ("grid", "grid_w"),
                ("load", "dual_power_w"),
            )
            if key in data and data[key] == 0
        ]
        power_flow_attrs: dict[str, Any] = {}
        for _attr, _key in (
            ("power_flow_grid_valid", "grid_valid"),
            ("power_flow_bsensor_valid", "bsensor_valid"),
            ("power_flow_solar_efficiency", "solar_efficiency"),
            ("power_flow_thirdparty_pv_on", "thirdparty_pv_on"),
        ):
            if _key in data and data[_key] is not None:
                power_flow_attrs[_attr] = data[_key]
        if zero_channels:
            power_flow_attrs["power_flow_zero_channels"] = zero_channels
        if data.get("power_flow_source"):
            power_flow_attrs["power_flow_source"] = data["power_flow_source"]
        if data.get("clustering_io_state"):
            power_flow_attrs["power_flow_clustering"] = data["clustering_io_state"]
        # #77 diagnostics: why the 0x49 probe is armed, and what the last one
        # returned. Without them a parallel home that still reads 0 W gives no
        # hint whether the gate stayed closed or the master answered nothing.
        clustering_gate = getattr(c, "_clustering_gate_reason", None)
        if clustering_gate is not None:
            power_flow_attrs["power_flow_clustering_gate"] = clustering_gate
        clustering_probe = getattr(c, "_clustering_diag", None)
        if clustering_probe:
            power_flow_attrs["power_flow_clustering_probe"] = clustering_probe

        return {
            "total_polls": c.stats_total_polls,
            "successful_polls": c.stats_successful_polls,
            "success_rate_pct": success_rate,
            "success_rate_recent_pct": success_rate_recent,
            "success_rate_window": recent_window_size,
            "empty_reads": c.stats_empty_reads,
            "reconnects": c.stats_reconnects,
            "reconnect_probes": c.stats_reconnect_probes,
            "reconnects_avoided": c.stats_reconnects_avoided,
            "empty_reconnect_deferrals_healthy_keepalive": c.stats_empty_reconnect_deferrals_healthy_keepalive,
            "last_reconnect_reason": c.stats_last_reconnect_reason,
            "reconnect_reasons": reconnect_reasons,
            "last_read_error": getattr(c, "stats_last_read_error", None),
            **stream_attrs,
            "keepalive_failures": c.stats_keepalive_failures,
            "keepalive_failures_session_expired": c.stats_keepalive_failures_session_expired,
            "keepalive_failures_closed": c.stats_keepalive_failures_closed,
            "keepalive_failures_exception": c.stats_keepalive_failures_exception,
            "keepalive_failures_response_timeout": getattr(
                c, "stats_keepalive_failures_response_timeout", 0
            ),
            "keepalive_failures_other": c.stats_keepalive_failures_other,
            "e2e_rtt_last_ms": c.stats_e2e_rtt_last_ms,
            "e2e_rtt_avg_ms": avg_rtt,
            "e2e_rtt_min_ms": round(c.stats_e2e_rtt_min_ms, 1)
            if c.stats_e2e_rtt_min_ms is not None
            else None,
            "e2e_rtt_max_ms": round(c.stats_e2e_rtt_max_ms, 1)
            if c.stats_e2e_rtt_max_ms is not None
            else None,
            "e2e_rtt_samples": c.stats_e2e_rtt_samples,
            "powerflow_initial_timeouts": c.stats_powerflow_initial_timeouts,
            "powerflow_initial_session_expired": c.stats_powerflow_initial_session_expired,
            "powerflow_initial_nonmatching": c.stats_powerflow_initial_nonmatching,
            "powerflow_drain_packets_seen": c.stats_powerflow_drain_packets_seen,
            "powerflow_drain_regfreq_hits": c.stats_powerflow_drain_regfreq_hits,
            "powerflow_drain_powerflow_hits": c.stats_powerflow_drain_powerflow_hits,
            "powerflow_drain_session_expired": c.stats_powerflow_drain_session_expired,
            "powerflow_drain_timeouts": c.stats_powerflow_drain_timeouts,
            "powerflow_drain_exhausted": c.stats_powerflow_drain_exhausted,
            "powerflow_sanity_drops": c.stats_powerflow_sanity_drops,
            "powerflow_last_diag": c.stats_powerflow_last_diag,
            "undecryptable_polls": getattr(c, "stats_undecryptable_polls", 0),
            "legacy_fallback_active": getattr(c, "_legacy_fallback_active", False),
            "last_handshake_response": getattr(
                c, "stats_last_handshake_response", None
            ),
            "override_last_result": getattr(
                c, "stats_override_last_result", None
            ),
            "stall_snapshot": getattr(c, "_stall_snapshot", None),
            "last_success": _to_iso(c.stats_last_success),
            "stream_stale": (
                c.stats_last_success is not None
                and (time.time() - c.stats_last_success) > STREAM_STALE_AFTER
            ),
            "last_failure": _to_iso(c.stats_last_failure),
            "last_reconnect": _to_iso(c.stats_last_reconnect),
            **power_flow_attrs,
        }


class EmaldoParallelStatusSensor(
    CoordinatorEntity[EmaldoCoordinator], SensorEntity
):
    """Diagnostic sensor reporting the multi-unit ("parallel") state of a home.

    State is one of:
    - ``single``: this home is not a multi-unit install.
    - ``master``: the backend named this device as the home's master unit.
    - ``slave``: the backend named a different device as the master.
    - ``unknown``: several units are configured, but the master could not be
      determined (the backend reports no master, or the lookup failed — see the
      ``parallel_master_lookup_status`` attribute).
    """

    _attr_has_entity_name = True
    _attr_translation_key = "parallel_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:home-group"

    def __init__(
        self, coordinator: EmaldoCoordinator, unit_count: int = 1
    ) -> None:
        """Initialize the parallel-status diagnostic sensor."""
        super().__init__(coordinator)
        self._unit_count = unit_count
        self._attr_unique_id = f"{_uid_base(coordinator)}_parallel_status"

    def _home_unit_count(self) -> int:
        """Return the home-wide unit count across all config entries."""
        hass = getattr(self, "hass", None)
        if hass is None:
            return self._unit_count
        base = getattr(hass, "data", None)
        if base is None:
            base = {}
        base_domain = base.get(DOMAIN) or {}
        if not isinstance(base_domain, dict):
            return self._unit_count
        my_home_id = getattr(self.coordinator, "home_id", None)
        if my_home_id is None:
            return self._unit_count
        total = 0
        for value in base_domain.values():
            if not isinstance(value, dict):
                continue
            if "devices" not in value:
                continue
            devs = value.get("devices") or []
            if not devs:
                continue
            first_dev = devs[0] or {}
            power = first_dev.get("power")
            entry_home = getattr(power, "home_id", None)
            if entry_home == my_home_id and entry_home is not None:
                total += len(devs)
        return max(total, 1)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info linking to the main Emaldo device."""
        c = self.coordinator
        return DeviceInfo(
            identifiers={(DOMAIN, c.device_id or c.home_id)},
            name=c.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=c.device_model,
        )

    @property
    def native_value(self) -> str | None:
        """Return the parallel/master state of this device.

        "master" / "slave" when the backend reported a master unit for the
        home, "single" when this home is not a multi-unit install, and
        "unknown" when several units are configured but the master could not
        be determined.
        """
        c = self.coordinator
        master = c.master_bmt
        if master is not None:
            return "master" if c.is_master_device else "slave"
        # The backend has not told us which unit is the master. Fall back to
        # the unit count so a genuinely single-unit home does not read
        # "unknown" just because it has no master to report.
        if self._home_unit_count() > 1:
            return "unknown"
        return "single"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the master-unit details reported by the backend."""
        c = self.coordinator
        master_bmt = c.master_bmt or {}
        attrs: dict[str, Any] = {"parallel_unit_count": self._home_unit_count()}
        if self._unit_count is not None:
            attrs["parallel_entry_unit_count"] = self._unit_count
        for key, value in (
            ("parallel_reported_unit_count", master_bmt.get("unit_count")),
            ("parallel_master_device_id", master_bmt.get("id")),
            ("parallel_master_device_name", master_bmt.get("name")),
            ("parallel_master_device_model", master_bmt.get("model")),
            ("parallel_bmt_models", master_bmt.get("bmt_models")),
            ("parallel_home_dual_power_open", c.home_dual_power_open),
            ("parallel_is_master_device", c.is_master_device),
            ("parallel_master_lookup_status", c.master_bmt_status),
        ):
            if value is not None:
                attrs[key] = value
        if c.master_bmt_status == "failed" and c.master_bmt_error:
            attrs["parallel_master_lookup_error"] = c.master_bmt_error
        return attrs


# Per-module battery metric definitions: translation_key, unit, device_class,
# state_class, icon, and diagnostic flag. Drives both entity creation and the
# displayed order. Insertion order defines the on-screen sensor order.
_BATTERY_MODULE_METRIC_CONFIG: dict[str, dict[str, Any]] = {
    "model": {
        "translation_key": "battery_module_model",
        "icon": "mdi:information-outline",
        "diagnostic": True,
    },
    "soc": {
        "translation_key": "battery_module_soc",
        "unit": PERCENTAGE,
        # No device_class=BATTERY here: the system-wide battery_soc sensor
        # already carries that class, and HA would otherwise pick the
        # per-module soc (alphabetically first) as the device badge instead
        # of showing the whole Power Store SoC in the device top-right.
        "state_class": SensorStateClass.MEASUREMENT,
        "icon": "mdi:battery",
        "diagnostic": True,
    },
    "current_a": {
        "translation_key": "battery_module_current",
        "unit": UnitOfElectricCurrent.AMPERE,
        "device_class": SensorDeviceClass.CURRENT,
        "state_class": SensorStateClass.MEASUREMENT,
        "diagnostic": True,
    },
    "soh": {
        "translation_key": "battery_module_health",
        "unit": PERCENTAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "icon": "mdi:battery-heart",
        "diagnostic": True,
    },
    "cycle_count": {
        "translation_key": "battery_module_cycles",
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "icon": "mdi:counter",
        "diagnostic": True,
    },
    "current_energy_wh": {
        "translation_key": "battery_module_stored_energy",
        "unit": UnitOfEnergy.WATT_HOUR,
        "device_class": SensorDeviceClass.ENERGY_STORAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "diagnostic": True,
    },
    "full_energy_wh": {
        "translation_key": "battery_module_max_capacity",
        "unit": UnitOfEnergy.WATT_HOUR,
        "device_class": SensorDeviceClass.ENERGY_STORAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "diagnostic": True,
    },
    "bms_temp_c": {
        "translation_key": "battery_module_temperature",
        "unit": UnitOfTemperature.CELSIUS,
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "diagnostic": True,
    },
    "electrode_a_temp_c": {
        "translation_key": "battery_module_cell_a_temp",
        "unit": UnitOfTemperature.CELSIUS,
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "diagnostic": True,
    },
    "electrode_b_temp_c": {
        "translation_key": "battery_module_cell_b_temp",
        "unit": UnitOfTemperature.CELSIUS,
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "diagnostic": True,
    },
    "capacity": {
        "translation_key": "battery_module_nominal_capacity",
        "unit": UnitOfEnergy.WATT_HOUR,
        "device_class": SensorDeviceClass.ENERGY_STORAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "diagnostic": True,
    },
    "voltage_v": {
        "translation_key": "battery_module_voltage",
        "unit": UnitOfElectricPotential.VOLT,
        "device_class": SensorDeviceClass.VOLTAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "diagnostic": True,
    },
    "serial": {
        "translation_key": "battery_module_serial",
        "icon": "mdi:identifier",
        "diagnostic": True,
    },
    "position": {
        "translation_key": "battery_module_position",
        "icon": "mdi:grid",
        "diagnostic": True,
    },
}

# Metrics whose decoded value is a string rather than a number.
_BATTERY_MODULE_STRING_METRICS = {"model", "serial", "position"}


class EmaldoPeakShavingSensor(
    CoordinatorEntity[EmaldoRealtimeCoordinator], SensorEntity
):
    """Diagnostic sensor exposing peak-shaving configuration state (0x5B/0x5C).

    The battery's Fixed Peak Reserve config and schedule, polled alongside
    balancing. Values are attributes; the native state is the enabled flag.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "peak_shaving_status"
    _attr_icon = "mdi:chart-bell-curve-cumulative"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, coordinator: EmaldoRealtimeCoordinator) -> None:
        """Initialise the peak-shaving diagnostic sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{_uid_base(coordinator)}_peak_shaving_status"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info linking to the main Emaldo device."""
        c = self.coordinator
        return DeviceInfo(
            identifiers={(DOMAIN, c.device_id or c.home_id)},
            name=c.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=c.device_model,
        )

    @property
    def native_value(self) -> str | None:
        """Return 'on'/'off' when known, else None (unavailable)."""
        if self.coordinator.data is None:
            return None
        on = self.coordinator.data.get("peak_shaving_on")
        if on is None:
            return None
        return "on" if on else "off"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the full polled 0x5B/0x5C state."""
        data = self.coordinator.data or {}
        attrs: dict[str, Any] = {}
        for key in (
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
            val = data.get(key)
            if val is not None:
                attrs[key] = val
        return attrs


class EmaldoBatteryModuleSensor(
    _RealtimeRestoreSensor, CoordinatorEntity[EmaldoRealtimeCoordinator]
):
    """A sensor for one metric of one physical battery module slot."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EmaldoRealtimeCoordinator,
        slot_index: int,
        metric: str,
    ) -> None:
        """Initialize a per-slot battery sensor."""
        super().__init__(coordinator)
        self._slot_index = slot_index
        self._metric = metric
        self._attr_unique_id = f"{_uid_base(coordinator)}_module_slot_{slot_index}_{metric}"
        self._attr_translation_placeholders = {"module": str(slot_index + 1)}

        cfg = _BATTERY_MODULE_METRIC_CONFIG[metric]
        self._attr_translation_key = cfg["translation_key"]
        if "unit" in cfg:
            self._attr_native_unit_of_measurement = cfg["unit"]
        if "device_class" in cfg:
            self._attr_device_class = cfg["device_class"]
        if "state_class" in cfg:
            self._attr_state_class = cfg["state_class"]
        if "icon" in cfg:
            self._attr_icon = cfg["icon"]
        if cfg.get("diagnostic"):
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        c = self.coordinator
        return DeviceInfo(
            identifiers={(DOMAIN, c.device_id or c.home_id)},
            name=c.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=c.device_model,
        )

    def _module_for_slot(self) -> dict | None:
        """Return the module currently occupying this slot, if any."""
        slots = (self.coordinator.data or {}).get("battery_module_slots") or {}
        return slots.get(self._slot_index)

    @property
    def native_value(self) -> float | str | None:
        """Return the metric value for the module in this slot."""
        module = self._module_for_slot()
        if module is None:
            # During a relay rejection storm the standalone battery-module scan
            # may fail while the realtime power-flow stream is healthy.  The
            # module scan lags behind the first successful refresh, so
            # _cold_start_value() returns None (first refresh already landed).
            # Fall back to the restored reading so the entity reports its
            # last-known value rather than going blank.
            return self._cold_start_value() or self._restored_native_value
        if self._metric == "serial":
            return module.get("serial") or None
        if self._metric == "position":
            cabinet = module.get("cabinet_index")
            cabinet_pos = module.get("cabinet_position")
            if cabinet is None or cabinet_pos is None:
                return None
            return f"Cabinet {int(cabinet) + 1}, Module {int(cabinet_pos) + 1}"
        val = module.get(self._metric)
        if val is None:
            return None
        if self._metric in _BATTERY_MODULE_STRING_METRICS:
            return str(val) or None
        return float(val)

    @property
    def extra_state_attributes(self) -> dict:
        """Return serial number and SoC for diagnostics."""
        module = self._module_for_slot()
        attrs: dict[str, Any] = {"slot_index": self._slot_index}
        if module is not None:
            serial = module.get("serial")
            if serial:
                attrs["serial_number"] = serial
            soc = module.get("soc")
            if soc is not None:
                attrs["battery_soc"] = int(soc)
        return attrs


class EmaldoBatteryTotalEnergySensor(
    _RealtimeRestoreSensor, CoordinatorEntity[EmaldoRealtimeCoordinator]
):
    """Total energy currently stored across all battery modules.

    Sums each module's stored energy (``current_energy_wh``) to mirror the
    CLI ``battery-detail`` "Total Energy" summary line. The combined maximum
    capacity is exposed as an attribute.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "total_energy"
    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY_STORAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-high"

    def __init__(self, coordinator: EmaldoRealtimeCoordinator) -> None:
        """Initialize the total energy sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{_uid_base(coordinator)}_total_energy"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        c = self.coordinator
        return DeviceInfo(
            identifiers={(DOMAIN, c.device_id or c.home_id)},
            name=c.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=c.device_model,
        )

    def _stable_modules(self) -> list[dict]:
        """Return per-slot modules, retaining slots that were briefly silent.

        The per-slot map keeps each slot's last-known module even when it does
        not answer a given ~5-minute battery scan, so summing over it avoids the
        sharp 5-minute dips that summing the latest raw ``battery_modules`` list
        produces when a module is momentarily silent (#41). Falls back to the
        raw list before the first scan has populated the slot map.
        """
        data = self.coordinator.data or {}
        slots = data.get("battery_module_slots") or {}
        if slots:
            return list(slots.values())
        return data.get("battery_modules") or []

    @property
    def native_value(self) -> int | None:
        """Return the summed stored energy (Wh) across all modules."""
        total = 0
        found = False
        for m in self._stable_modules():
            val = m.get("current_energy_wh")
            if val is not None:
                total += val
                found = True
        return total if found else self._cold_start_value()

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the combined maximum capacity and module count."""
        modules = self._stable_modules()
        if not modules:
            return None
        max_capacity = sum(m.get("full_energy_wh") or 0 for m in modules)
        return {
            "maximum_capacity_wh": max_capacity,
            "module_count": len(modules),
        }

