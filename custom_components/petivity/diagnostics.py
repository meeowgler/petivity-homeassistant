"""Diagnostics for Petivity.

Diagnostics end up attached to public bug reports, so nothing in them should
identify the account: names, serial numbers and tokens are redacted, and
every Petivity ID (household, monitors, cats, events) is replaced by a
stable alias such as ``monitor_1`` or ``cat_2``. The aliases keep the
relationships readable ("cat_1's visit on monitor_2") without the real IDs,
including where an ID is used as a dictionary key.
"""

from __future__ import annotations

import base64
from dataclasses import asdict
import re
from typing import Any

from homeassistant.core import HomeAssistant

from .const import (
    CONF_DPOP_KEY,
    CONF_EMAIL,
    CONF_ID_TOKEN,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
)
from .coordinator import PetivityConfigEntry, PetivityData

REDACTED = "**REDACTED**"
TO_REDACT = {
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_ID_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_DPOP_KEY,
    "sn",
    "name",
}

_IN_REPORT = {"feeders", "feeder_last_dispense", "cat_last_meal"}


def _aliases(data: PetivityData) -> dict[str, str]:
    aliases = {data.household_id: "household"}
    aliases.update({mid: f"monitor_{i}" for i, mid in enumerate(data.machines, 1)})
    aliases.update({cid: f"cat_{i}" for i, cid in enumerate(data.cats, 1)})
    aliases.update({fid: f"feeder_{i}" for i, fid in enumerate(data.feeders or {}, 1)})
    return aliases


def anonymize(value: Any, aliases: dict[str, str]) -> Any:
    """Redact sensitive keys and replace every Petivity ID with its alias.

    ``aliases`` is extended in place with any ID not seen before (events).
    """

    def alias(raw: str) -> str:
        if raw not in aliases:
            aliases[raw] = f"id_{sum(a.startswith('id_') for a in aliases.values()) + 1}"
        return aliases[raw]

    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            new_key = aliases.get(key, key) if isinstance(key, str) else key
            if key in TO_REDACT:
                out[new_key] = REDACTED if item is not None else None
            elif key in ("id", "catId") and item is not None:
                out[new_key] = alias(str(item))
            else:
                out[new_key] = anonymize(item, aliases)
        return out
    if isinstance(value, (list, tuple, set)):
        return [anonymize(item, aliases) for item in value]
    if isinstance(value, str) and value in aliases:
        return aliases[value]
    return value


# A value or word that cannot identify anyone: a date, a time, a version (at most
# three numbers, because four would be an IP address).
_PLAIN = re.compile(
    r"\d{4}-\d\d-\d\d(T\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)?)?"
    r"|\d\d?:\d\d(:\d\d(\.\d+)?)?"
    r"|v?\d{1,3}(\.\d{1,5}){1,2}"
)
_HEX_ID = re.compile(r"[A-Fa-f]{8,}")


def _is_petivity_id(word: str) -> bool:
    """Whether a word is base64 of "Type:id", which can be letters only."""
    try:
        decoded = base64.urlsafe_b64decode(word + "=" * (-len(word) % 4))
    except ValueError:
        return False
    return re.match(rb"[A-Za-z]+:", decoded) is not None


def scrub(text: str, names: set[str]) -> str:
    """Keep the plain words of a text and hide what could be an ID or a name.

    Error messages and status texts come from Petivity as they are. Words made
    of letters stay readable, so an error still names its field. Anything with
    a digit in it (serial numbers, MAC addresses, tokens), email addresses,
    IDs and the names on the account become ``...``.
    """
    if _PLAIN.fullmatch(text):
        return text
    for name in sorted(names, key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", "...", text, flags=re.IGNORECASE)

    def word(match: re.Match[str]) -> str:
        raw = match[0]
        core = raw.strip("\"'`.,;:!?()[]{}<>")
        if not core or _PLAIN.fullmatch(core):
            return raw
        if (
            re.fullmatch(r"[^\W\d]+([-/.'][^\W\d]+)*", core)
            and not _HEX_ID.fullmatch(core.replace("-", ""))
            and not _is_petivity_id(core)
        ):
            return raw
        return raw.replace(core, "...")

    return re.sub(r"\S+", word, text)


def _scrub_all(value: Any, names: set[str], aliases: dict[str, str]) -> Any:
    """Scrub every text in an anonymized value, leaving the aliases readable."""
    if isinstance(value, dict):
        return {key: _scrub_all(item, names, aliases) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_all(item, names, aliases) for item in value]
    if isinstance(value, str) and value != REDACTED and value not in aliases.values():
        return scrub(value, names)[:300]
    return value


def _names(value: Any) -> set[str]:
    """Collect every name on the account, to remove it from texts."""
    if isinstance(value, dict):
        own = {value["name"]} if isinstance(value.get("name"), str) and value["name"] else set()
        return own.union(*(_names(item) for item in value.values()))
    if isinstance(value, (list, tuple)):
        return set().union(*(_names(item) for item in value))
    return set()


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PetivityConfigEntry
) -> dict[str, Any]:
    """Return anonymized diagnostics for a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data
    aliases = _aliases(data)
    feeder = await coordinator.client.async_get_feeder_report()
    # The report below has the feeders in full, with their texts scrubbed too.
    shown = {key: value for key, value in asdict(data).items() if key not in _IN_REPORT}
    names = _names(feeder) | _names(data.machines) | _names(data.cats)
    return {
        "entry": anonymize(dict(entry.data), aliases),
        "data": anonymize(shown, aliases),
        "feeder": _scrub_all(anonymize(feeder, aliases), names, aliases),
    }
