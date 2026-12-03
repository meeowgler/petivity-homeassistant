"""Visit events for Petivity."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from homeassistant.util import dt as dt_util

from .coordinator import PetivityConfigEntry, PetivityCoordinator, event_start
from .entity import PetivityMachineEntity

EVENT_VISIT = "visit"
EVENT_SCOOP = "scoop"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PetivityConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one visit event entity per monitor."""
    coordinator = entry.runtime_data
    async_add_entities(
        PetivityVisitEvent(coordinator, machine_id) for machine_id in coordinator.data.machines
    )


class PetivityVisitEvent(PetivityMachineEntity, EventEntity):
    """Fires once for every new cat visit or scooping a monitor uploads."""

    _attr_translation_key = "visit"
    _attr_event_types = [EVENT_VISIT, EVENT_SCOOP]

    def __init__(self, coordinator: PetivityCoordinator, machine_id: str) -> None:
        super().__init__(coordinator, machine_id, "visit")

    def _attributes(self, event: dict[str, Any]) -> dict[str, Any]:
        cls = event.get("normalisedClassification") or {}
        cat_id = (cls.get("cat") or {}).get("id")
        cat = self.coordinator.data.cats.get(cat_id) if cat_id else None
        grams = cls.get("catWeight")
        started = event_start(event)
        elim = (cls.get("elimType") or "").lower() if cls.get("isElimination") else "none"
        return {
            "cat": cat.get("name") if cat else None,
            "visit_type": elim or None,
            "weight_kg": None if grams is None or cls.get("isWeightOutlier") else round(grams / 1000, 3),
            "duration_s": cls.get("visitDuration"),
            "started": started.isoformat() if started else None,
        }

    def _scoop_attributes(self, event: dict[str, Any]) -> dict[str, Any]:
        started = event_start(event)
        return {
            "duration_s": (event.get("normalisedClassification") or {}).get("visitDuration"),
            "started": started.isoformat() if started else None,
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        data = self.coordinator.data
        mine = [
            (kind, event)
            for kind, events in ((EVENT_VISIT, data.new_visits), (EVENT_SCOOP, data.new_scoops))
            for event in events
            if (event.get("machine") or {}).get("id") == self.machine_id
        ]
        # Oldest first across both kinds, so "visit after scoop" arrives in
        # the order it happened.
        mine.sort(key=lambda item: event_start(item[1]) or dt_util.utc_from_timestamp(0))
        # Write state after each event so every one in a poll is recorded,
        # not just the last.
        for kind, event in mine:
            attributes = self._attributes(event) if kind == EVENT_VISIT else self._scoop_attributes(event)
            self._trigger_event(kind, attributes)
            self.async_write_ha_state()
        super()._handle_coordinator_update()
