"""Sensors for NISC SmartHub.

These summarize the current billing period, the latest complete day and the
billing state. Long-term energy history is imported as statistics instead (see
statistics.py), because utility data arrives hours after the fact.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import CONF_HOST, EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    ENERGY_COST,
    EXPORT_CREDIT,
    GRID_EXPORT,
    GRID_IMPORT,
    SOLAR_PRODUCTION,
)
from .coordinator import SmartHubConfigEntry, SmartHubCoordinator
from .models import home_consumption

HOME_CONSUMPTION = "home_consumption"


@dataclass(frozen=True, kw_only=True)
class SmartHubSensorDescription(SensorEntityDescription):
    """Describe a SmartHub sensor."""

    value_fn: Callable[[SmartHubCoordinator], StateType | datetime]
    attributes_fn: Callable[[SmartHubCoordinator], Mapping[str, Any]] | None = None
    # The energy role this sensor needs, or None if it is always created.
    requires: str | None = None
    monetary: bool = False


def _with_home(totals: Mapping[str, float]) -> dict[str, float | None]:
    return {
        **totals,
        HOME_CONSUMPTION: home_consumption(
            totals.get(GRID_IMPORT),
            totals.get(GRID_EXPORT),
            totals.get(SOLAR_PRODUCTION),
        ),
    }


def _period(role: str) -> Callable[[SmartHubCoordinator], StateType]:
    return lambda coordinator: _with_home(coordinator.data.period_totals).get(role)


def _period_net_cost(coordinator: SmartHubCoordinator) -> StateType:
    """Energy charges so far this period, less credits for exported energy."""
    totals = coordinator.data.period_totals
    if ENERGY_COST not in totals:
        return None
    return round(totals[ENERGY_COST] - totals.get(EXPORT_CREDIT, 0.0), 2)


def _latest_day(role: str) -> Callable[[SmartHubCoordinator], StateType]:
    return lambda coordinator: _with_home(coordinator.data.latest_day_totals).get(role)


def _period_attributes(coordinator: SmartHubCoordinator) -> Mapping[str, Any]:
    return {"period_start": coordinator.data.period_start}


def _latest_day_attributes(coordinator: SmartHubCoordinator) -> Mapping[str, Any]:
    return {"date": coordinator.data.latest_day}


def _energy(
    key: str, role: str, source: Callable[[str], Callable[..., StateType]], attributes
) -> SmartHubSensorDescription:
    return SmartHubSensorDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
        value_fn=source(role),
        attributes_fn=attributes,
        requires=SOLAR_PRODUCTION if role == HOME_CONSUMPTION else role,
    )


_ENERGY_SENSOR_ROLES = (GRID_IMPORT, GRID_EXPORT, SOLAR_PRODUCTION, HOME_CONSUMPTION)

SENSORS: tuple[SmartHubSensorDescription, ...] = (
    *(
        _energy(f"billing_period_{role}", role, _period, _period_attributes)
        for role in _ENERGY_SENSOR_ROLES
    ),
    SmartHubSensorDescription(
        key="billing_period_energy_cost",
        translation_key="billing_period_energy_cost",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        value_fn=_period_net_cost,
        attributes_fn=_period_attributes,
        requires=ENERGY_COST,
        monetary=True,
    ),
    *(
        _energy(f"latest_day_{role}", role, _latest_day, _latest_day_attributes)
        for role in _ENERGY_SENSOR_ROLES
    ),
    SmartHubSensorDescription(
        key="last_bill",
        translation_key="last_bill",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        value_fn=lambda c: c.data.last_bill.amount if c.data.last_bill else None,
        attributes_fn=lambda c: (
            {
                "billed_at": c.data.last_bill.billed_at,
                "billing_period": c.data.last_bill.period,
            }
            if c.data.last_bill
            else {}
        ),
        monetary=True,
    ),
    SmartHubSensorDescription(
        key="balance_due",
        translation_key="balance_due",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        value_fn=lambda c: c.data.balance.amount if c.data.balance else None,
        attributes_fn=lambda c: {"due": c.data.balance.due} if c.data.balance else {},
        monetary=True,
    ),
    SmartHubSensorDescription(
        key="data_through",
        translation_key="data_through",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.data_through,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmartHubConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create the sensors the service location has data for."""
    coordinator = entry.runtime_data
    available = set(coordinator.data.period_totals)
    async_add_entities(
        SmartHubSensor(coordinator, description)
        for description in SENSORS
        if description.requires is None or description.requires in available
    )


class SmartHubSensor(CoordinatorEntity[SmartHubCoordinator], SensorEntity):
    """One figure from a SmartHub service location."""

    entity_description: SmartHubSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self, coordinator: SmartHubCoordinator, description: SmartHubSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self.entity_description = description
        self._attr_unique_id = f"{entry.unique_id or entry.entry_id}_{description.key}"
        if description.monetary:
            self._attr_native_unit_of_measurement = coordinator.hass.config.currency
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id or entry.entry_id)},
            name=coordinator.utility_name,
            manufacturer="NISC",
            model="SmartHub",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url=f"https://{entry.data[CONF_HOST]}",
        )

    @property
    def native_value(self) -> StateType | datetime:
        """Return the current figure."""
        return self.entity_description.value_fn(self.coordinator)

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return what the figure refers to."""
        if self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self.coordinator)
