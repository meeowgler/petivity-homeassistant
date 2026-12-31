"""Sensors for Petivity."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfMass,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from .coordinator import (
    DailyCounts,
    PetivityConfigEntry,
    PetivityCoordinator,
    next_dispense,
    parse_time,
    scrolled_out,
)
from .entity import (
    PetivityCatEntity,
    PetivityCatMealEntity,
    PetivityFeederEntity,
    PetivityMachineEntity,
    add_with_feeder,
)

ELIMINATION_TYPES = ["urination", "defecation", "combo", "none"]


_time = parse_time


def _weight_kg(event: dict[str, Any] | None) -> float | None:
    """Return the cat's weight in kilograms (the API reports grams)."""
    cls = _cls(event)
    grams = cls.get("catWeight")
    if grams is None or cls.get("isWeightOutlier"):
        return None
    return round(grams / 1000, 3)


def _cls(event: dict[str, Any] | None) -> dict[str, Any]:
    return (event or {}).get("normalisedClassification") or {}


def _elim(event: dict[str, Any] | None) -> str | None:
    if event is None:
        return None
    cls = _cls(event)
    if not cls.get("isElimination"):
        return "none"
    elim = (cls.get("elimType") or "").lower()
    return elim if elim in ELIMINATION_TYPES else None


def _feeder_battery(feeder: dict[str, Any]) -> int | None:
    """Return the battery level. On wall power, 0 means no batteries are fitted."""
    level = feeder.get("batteryLevel")
    return None if level == 0 and feeder.get("powerMode") == "AC" else level


def _meal_grams(meal: dict[str, Any] | None) -> float | None:
    """Return how much was eaten, if one cat ate alone. A shared meal has only a total."""
    cls = (meal or {}).get("normalisedClassifications") or {}
    if len(cls.get("individualConsumptions") or []) != 1:
        return None
    return cls.get("totalConsumptionAmount")


@dataclass(frozen=True, kw_only=True)
class MachineSensorDescription(SensorEntityDescription):
    """Describes a monitor or feeder sensor."""

    value_fn: Callable[[dict[str, Any]], Any]


@dataclass(frozen=True, kw_only=True)
class CountSensorDescription(SensorEntityDescription):
    """Describes a daily visit counter."""

    value_fn: Callable[[DailyCounts], int]


@dataclass(frozen=True, kw_only=True)
class LatestSensorDescription(SensorEntityDescription):
    """Describes a sensor read from a cat's or monitor's latest visit."""

    value_fn: Callable[[dict[str, Any] | None], Any]


MACHINE_SENSORS: tuple[MachineSensorDescription, ...] = (
    MachineSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda m: m.get("batteryPercentage"),
    ),
    MachineSensorDescription(
        key="last_upload",
        translation_key="last_upload",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda m: _time(m.get("mostRecentUploadAt")),
    ),
    MachineSensorDescription(
        key="power_mode",
        translation_key="power_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda m: m.get("powerMode"),
    ),
    MachineSensorDescription(
        key="wifi_rssi",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda m: m.get("wifiRssi"),
    ),
    MachineSensorDescription(
        key="st_firmware",
        translation_key="st_firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda m: m.get("stFirmwareRevision"),
    ),
    MachineSensorDescription(
        key="esp_firmware",
        translation_key="esp_firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda m: m.get("espFirmwareRevision"),
    ),
)

COUNT_SENSORS: tuple[CountSensorDescription, ...] = (
    CountSensorDescription(
        key="visits_today",
        translation_key="visits_today",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda c: c.visits,
    ),
    CountSensorDescription(
        key="urinations_today",
        translation_key="urinations_today",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda c: c.urinations,
    ),
    CountSensorDescription(
        key="defecations_today",
        translation_key="defecations_today",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda c: c.defecations,
    ),
)

LATEST_SENSORS: tuple[LatestSensorDescription, ...] = (
    LatestSensorDescription(
        key="last_visit",
        translation_key="last_visit",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda e: _time((e or {}).get("startTime")),
    ),
    LatestSensorDescription(
        key="last_visit_type",
        translation_key="last_visit_type",
        device_class=SensorDeviceClass.ENUM,
        options=ELIMINATION_TYPES,
        value_fn=_elim,
    ),
    LatestSensorDescription(
        key="last_visit_duration",
        translation_key="last_visit_duration",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=lambda e: _cls(e).get("visitDuration"),
    ),
)

MACHINE_LAST_SCOOPED = LatestSensorDescription(
    key="last_scooped",
    translation_key="last_scooped",
    device_class=SensorDeviceClass.TIMESTAMP,
    value_fn=lambda e: _time((e or {}).get("startTime")),
)

CAT_WEIGHT = LatestSensorDescription(
    key="weight",
    device_class=SensorDeviceClass.WEIGHT,
    native_unit_of_measurement=UnitOfMass.KILOGRAMS,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=2,
    value_fn=_weight_kg,
)

