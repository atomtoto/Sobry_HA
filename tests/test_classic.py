"""Tests for the prices built from a classic provider tariff (EDF...)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.sobry.classic import (
    build_classic_entries,
    classic_price,
    in_offpeak,
    is_classic_source,
    parse_tempo_color,
    tempo_colors,
    tempo_price_key,
)
from custom_components.sobry.const import MODE_CHEAPEST_SLOTS
from custom_components.sobry.planner import build_plan, build_slots

from .common import (
    CLASSIC_BASE_SETTINGS,
    CLASSIC_HPHC_SETTINGS,
    CLASSIC_TEMPO_SETTINGS,
    NOW,
    PARIS,
    WATER_HEATER,
    setup_entry,
    sobry_entry,
)


def test_parse_tempo_color() -> None:
    """The colour is read in English or French, whatever the case."""
    assert parse_tempo_color("BLEU") == "blue"
    assert parse_tempo_color(" Blanc ") == "white"
    assert parse_tempo_color("red") == "red"
    assert parse_tempo_color("jour rouge") == "red"
    assert parse_tempo_color("Tempo: WHITE") == "white"
    assert parse_tempo_color("unknown") is None
    assert parse_tempo_color(None) is None
    assert parse_tempo_color("") is None


def test_tempo_price_key() -> None:
    """Each colour and hour type has its own setting."""
    assert tempo_price_key("blue", False) == "tempo_blue_hp"
    assert tempo_price_key("red", True) == "tempo_red_hc"


def test_in_offpeak() -> None:
    """The off-peak window, overnight or not, empty when start == end."""
    assert in_offpeak(time(22, 0), time(22), time(6))
    assert in_offpeak(time(5, 59), time(22), time(6))
    assert not in_offpeak(time(6, 0), time(22), time(6))
    assert not in_offpeak(time(21, 59), time(22), time(6))
    assert in_offpeak(time(13), time(12), time(14))
    assert not in_offpeak(time(14), time(12), time(14))
    assert not in_offpeak(time(3), time(0), time(0))


def test_is_classic_source() -> None:
    """Only a valid tariff marks a classic source."""
    assert is_classic_source(CLASSIC_BASE_SETTINGS)
    assert is_classic_source({"classic_tariff": "tempo"})
    assert not is_classic_source({"classic_tariff": ""})
    assert not is_classic_source({})


def test_classic_price_base() -> None:
    """A fixed price applies at every hour."""
    assert classic_price(CLASSIC_BASE_SETTINGS, NOW) == 0.25
    assert (
        classic_price(CLASSIC_BASE_SETTINGS, datetime(2026, 1, 16, 3, 0, tzinfo=PARIS))
        == 0.25
    )
    assert classic_price({**CLASSIC_BASE_SETTINGS, "classic_tariff": "x"}, NOW) is None


def test_classic_price_hphc() -> None:
    """HP/HC: the off-peak price inside the window, even across midnight."""
    settings = CLASSIC_HPHC_SETTINGS
    assert classic_price(settings, datetime(2026, 1, 15, 12, 0, tzinfo=PARIS)) == 0.30
    assert classic_price(settings, datetime(2026, 1, 15, 21, 59, tzinfo=PARIS)) == 0.30
    assert classic_price(settings, datetime(2026, 1, 15, 22, 0, tzinfo=PARIS)) == 0.20
    assert classic_price(settings, datetime(2026, 1, 16, 5, 59, tzinfo=PARIS)) == 0.20
    assert classic_price(settings, datetime(2026, 1, 16, 6, 0, tzinfo=PARIS)) == 0.30


def test_classic_price_tempo() -> None:
    """Tempo: the price of the colour of the day and of the hour type."""
    settings = CLASSIC_TEMPO_SETTINGS
    colors = {date(2026, 1, 15): "red", date(2026, 1, 16): "blue"}
    assert (
        classic_price(settings, datetime(2026, 1, 15, 12, 0, tzinfo=PARIS), colors)
        == 0.76
    )
    assert (
        classic_price(settings, datetime(2026, 1, 15, 23, 0, tzinfo=PARIS), colors)
        == 0.20
    )
    assert (
        classic_price(settings, datetime(2026, 1, 16, 12, 0, tzinfo=PARIS), colors)
        == 0.16
    )
    # A day without a known colour falls back to blue.
    assert (
        classic_price(settings, datetime(2026, 1, 17, 12, 0, tzinfo=PARIS), colors)
        == 0.16
    )


def test_tempo_keeps_fridays_color_until_6_on_saturday() -> None:
    """A red Friday stays red in off-peak hours until the white Saturday starts."""
    friday = date(2026, 1, 16)
    saturday = friday + timedelta(days=1)
    colors = {friday: "red", saturday: "white"}
    expected = [
        (friday, time(23, 45), 0.20),
        (saturday, time(0), 0.20),
        (saturday, time(5, 45), 0.20),
        (saturday, time(6), 0.25),
    ]
    settings = {**CLASSIC_TEMPO_SETTINGS, "tempo_white_hp": 0.25}
    for day, hour, price in expected:
        moment = datetime.combine(day, hour, tzinfo=PARIS).astimezone(UTC)
        assert classic_price(settings, moment, colors) == price


def test_build_classic_entries_hphc() -> None:
    """Three local days, one entry per slot, with the UTC timestamp."""
    entries = build_classic_entries(CLASSIC_HPHC_SETTINGS, date(2026, 1, 14), 3)
    assert len(entries) == 72
    timestamps = [entry["timestamp"] for entry in entries]
    assert timestamps == sorted(timestamps)

    by_local = {f"{e['date']}T{e['time']}": e["price"] for e in entries}
    assert by_local["2026-01-15T21:00"] == 0.30
    assert by_local["2026-01-15T22:00"] == 0.20
    assert by_local["2026-01-16T05:00"] == 0.20
    assert by_local["2026-01-16T06:00"] == 0.30
    # 22:00 in Paris in January is 21:00 UTC.
    entry = next(
        e for e in entries if e["date"] == "2026-01-15" and e["time"] == "22:00"
    )
    assert entry["timestamp"] == "2026-01-15T21:00:00+00:00"


def test_build_classic_entries_quarter_hourly() -> None:
    """The granularity decides the number of slots of a day."""
    entries = build_classic_entries(
        {**CLASSIC_BASE_SETTINGS, "granularity": "quarter_hourly"},
        date(2026, 1, 15),
        1,
    )
    assert len(entries) == 96
    assert all(entry["price"] == 0.25 for entry in entries)


def test_plan_prefers_offpeak_hours() -> None:
    """A plan on HP/HC prices selects the off-peak hours of the day."""
    entries = build_classic_entries(CLASSIC_HPHC_SETTINGS, date(2026, 1, 14), 3)
    slots = build_slots(entries, timedelta(hours=1))
    result = build_plan(
        slots,
        NOW,
        PARIS,
        mode=MODE_CHEAPEST_SLOTS,
        hours=8.0,
        window_start=time(0),
        window_end=time(0),
        require_complete_data=True,
    )
    assert result.data_complete
    assert result.scheduled_hours == 16.0  # 8 h today, 8 h tomorrow
    assert result.selected
    assert all(slot.price == 0.20 for slot in result.selected)
    # Every selected slot falls in the off-peak window.
    for slot in result.selected:
        moment = slot.start.astimezone(PARIS).time()
        assert moment >= time(22) or moment < time(6)


def _hass_with_state(state: str, attributes: dict) -> SimpleNamespace:
    """Return a bare hass whose states registry serves one entity."""
    return SimpleNamespace(
        states=SimpleNamespace(
            get=lambda _entity_id: SimpleNamespace(state=state, attributes=attributes)
        )
    )


def test_tempo_colors_from_entity() -> None:
    """Today's colour is the state, tomorrow's an attribute."""
    today = date(2026, 1, 15)
    hass = _hass_with_state("ROUGE", {"tomorrow": "blanc"})
    assert tempo_colors(hass, CLASSIC_TEMPO_SETTINGS, today) == {
        today: "red",
        today + timedelta(days=1): "white",
    }


def test_tempo_colors_without_usable_entity() -> None:
    """A missing, unavailable or unreadable entity gives no colour."""
    today = date(2026, 1, 15)
    unavailable = _hass_with_state("unavailable", {})
    assert tempo_colors(unavailable, CLASSIC_TEMPO_SETTINGS, today) == {}
    unknown = _hass_with_state("unknown", {})
    assert tempo_colors(unknown, CLASSIC_TEMPO_SETTINGS, today) == {}
    unreadable = _hass_with_state("mardi", {})
    assert tempo_colors(unreadable, CLASSIC_TEMPO_SETTINGS, today) == {}
    missing = SimpleNamespace(states=SimpleNamespace(get=lambda _eid: None))
    assert tempo_colors(missing, CLASSIC_TEMPO_SETTINGS, today) == {}
    assert tempo_colors(missing, {"tempo_color_entity": ""}, today) == {}


async def test_classic_makes_no_request(
    hass: HomeAssistant, paris: FrozenDateTimeFactory, aioclient_mock: AiohttpClientMocker
) -> None:
    """A classic tariff builds the prices locally: no HTTP call is made."""
    entry = sobry_entry(data=CLASSIC_HPHC_SETTINGS)
    await setup_entry(hass, entry)
    assert aioclient_mock.mock_calls == []

    coordinator = entry.runtime_data.coordinator
    # Yesterday, today and tomorrow, hourly.
    assert len(coordinator.price_slots) == 72
    # 10:30 in Paris is a peak hour.
    assert hass.states.get("sensor.sobry_current_price").state == "0.3"
    metadata = coordinator.data["pricing_metadata"]
    assert metadata["source"] == "classic"
    assert metadata["tariff"] == "hphc"
    assert metadata["hc_start"] == "22:00:00"
    assert metadata["hc_end"] == "06:00:00"


async def test_classic_tempo_reads_the_color_entity(
    hass: HomeAssistant, paris: FrozenDateTimeFactory, aioclient_mock: AiohttpClientMocker
) -> None:
    """The Tempo prices follow the colour of the day given by the entity."""
    hass.states.async_set("sensor.tempo_color", "rouge", {"tomorrow": "bleu"})
    entry = sobry_entry(data=CLASSIC_TEMPO_SETTINGS)
    await setup_entry(hass, entry)
    assert aioclient_mock.mock_calls == []

    # 10:30 in Paris: red day, peak hours.
    assert hass.states.get("sensor.sobry_current_price").state == "0.76"
    coordinator = entry.runtime_data.coordinator
    assert coordinator.data["pricing_metadata"]["tempo_colors"] == {
        "2026-01-15": "red",
        "2026-01-16": "blue",
    }
    slots = {slot.start: slot for slot in coordinator.price_slots}
    noon_tomorrow = datetime(2026, 1, 16, 12, 0, tzinfo=PARIS).astimezone(UTC)
    evening_tomorrow = datetime(2026, 1, 16, 23, 0, tzinfo=PARIS).astimezone(UTC)
    assert slots[noon_tomorrow].price == 0.16  # blue, HP
    assert slots[evening_tomorrow].price == 0.12  # blue, HC


async def test_classic_tempo_keeps_previous_colour_after_reload(
    hass: HomeAssistant, paris: FrozenDateTimeFactory
) -> None:
    """The live price sensor keeps Friday's known colour on a Saturday reload."""
    friday = date(2026, 1, 16)
    saturday = friday + timedelta(days=1)
    paris.move_to(datetime.combine(friday, time(23, 45), tzinfo=PARIS))
    hass.states.async_set("sensor.tempo_color", "rouge", {"tomorrow": "blanc"})
    entry = sobry_entry(
        data={
            **CLASSIC_TEMPO_SETTINGS,
            "granularity": "quarter_hourly",
            "tempo_white_hp": 0.25,
        }
    )
    await setup_entry(hass, entry)
    sensor = "sensor.sobry_current_price"
    assert hass.states.get(sensor).state == "0.2"
    assert await hass.config_entries.async_unload(entry.entry_id)

    paris.move_to(datetime.combine(saturday, time(0), tzinfo=PARIS))
    # No yesterday attribute: a new coordinator must recover Friday from disk.
    hass.states.async_set("sensor.tempo_color", "blanc")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(sensor).state == "0.2"
    coordinator = entry.runtime_data.coordinator
    for hour, expected in ((time(5, 45), 0.20), (time(6), 0.25)):
        slot = coordinator.slot_at(datetime.combine(saturday, hour, tzinfo=PARIS))
        assert slot is not None
        assert slot.price == expected


