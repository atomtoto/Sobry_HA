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
from homeassistant.helpers.storage import Store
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
    DOMAIN,
    PRICE_SOURCE_CLASSIC,
    TARIFF_BASE,
    TARIFF_HPHC,
)

# Yesterday, today and tomorrow: the same horizon as the public request.
CLASSIC_PRICE_DAYS = 3

_LOGGER = logging.getLogger(__name__)

# French tariffs are defined in local French time: the off-peak hours and the
# Tempo colour of a day are read in Europe/Paris, whatever the zone of Home
# Assistant or of the host.
CLASSIC_TIME_ZONE = ZoneInfo("Europe/Paris")

TEMPO_DAY_START = time(6)
# Optional attributes for adjacent calendar dates, depending on the source.
_TEMPO_ADJACENT_DAYS = ((-1, ("yesterday", "hier")), (1, ("tomorrow", "demain")))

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
    # A Tempo tariff day runs from 06:00 to 06:00 in Europe/Paris.
    tariff_day = local.date()
    if local.time() < TEMPO_DAY_START:
        tariff_day -= timedelta(days=1)
    color = (colors or {}).get(tariff_day) or DEFAULT_TEMPO_COLOR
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
    settings: Mapping[str, Any], today: date, colors: Mapping[date, str]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Return the coordinator payload of a classic tariff around ``today``.

    The shape matches an API answer: ``payload``, ``statistics``,
    ``pricing_metadata`` and the sorted price entries.
    """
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

    The state labels today's calendar date. Yesterday and tomorrow may be
    provided as attributes, depending on the source integration.
    """
    colors: dict[date, str] = {}
    entity_id = str(settings.get(CONF_TEMPO_COLOR_ENTITY) or "").strip()
    if not entity_id:
        return colors
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        _LOGGER.warning(
            "Tempo colour entity %s is %s, missing dates fall back to blue",
            entity_id,
            state.state if state else "missing",
        )
        return colors
    color = parse_tempo_color(state.state)
    if color:
        colors[today] = color
    for offset, keys in _TEMPO_ADJACENT_DAYS:
        for key in keys:
            if adjacent := parse_tempo_color(state.attributes.get(key)):
                colors[today + timedelta(days=offset)] = adjacent
                break
    if not colors:
        _LOGGER.warning(
            "Tempo colour entity %s gave no usable colour, missing dates fall back to blue",
            entity_id,
        )
    return colors


class TempoColorHistory:
    """Keep enough dated colours to rebuild overnight prices after a restart."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self.store = Store[dict[str, Any]](hass, 1, f"{DOMAIN}.{entry_id}.tempo_colors")
        self.saved: dict[str, Any] | None = None

    async def async_colors(
        self, settings: Mapping[str, Any], today: date
    ) -> dict[date, str]:
        """Merge the selected entity's values with its saved calendar labels."""
        entity_id = str(settings.get(CONF_TEMPO_COLOR_ENTITY) or "").strip()
        if not entity_id:
            return {}
        if self.saved is None:
            self.saved = await self.store.async_load() or {}
        cached = (
            self.saved.get("colors", {})
            if self.saved.get("entity_id") == entity_id
            else {}
        )
        # The first six hours of yesterday's slots belong to the day before.
        dates = [today + timedelta(days=offset) for offset in range(-2, 2)]
        colors = {
            day: color
            for day in dates
            if (color := parse_tempo_color(cached.get(day.isoformat())))
        }
        colors.update(tempo_colors(self.hass, settings, today))
        saved = {
            "entity_id": entity_id,
            "colors": {day.isoformat(): color for day, color in colors.items()},
        }
        if saved != self.saved:
            await self.store.async_save(saved)
            self.saved = saved
        return colors
