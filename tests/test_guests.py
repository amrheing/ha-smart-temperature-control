"""Gäste-Komfort and the vacation / guest calendars."""

from __future__ import annotations

from datetime import datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.smart_temperature_control.config_flow import DEFAULT_OPTIONS
from custom_components.smart_temperature_control.const import DOMAIN
from custom_components.smart_temperature_control.controller import _event_time

ROOM = {
    "name": "Grünes Zimmer",
    "thermostats": ["climate.gruen"],
    "external_inputs": [],
    "sensors": [],
    "windows": [],
    "window_delay": 60,
    "profile": "danfoss_ally",
}


def _trv(hass, setpoint):
    hass.states.async_set(
        "climate.gruen",
        "heat",
        {"temperature": setpoint, "current_temperature": 15.0, "hvac_modes": ["heat"], "min_temp": 5},
    )


@pytest.fixture
async def setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory):
    tz = dt_util.get_default_time_zone()
    freezer.move_to(datetime(2026, 12, 2, 12, 0, tzinfo=tz))
    _trv(hass, 5)
    events: dict[str, list[dict]] = {"calendar.gaste": [], "calendar.urlaub": []}
    hass.states.async_set("calendar.gaste", "off")
    hass.states.async_set("calendar.urlaub", "off")

    async def _get_events(call: ServiceCall):
        start, end = call.data["start_date_time"], call.data["end_date_time"]
        out = {}
        for eid in call.data["entity_id"] if isinstance(call.data["entity_id"], list) else [call.data["entity_id"]]:
            found = []
            for ev in events[eid]:
                s, e = _event_time(ev["start"]), _event_time(ev["end"])
                if s < end and e > start:
                    found.append(ev)
            out[eid] = {"events": found}
        return out

    hass.services.async_register("calendar", "get_events", _get_events, supports_response=SupportsResponse.ONLY)
    options = {**DEFAULT_OPTIONS, "guest_calendar": "calendar.gaste", "vacation_calendar": "calendar.urlaub",
               "guest_preheat": 120}
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Heizung Haus",
        unique_id=DOMAIN,
        options=options,
        subentries_data=[ConfigSubentryData(data=ROOM, subentry_type="room", title="Grünes Zimmer", unique_id=None)],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    temp = async_mock_service(hass, "climate", "set_temperature")
    room = next(iter(entry.runtime_data.rooms.values()))
    room.update(on=False, control=False)
    await hass.async_block_till_done()
    return entry.runtime_data, room, temp, events


async def test_guest_switch_turns_rooms_on_and_releases_after_off(hass, setup):
    house, room, temp, _ = setup
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.heizung_guest_room"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.heizung_haus_guest_comfort"}, blocking=True)
    await hass.async_block_till_done()
    assert room.stored["on"] and room.control
    assert temp[-1].data["temperature"] == room.stored["comfort"]
    _trv(hass, room.stored["comfort"])

    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.heizung_haus_guest_comfort"}, blocking=True)
    await hass.async_block_till_done()
    assert not room.stored["on"]
    assert room.control  # still controlled until the thermostat reports off
    assert temp[-1].data["temperature"] == 5.0
    _trv(hass, 5)
    await room.async_refresh()
    assert not room.control
    assert not room.stored["release_control"]


async def test_guest_calendar_edges_and_manual_override(hass, setup):
    house, room, _, events = setup
    house.set_guest_room(room, True)
    now = dt_util.now()
    events["calendar.gaste"].append(
        {"start": (now + timedelta(hours=3)).isoformat(), "end": (now + timedelta(days=2)).isoformat(), "summary": "Besuch"}
    )
    await house.async_check_calendars(now)
    assert not house.guest  # 3 h ahead, preheat is 2 h
    await house.async_check_calendars(now + timedelta(hours=1, minutes=1))
    await hass.async_block_till_done()
    assert house.guest and room.stored["on"]
    # manual off holds while the event lasts
    house.set_guest(False)
    await house.async_check_calendars(now + timedelta(hours=5))
    assert not house.guest
    # end of the event: stays off, no flapping
    await house.async_check_calendars(now + timedelta(days=3))
    assert not house.guest
    assert house.h["guest_calendar_active"] is False


async def test_vacation_calendar_fills_start_end_and_clears(hass, setup):
    house, _, _, events = setup
    events["calendar.urlaub"].append({"start": "2026-12-24", "end": "2027-01-02", "summary": "Urlaub"})
    await house.async_check_calendars()
    await hass.async_block_till_done()
    assert house.vacation_start == dt_util.start_of_local_day(datetime(2026, 12, 24))
    assert house.vacation_end == dt_util.start_of_local_day(datetime(2027, 1, 2))
    # manual change holds while the calendar is unchanged
    manual = dt_util.start_of_local_day(datetime(2026, 12, 23))
    house.set_house(vacation_start=manual)
    await house.async_check_calendars()
    assert house.vacation_start == manual
    # event deleted: manual values are not the calendar's, so they stay
    events["calendar.urlaub"].clear()
    await house.async_check_calendars()
    assert house.vacation_start == manual


async def test_vacation_calendar_removed_event_clears_calendar_values(hass, setup):
    house, _, _, events = setup
    events["calendar.urlaub"].append({"start": "2026-12-24", "end": "2027-01-02", "summary": "Urlaub"})
    await house.async_check_calendars()
    events["calendar.urlaub"].clear()
    await house.async_check_calendars()
    await hass.async_block_till_done()
    assert house.vacation_start is None and house.vacation_end is None


async def test_next_event_sensors(hass, setup):
    house, _, _, events = setup
    events["calendar.urlaub"].append({"start": "2027-01-13", "end": "2027-01-21", "summary": "Ocean Race"})
    events["calendar.gaste"].append({"start": "2026-12-20T15:00:00+01:00", "end": "2026-12-27T11:00:00+01:00", "summary": "Besuch"})
    await house.async_check_calendars()
    await hass.async_block_till_done()
    vac = hass.states.get("sensor.heizung_haus_next_vacation")
    assert dt_util.parse_datetime(vac.state) == dt_util.start_of_local_day(datetime(2027, 1, 13))
    assert vac.attributes["summary"] == "Ocean Race"
    assert vac.attributes["calendar"] == "calendar.urlaub"
    guest = hass.states.get("sensor.heizung_haus_next_guest_visit")
    assert guest.attributes["summary"] == "Besuch"
    assert guest.attributes["active"] is False
    events["calendar.gaste"].clear()
    await house.async_check_calendars()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.heizung_haus_next_guest_visit").state == "unknown"
