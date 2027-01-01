"""Tests for the whole integration inside Home Assistant."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xmeye.const import DOMAIN
from custom_components.xmeye.coordinator import XMEyeCoordinator

from .fake_device import FakeDevice


async def _until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


@pytest.fixture
async def entry(
    hass: HomeAssistant, device: FakeDevice
) -> AsyncIterator[MockConfigEntry]:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "127.0.0.1",
            "port": device.port,
            "username": "admin",
            "password": "",
            "channel_count": 2,
            "device_type": "HVR",
        },
    )
    entry.add_to_hass(hass)
    # The fake device has neither HTTP nor RTSP.
    with (
        patch.object(XMEyeCoordinator, "_probe_channel_http", return_value=False),
        patch("custom_components.xmeye.camera.XMEyeCamera._probe_urls"),
    ):
        yield entry
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, device: FakeDevice
) -> XMEyeCoordinator:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _until(lambda: device.subscribers)
    await hass.async_block_till_done()
    return entry.runtime_data


def _entity(hass: HomeAssistant, entry: MockConfigEntry, domain: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{entry.entry_id}_{key}"
    )
    assert entity_id is not None
    return entity_id


async def _switch(hass: HomeAssistant, entity_id: str, service: str) -> None:
    await hass.services.async_call(
        "switch", service, {"entity_id": entity_id}, blocking=True
    )


async def test_changes_are_applied_as_the_device_writes_them(
    hass: HomeAssistant, entry: MockConfigEntry, device: FakeDevice
) -> None:
    await _setup(hass, entry, device)
    motion = _entity(hass, entry, "switch", "ch1_motion_detection")
    await _switch(hass, motion, "turn_off")
    assert hass.states.get(motion).state == "off"
    enable = [c["Enable"] for c in device.settings["Detect.MotionDetect"]]
    assert enable == [1, 0]
    assert type(enable[1]) is int

    recording = _entity(hass, entry, "switch", "ch0_recording")
    await _switch(hass, recording, "turn_off")
    assert device.settings["Record"][0]["RecordMode"] == "ClosedRecord"
    await _switch(hass, recording, "turn_on")
    assert device.settings["Record"][0]["RecordMode"] == "ConfigRecord"


@pytest.mark.parametrize("key", ["ch0_motion_detection", "ch0_recording"])
@pytest.mark.parametrize(
    ("ret", "ignores", "translation_key"),
    [
        (107, False, "command_forbidden"),
        (607, False, "command_refused"),
        (100, True, "command_ignored"),
    ],
)
async def test_failed_change_is_reported(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    device: FakeDevice,
    key: str,
    ret: int,
    ignores: bool,
    translation_key: str,
) -> None:
    await _setup(hass, entry, device)
    device.set_ret = ret
    device.ignores_changes = ignores
    entity_id = _entity(hass, entry, "switch", key)
    with pytest.raises(HomeAssistantError) as err:
        await _switch(hass, entity_id, "turn_off")
    assert err.value.translation_key == translation_key
    assert hass.states.get(entity_id).state == "on"


async def test_privacy_hides_the_camera_even_if_recording_goes_on(
    hass: HomeAssistant, entry: MockConfigEntry, device: FakeDevice
) -> None:
    await _setup(hass, entry, device)
    device.set_ret = 107
    with pytest.raises(HomeAssistantError):
        await _switch(hass, _entity(hass, entry, "switch", "ch0_privacy"), "turn_on")
    camera = _entity(hass, entry, "camera", "ch0_camera")
    assert hass.states.get(camera).state == "unavailable"


async def test_silent_name_does_not_cost_the_others(
    hass: HomeAssistant, entry: MockConfigEntry, device: FakeDevice
) -> None:
    device.silent.add("General")
    coordinator = await _setup(hass, entry, device)
    assert coordinator.device_info_cache["firmware"] == "1"
    assert coordinator.channel_titles == ["Front", "Back"]
    assert coordinator.recording_on(0) is True
    assert device.logins() == 2


async def test_lost_connection_clears_alarms(
    hass: HomeAssistant, entry: MockConfigEntry, device: FakeDevice
) -> None:
    coordinator = await _setup(hass, entry, device)
    motion = _entity(hass, entry, "binary_sensor", "ch0_motion")
    device.push_alarm(Channel=0, Event="VideoMotion", Status="Start")
    await _until(lambda: hass.states.get(motion).state == "on")

    device.hang_up()
    await _until(lambda: not coordinator.connected)
    await _until(lambda: device.subscribers and coordinator.connected)
    assert hass.states.get(motion).state == "off"


async def test_only_a_refused_login_stops_the_retries(
    hass: HomeAssistant, entry: MockConfigEntry, device: FakeDevice
) -> None:
    coordinator = await _setup(hass, entry, device)
    good = device.login_reply
    device.login_reply = b"{garbage"
    seen = device.logins()
    device.hang_up()
    await _until(lambda: device.logins() >= seen + 2)
    assert not coordinator.auth_failed

    device.login_reply = good
    await _until(lambda: device.subscribers)

    device.login_reply = {"Ret": 203}
    device.hang_up()
    await _until(lambda: coordinator.auth_failed)
    seen = device.logins()
    await asyncio.sleep(0.2)
    assert device.logins() == seen
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN)
