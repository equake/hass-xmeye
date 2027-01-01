"""Async XMEye/Sofia DVRIP protocol client."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import struct
from collections.abc import AsyncIterator
from dataclasses import dataclass

from .const import (
    MSG_ABILITY_GET,
    MSG_ALARM_NOTIFY,
    MSG_ALARM_SUBSCRIBE,
    MSG_CHANNEL_TITLE,
    MSG_CONFIG_GET,
    MSG_CONFIG_SET,
    MSG_KEEPALIVE,
    MSG_LOGIN,
    MSG_MACHINE,
    MSG_PTZ_CONTROL,
    MSG_SYSTEM_INFO,
    RET_FORBIDDEN,
    RET_OK,
    RET_RESTART_REQUIRED,
)

_LOGGER = logging.getLogger(__name__)

# DVRIP packet header: magic(B) req/resp(B) reserved(xx) session(I) seq(I) total(B) cur(B) cmd(H) length(I)
# Total: 1+1+2+4+4+1+1+2+4 = 20 bytes
_HEADER_FMT = "<BB2xII2xHI"
_HEADER_SIZE = struct.calcsize(_HEADER_FMT)  # 20

_MAGIC = 0xFF
_REQ_BYTE = 0x00  # second byte for requests
_SOFIA_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

_CONNECT_TIMEOUT = 10.0
_LOGIN_TIMEOUT = 10.0
_REPLY_TIMEOUT = 10.0
_PTZ_ACK_TIMEOUT = 2.0
_REBOOT_TIMEOUT = 3.0
# The device answers every keepalive, so a quiet alarm connection is a dead one.
_MIN_SILENCE = 60.0

# The largest legitimate body seen is a ~155 KB Detect block.
_MAX_BODY = 4 * 1024 * 1024
_MAX_CHANNELS = 256
_MAX_KEEPALIVE = 300
_MAX_EVENT_NAME = 64


def sofia_hash(password: str) -> str:
    """XMEye/Sofia MD5-based password hash."""
    digest = hashlib.md5(password.encode("utf-8")).digest()
    return "".join(
        _SOFIA_CHARS[(digest[i * 2] + digest[i * 2 + 1]) % 62] for i in range(8)
    )


@dataclass
class LoginInfo:
    session_id: int
    channel_count: int
    device_type: str
    keepalive_interval: int


@dataclass
class AlarmEvent:
    channel: int
    event_type: str
    active: bool  # True = Start, False = Stop


class XMEyeAuthError(Exception):
    """Raised when login credentials are rejected."""


class XMEyeProtocolError(ConnectionError):
    """Raised when the device sends something that makes no sense."""


class XMEyeCommandError(Exception):
    """Raised when the device refuses a command, or accepts it without effect."""

    def __init__(self, name: str, ret: object = None) -> None:
        self.name = name
        self.ret = ret
        super().__init__(
            f"{name} had no effect" if ret is None else f"{name} refused, Ret={ret}"
        )

    @property
    def ignored(self) -> bool:
        return self.ret is None

    @property
    def forbidden(self) -> bool:
        return self.ret == RET_FORBIDDEN


def _field(body: dict, name: str) -> object:
    """Read a login field; some firmwares append a space to the key names."""
    value = body.get(name)
    return body.get(f"{name} ") if value is None else value


def _positive(value: object, default: int, maximum: int) -> int:
    if isinstance(value, int) and value > 0:
        return min(value, maximum)
    return default


def parse_alarm(body: dict, channel_count: int) -> AlarmEvent | None:
    """Parse an AlarmInfo push, or None if it makes no sense.

    Body: {"Name": "AlarmInfo", "AlarmInfo": {...}, "SessionID": "0x..."}
    """
    data = body.get(str(body.get("Name") or "AlarmInfo"))
    if not isinstance(data, dict):
        return None
    event_type = data.get("Event")
    if not isinstance(event_type, str):
        return None
    event_type = "".join(c for c in event_type if c.isprintable()).strip()
    channel = data.get("Channel", 0)
    if (
        not event_type
        or not isinstance(channel, int)
        or not 0 <= channel < channel_count
    ):
        return None
    status = data.get("Status") or data.get("State") or "Start"
    return AlarmEvent(
        channel=channel,
        event_type=event_type[:_MAX_EVENT_NAME],
        active=str(status).strip().lower() != "stop",
    )


class XMEyeClient:
    """Async DVRIP/XMEye client for alarm event subscription."""

    def __init__(self, host: str, port: int, username: str, password: str) -> None:
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._session_id: int = 0
        self._seq: int = 0
        self._login_info: LoginInfo | None = None

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self._host, self._port),
            timeout=_CONNECT_TIMEOUT,
        )
        _LOGGER.debug("Connected to %s:%d", self._host, self._port)

    async def close(self) -> None:
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._writer = None
                self._reader = None

    async def __aenter__(self) -> XMEyeClient:
        try:
            await self.connect()
            await self.login()
        except BaseException:
            # __aexit__ does not run when __aenter__ raises.
            await self.close()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def login(self) -> LoginInfo:
        body = {
            "EncryptType": "MD5",
            "LoginType": "DVRIP-Web",
            "PassWord": sofia_hash(self._password),
            "UserName": self._username,
        }
        resp = await self._request(MSG_LOGIN, body, timeout=_LOGIN_TIMEOUT)

        # Only an explicit refusal counts as one: credentials are never retried
        # after it, so a garbled reply must stay an ordinary connection error.
        ret = resp.get("Ret")
        if isinstance(ret, int) and ret not in RET_OK:
            raise XMEyeAuthError(f"Login rejected, code={ret}")
        try:
            self._session_id = int(str(_field(resp, "SessionID")), 16)
        except ValueError as err:
            raise XMEyeProtocolError("Malformed login reply") from err

        device_type = str(_field(resp, "DeviceType") or "XMEye").strip()
        self._login_info = LoginInfo(
            session_id=self._session_id,
            channel_count=_positive(_field(resp, "ChannelNum"), 1, _MAX_CHANNELS),
            device_type=device_type,
            keepalive_interval=_positive(
                _field(resp, "AliveInterval"), 20, _MAX_KEEPALIVE
            ),
        )
        _LOGGER.debug(
            "Logged in: session=0x%08X channels=%d device=%s",
            self._session_id,
            self._login_info.channel_count,
            device_type,
        )
        return self._login_info

    async def subscribe_alarms(self) -> None:
        """Send alarm subscription request (cmd 1500).

        The ACK is deliberately not awaited: some devices do not answer at all
        and others may push a 1504 alarm before/without the ACK. Consuming the
        next packet here could swallow a real alarm event; read_events() skips
        any non-1504 packet (including the ACK) instead.
        """
        body = {"Name": "", "SessionID": f"0x{self._session_id:08X}"}
        await self._send(MSG_ALARM_SUBSCRIBE, body)

    async def keepalive(self) -> None:
        """Send a keepalive packet to maintain the session."""
        body = {"Name": "KeepAlive", "SessionID": f"0x{self._session_id:08X}"}
        await self._send(MSG_KEEPALIVE, body)

    async def config_get(self, name: str) -> dict:
        """Fetch a named config block via cmd 1042. Returns the inner dict or {} on failure."""
        body = {"Name": name, "SessionID": f"0x{self._session_id:08X}"}
        resp = await self._request(MSG_CONFIG_GET, body)
        ret = resp.get("Ret", 0)
        if ret not in RET_OK:
            _LOGGER.debug("config_get(%s) failed, Ret=%s", name, ret)
            return {}
        return resp.get(name) or {}

    async def system_info(self, name: str) -> dict | list:
        """Fetch runtime system info via cmd 1020 (e.g. StorageInfo, SystemInfo, WorkState).

        These are NOT ConfigGet (1042) blocks — querying them via config_get returns
        Ret=607. Returns the inner value for ``name`` (a dict or a list) or {} on failure.
        """
        body = {"Name": name, "SessionID": f"0x{self._session_id:08X}"}
        resp = await self._request(MSG_SYSTEM_INFO, body)
        ret = resp.get("Ret", 0)
        if ret not in RET_OK:
            _LOGGER.debug("system_info(%s) failed, Ret=%s", name, ret)
            return {}
        return resp.get(name) or {}

    async def ability_get(self, name: str) -> dict:
        """Query a capability block via cmd 1360 (e.g. SystemFunction).

        Capabilities are not ConfigGet (1042) blocks; querying them via 1042
        returns Ret=607. Returns the inner dict for ``name`` or {} on failure.
        """
        body = {"Name": name, "SessionID": f"0x{self._session_id:08X}"}
        resp = await self._request(MSG_ABILITY_GET, body)
        ret = resp.get("Ret", 0)
        if ret not in RET_OK:
            _LOGGER.debug("ability_get(%s) failed, Ret=%s", name, ret)
            return {}
        inner = resp.get(name)
        return inner if isinstance(inner, dict) else {}

    async def config_get_raw(self, name: str) -> tuple[int, object]:
        """Like config_get but returns (Ret, value) so callers can use indexed names.

        Used for per-channel sections such as ``Detect.MotionDetect.[2]`` where the
        returned value is a dict/list and the Ret code matters.
        """
        body = {"Name": name, "SessionID": f"0x{self._session_id:08X}"}
        resp = await self._request(MSG_CONFIG_GET, body)
        return resp.get("Ret", 0), resp.get(name)

    async def channel_title(self) -> list[str]:
        """Get channel titles (names) via cmd 1048. Returns list of channel names."""
        body = {"Name": "ChannelTitle", "SessionID": f"0x{self._session_id:08X}"}
        resp = await self._request(MSG_CHANNEL_TITLE, body)
        ret = resp.get("Ret", 0)
        if ret not in RET_OK:
            _LOGGER.debug("channel_title failed, Ret=%s", ret)
            return []
        titles = resp.get("ChannelTitle")
        if isinstance(titles, list):
            return [str(t) for t in titles]
        return []

    async def config_set(self, name: str, value: object) -> bool:
        """Write a named config block via cmd 1040.

        Returns True if it only takes effect after a restart. Raises
        XMEyeCommandError if the device refuses it.
        """
        body = {"Name": name, "SessionID": f"0x{self._session_id:08X}", name: value}
        resp = await self._request(MSG_CONFIG_SET, body)
        ret = resp.get("Ret", 0)
        if ret in RET_RESTART_REQUIRED:
            return True
        if ret not in RET_OK:
            raise XMEyeCommandError(name, ret)
        return False

    async def ptz_control(
        self, channel: int, command: str, step: int = 5, preset: int = 65535
    ) -> None:
        """Send a PTZ command via cmd 1400.

        Use preset=65535 to start movement, preset=-1 to stop.
        The stop payload must repeat the same command as the move that started it.
        """
        body = {
            "Name": "OPPTZControl",
            "SessionID": f"0x{self._session_id:08X}",
            "OPPTZControl": {
                "Command": command,
                "Parameter": {
                    "AUX": {"Number": 0, "Status": "On"},
                    "Channel": channel,
                    "MenuOpts": "Enter",
                    "POINT": {"bottom": 0, "left": 0, "right": 0, "top": 0},
                    "Pattern": "SetBegin",
                    "Preset": preset,
                    "Step": step,
                    "Tour": 0,
                },
            },
        }
        try:
            await self._request(MSG_PTZ_CONTROL, body, timeout=_PTZ_ACK_TIMEOUT)
        except TimeoutError:
            pass  # many firmwares do not ACK PTZ commands

    async def reboot(self) -> None:
        """Reboot the device via OPMachine (cmd 1450)."""
        body = {
            "Name": "OPMachine",
            "SessionID": f"0x{self._session_id:08X}",
            "OPMachine": {"Action": "Reboot"},
        }
        try:
            resp = await self._request(MSG_MACHINE, body, timeout=_REBOOT_TIMEOUT)
        except (ConnectionError, TimeoutError):
            return  # some devices go down before they answer
        ret = resp.get("Ret", 0)
        if ret not in RET_OK:
            raise XMEyeCommandError("OPMachine", ret)

    async def read_events(self) -> AsyncIterator[AlarmEvent]:
        """Async generator that yields alarm events from the device.

        Runs until the connection is closed or an I/O error occurs.
        """
        info = self._login_info
        channel_count = info.channel_count if info else _MAX_CHANNELS
        silence = max(_MIN_SILENCE, 2.0 * info.keepalive_interval if info else 0)
        while True:
            try:
                msg_id, body = await asyncio.wait_for(self._recv(), timeout=silence)
            except TimeoutError as exc:
                raise ConnectionError("Receive timeout — connection likely lost") from exc

            if msg_id == MSG_ALARM_SUBSCRIBE + 1:
                ret = body.get("Ret")
                if isinstance(ret, int) and ret not in RET_OK:
                    _LOGGER.warning(
                        "%s refuses to send alarm events (Ret=%s)", self._host, ret
                    )
                continue
            if msg_id != MSG_ALARM_NOTIFY:
                _LOGGER.debug(
                    "Ignoring non-alarm packet: cmd=%d Ret=%s", msg_id, body.get("Ret")
                )
                continue

            event = parse_alarm(body, channel_count)
            if event is None:
                _LOGGER.debug("Ignoring an alarm event that makes no sense: %s", body)
                continue
            _LOGGER.debug("Alarm event: %s", event)
            yield event

    # ------------------------------------------------------------------
    # Low-level send / receive
    # ------------------------------------------------------------------

    async def _request(
        self, msg_id: int, body: dict, timeout: float | None = None
    ) -> dict:
        """Send a request and return its reply (always the request id + 1).

        Pushes and replies to other messages may be interleaved and are skipped.
        After a timeout the connection is closed: the late reply would otherwise
        be taken for the answer to the next request of the same kind.
        """
        await self._send(msg_id, body)
        try:
            async with asyncio.timeout(timeout or _REPLY_TIMEOUT):
                while True:
                    reply_id, reply = await self._recv()
                    if reply_id == msg_id + 1:
                        return reply
                    _LOGGER.debug(
                        "Ignoring cmd=%d while waiting for %d", reply_id, msg_id + 1
                    )
        except TimeoutError:
            await self.close()
            raise

    async def _send(self, msg_id: int, body: dict) -> None:
        if self._writer is None:
            raise ConnectionError("Not connected")
        # Payload: JSON body + newline terminator (device convention)
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\x0a\x00"
        header = struct.pack(
            _HEADER_FMT,
            _MAGIC,
            _REQ_BYTE,
            self._session_id,
            self._seq,
            msg_id,
            len(payload),
        )
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        self._writer.write(header + payload)
        await self._writer.drain()

    async def _recv(self) -> tuple[int, dict]:
        if self._reader is None:
            raise ConnectionError("Not connected")
        try:
            header_raw = await self._reader.readexactly(_HEADER_SIZE)
            magic, _resp_byte, _sid, _seq, msg_id, length = struct.unpack(
                _HEADER_FMT, header_raw
            )
            if magic != _MAGIC:
                raise XMEyeProtocolError(f"Unexpected magic byte: {magic:#x}")
            if length > _MAX_BODY:
                raise XMEyeProtocolError(f"Body too large: {length} bytes")
            raw = await self._reader.readexactly(length)
        except asyncio.IncompleteReadError as exc:
            raise ConnectionError("Connection closed by device") from exc

        body: object = {}
        if raw := raw.rstrip(b"\x00\x0a"):
            try:
                body = json.loads(raw.decode("utf-8", "replace"))
            except ValueError as exc:
                _LOGGER.debug("Failed to parse JSON body (cmd=%d): %s | raw=%r", msg_id, exc, raw[:120])

        return msg_id, body if isinstance(body, dict) else {}
