"""Smart Feeder entities. The answers follow the shape a real feeder returned (#10)."""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import MagicMock

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.petivity.api import GRAPHQL_URL, PetivityConnectionError
from custom_components.petivity.const import DOMAIN, SCAN_INTERVAL
from custom_components.petivity.coordinator import next_dispense, unidentified_on
from homeassistant.util import dt as dt_util

from .conftest import CAT_TOM, CAT_ZOE, HOUSEHOLD, MACHINE_A
from .test_api import _client

FEEDER = "RmVlZGVyOmFiY2Q="
# 4:30 PM in New York (UTC-5) on a Wednesday.
NOW = "2026-12-02T21:30:00+00:00"
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _meal(event_id: str, start: str, grams: float, *cats: str | None) -> dict[str, Any]:
    return {
        "node": {
            "id": event_id,
            "startTime": start,
            "normalisedClassifications": {
                "individualConsumptions": [{"isCat": True, "catId": cat} for cat in cats],
                "totalConsumptionAmount": grams,
            },
        }
    }


def _slot(at: str | None, weight: float = 5.5, status: str = "SUCCESS") -> dict[str, Any]:
    if at is None:
        return {"dispense": None}
    return {"dispense": {"id": at, "weight": weight, "dispensedAt": at, "status": status}}


FEEDING: dict[str, Any] = {
    "feeders": [
        {
            "id": FEEDER,
            "name": "Snack Bar",
            "powerMode": "AC",
            "batteryLevel": 100,
            "batteryNotification": False,
            "wifiRssi": -44,
            "kibbleStatus": "LOW",
            "jamState": False,
            "tipState": True,
            "mcuFirmwareVersion": "3.1.6",
            "connectivityStatus": {"connected": True},
            "schedule": {
                "enabled": True,
                "entries": [
                    {"dayOfWeek": day, "dispenseTime": time, "enabled": True}
                    for day in DAYS
                    for time in ("07:00:00", "16:00:00")
                ],
            },
            "todaysSchedule": [
                _slot("2026-12-02T12:00:05", 5.1),
                _slot("2026-12-02T21:00:04", 5.3),
            ],
        }
    ],
    "consumptionEvents": {
        "edges": [
            _meal("m4", "2026-12-02T21:10:00.100000+00:00", 9.0, None),
            _meal("m3", "2026-12-02T21:05:00.277000+00:00", 14.0, CAT_TOM, CAT_ZOE),
            _meal("m2", "2026-12-02T15:00:00+00:00", 8.25, CAT_TOM),
        ]
    },
    "cats": [
        {
            "id": CAT_TOM,
            "aggregatedConsumption": {
                "edges": [
                    {"node": {"date": "2026-12-01", "consumptionAmountGrams": 40.5}},
                    {"node": {"date": "2026-12-02", "consumptionAmountGrams": 34.25}},
                ]
            },
        },
        {"id": CAT_ZOE, "aggregatedConsumption": {"edges": []}},
    ],
}


