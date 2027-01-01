"""Coordinator for XMEye/Sofia alarm integration."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from functools import partial
from typing import Any, TypeVar

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .client import AlarmEvent, XMEyeAuthError, XMEyeClient, XMEyeCommandError
from .const import (
    CONF_CHANNEL_COUNT,
    CONF_DEVICE_TYPE,
    CONF_MOTION_CLEAR_DELAY,
    CONF_NAME_DETECT,
    CONF_NAME_GENERAL,
    CONF_NAME_RECORD,
    CONF_NAME_STORAGE,
    CONF_NAME_SYSFUNCTION,
    CONF_STORAGE_REFRESH_INTERVAL,
    DEFAULT_MOTION_CLEAR_DELAY,
    DEFAULT_STORAGE_REFRESH_INTERVAL,
    DETECT_KINDS,
    DOMAIN,
    MAX_STORAGE_REFRESH_INTERVAL,
    MIN_SNAPSHOT_BYTES,
    MIN_STORAGE_REFRESH_INTERVAL,
    RECONNECT_DELAY,
    RECORD_MODE_OFF,
    RECORD_MODE_SCHEDULE,
    RET_OK,
    SIGNAL_NEW_CHANNEL,
)
from .go2rtc_client import Go2RTCClient

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")

_CHANNEL_RECHECK_INTERVAL = timedelta(minutes=5)

# How long platform setup waits for the first login's data fetches so entities
# register a complete DeviceInfo (serial/firmware/model) in the device registry.
_INITIAL_DATA_TIMEOUT = 5.0

# Some firmwares take a moment to report a changed setting.
_RECHECK_DELAY = 1.0

# Event types whose Stop is debounced. Discrete/physical events are excluded.
_DEBOUNCED_EVENTS = {"MotionDetect", "CrossLineDetection", "PEAAlarm"}

# Best-effort decode of StorageInfo partition fields (reverse-engineered; only the
# normal value 0 has been observed). Unknown codes are logged at debug and fall back
# to a generic label / the "error" state, so the enum never trusts an unverified code.
_HDD_DRIVER_TYPES = {0: "read_write", 1: "read_only", 2: "redundant", 3: "snapshot"}
_KNOWN_HDD_STATUS = {0}

# Some IPC/DVR firmwares use different names for the same alarm event type.
# Normalize them to the canonical names used in binary_sensor.py so that
# sensors fire regardless of which firmware variant sent the event.
_EVENT_ALIASES: dict[str, str] = {
    "VideoMotion": "MotionDetect",              # IPC firmware variant
    "Motion": "MotionDetect",                   # rare short form
    "appEventHumanDetectAlarm": "MotionDetect", # AI human-detect on XMEye IPC/NVR
    "FaceDetect": "MotionDetect",               # face-detect on HVR/NVR firmware
    "VideoLoss": "VideoLost",                   # some firmwares spell it without 't'
    "BlindDetect": "HideAlarm",                 # alternate name for video blind/tamper
    "LocalAlarm": "AlarmLocal",                 # alternate order seen on some DVRs
}


class XMEyeCoordinator:
    """Manages the persistent connection to one XMEye/Sofia device.

    All platforms register listeners here. Alarm events arrive via the
    persistent connection; one-shot commands (PTZ, config get/set, reboot)
    use short-lived secondary connections via async_run_command().
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry

        # Persisted across reconnects
        self.channel_count: int = entry.data.get(CONF_CHANNEL_COUNT, 1)
        self.device_type: str = entry.data.get(CONF_DEVICE_TYPE, "XMEye Device")
        self.connected: bool = False

        # (channel_index, event_type_string) → True/False
        self.states: dict[tuple[int, str], bool] = {}

        # Cached device & storage info (populated after first login)
        self.device_info_cache: dict[str, str | None] = {}
        self.storage_cache: list[dict[str, Any]] = []

        # Per-channel control state, fetched on connect (and after writes).
        # detect_cache: {kind -> list-of-dicts per channel}; record_cache: list per channel.
        self.detect_cache: dict[str, list] = {}
        self.record_cache: list[dict[str, Any]] = []
        self.system_function: dict[str, Any] = {}
        # Channels the user has put in privacy mode (HA-side): camera hidden + not recording.
        self.private_channels: set[int] = set()
        # RecordMode to restore when leaving privacy / turning recording back on.
        self._record_restore: dict[int, str] = {}

        # Channels confirmed to have a camera connected.
        # Populated by HTTP probe at startup; updated by events and periodic recheck.
        self.connected_channels: set[int] = set()

        # Channel titles (names) from ChannelTitle config (cmd 1048).
        # Index N = name of channel N. Populated after first login.
        self.channel_titles: list[str] = []

        self._listeners: list[Callable[[], None]] = []
        self._task: asyncio.Task | None = None
        # Set when the device rejects our credentials. Nothing may contact the
        # device again until the entry is reloaded: repeated bad logins can
        # lock the account on the DVR.
        self.auth_failed = False
        self._setting_up = False
        self._command_lock = asyncio.Lock()
        # Set once the first connection attempt fetched its data or failed.
        self._initial_data_ready = asyncio.Event()
        self._unsub_refresh: Callable[[], None] | None = None
        self._unsub_channel_check: Callable[[], None] | None = None
        # Pending debounce timers: (channel, event_type) → unsub callable
        self._clear_unsubs: dict[tuple[int, str], Callable[[], None]] = {}
        # Shared HTTP client to whichever go2rtc this HA talks to. Camera
        # entities use it to register the multi-source streams that let
        # H.265-only channels play in browsers without HEVC. The endpoint is
        # resolved lazily on first use.
        self.go2rtc_client: Go2RTCClient | None = Go2RTCClient(hass)
        # Camera streams detected as H.265, keyed by (channel, stream) with
        # stream 0 = main entity, 1 = sub-stream entity → True when go2rtc is
        # transcoding them, False when it is not reachable. Drives the repair
        # issues and diagnostics.
        self.h265_channels: dict[tuple[int, int], bool] = {}
        # Per-entity stream probe results, same keys, for diagnostics only.
        self.stream_info: dict[tuple[int, int], dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_setup(self) -> None:
        # A login rejection during setup is reported via ConfigEntryAuthFailed
        # below, which already starts the reauth flow.
        self._setting_up = True
        # Log in first: the HTTP channel probe below sends the credentials once
        # per channel, which must not happen if the device rejects them.
        self._task = self.hass.async_create_background_task(
            self._connection_loop(),
            name=f"xmeye_{self.entry.entry_id}",
            eager_start=True,
        )
        # Platform setup runs right after this returns and snapshots the
        # coordinator's caches into the device registry and entity layout.
        # Waiting briefly for the first login's fetches avoids creating the
        # device without serial/firmware on slower links. Offline devices fall
        # through once the first attempt fails or the timeout expires; later
        # fetches sync the registry.
        try:
            async with asyncio.timeout(_INITIAL_DATA_TIMEOUT):
                await self._initial_data_ready.wait()
        except TimeoutError:
            _LOGGER.debug(
                "Initial data not ready for %s after %.0fs — continuing setup",
                self.entry.data[CONF_HOST],
                _INITIAL_DATA_TIMEOUT,
            )
        if not self.auth_failed:
            # Runs before async_forward_entry_setups() so platforms can use
            # connected_channels to create only the relevant entities.
            await self._detect_connected_channels()
        if self.auth_failed:
            await self.async_shutdown()
            raise ConfigEntryAuthFailed(
                f"Credentials rejected by {self.entry.data[CONF_HOST]}"
            )
        interval = int(self.entry.options.get(
            CONF_STORAGE_REFRESH_INTERVAL, DEFAULT_STORAGE_REFRESH_INTERVAL
        ))
        interval = max(MIN_STORAGE_REFRESH_INTERVAL, min(MAX_STORAGE_REFRESH_INTERVAL, interval))
        self._unsub_refresh = async_track_time_interval(
            self.hass,
            self._async_refresh_storage,
            timedelta(seconds=interval),
        )
        self._unsub_channel_check = async_track_time_interval(
            self.hass,
            self._async_recheck_channels,
            _CHANNEL_RECHECK_INTERVAL,
        )
        self._setting_up = False

    def _cancel_periodic_tasks(self) -> None:
        if self._unsub_channel_check:
            self._unsub_channel_check()
            self._unsub_channel_check = None
        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

    @callback
    def _handle_auth_failure(self, err: XMEyeAuthError) -> None:
        """Stop all traffic to the device and ask the user for new credentials."""
        if self.auth_failed:
            return
        self.auth_failed = True
        _LOGGER.error(
            "Authentication failed for %s - not retrying until reauthenticated: %s",
            self.entry.data[CONF_HOST],
            err,
        )
        self._cancel_periodic_tasks()
        if self._task is not None and self._task is not asyncio.current_task():
            self._task.cancel()
        self._mark_disconnected()
        if not self._setting_up:
            self.entry.async_start_reauth(self.hass)

    def _cancel_clear_timers(self) -> None:
        for unsub in self._clear_unsubs.values():
            unsub()
        self._clear_unsubs.clear()

    @callback
    def _mark_disconnected(self) -> None:
        """Forget alarm states too: their Stop may be lost with the connection."""
        self.connected = False
        self._cancel_clear_timers()
        self.states.clear()
        self._notify_listeners()

    async def async_shutdown(self) -> None:
        self._cancel_clear_timers()
        self._cancel_periodic_tasks()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOGGER.debug("Connection task had failed", exc_info=True)
            self._task = None
        if self.go2rtc_client is not None:
            await self.go2rtc_client.close()
            self.go2rtc_client = None

    # ------------------------------------------------------------------
    # Shared DeviceInfo (used by all entity platforms)
    # ------------------------------------------------------------------

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.entry_id)},
            name=self.device_type or "XMEye Device",
            manufacturer="Xiongmai / XMEye",
            model=self.device_info_cache.get("model") or self.device_type,
            sw_version=self.device_info_cache.get("firmware"),
            serial_number=self.device_info_cache.get("serial"),
        )

    # ------------------------------------------------------------------
    # Listener registration
    # ------------------------------------------------------------------

    def async_add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a state-change listener; returns a removal callable."""
        self._listeners.append(callback)

        def _remove() -> None:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

        return _remove

    def _notify_listeners(self) -> None:
        # Copy: a listener may add entities, which register listeners of their own.
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:
                _LOGGER.exception("Error in listener callback")

    def notify_listeners(self) -> None:
        """Notify entities after an out-of-band state change (e.g. privacy restore)."""
        self._notify_listeners()

    # ------------------------------------------------------------------
    # Command execution (short-lived secondary connection)
    # ------------------------------------------------------------------

    async def async_run_command(
        self, fn: Callable[[XMEyeClient], Awaitable[_T]]
    ) -> _T:
        """Open a short-lived authenticated connection, run fn(client), close.

        Serialised by _command_lock so concurrent callers queue up safely.
        Raises XMEyeAuthError without connecting once credentials were rejected.
        """
        host = self.entry.data[CONF_HOST]
        port = self.entry.data[CONF_PORT]
        username = self.entry.data[CONF_USERNAME]
        password = self.entry.data[CONF_PASSWORD]

        async with self._command_lock:
            # Checked under the lock so queued callers see an earlier rejection.
            if self.auth_failed:
                raise XMEyeAuthError("Credentials rejected; reauthentication required")
            try:
                async with XMEyeClient(host, port, username, password) as client:
                    return await fn(client)
            except XMEyeAuthError as err:
                self._handle_auth_failure(err)
                raise

    # ------------------------------------------------------------------
    # Config helpers (used by switch.py)
    # ------------------------------------------------------------------

    async def async_get_channel_titles(self) -> list[str]:
        """Fetch channel titles from the device via cmd 1048.

        Returns a list where index N is the name of channel N.
        Used to map camera names (e.g. 'Externa') to channel indices.
        """
        async def _get(client: XMEyeClient) -> list[str]:
            return await client.channel_title()

        return await self.async_run_command(_get)

    # ------------------------------------------------------------------
    # Per-channel controls (detection / recording / privacy)
    # ------------------------------------------------------------------

    async def _fetch_system_function(self, client: XMEyeClient) -> None:
        self.system_function = await client.ability_get(CONF_NAME_SYSFUNCTION)

    async def _fetch_detect(self, client: XMEyeClient, subkey: str) -> None:
        """Cache one Detect sub-list (the whole Detect block is ~155 KB)."""
        ret, val = await client.config_get_raw(f"{CONF_NAME_DETECT}.{subkey}")
        if ret in RET_OK and isinstance(val, list):
            self.detect_cache[subkey] = val
        else:
            self.detect_cache.pop(subkey, None)

    async def _fetch_record(self, client: XMEyeClient) -> None:
        rec = await client.config_get(CONF_NAME_RECORD)
        self.record_cache = rec if isinstance(rec, list) else []

    async def _write_config(
        self,
        client: XMEyeClient,
        name: str,
        value: object,
        applied: Callable[[object], bool],
    ) -> None:
        """Write a config block and read it back until ``applied`` accepts it.

        Some devices answer that a change was made and ignore it.
        """
        if await client.config_set(name, value):
            _LOGGER.warning(
                "%s was saved on %s but only takes effect after a restart",
                name,
                self.entry.data[CONF_HOST],
            )
            return
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(_RECHECK_DELAY)
            ret, now = await client.config_get_raw(name)
            if ret in RET_OK and applied(now):
                return
        raise XMEyeCommandError(name)

    def detect_supported(self, kind: str, channel: int) -> bool:
        """True if this detection kind is usable for the channel on this device."""
        subkey, cap = DETECT_KINDS[kind]
        alarm = self.system_function.get("AlarmFunction", {}) if self.system_function else {}
        # If capabilities were read, require the flag; otherwise fall back to shape.
        if alarm and not alarm.get(cap, False):
            return False
        block = self.detect_cache.get(subkey)
        return (
            isinstance(block, list)
            and channel < len(block)
            and isinstance(block[channel], dict)
            and "Enable" in block[channel]
        )

    def detect_enabled(self, kind: str, channel: int) -> bool | None:
        subkey, _cap = DETECT_KINDS[kind]
        block = self.detect_cache.get(subkey) or []
        if channel < len(block) and isinstance(block[channel], dict):
            return bool(block[channel].get("Enable"))
        return None

    async def async_set_detect_enabled(self, kind: str, channel: int, enabled: bool) -> None:
        """Toggle a detection kind for one channel via the per-channel Detect section.

        GET the whole per-channel sub-section, change only Enable, SET it back — the
        full Detect block is ~155 KB and times out, and rebuilding would wipe the
        sensitivity/region masks.
        """
        subkey, _cap = DETECT_KINDS[kind]
        name = f"{CONF_NAME_DETECT}.{subkey}.[{channel}]"

        async def _set(client: XMEyeClient) -> None:
            ret, cfg = await client.config_get_raw(name)
            if ret not in RET_OK or not isinstance(cfg, dict):
                raise XMEyeCommandError(name, ret)
            # Written back in the type the firmware uses: some have 0/1.
            cfg["Enable"] = (
                int(enabled) if type(cfg.get("Enable")) is int else enabled
            )
            await self._write_config(
                client,
                name,
                cfg,
                lambda now: isinstance(now, dict)
                and bool(now.get("Enable")) == enabled,
            )
            block = self.detect_cache.get(subkey, [])
            if channel < len(block) and isinstance(block[channel], dict):
                block[channel]["Enable"] = enabled

        await self.async_run_command(_set)
        self._notify_listeners()

    def record_mode(self, channel: int) -> str | None:
        if channel < len(self.record_cache):
            return self.record_cache[channel].get("RecordMode")
        return None

    def recording_on(self, channel: int) -> bool | None:
        mode = self.record_mode(channel)
        return None if mode is None else mode != RECORD_MODE_OFF

    async def async_set_record_mode(self, channel: int, mode: str) -> None:
        """Set RecordMode for one channel (GET the Record list, change one, SET)."""
        async def _set(client: XMEyeClient) -> None:
            def mode_of(value: object) -> str | None:
                if (
                    isinstance(value, list)
                    and channel < len(value)
                    and isinstance(value[channel], dict)
                ):
                    return value[channel].get("RecordMode")
                return None

            ret, rec = await client.config_get_raw(CONF_NAME_RECORD)
            if ret not in RET_OK or mode_of(rec) is None:
                raise XMEyeCommandError(CONF_NAME_RECORD, ret)
            rec[channel]["RecordMode"] = mode
            await self._write_config(
                client, CONF_NAME_RECORD, rec, lambda now: mode_of(now) == mode
            )
            self.record_cache = rec

        await self.async_run_command(_set)
        self._notify_listeners()

    async def async_set_recording_on(self, channel: int, on: bool) -> None:
        """Recording switch: ON restores the remembered mode, OFF closes recording."""
        if on:
            mode = self._record_restore.get(channel, RECORD_MODE_SCHEDULE)
            await self.async_set_record_mode(channel, mode)
            self._record_restore.pop(channel, None)
            return
        current = self.record_mode(channel)
        await self.async_set_record_mode(channel, RECORD_MODE_OFF)
        if current and current != RECORD_MODE_OFF:
            self._record_restore[channel] = current

    async def async_set_privacy(self, channel: int, private: bool) -> None:
        """HA-side privacy: stop recording + hide the camera entity (no device encode lever)."""
        if private:
            self.private_channels.add(channel)
        else:
            self.private_channels.discard(channel)
        # The camera is hidden or shown even if the recording cannot be changed.
        self._notify_listeners()
        await self.async_set_recording_on(channel, not private)

    # ------------------------------------------------------------------
    # Channel detection (which slots have a camera connected)
    # ------------------------------------------------------------------

    async def _probe_channel_http(
        self,
        session: aiohttp.ClientSession,
        host: str,
        user: str,
        pwd: str,
        channel: int,
    ) -> bool:
        """Return True if a real JPEG frame is served for this channel."""
        if self.auth_failed:
            return False
        ch1 = channel + 1
        url = (
            f"http://{host}/webcapture.jpg"
            f"?command=snap&channel={ch1}&user={user}&password={pwd}"
        )
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                data = await resp.read()
                return data[:3] == b"\xff\xd8\xff" and len(data) > MIN_SNAPSHOT_BYTES
        except Exception:  # noqa: BLE001
            return False

    async def _detect_connected_channels(self) -> None:
        """Probe all channels concurrently and populate connected_channels.

        Falls back to all channels if HTTP is not available on the device.
        """
        host = self.entry.data[CONF_HOST]
        user = self.entry.data[CONF_USERNAME]
        pwd = self.entry.data[CONF_PASSWORD]

        async with aiohttp.ClientSession() as session:
            results = await asyncio.gather(
                *[
                    self._probe_channel_http(session, host, user, pwd, ch)
                    for ch in range(self.channel_count)
                ],
                return_exceptions=True,
            )

        found = {ch for ch, ok in enumerate(results) if ok is True}
        if found:
            # Merge: alarm events may already have confirmed other channels.
            self.connected_channels |= found
            _LOGGER.debug(
                "Connected channels on %s: %s",
                host,
                sorted(ch + 1 for ch in found),
            )
        else:
            # HTTP snapshot not available — assume all channels have cameras.
            self.connected_channels = set(range(self.channel_count))
            _LOGGER.debug(
                "Channel probe failed for %s — assuming all %d channels connected",
                host,
                self.channel_count,
            )

    async def _async_recheck_channels(self, _now: object = None) -> None:
        """Periodically probe channels not yet confirmed, dispatch signal for new ones."""
        if self.auth_failed:
            return
        unchecked = sorted(set(range(self.channel_count)) - self.connected_channels)
        if not unchecked:
            return

        host = self.entry.data[CONF_HOST]
        user = self.entry.data[CONF_USERNAME]
        pwd = self.entry.data[CONF_PASSWORD]

        async with aiohttp.ClientSession() as session:
            results = await asyncio.gather(
                *[self._probe_channel_http(session, host, user, pwd, ch) for ch in unchecked],
                return_exceptions=True,
            )

        if self.auth_failed:
            return
        for ch, ok in zip(unchecked, results, strict=False):
            # An alarm event may have confirmed this channel while the HTTP
            # probes were in flight; only announce genuinely new channels.
            if ok is True and ch not in self.connected_channels:
                self.connected_channels.add(ch)
                _LOGGER.debug("New camera detected on channel %d", ch + 1)
                async_dispatcher_send(
                    self.hass,
                    SIGNAL_NEW_CHANNEL.format(self.entry.entry_id),
                    ch,
                )

    # ------------------------------------------------------------------
    # Storage refresh (periodic + initial)
    # ------------------------------------------------------------------

    async def _async_refresh_storage(self, _now: object = None) -> None:
        """Fetch storage info via a short-lived connection and notify listeners."""
        try:
            await self.async_run_command(self._fetch_storage)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Storage refresh failed (device may be offline)")
        else:
            self._notify_listeners()

    async def _fetch_storage(self, client: XMEyeClient) -> None:
        # Storage is runtime info via SystemInfo (cmd 1020); ConfigGet (1042) returns Ret=607.
        raw = await client.system_info(CONF_NAME_STORAGE)
        disks = [d for d in (raw if isinstance(raw, list) else [raw]) if isinstance(d, dict)]
        if disks:
            # Keep zero-capacity entries too: they surface as the "no_disk" status.
            self.storage_cache = [self._parse_storage_entry(d) for d in disks]
            return
        _LOGGER.debug(
            "HDD info not available on %s (queried %s via SystemInfo)",
            self.entry.data.get("host", "device"),
            CONF_NAME_STORAGE,
        )

    @staticmethod
    def _parse_storage_entry(disk: dict) -> dict[str, Any]:
        """Map one physical disk (a SystemInfo StorageInfo entry) to sensor fields.

        Spaces are hex strings in MB (e.g. ``"0x001D1C11"``); older firmwares may send
        plain ints. Each disk holds a ``Partition`` list with TotalSpace/RemainSpace.
        Capacity and ``IsCurrent`` are reliable; the ``Status``/``DirverType`` ints are
        best-effort (see _HDD_DRIVER_TYPES / _KNOWN_HDD_STATUS).
        """
        def to_mb(val: object) -> int:
            if isinstance(val, str):
                val = val.strip()
                try:
                    return int(val, 16) if val.lower().startswith("0x") else int(val or 0)
                except ValueError:
                    return 0
            if isinstance(val, (int, float)):
                return int(val)
            return 0

        def clean_time(val: object) -> str | None:
            text = str(val or "").strip()
            return None if not text or text.startswith("0000-00-00") else text

        partitions = disk.get("Partition") or []
        total_mb = sum(to_mb(p.get("TotalSpace", 0)) for p in partitions)
        remain_mb = sum(to_mb(p.get("RemainSpace", 0)) for p in partitions)
        used_mb = max(total_mb - remain_mb, 0)

        sized = [p for p in partitions if to_mb(p.get("TotalSpace", 0)) > 0]
        for part in sized:
            code = int(part.get("Status", 0) or 0)
            if code not in _KNOWN_HDD_STATUS:
                _LOGGER.debug("Unknown HDD partition Status=%s (treated as error)", code)
        has_fault = any(int(p.get("Status", 0) or 0) != 0 for p in sized)

        if total_mb == 0:
            status = "no_disk"
        elif has_fault:
            status = "error"
        elif remain_mb == 0:
            status = "full"  # full and recycling — normal DVR overwrite mode
        else:
            status = "ok"

        # Details come from the partition currently being recorded to (else first sized).
        current = next(
            (p for p in partitions if p.get("IsCurrent")),
            sized[0] if sized else {},
        )
        driver_type = int(current.get("DirverType", 0) or 0)

        return {
            "name": disk.get("ModelNumber") or disk.get("SerialNumber") or "HDD",
            "status": status,
            "total_gb": round(total_mb / 1024, 1),
            "used_gb": round(used_mb / 1024, 1),
            "free_gb": round(remain_mb / 1024, 1),
            "used_pct": round(used_mb / total_mb * 100, 1) if total_mb else None,
            "model": disk.get("ModelNumber") or None,
            "serial": disk.get("SerialNumber") or None,
            "partition_count": len(partitions),
            "read_write": _HDD_DRIVER_TYPES.get(driver_type, f"type_{driver_type}"),
            "driver_type": driver_type,
            "status_code": int(current.get("Status", 0) or 0),
            "is_recording": bool(current.get("IsCurrent")),
            "oldest_record": clean_time(current.get("OldStartTime")),
            "newest_record": clean_time(current.get("NewEndTime")),
        }

    # ------------------------------------------------------------------
    # Connection loop
    # ------------------------------------------------------------------

    async def _connection_loop(self) -> None:
        while True:
            try:
                await self._run_once()
            except asyncio.CancelledError:
                raise
            except XMEyeAuthError as err:
                self._handle_auth_failure(err)
                self._initial_data_ready.set()
                return
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "XMEye connection lost for %s: %s - retrying in %ds",
                    self.entry.data[CONF_HOST],
                    err,
                    RECONNECT_DELAY,
                )

            self._initial_data_ready.set()

            if self.connected:
                _LOGGER.warning(
                    "Disconnected from XMEye device %s",
                    self.entry.data[CONF_HOST],
                )
                self._mark_disconnected()

            await asyncio.sleep(RECONNECT_DELAY)

    async def _run_once(self) -> None:
        host = self.entry.data[CONF_HOST]
        port = self.entry.data[CONF_PORT]
        username = self.entry.data[CONF_USERNAME]
        password = self.entry.data[CONF_PASSWORD]

        client = XMEyeClient(host, port, username, password)
        try:
            await client.connect()
            login_info = await client.login()

            if login_info.channel_count != self.channel_count:
                self.channel_count = login_info.channel_count
            if login_info.device_type and login_info.device_type != self.device_type:
                self.device_type = login_info.device_type

            # Fetch device info and storage before entering the alarm loop
            try:
                await self._fetch_initial_data(client)
            finally:
                # Release platform setup even if a fetch raised; a later
                # reconnect syncs whatever is missing.
                self._initial_data_ready.set()

            if not self.connected:
                _LOGGER.info(
                    "Connected to XMEye device %s (%s)",
                    host,
                    login_info.device_type,
                )
            self.connected = True
            self._notify_listeners()

            await client.subscribe_alarms()

            keepalive_task = asyncio.create_task(
                self._keepalive_loop(client, login_info.keepalive_interval),
                name=f"xmeye_keepalive_{self.entry.entry_id}",
            )
            try:
                async for event in client.read_events():
                    self._handle_event(event)
            finally:
                keepalive_task.cancel()
                try:
                    await keepalive_task
                except asyncio.CancelledError:
                    pass
        finally:
            await client.close()

    async def _fetch_initial_data(self, client: XMEyeClient) -> None:
        """Read everything the entities need, one request at a time.

        All of it is optional. Some firmwares hang up on, or never answer, a name
        they do not know: the next request then needs a new connection.
        """
        info: dict[str, Any] = {}
        general: dict[str, Any] = {}

        async def _system_info(client: XMEyeClient) -> None:
            raw = await client.system_info("SystemInfo")
            if isinstance(raw, dict):
                info.update(raw)

        async def _general(client: XMEyeClient) -> None:
            # Nested: top-level keys are sub-sections (AdaptEncode, AutoLogin, …);
            # the device name lives inside the inner "General" sub-section.
            raw = await client.config_get(CONF_NAME_GENERAL)
            if isinstance(raw, dict):
                general.update(raw)
                if isinstance(inner := raw.get("General"), dict):
                    general.update(inner)

        async def _fetch(request: Callable[[XMEyeClient], Awaitable[None]]) -> None:
            try:
                await request(client)
            except (OSError, TimeoutError) as err:
                _LOGGER.debug("Optional request failed, reconnecting: %r", err)
                await client.close()
                await client.connect()
                await client.login()
            except Exception:
                _LOGGER.debug("Could not use an optional reply", exc_info=True)

        await _fetch(_system_info)
        await _fetch(_general)
        self._update_device_info(info, general)
        await _fetch(self._fetch_storage)
        await _fetch(self._fetch_channel_titles)
        await _fetch(self._fetch_system_function)
        for subkey, _cap in DETECT_KINDS.values():
            await _fetch(partial(self._fetch_detect, subkey=subkey))
        await _fetch(self._fetch_record)

    def _update_device_info(
        self, info: dict[str, Any], general: dict[str, Any]
    ) -> None:
        """Populate device_info_cache.

        Firmware/serial/hardware live in SystemInfo (cmd 1020), NOT in the General
        config (cmd 1042) — General only carries the friendly device name (MachineName).
        """
        if not info and not general:
            return  # keep any previously cached values on transient failure

        # Model: hardware code + configured name, e.g. "NBD80X16S-KL (LocalHost)".
        # A transient SystemInfo failure leaves only MachineName ("LocalHost");
        # keep the previously known hardware-qualified model in that case.
        previous = self.device_info_cache
        hardware = info.get("HardWare")
        machine = general.get("MachineName")
        if hardware:
            model = f"{hardware} ({machine})" if machine else hardware
        elif machine and not previous.get("model"):
            model = machine
        else:
            model = previous.get("model") or self.device_type

        # Merge per field: never wipe a known value when only one query worked
        # (e.g. SystemInfo timed out but General answered, or vice versa).
        firmware = (
            info.get("SoftWareVersion") or info.get("Version")
            or general.get("Firmware") or general.get("Version")
            or previous.get("firmware")
        )
        serial = (
            info.get("SerialNo") or info.get("Serial")
            or general.get("SerialNo") or general.get("Serial")
            or previous.get("serial")
        )
        self.device_info_cache = {
            "firmware": firmware,
            "serial": serial,
            "model": model,
        }
        self._sync_device_registry()

    def _sync_device_registry(self) -> None:
        """Push a later device_info_cache update into HA's device registry.

        Entities only write DeviceInfo when they are added; a fetch that
        succeeds after setup (slow device, reconnect, device offline at boot)
        would otherwise never reach the device page.
        """
        registry = dr.async_get(self.hass)
        device = registry.async_get_device(
            identifiers={(DOMAIN, self.entry.entry_id)}
        )
        if device is None:
            return
        changes: dict[str, str] = {}
        if model := self.device_info_cache.get("model"):
            changes["model"] = model
        if firmware := self.device_info_cache.get("firmware"):
            changes["sw_version"] = firmware
        if serial := self.device_info_cache.get("serial"):
            changes["serial_number"] = serial
        if changes:
            registry.async_update_device(device.id, **changes)

    async def _fetch_channel_titles(self, client: XMEyeClient) -> None:
        """Fetch channel titles (cmd 1048) using the already-logged-in alarm client."""
        titles = await client.channel_title()
        if titles:
            self.channel_titles = titles
            _LOGGER.debug("Channel titles: %s", titles)

    def _handle_event(self, event: AlarmEvent) -> None:
        event_type = _EVENT_ALIASES.get(event.event_type, event.event_type)

        # Any event from a channel is proof that a camera is connected there.
        if event.channel not in self.connected_channels:
            self.connected_channels.add(event.channel)
            _LOGGER.debug("Camera on channel %d confirmed via alarm event", event.channel + 1)
            async_dispatcher_send(
                self.hass,
                SIGNAL_NEW_CHANNEL.format(self.entry.entry_id),
                event.channel,
            )

        key = (event.channel, event_type)

        if event.active:
            # Cancel any pending debounce clear so the sensor stays ON.
            if key in self._clear_unsubs:
                self._clear_unsubs.pop(key)()
            if not self.states.get(key):
                self.states[key] = True
                self._notify_listeners()
        elif event_type in _DEBOUNCED_EVENTS:
            # Delay the clear; ignore if sensor is already OFF or timer already running.
            delay = int(self.entry.options.get(CONF_MOTION_CLEAR_DELAY, DEFAULT_MOTION_CLEAR_DELAY))
            if delay > 0 and self.states.get(key) and key not in self._clear_unsubs:
                def _make_clear(k: tuple[int, str], d: int) -> None:
                    @callback
                    def _do_clear(_now: object) -> None:
                        self._clear_unsubs.pop(k, None)
                        if self.states.get(k):
                            self.states[k] = False
                            self._notify_listeners()
                    self._clear_unsubs[k] = async_call_later(self.hass, d, _do_clear)
                _make_clear(key, delay)
            elif delay == 0 and self.states.get(key):
                self.states[key] = False
                self._notify_listeners()
        else:
            # Non-debounced events (VideoLost, HideAlarm, etc.) clear immediately.
            if self.states.get(key):
                self.states[key] = False
                self._notify_listeners()

    async def _keepalive_loop(self, client: XMEyeClient, interval: int) -> None:
        # Margin against the device's own deadline.
        effective_interval = interval / 2
        try:
            while True:
                await asyncio.sleep(effective_interval)
                await client.keepalive()
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Keepalive error - main loop will handle reconnect")