FEEDER_SENSORS: tuple[MachineSensorDescription, ...] = (
    MachineSensorDescription(
        key="kibble",
        translation_key="kibble",
        value_fn=lambda f: f.get("kibbleStatus"),
    ),
    MachineSensorDescription(
        key="next_dispense",
        translation_key="next_dispense",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda f: next_dispense(f, dt_util.utcnow()),
    ),
    MachineSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_feeder_battery,
    ),
    MachineSensorDescription(
        key="power_mode",
        translation_key="power_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda f: f.get("powerMode"),
    ),
    MachineSensorDescription(
        key="wifi_rssi",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda f: f.get("wifiRssi"),
    ),
)

DISPENSE_SENSORS: tuple[LatestSensorDescription, ...] = (
    LatestSensorDescription(
        key="last_dispense",
        translation_key="last_dispense",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda d: _time((d or {}).get("dispensedAt")),
    ),
    LatestSensorDescription(
        key="last_dispense_weight",
        translation_key="last_dispense_weight",
        device_class=SensorDeviceClass.WEIGHT,
        native_unit_of_measurement=UnitOfMass.GRAMS,
        suggested_display_precision=1,
        value_fn=lambda d: (d or {}).get("weight"),
    ),
)

MEAL_SENSORS: tuple[LatestSensorDescription, ...] = (
    LatestSensorDescription(
        key="last_meal",
        translation_key="last_meal",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda m: _time((m or {}).get("startTime")),
    ),
    LatestSensorDescription(
        key="last_meal_amount",
        translation_key="last_meal_amount",
        device_class=SensorDeviceClass.WEIGHT,
        native_unit_of_measurement=UnitOfMass.GRAMS,
        suggested_display_precision=1,
        value_fn=_meal_grams,
    ),
)

EATEN_TODAY = SensorEntityDescription(
    key="eaten_today",
    translation_key="eaten_today",
    device_class=SensorDeviceClass.WEIGHT,
    native_unit_of_measurement=UnitOfMass.GRAMS,
    # Not total_increasing: labeling a meal in the app can move it to another cat.
    state_class=SensorStateClass.TOTAL,
    suggested_display_precision=1,
)

