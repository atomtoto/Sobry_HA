"""Prices of a classic provider (EDF and others), built from the contract.

A classic provider does not publish a price API Sobry can read: the tariff is
read on the bill (fixed price, peak/off-peak, Tempo) and the price series is
generated locally, in the French time zone the tariffs are defined in. No
request is made.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
import logging
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    CLASSIC_TARIFFS,
    CONF_BASE_PRICE,
    CONF_CLASSIC_TARIFF,
    CONF_GRANULARITY,
    CONF_HC_END,
    CONF_HC_PRICE,
    CONF_HC_START,
    CONF_HP_PRICE,
    CONF_TEMPO_COLOR_ENTITY,
    DEFAULT_GRANULARITY,
    DEFAULT_HC_END,
    DEFAULT_HC_START,
    DEFAULT_TEMPO_COLOR,
    PRICE_SOURCE_CLASSIC,
    TARIFF_BASE,
    TARIFF_HPHC,
    TARIFF_TEMPO,
)

# Yesterday, today and tomorrow: the same horizon as the public request.
CLASSIC_PRICE_DAYS = 3

_LOGGER = logging.getLogger(__name__)

# French tariffs are defined in local French time: the off-peak hours and the
# Tempo colour of a day are read in Europe/Paris, whatever the zone of Home
# Assistant or of the host.
CLASSIC_TIME_ZONE = ZoneInfo("Europe/Paris")

# Attributes of the colour entity that may hold tomorrow's colour, depending
# on the integration behind it.
TEMPO_TOMORROW_ATTRIBUTES = ("tomorrow", "demain")

_TEMPO_COLOR_ALIASES = {
    "blue": "blue",
    "bleu": "blue",
    "white": "white",
    "blanc": "white",
    "red": "red",
    "rouge": "red",
}


def tempo_price_key(color: str, offpeak: bool) -> str:
    """Return the setting holding the Tempo price of a colour and an hour type."""
    return f"tempo_{color}_{'hc' if offpeak else 'hp'}"


def is_classic_source(settings: Mapping[str, Any]) -> bool:
    """Return whether the prices come from a classic provider tariff."""
    return settings.get(CONF_CLASSIC_TARIFF) in CLASSIC_TARIFFS


def parse_tempo_color(value: Any) -> str | None:
    """Return ``blue``, ``white`` or ``red`` from a colour in English or French."""
    if value in (None, ""):
        return None
    text = str(value).strip().lower()
    for alias, color in _TEMPO_COLOR_ALIASES.items():
        if alias in text:
            return color
    return None


def _as_float(value: Any) -> float | None:
    """Return ``value`` as a float, or None when it is not usable."""
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _time(value: Any, default: str) -> time:
    """Parse a ``HH:MM(:SS)`` setting, falling back to ``default``."""
    parsed = dt_util.parse_time(str(value)) if value not in (None, "") else None
    return parsed or dt_util.parse_time(default) or time(0, 0)


def in_offpeak(moment: time, hc_start: time, hc_end: time) -> bool:
    """Return whether a local time of day falls in the off-peak window.

    An empty window (same start and end) means no off-peak hours at all.
    """
    if hc_start == hc_end:
        return False
    if hc_start < hc_end:
        return hc_start <= moment < hc_end
    # The window crosses midnight.
    return moment >= hc_start or moment < hc_end


def classic_price(
    settings: Mapping[str, Any],
    moment: datetime,
    colors: Mapping[date, str] | None = None,
) -> float | None:
    """Return the EUR/kWh price of a classic tariff at ``moment``, in any zone."""
    tariff = settings.get(CONF_CLASSIC_TARIFF)
    if tariff not in CLASSIC_TARIFFS:
        return None
    local = moment.astimezone(CLASSIC_TIME_ZONE)
    if tariff == TARIFF_BASE:
        return _as_float(settings.get(CONF_BASE_PRICE))
    offpeak = in_offpeak(
        local.time(),
        _time(settings.get(CONF_HC_START), DEFAULT_HC_START),
        _time(settings.get(CONF_HC_END), DEFAULT_HC_END),
    )
    if tariff == TARIFF_HPHC:
        return _as_float(settings.get(CONF_HC_PRICE if offpeak else CONF_HP_PRICE))
    # Tempo: the price depends on the colour of the day and the hour type.
    color = (colors or {}).get(local.date()) or DEFAULT_TEMPO_COLOR
    return _as_float(settings.get(tempo_price_key(color, offpeak)))


def classic_slot_duration(settings: Mapping[str, Any]) -> timedelta:
    """Return the length of a price slot for the configured granularity."""
    granularity = settings.get(CONF_GRANULARITY, DEFAULT_GRANULARITY)
    return timedelta(hours=1) if granularity == "hourly" else timedelta(minutes=15)


def build_classic_entries(
    settings: Mapping[str, Any],
    first_day: date,
    days: int,
    colors: Mapping[date, str] | None = None,
) -> list[dict[str, Any]]:
    """Return the price entries of a classic tariff, from ``first_day`` on.

    One entry per slot of the configured granularity, for ``days`` local days,
    each carrying the UTC ``timestamp`` the rest of the integration expects
    along with the local ``date`` and ``time``.
    """
    step = classic_slot_duration(settings)
    entries: list[dict[str, Any]] = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        moment = datetime.combine(day, time(0), tzinfo=CLASSIC_TIME_ZONE)
        for _ in range(int(timedelta(days=1) / step)):
            price = classic_price(settings, moment, colors)
            if price is not None:
                entries.append(
                    {
                        "timestamp": moment.astimezone(UTC).isoformat(),
                        "date": day.isoformat(),
                        "time": moment.strftime("%H:%M"),
                        "price": price,
                    }
                )
            moment += step
    return entries


def classic_payload(
    hass: HomeAssistant, settings: Mapping[str, Any], today: date
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Return the coordinator payload of a classic tariff around ``today``.

    The shape matches an API answer: ``payload``, ``statistics``,
    ``pricing_metadata`` and the sorted price entries.
    """
    colors = (
        tempo_colors(hass, settings, today)
        if settings.get(CONF_CLASSIC_TARIFF) == TARIFF_TEMPO
        else {}
    )
    entries = build_classic_entries(
        settings, today - timedelta(days=1), CLASSIC_PRICE_DAYS, colors
    )
    payload = {"data": entries}
    statistics: dict[str, Any] = {}
    pricing_metadata = {
        "source": PRICE_SOURCE_CLASSIC,
        "tariff": settings.get(CONF_CLASSIC_TARIFF),
        "hc_start": settings.get(CONF_HC_START, DEFAULT_HC_START),
        "hc_end": settings.get(CONF_HC_END, DEFAULT_HC_END),
        "tempo_colors": {
            day.isoformat(): color for day, color in sorted(colors.items())
        },
    }
    return payload, statistics, pricing_metadata, entries


def tempo_colors(
    hass: HomeAssistant, settings: Mapping[str, Any], today: date
) -> dict[date, str]:
    """Return the Tempo colours read from the configured entity.

    Today's colour is the state of the entity; tomorrow's, when the
    integration behind it publishes it, is one of its attributes. Days left
    without a colour fall back to blue, by far the most common one.
    """
    colors: dict[date, str] = {}
    entity_id = str(settings.get(CONF_TEMPO_COLOR_ENTITY) or "").strip()
    if not entity_id:
        return colors
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        _LOGGER.warning(
            "Tempo colour entity %s is %s, blue days are assumed",
            entity_id,
            state.state if state else "missing",
        )
        return colors
    color = parse_tempo_color(state.state)
    if color:
        colors[today] = color
    for key in TEMPO_TOMORROW_ATTRIBUTES:
        if key in state.attributes:
            following = parse_tempo_color(state.attributes[key])
            if following:
                colors[today + timedelta(days=1)] = following
            break
    if not colors:
        _LOGGER.warning(
            "Tempo colour entity %s gave no usable colour, blue days are assumed",
            entity_id,
        )
    return colors
