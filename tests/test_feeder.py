"""The Smart Feeder report in the diagnostics download."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.petivity.api import GRAPHQL_URL
from custom_components.petivity.diagnostics import (
    async_get_config_entry_diagnostics,
    scrub,
)

from .conftest import CAT_TOM, household
from .test_api import _client

FEEDER_ID = "RmVlZGVyOmFiY2Q="  # "Feeder:abcd"


def _home(**fields: object) -> dict:
    return {"data": {"authenticate": {"myHousehold": fields}}}


def _serve(mock: AiohttpClientMocker, feeders: list, meals: dict) -> list[str]:
    asked: list[str] = []

    async def answer(method, url, data):
        query = data["query"]
        asked.append(query)
        # Every declared variable is sent, and no others.
        declared = query[: query.index(")")].count("$")
        assert declared == len(data["variables"])
        if "consumptionEvents" in query:
            body = meals
        elif "aggregatedConsumption" in query:
            body = _home(cats=[{"id": CAT_TOM, "feederLabelCount": 3}])
        else:
            body = _home(feeders=feeders)
        return AiohttpClientMockResponse(method, url, json=body)

    mock.post(GRAPHQL_URL, side_effect=answer)
    return asked


async def test_no_feeder_asks_once(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    asked = _serve(aioclient_mock, [], _home())
    client, _ = _client(hass)
    assert await client.async_get_feeder_report() == {"feeders": []}
    assert len(asked) == 1


async def test_report_keeps_going_after_a_refused_query(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    refused = {
        "data": {"authenticate": None},
        "errors": [{"message": f'Cannot query field "candidateTrainingRequest" for {FEEDER_ID}'}],
    }
    _serve(aioclient_mock, [{"id": FEEDER_ID, "kibbleStatus": "OK"}], refused)
    client, _ = _client(hass)
    report = await client.async_get_feeder_report()
    assert report["feeders"]["feeders"][0]["kibbleStatus"] == "OK"
    assert report["cats"]["cats"][0]["feederLabelCount"] == 3
    assert "candidateTrainingRequest" in report["errors"]["meals"][0]


async def test_partial_answer_keeps_data_and_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    partial = {**_home(consumptionEvents=None), "errors": [{"message": "boom"}]}
    _serve(aioclient_mock, [{"id": FEEDER_ID}], partial)
    client, _ = _client(hass)
    report = await client.async_get_feeder_report()
    assert report["meals"] == {"consumptionEvents": None}
    assert report["errors"] == {"meals": ["boom"]}


async def test_feeder_without_a_monitor_is_anonymous(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    """A household with a feeder and no litter box monitor loads and is masked."""
    home = household()
    home["machines"] = []
    mock_client.async_get_household.return_value = home
    mock_client.async_get_feeding.return_value = {
        "feeders": [{
            "id": FEEDER_ID, "name": "Snack Bar", "kibbleStatus": "LOW_KIBBLE",
            "todaysSchedule": [{"dispense": {
                "id": "RGlzcDox", "status": "SUCCESS", "dispensedAt": "2026-12-01T08:00:00"
            }}],
        }],
        "consumptionEvents": {"edges": [{"node": {
            "id": "TWVhbDox", "startTime": "2026-12-01T08:05:00+00:00",
            "normalisedClassifications": {
                "individualConsumptions": [{"isCat": True, "catId": CAT_TOM}],
                "totalConsumptionAmount": 5,
            },
        }}]},
        "cats": [],
    }
    mock_client.async_get_feeder_report.return_value = {
        "feeders": {"feeders": [{
            "id": FEEDER_ID, "name": "Snack Bar", "sn": "FD123", "associatedCat": {"id": CAT_TOM},
            "kibbleStatus": "LOW_KIBBLE", "firstConnectedAt": "2026-12-01T08:00:00.000Z",
            "connectivityStatus": {
                "disconnectReason": "Snack Bar FD123 at aa:bb:cc:dd:ee:ff lost Wi-Fi near Tom"
            },
            "todaysSchedule": [{"time": "08:00", "dispense": {"id": 987654, "error": None}}],
        }]},
        "meals": {"consumptionEvents": {"edges": [{"node": {"individualConsumptions": [
            {"id": "Q29uczox", "catId": CAT_TOM}, {"id": "Q29uczoy", "catId": None}
        ]}}]}},
    }
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    text = json.dumps(diag)
    for secret in (
        FEEDER_ID, "FD123", CAT_TOM, "Q29uczox", "Tom", "Snack", "aa:bb", "987654",
        "RGlzcDox", "TWVhbDox",
    ):
        assert secret not in text, secret
    [feeder] = diag["feeder"]["feeders"]["feeders"]
    assert feeder["id"] == "feeder_1"
    assert feeder["associatedCat"]["id"] == "cat_1"
    # What helps to build entities stays readable.
    assert feeder["kibbleStatus"] == "LOW_KIBBLE"
    assert feeder["firstConnectedAt"] == "2026-12-01T08:00:00.000Z"
    assert feeder["todaysSchedule"][0]["time"] == "08:00"
    assert feeder["connectivityStatus"]["disconnectReason"] == "... ... at ... lost Wi-Fi near ..."
    assert diag["data"]["machines"] == {}
    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("DISCONNECTED", "DISCONNECTED"),
        ("9.1.0", "9.1.0"),
        ("08:00:00", "08:00:00"),
        ('Cannot query field "candidateTrainingRequest".', 'Cannot query field "candidateTrainingRequest".'),
        (f"No node {FEEDER_ID}", "No node ..."),
        ("No node RmVlZGVyOmFiY2Rl", "No node ..."),  # letters and digits, no padding
        ("No node TWFjaGluZTphYWFh", "No node ..."),  # letters only
        ("mac aa:bb:cc:dd:ee:ff", "mac ..."),
        ("mac aa-bb-cc-dd-ee-ff", "mac ..."),
        ("mac aabbccddeeff", "mac ..."),
        ("user someone@example.com failed", "user ... failed"),
        ("feeder 123456 or FD12345678", "feeder ... or ..."),
        ("Zoe's bowl", "...'s bowl"),
        ("jwt abc.def.ghi1", "jwt ..."),
        ("client 203.0.113.7 lost", "client ... lost"),
        ("203.0.113.7", "..."),
    ],
)
def test_scrub(text: str, expected: str) -> None:
    assert scrub(text, {"Zoe"}) == expected