@pytest.fixture(autouse=True)
async def _new_york(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("America/New_York")


@pytest.fixture
def feeding(mock_client: MagicMock) -> dict[str, Any]:
    answer = copy.deepcopy(FEEDING)
    mock_client.async_get_feeding.return_value = answer
    return answer


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory, times: int = 1) -> None:
    for _ in range(times):
        freezer.tick(SCAN_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


def _id(hass: HomeAssistant, domain: str, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, unique_id)


def _state(hass: HomeAssistant, domain: str, unique_id: str) -> State:
    entity_id = _id(hass, domain, unique_id)
    assert entity_id, unique_id
    return hass.states.get(entity_id)


async def test_feeder_entities(
    hass: HomeAssistant, feeding: dict, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    expected = {
        "kibble": "LOW",
        "battery": "100",
        "power_mode": "AC",
        "wifi_rssi": "-44",
        "last_dispense": "2026-12-02T21:00:04+00:00",
        "last_dispense_weight": "5.3",
        # Tomorrow at 7:00 local time.
        "next_dispense": "2026-12-03T12:00:00+00:00",
    }
    assert {k: _state(hass, "sensor", f"{FEEDER}_{k}").state for k in expected} == expected
    weight = _state(hass, "sensor", f"{FEEDER}_last_dispense_weight")
    assert "unit_of_measurement" not in weight.attributes
    flags = {"connected": "on", "jam": "off", "tipped": "on", "battery_warning": "off"}
    assert {k: _state(hass, "binary_sensor", f"{FEEDER}_{k}").state for k in flags} == flags
    [device] = [
        device
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
        if (DOMAIN, FEEDER) in device.identifiers
    ]
    assert (device.name, device.model, device.sw_version) == ("Snack Bar", "Smart Feeder", "3.1.6")


async def test_cat_meals(
    hass: HomeAssistant, feeding: dict, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    # A shared meal counts as each cat's last one, without an amount.
    for cat in (CAT_TOM, CAT_ZOE):
        assert _state(hass, "sensor", f"{cat}_last_meal").state == "2026-12-02T21:05:00+00:00"
        assert _state(hass, "sensor", f"{cat}_last_meal_amount").state == STATE_UNKNOWN
    eaten = _state(hass, "sensor", f"{CAT_TOM}_eaten_today")
    assert eaten.state == "34.25"
    assert eaten.attributes["last_reset"] == "2026-12-02T00:00:00-05:00"
    assert _state(hass, "sensor", f"{CAT_ZOE}_eaten_today").state == STATE_UNKNOWN


async def test_meal_eaten_alone_has_an_amount(
    hass: HomeAssistant, feeding: dict, config_entry: MockConfigEntry
) -> None:
    del feeding["consumptionEvents"]["edges"][1]
    await _setup(hass, config_entry)
    assert _state(hass, "sensor", f"{CAT_TOM}_last_meal_amount").state == "8.25"
    assert _state(hass, "sensor", f"{CAT_ZOE}_last_meal").state == STATE_UNKNOWN


async def test_asks_for_the_local_day(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, feeding: dict,
    mock_client: MagicMock, config_entry: MockConfigEntry,
) -> None:
    """At 8 PM in New York it is already tomorrow in UTC."""
    freezer.move_to("2026-12-03T01:00:00+00:00")
    await _setup(hass, config_entry)
    assert mock_client.async_get_feeding.await_args.args[1].isoformat() == "2026-12-02"
    assert _state(hass, "sensor", f"{CAT_TOM}_eaten_today").state == "34.25"


async def test_no_feeder_asks_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory,
    mock_client: MagicMock, config_entry: MockConfigEntry,
) -> None:
    await _setup(hass, config_entry)
    await _poll(hass, freezer, 3)
    assert mock_client.async_get_household.await_count == 4
    assert mock_client.async_get_feeding.await_count == 1
    assert _id(hass, "sensor", f"{CAT_TOM}_eaten_today") is None


async def test_batteries_missing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, feeding: dict,
    config_entry: MockConfigEntry,
) -> None:
    feeder = feeding["feeders"][0]
    feeder["batteryLevel"] = 0
    await _setup(hass, config_entry)
    assert _state(hass, "sensor", f"{FEEDER}_battery").state == STATE_UNKNOWN
    feeder["powerMode"] = "BATTERY"
    await _poll(hass, freezer)
    assert _state(hass, "sensor", f"{FEEDER}_battery").state == "0"


async def test_failure_leaves_the_monitors_alone(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, feeding: dict,
    mock_client: MagicMock, config_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture,
) -> None:
    await _setup(hass, config_entry)
    mock_client.async_get_feeding.side_effect = PetivityConnectionError("boom")
    await _poll(hass, freezer, 2)
    assert _state(hass, "sensor", f"{FEEDER}_kibble").state == STATE_UNAVAILABLE
    assert _state(hass, "sensor", f"{CAT_TOM}_eaten_today").state == STATE_UNAVAILABLE
    assert _state(hass, "sensor", f"{MACHINE_A}_visits_today").state == "0"
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "Smart Feeder" in r.message]
    assert len(warnings) == 1
    mock_client.async_get_feeding.side_effect = None
    await _poll(hass, freezer)
    assert _state(hass, "sensor", f"{FEEDER}_kibble").state == "LOW"