UNIDENTIFIED_TODAY = SensorEntityDescription(
    key="unidentified_today",
    translation_key="unidentified_today",
    device_class=SensorDeviceClass.WEIGHT,
    native_unit_of_measurement=UnitOfMass.GRAMS,
    # Goes down again when a meal is labeled in the app.
    state_class=SensorStateClass.TOTAL,
    suggested_display_precision=1,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PetivityConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Petivity sensors."""
    coordinator = entry.runtime_data
    data = coordinator.data
    entities: list[SensorEntity] = []
    for machine_id in data.machines:
        entities += [MachineSensor(coordinator, machine_id, d) for d in MACHINE_SENSORS]
        entities += [MachineCountSensor(coordinator, machine_id, d) for d in COUNT_SENSORS]
        entities.append(MachineLatestSensor(coordinator, machine_id, LATEST_SENSORS[0]))
        entities.append(MachineScoopSensor(coordinator, machine_id, MACHINE_LAST_SCOOPED))
    for cat_id in data.cats:
        entities += [CatCountSensor(coordinator, cat_id, d) for d in COUNT_SENSORS]
        entities += [CatLatestSensor(coordinator, cat_id, d) for d in (*LATEST_SENSORS, CAT_WEIGHT)]
    async_add_entities(entities)
    add_with_feeder(
        entry,
        async_add_entities,
        lambda feeder_id: [
            *(FeederSensor(coordinator, feeder_id, d) for d in FEEDER_SENSORS),
            *(FeederDispenseSensor(coordinator, feeder_id, d) for d in DISPENSE_SENSORS),
        ],
        lambda cat_id: [
            *(CatMealSensor(coordinator, cat_id, d) for d in MEAL_SENSORS),
            CatEatenSensor(coordinator, cat_id),
        ],
        lambda feeder_id: [UnidentifiedFoodSensor(coordinator, feeder_id)],
    )


class MachineSensor(PetivityMachineEntity, SensorEntity):
    """A monitor property."""

    entity_description: MachineSensorDescription

    def __init__(
        self, coordinator: PetivityCoordinator, machine_id: str, description: MachineSensorDescription
    ) -> None:
        super().__init__(coordinator, machine_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.machine)


class MachineCountSensor(PetivityMachineEntity, SensorEntity):
    """Visits to one monitor since local midnight, all cats."""

    entity_description: CountSensorDescription

    def __init__(
        self, coordinator: PetivityCoordinator, machine_id: str, description: CountSensorDescription
    ) -> None:
        super().__init__(coordinator, machine_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> int:
        counts = self.coordinator.data.machine_today.get(self.machine_id, DailyCounts())
        return self.entity_description.value_fn(counts)


class MachineLatestSensor(PetivityMachineEntity, SensorEntity):
    """The latest cat visit to one monitor."""

    entity_description: LatestSensorDescription

    def __init__(
        self, coordinator: PetivityCoordinator, machine_id: str, description: LatestSensorDescription
    ) -> None:
        super().__init__(coordinator, machine_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(
            self.coordinator.data.machine_latest.get(self.machine_id)
        )


class MachineScoopSensor(MachineLatestSensor, RestoreSensor):
    """When one monitor last saw its litter box scooped, kept across restarts."""

    _restored: datetime | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, datetime):
            self._restored = last.native_value

    @property
    def native_value(self) -> Any:
        data = self.coordinator.data
        value = self.entity_description.value_fn(data.machine_last_scoop.get(self.machine_id))
        if value is None and scrolled_out(
            self._restored, data.machine_window_start.get(self.machine_id)
        ):
            return self._restored
        return value


class CatCountSensor(PetivityCatEntity, SensorEntity):
    """One cat's visits since local midnight."""

    entity_description: CountSensorDescription

    def __init__(
        self, coordinator: PetivityCoordinator, cat_id: str, description: CountSensorDescription
    ) -> None:
        super().__init__(coordinator, cat_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> int:
        counts = self.coordinator.data.cat_today.get(self.cat_id, DailyCounts())
        return self.entity_description.value_fn(counts)


class CatLatestSensor(PetivityCatEntity, SensorEntity):
    """A value from one cat's latest visit."""

    entity_description: LatestSensorDescription

    def __init__(
        self, coordinator: PetivityCoordinator, cat_id: str, description: LatestSensorDescription
    ) -> None:
        super().__init__(coordinator, cat_id, description.key)
        self.entity_description = description
        if description is CAT_WEIGHT:
            # Home Assistant does not convert kilograms for US customary
            # systems on its own, so suggest pounds there.
            self._attr_suggested_unit_of_measurement = (
                UnitOfMass.POUNDS
                if coordinator.hass.config.units is US_CUSTOMARY_SYSTEM
                else UnitOfMass.KILOGRAMS
            )

    @property
    def native_value(self) -> Any:
        data = self.coordinator.data
        # Weight comes from the latest visit that has one, so a visit the
        # scale could not weigh does not blank the sensor.
        source = data.cat_weighed if self.entity_description is CAT_WEIGHT else data.cat_latest
        return self.entity_description.value_fn(source.get(self.cat_id))


class FeederSensor(PetivityFeederEntity, SensorEntity):
    """A feeder property."""

    entity_description: MachineSensorDescription

    def __init__(
        self, coordinator: PetivityCoordinator, feeder_id: str, description: MachineSensorDescription
    ) -> None:
        super().__init__(coordinator, feeder_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.feeder)


class FeederDispenseSensor(PetivityFeederEntity, RestoreSensor):
    """A value from the last scheduled dispense, kept overnight and across restarts."""

    entity_description: LatestSensorDescription
    _restored: Any = None

    def __init__(
        self, coordinator: PetivityCoordinator, feeder_id: str, description: LatestSensorDescription
    ) -> None:
        super().__init__(coordinator, feeder_id, description.key)
        self.entity_description = description

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._restored = last.native_value

    @property
    def native_value(self) -> Any:
        dispense = self.coordinator.data.feeder_last_dispense.get(self.feeder_id)
        return self._restored if dispense is None else self.entity_description.value_fn(dispense)


class CatMealSensor(PetivityCatMealEntity, SensorEntity):
    """A value from one cat's latest meal."""

    entity_description: LatestSensorDescription

    def __init__(
        self, coordinator: PetivityCoordinator, cat_id: str, description: LatestSensorDescription
    ) -> None:
        super().__init__(coordinator, cat_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(
            self.coordinator.data.cat_last_meal.get(self.cat_id)
        )


class CatEatenSensor(PetivityCatMealEntity, SensorEntity):
    """What one cat ate since local midnight."""

    entity_description = EATEN_TODAY

    def __init__(self, coordinator: PetivityCoordinator, cat_id: str) -> None:
        super().__init__(coordinator, cat_id, EATEN_TODAY.key)

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data.cat_eaten_today.get(self.cat_id)

    @property
    def last_reset(self) -> datetime:
        return dt_util.start_of_local_day()


class UnidentifiedFoodSensor(PetivityFeederEntity, SensorEntity):
    """What was eaten since local midnight without Petivity knowing by which cat.

    Meals do not say which feeder they came from, so there is one sensor for
    the household. It sits on the first feeder.
    """

    entity_description = UNIDENTIFIED_TODAY

    def __init__(self, coordinator: PetivityCoordinator, feeder_id: str) -> None:
        super().__init__(coordinator, feeder_id, UNIDENTIFIED_TODAY.key)
        self._attr_unique_id = f"{coordinator.data.household_id}_{UNIDENTIFIED_TODAY.key}"

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data.unidentified_today

    @property
    def last_reset(self) -> datetime:
        return dt_util.start_of_local_day()
