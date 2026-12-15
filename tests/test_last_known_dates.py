"""The calendar must keep its pickups when the trash API fails."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

import custom_components.afvalinfo  # noqa: F401  (Home Assistant then finds it here)

CALENDAR = "calendar.afvalinfo_home_calendar"
GFT = "sensor.afvalinfo_home_gft"


@pytest.fixture(autouse=True)
def _setup(enable_custom_integrations, freezer):
    freezer.move_to("2026-12-15 09:00:00+01:00")
    # The clock stands still, so a real sleep during setup would never end
    with patch("custom_components.afvalinfo.asyncio", MagicMock(sleep=AsyncMock())):
        yield


def response(dates, status=200):
    """Answer like the trash API: a list of dates, or a dict with an error."""
    reply = requests.Response()
    reply.status_code = status
    reply.json = MagicMock(
        return_value=[
            {"name": name, "date": f"{day}T00:00:00", "totalThisYear": 0}
            for name, day in dates
        ]
        if status == 200
        else {"location": "hoorn", "zipCode": "1234AB"}
    )
    return reply


GOOD = response(
    [("gft", "2026-12-17"), ("papier", "2026-12-18"), ("gft", "2026-12-31")]
)
FAILURES = {
    "http 404": {"return_value": response([], 404)},
    "no connection": {"side_effect": requests.ConnectionError("down")},
    "timeout": {"side_effect": requests.Timeout("slow")},
    "empty list": {"return_value": response([])},
}


def make_entry(hass, **changes):
    data = {
        "id": "home",
        "postcode": "1234AB",
        "streetnumber": 1,
        "streetnumbersuffix": "",
        "location": "",
        "dateformat": "%d-%m-%Y",
        "locale": "nl",
        "notrashtext": "geen",
        "diftarcode": "",
        "sensors": ["gft", "papier"],
        "calendar": True,
        "calendar_all_day": True,
        "calendar_start_time": "20:00",
        **changes,
    }
    entry = MockConfigEntry(domain="afvalinfo", unique_id="home", data=data)
    entry.add_to_hass(hass)
    return entry


async def setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def tick(hass, freezer, delta):
    """Let time pass, then let Home Assistant poll its entities."""
    freezer.tick(delta)
    for _ in range(2):
        freezer.tick(timedelta(seconds=61))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)


async def pickups(hass):
    """The pickups that a dashboard card gets for the coming weeks."""
    reply = await hass.services.async_call(
        "calendar",
        "get_events",
        {"entity_id": CALENDAR, "duration": {"days": 21}},
        blocking=True,
        return_response=True,
    )
    return [(e["summary"], e["start"][:10]) for e in reply[CALENDAR]["events"]]


ALL = [("GFT", "2026-12-17"), ("Papier", "2026-12-18"), ("GFT", "2026-12-31")]


@pytest.mark.parametrize("failure", FAILURES.values(), ids=FAILURES)
@pytest.mark.parametrize("all_day", [True, False])
async def test_failed_update_keeps_pickups(hass, freezer, failure, all_day):
    with patch("requests.get", return_value=GOOD):
        await setup(hass, make_entry(hass, calendar_all_day=all_day))
        assert await pickups(hass) == ALL
    with patch("requests.get", **failure) as get:
        await tick(hass, freezer, timedelta(hours=3))
        assert get.called
        assert await pickups(hass) == ALL
        assert hass.states.get(CALENDAR).attributes["message"] == "GFT"


async def test_retries_soon_and_recovers(hass, freezer):
    with patch("requests.get", return_value=GOOD):
        await setup(hass, make_entry(hass))
    with patch("requests.get", **FAILURES["http 404"]) as get:
        await tick(hass, freezer, timedelta(hours=3))
        assert get.call_count == 1
        assert hass.states.get(GFT).attributes["error"] is True
        assert hass.states.get(GFT).state == "17-12-2026"
        await tick(hass, freezer, timedelta(minutes=10))
        assert get.call_count == 1
    new = response([("gft", "2026-12-19")])
    with patch("requests.get", return_value=new) as get:
        await tick(hass, freezer, timedelta(minutes=30))
        assert get.call_count == 1
        assert await pickups(hass) == [("GFT", "2026-12-19")]
        assert hass.states.get(GFT).attributes["error"] is False
        await tick(hass, freezer, timedelta(hours=2))
        assert get.call_count == 1


async def test_passed_dates_make_way_for_the_next(hass, freezer):
    with patch("requests.get", return_value=GOOD):
        await setup(hass, make_entry(hass))
    with patch("requests.get", **FAILURES["http 404"]):
        await tick(hass, freezer, timedelta(days=4))
        assert await pickups(hass) == [("GFT", "2026-12-31")]
        assert hass.states.get(GFT).state == "31-12-2026"
        assert hass.states.get(GFT).attributes["days_until_collection_date"] == 12


async def test_dates_survive_a_restart(hass, hass_storage, freezer):
    with patch("requests.get", return_value=GOOD):
        entry = make_entry(hass)
        await setup(hass, entry)
        assert await hass.config_entries.async_unload(entry.entry_id)
    with patch("requests.get", **FAILURES["http 404"]):
        await setup(hass, entry)
        assert await pickups(hass) == ALL
        assert await hass.config_entries.async_unload(entry.entry_id)

        # The old dates say nothing about another address
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "postcode": "9999ZZ"}
        )
        await setup(hass, entry)
        assert await pickups(hass) == []

    assert f"afvalinfo.{entry.entry_id}" in hass_storage
    await hass.config_entries.async_remove(entry.entry_id)
    assert f"afvalinfo.{entry.entry_id}" not in hass_storage


async def test_no_dates_is_fine_when_none_were_left(hass, freezer):
    with patch("requests.get", return_value=response([("gft", "2026-12-16")])):
        await setup(hass, make_entry(hass))
    with patch("requests.get", **FAILURES["empty list"]) as get:
        await tick(hass, freezer, timedelta(days=2))
        assert await pickups(hass) == []
        await tick(hass, freezer, timedelta(hours=1))
        assert get.call_count == 1


async def test_reading_the_calendar_does_not_wait_for_the_api(hass, freezer):
    with patch("requests.get", return_value=GOOD):
        await setup(hass, make_entry(hass))
    calendar = hass.data["calendar"].get_entity(CALENDAR)
    with patch("requests.get", **FAILURES["timeout"]) as get:
        freezer.tick(timedelta(hours=3))
        now = dt_util.now()
        events = await calendar.async_get_events(hass, now, now + timedelta(days=21))
        assert [(e.summary, str(e.start)) for e in events] == ALL
        assert not get.called
        await calendar.async_update()
        assert get.called
