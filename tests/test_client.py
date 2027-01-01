"""Tests for the DVRIP client against a fake device."""

from __future__ import annotations

import asyncio
import logging

import pytest

from custom_components.xmeye.client import (
    AlarmEvent,
    XMEyeAuthError,
    XMEyeClient,
    XMEyeCommandError,
    parse_alarm,
    sofia_hash,
)

from .fake_device import OK, FakeDevice, packet


def _client(device: FakeDevice) -> XMEyeClient:
    return XMEyeClient("127.0.0.1", device.port, "admin", "")


def test_sofia_hash() -> None:
    assert sofia_hash("") == "tlJwpbo6"


async def test_login_reads_keys_with_trailing_space(device: FakeDevice) -> None:
    async with _client(device) as client:
        assert client._login_info is not None
        assert client._login_info.device_type == "HVR"
        assert client._login_info.channel_count == 2


@pytest.mark.parametrize("ret", [101, 106, 203, 205])
async def test_login_refused(device: FakeDevice, ret: int) -> None:
    device.login_reply = {"Ret": ret, "SessionID": "0x00000000"}
    with pytest.raises(XMEyeAuthError):
        async with _client(device):
            pass


@pytest.mark.parametrize("reply", [b"", b"{garbage", b"[1]", {"Ret": 100}])
async def test_garbled_login_is_not_a_refusal(
    device: FakeDevice, reply: object
) -> None:
    device.login_reply = reply
    with pytest.raises(ConnectionError):
        async with _client(device):
            pass


async def test_unrelated_packets_are_skipped(device: FakeDevice) -> None:
    def answer(body: dict, writer: asyncio.StreamWriter) -> None:
        writer.write(packet(1007, OK))
        writer.write(packet(1504, {"AlarmInfo": {"Event": "x"}}))
        writer.write(packet(1043, {**OK, "Record": ["right"]}))

    device.hooks[1042] = answer
    async with _client(device) as client:
        assert await client.config_get("Record") == ["right"]


async def test_late_reply_is_not_taken_for_the_next(device: FakeDevice) -> None:
    device.silent.add("General")
    async with _client(device) as client:
        with pytest.raises(TimeoutError):
            await client.config_get("General")
        with pytest.raises(ConnectionError):
            await client.config_get("Record")


async def test_oversized_body(device: FakeDevice) -> None:
    device.hooks[1042] = lambda _body, writer: writer.write(
        packet(1043, b"")[:16] + b"\xff\xff\xff\x7f"
    )
    async with _client(device) as client:
        with pytest.raises(ConnectionError, match="too large"):
            await client.config_get("Record")


async def test_config_set_results(device: FakeDevice) -> None:
    async with _client(device) as client:
        assert await client.config_set("Record", []) is False
        device.set_ret = 603
        assert await client.config_set("Record", []) is True
        device.set_ret = 107
        with pytest.raises(XMEyeCommandError) as err:
            await client.config_set("Record", [])
        assert err.value.forbidden


async def test_reboot(device: FakeDevice) -> None:
    async with _client(device) as client:
        await client.reboot()
    msg_id, body = device.requests[-1]
    assert (msg_id, body["OPMachine"]) == (1450, {"Action": "Reboot"})

    device.hooks[1450] = lambda _body, writer: writer.close()
    async with _client(device) as client:
        await client.reboot()

    device.hooks[1450] = lambda _body, writer: writer.write(packet(1451, {"Ret": 107}))
    async with _client(device) as client:
        with pytest.raises(XMEyeCommandError):
            await client.reboot()


async def test_ptz_without_ack(device: FakeDevice) -> None:
    device.silent.add("OPPTZControl")
    async with _client(device) as client:
        await client.ptz_control(1, "DirectionUp")


async def test_events_survive_garbage(device: FakeDevice) -> None:
    async with _client(device) as client:
        await client.subscribe_alarms()
        events = client.read_events()
        first = asyncio.ensure_future(anext(events))
        while not device.subscribers:  # noqa: ASYNC110
            await asyncio.sleep(0)
        device.push_alarm(Channel="?", Event="MotionDetect")
        device.subscribers[0].write(packet(1504, b"{garbage"))
        device.push_alarm(Channel=1, Event="MotionDetect", Status="Start")
        assert await first == AlarmEvent(1, "MotionDetect", True)
        device.hang_up()
        with pytest.raises(ConnectionError):
            await anext(events)


async def test_refused_subscription_is_logged(
    device: FakeDevice, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(_body: dict, writer: asyncio.StreamWriter) -> None:
        writer.write(packet(1501, {"Ret": 607}))
        writer.close()

    device.hooks[1500] = refuse
    async with _client(device) as client:
        await client.subscribe_alarms()
        with caplog.at_level(logging.WARNING), pytest.raises(ConnectionError):
            await anext(client.read_events())
    assert "refuses to send alarm events" in caplog.text


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        ({"Channel": 1, "Event": "X", "Status": "Start"}, AlarmEvent(1, "X", True)),
        ({"Channel": 1, "Event": "X", "Status": "Stop"}, AlarmEvent(1, "X", False)),
        ({"Channel": 1, "Event": "X", "State": "stop"}, AlarmEvent(1, "X", False)),
        ({"Event": " a\nb "}, AlarmEvent(0, "ab", True)),
        ({"Channel": -1, "Event": "X"}, None),
        ({"Channel": 2, "Event": "X"}, None),
        ({"Channel": "1", "Event": "X"}, None),
        ({"Channel": 0, "Event": " "}, None),
        ({"Channel": 0, "Event": 3}, None),
        ([1], None),
        (None, None),
    ],
)
def test_parse_alarm(info: object, expected: AlarmEvent | None) -> None:
    assert parse_alarm({"Name": "AlarmInfo", "AlarmInfo": info}, 2) == expected