async def test_switching_provider_changes_the_current_price_sensor(
    hass: HomeAssistant, paris: FrozenDateTimeFactory, public_api: AiohttpClientMocker
) -> None:
    """The same current price sensor follows the provider chosen in Configure."""
    entry = sobry_entry()
    await setup_entry(hass, entry)
    sensor = "sensor.sobry_current_price"
    registry = er.async_get(hass)
    unique_id = registry.async_get(sensor).unique_id
    # The public price in force at 10:30.
    assert hass.states.get(sensor).state == "0.05"
    calls = public_api.call_count

    # Switch to a classic provider with a fixed price.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"price_source": "classic"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"classic_tariff": "base"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"base_price": 0.42, "granularity": "hourly"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    # Same entity, same unique id, now priced by the tariff, without a request.
    assert registry.async_get(sensor).unique_id == unique_id
    assert hass.states.get(sensor).state == "0.42"
    assert public_api.call_count == calls
    metadata = hass.states.get(sensor).attributes["pricing_metadata"]
    assert metadata["source"] == "classic"
    assert metadata["tariff"] == "base"

    # Back to the public prices: the sensor follows the new source again.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"price_source": "public_c5"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "turpe": "cu4",
            "profil": "particulier",
            "display": "ttc",
            "granularity": "hourly",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert registry.async_get(sensor).unique_id == unique_id
    assert hass.states.get(sensor).state == "0.05"
    assert public_api.call_count == calls + 1


async def test_classic_plan_runs_during_offpeak(
    hass: HomeAssistant, paris: FrozenDateTimeFactory, aioclient_mock: AiohttpClientMocker
) -> None:
    """An appliance on HP/HC prices is planned in the off-peak hours."""
    entry = sobry_entry(WATER_HEATER, data=CLASSIC_HPHC_SETTINGS)
    await setup_entry(hass, entry)
    assert aioclient_mock.mock_calls == []

    plan = entry.runtime_data.plans[0]
    # At 10:30 the next run starts at 22:00 Paris, the beginning of the HC
    # window: 21:00 UTC.
    assert plan.next_start == datetime(2026, 1, 15, 21, 0, tzinfo=UTC)
    state = hass.states.get("binary_sensor.water_heater")
    assert state.state == "off"
    # Every planned run is priced off-peak, including the one that started
    # at 22:00 yesterday and the one starting at 22:00 today.
    windows = state.attributes["windows"]
    assert all(window["price"] == 0.2 for window in windows)
    assert "2026-01-15T00:00:00+01:00" in [w["start"] for w in windows]
    assert "2026-01-15T22:00:00+01:00" in [w["start"] for w in windows]
