"""Fake DVRIP device.

It has its own framing instead of the client's, so that a framing bug cannot
cancel itself out.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable
from typing import Any

OK = {"Ret": 100}


def packet(msg_id: int, body: object) -> bytes:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode() + b"\n\x00"
    return (
        b"\xff\x01\x00\x00"
        + bytes(8)
        + b"\x00\x00"
        + msg_id.to_bytes(2, "little")
        + len(raw).to_bytes(4, "little")
        + raw
    )


class FakeDevice:
    """Answers like a two-channel recorder, unless told otherwise."""

    def __init__(self) -> None:
        self.login_reply: object = {
            "Ret": 100,
            "SessionID": "0x0000002A",
            "AliveInterval": 20,
            "ChannelNum": 2,
            "DeviceType ": "HVR",
        }
        self.settings: dict[str, Any] = {
            "SystemInfo": {"HardWare": "FAKE", "SoftWareVersion": "1", "SerialNo": "0"},
            "General": {"General": {"MachineName": "Fake"}},
            "StorageInfo": [],
            "ChannelTitle": ["Front", "Back"],
            "SystemFunction": {"AlarmFunction": {"MotionDetect": True}},
            "Detect.MotionDetect": [{"Enable": 1}, {"Enable": 1}],
            "Record": [{"RecordMode": "ConfigRecord"}, {"RecordMode": "ConfigRecord"}],
        }
        self.set_ret = 100
        # Says that a change was made, but it was not.
        self.ignores_changes = False
        # Names that get no answer, as some firmwares do.
        self.silent: set[str] = set()
        self.hooks: dict[int, Callable[[dict, asyncio.StreamWriter], None]] = {}
        self.requests: list[tuple[int, dict]] = []
        self.subscribers: list[asyncio.StreamWriter] = []
        self._writers: list[asyncio.StreamWriter] = []
        self._server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        self.hang_up()
        await self._server.wait_closed()

    def hang_up(self) -> None:
        for writer in self._writers:
            writer.close()
        self._writers.clear()
        self.subscribers.clear()

    def logins(self) -> int:
        return sum(msg_id == 1000 for msg_id, _ in self.requests)

    def push_alarm(self, **info: object) -> None:
        for writer in self.subscribers:
            writer.write(packet(1504, {"Name": "AlarmInfo", "AlarmInfo": info}))

    def _section(self, name: str) -> tuple[Any, Any] | None:
        """The container and key of a setting, also for names such as ``Record.[1]``."""
        if name in self.settings:
            return self.settings, name
        base, _, index = name.rpartition(".[")
        if base in self.settings:
            return self.settings[base], int(index.rstrip("]"))
        return None

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writers.append(writer)
        try:
            while True:
                head = await reader.readexactly(20)
                msg_id = int.from_bytes(head[14:16], "little")
                raw = await reader.readexactly(int.from_bytes(head[16:20], "little"))
                body = json.loads(raw.rstrip(b"\n\x00"))
                self.requests.append((msg_id, body))
                if hook := self.hooks.get(msg_id):
                    hook(body, writer)
                elif (reply := self._reply(msg_id, body, writer)) is not None:
                    writer.write(packet(msg_id + 1, reply))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def _reply(
        self, msg_id: int, body: dict, writer: asyncio.StreamWriter
    ) -> object | None:
        name = body.get("Name", "")
        if msg_id == 1000:
            return self.login_reply
        if name in self.silent:
            return None
        if msg_id == 1500:
            self.subscribers.append(writer)
            return OK
        if msg_id in (1020, 1042, 1048, 1360):
            if (found := self._section(name)) is None:
                return {"Ret": 607}
            container, key = found
            return {**OK, "Name": name, name: container[key]}
        if msg_id == 1040:
            if (found := self._section(name)) is None:
                return {"Ret": 607}
            if self.set_ret == 100 and not self.ignores_changes:
                container, key = found
                container[key] = copy.deepcopy(body[name])
            return {"Ret": self.set_ret}
        return OK if msg_id in (1006, 1400, 1450) else {"Ret": 607}