async def test_repeated_failures_slow_down(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, feeding: dict,
    mock_client: MagicMock, config_entry: MockConfigEntry,
) -> None:
    mock_client.async_get_feeding.side_effect = PetivityConnectionError("boom")
    await _setup(hass, config_entry)
    await _poll(hass, freezer, 7)
    assert mock_client.async_get_household.await_count == 8
    assert mock_client.async_get_feeding.await_count == 3
    # The feeder answers for the first time: its entities are added then, once.
    mock_client.async_get_feeding.side_effect = None
    await _poll(hass, freezer, 3)
    assert _state(hass, "sensor", f"{FEEDER}_kibble").state == "LOW"
    assert _state(hass, "binary_sensor", f"{FEEDER}_jam").state == "off"
    assert _state(hass, "sensor", f"{CAT_TOM}_eaten_today").state == "34.25"


async def test_last_dispense_survives_midnight(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, feeding: dict,
    config_entry: MockConfigEntry,
) -> None:
    # A failed dispense and an open slot are not the last dispense.
    feeding["feeders"][0]["todaysSchedule"] += [
        _slot("2026-12-02T21:20:00", 0, "FAILED"), _slot(None)
    ]
    await _setup(hass, config_entry)
    assert _state(hass, "sensor", f"{FEEDER}_last_dispense_weight").state == "5.3"
    feeding["feeders"][0]["todaysSchedule"] = [_slot(None)]
    await _poll(hass, freezer)
    assert _state(hass, "sensor", f"{FEEDER}_last_dispense").state == "2026-12-02T21:00:04+00:00"
    assert _state(hass, "sensor", f"{FEEDER}_last_dispense_weight").state == "5.3"


async def test_last_dispense_survives_a_restart(
    hass: HomeAssistant, feeding: dict, config_entry: MockConfigEntry
) -> None:
    feeding["feeders"][0]["todaysSchedule"] = []
    config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    ids = {
        key: registry.async_get_or_create(
            "sensor", DOMAIN, f"{FEEDER}_{key}", config_entry=config_entry
        ).entity_id
        for key in ("last_dispense", "last_dispense_weight")
    }
    at = dt_util.parse_datetime("2026-12-01T21:00:04+00:00")
    mock_restore_cache_with_extra_data(
        hass,
        [
            (State(ids["last_dispense"], at.isoformat()), {
                "native_value": {"__type": "<class 'datetime.datetime'>", "isoformat": at.isoformat()},
                "native_unit_of_measurement": None,
            }),
            (State(ids["last_dispense_weight"], "4.9"), {
                "native_value": 4.9, "native_unit_of_measurement": "g",
            }),
        ],
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(ids["last_dispense"]).state == at.isoformat()
    assert hass.states.get(ids["last_dispense_weight"]).state == "4.9"


@pytest.mark.parametrize(
    ("schedule", "expected"),
    [
        # Later today, then only next week, then nothing that is switched on.
        ([("Wednesday", "18:00:00", True)], "2026-12-02T23:00:00+00:00"),
        ([("Wednesday", "16:00:00", True)], "2026-12-09T21:00:00+00:00"),
        ([("Thursday", "07:00:00", False), ("Friday", "07:00:00", True)], "2026-12-04T12:00:00+00:00"),
        ([("Thursday", "07:00:00", False)], None),
        ([("Thursday", None, True)], None),
        ([], None),
    ],
)
async def test_next_dispense(hass: HomeAssistant, schedule: list, expected: str | None) -> None:
    entries = [{"dayOfWeek": d, "dispenseTime": t, "enabled": on} for d, t, on in schedule]
    now = dt_util.utcnow()
    found = next_dispense({"schedule": {"enabled": True, "entries": entries}}, now)
    assert (dt_util.as_utc(found).isoformat() if found else None) == expected
    assert next_dispense({"schedule": {"enabled": False, "entries": entries}}, now) is None
    assert next_dispense({"schedule": None}, now) is None


async def test_client_feeding(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    client, _ = _client(hass)
    now = dt_util.utcnow()

    def answer(home: dict | None, **extra: Any) -> None:
        aioclient_mock.clear_requests()
        aioclient_mock.post(
            GRAPHQL_URL, json={"data": {"authenticate": {"myHousehold": home}}, **extra}
        )

    answer({"feeders": []})
    assert await client.async_get_feeding(now, now.date()) == {"feeders": []}
    sent = aioclient_mock.mock_calls[-1][2]["variables"]
    assert (sent["now"], sent["today"]) == ("2026-12-02T21:30:00.000Z", "2026-12-02")
    # Meals that fail on their own leave the feeder usable.
    answer({"feeders": [{"id": FEEDER}], "consumptionEvents": None}, errors=[{"message": "x"}])
    assert (await client.async_get_feeding(now, now.date()))["feeders"]
    answer({"feeders": None}, errors=[{"message": "no feeders today"}])
    with pytest.raises(PetivityConnectionError, match="no feeders today"):
        await client.async_get_feeding(now, now.date())


UNIDENTIFIED = f"{HOUSEHOLD['id']}_unidentified_today"


async def test_unidentified_food(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, feeding: dict, config_entry: MockConfigEntry
) -> None:
    """Only meals without a known cat count, and labeling one takes it out again."""
    edges = feeding["consumptionEvents"]["edges"]
    edges += [
        # 11:30 PM the day before in New York, but the same day in UTC.
        _meal("m1", "2026-12-02T04:30:00+00:00", 7.0, None),
        # One of the two cats is known: no telling how much the other ate.
        _meal("m0", "2026-12-02T14:00:00+00:00", 6.0, CAT_TOM, None),
    ]
    await _setup(hass, config_entry)
    state = _state(hass, "sensor", UNIDENTIFIED)
    assert state.state == "9.0"
    assert state.attributes["last_reset"] == "2026-12-02T00:00:00-05:00"

    edges[0] = _meal("m4", "2026-12-02T21:10:00.100000+00:00", 9.0, CAT_ZOE)
    await _poll(hass, freezer)
    assert _state(hass, "sensor", UNIDENTIFIED).state == "0.0"


async def test_unidentified_food_unknown_without_meals_answer(
    hass: HomeAssistant, feeding: dict, config_entry: MockConfigEntry
) -> None:
    feeding["consumptionEvents"] = None
    await _setup(hass, config_entry)
    assert _state(hass, "sensor", UNIDENTIFIED).state == STATE_UNKNOWN


async def test_unidentified_food_once_for_two_feeders(
    hass: HomeAssistant, feeding: dict, config_entry: MockConfigEntry
) -> None:
    feeding["feeders"].append({**feeding["feeders"][0], "id": "RmVlZGVyOmVmZ2g="})
    await _setup(hass, config_entry)
    assert _state(hass, "sensor", UNIDENTIFIED).state == "9.0"
    entries = er.async_entries_for_config_entry(er.async_get(hass), config_entry.entry_id)
    assert sum(e.unique_id.endswith("_unidentified_today") for e in entries) == 1


def test_unidentified_skips_what_was_not_a_cat_or_not_measured() -> None:
    day = dt_util.parse_date("2026-12-02")
    dog = _meal("d", NOW, 5.0, None)["node"]
    dog["normalisedClassifications"]["individualConsumptions"][0]["isCat"] = False
    pending = {"id": "p", "startTime": NOW, "normalisedClassifications": None}
    nobody = _meal("n", NOW, 2.5)["node"]
    assert unidentified_on([dog, pending], day) == 0
    assert unidentified_on([nobody], day) == 2.5
