"""Per-channel control switches: detection (motion/human/face), recording, privacy."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from . import XMEyeConfigEntry
from .const import SIGNAL_NEW_CHANNEL
from .coordinator import XMEyeCoordinator
from .entity import XMEyeEntity

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class XMEyeSwitchDescription(SwitchEntityDescription):
    kind: str  # "motion" | "human" | "face" | "recording" | "privacy"


# Detection switches — created only when the device reports support for the kind.
_DETECT_SWITCHES: tuple[XMEyeSwitchDescription, ...] = (
    XMEyeSwitchDescription(
        key="motion_detection", translation_key="motion_detection",
        kind="motion", icon="mdi:motion-sensor",
    ),
    XMEyeSwitchDescription(
        key="human_detection", translation_key="human_detection",
        kind="human", icon="mdi:human",
    ),
    XMEyeSwitchDescription(
        key="face_detection", translation_key="face_detection",
        kind="face", icon="mdi:face-recognition",
    ),
)
_RECORDING = XMEyeSwitchDescription(
    key="recording", translation_key="recording", kind="recording", icon="mdi:record-circle",
)
_PRIVACY = XMEyeSwitchDescription(
    key="privacy", translation_key="privacy", kind="privacy", icon="mdi:eye-off",
)


def _descriptions_for_channel(
    coordinator: XMEyeCoordinator, channel: int
) -> list[XMEyeSwitchDescription]:
    return [
        *(d for d in _DETECT_SWITCHES if coordinator.detect_supported(d.kind, channel)),
        _RECORDING,
        _PRIVACY,
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: XMEyeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: XMEyeCoordinator = entry.runtime_data
    added: set[tuple[int, str]] = set()

    @callback
    def _add_missing(_channel: int | None = None) -> None:
        # Detection switches are gated on capabilities the device reports after
        # login, which for a slow or offline device happens after this setup.
        new: list[XMEyeSwitch] = []
        for ch in sorted(coordinator.connected_channels):
            for desc in _descriptions_for_channel(coordinator, ch):
                if (ch, desc.key) not in added:
                    added.add((ch, desc.key))
                    new.append(XMEyeSwitch(coordinator, ch, desc))
        if new:
            async_add_entities(new)

    _add_missing()
    entry.async_on_unload(coordinator.async_add_listener(_add_missing))
    entry.async_on_unload(
        async_dispatcher_connect(
            hass, SIGNAL_NEW_CHANNEL.format(entry.entry_id), _add_missing
        )
    )


class XMEyeSwitch(XMEyeEntity, SwitchEntity, RestoreEntity):
    """A per-channel control switch (detection / recording / privacy)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: XMEyeCoordinator,
        channel: int,
        description: XMEyeSwitchDescription,
    ) -> None:
        super().__init__(coordinator)
        self._channel = channel
        self._description = description
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.entry.entry_id}_ch{channel}_{description.key}"
        self._attr_translation_placeholders = {"channel": str(channel + 1)}

    @property
    def available(self) -> bool:
        if not self._coordinator.connected:
            return False
        kind = self._description.kind
        if kind == "privacy":
            return True  # HA-side state, always actionable while connected
        if kind == "recording":
            return self._coordinator.recording_on(self._channel) is not None
        return self._coordinator.detect_enabled(kind, self._channel) is not None

    @property
    def is_on(self) -> bool | None:
        kind = self._description.kind
        if kind == "privacy":
            return self._channel in self._coordinator.private_channels
        if kind == "recording":
            return self._coordinator.recording_on(self._channel)
        return self._coordinator.detect_enabled(kind, self._channel)

    async def async_turn_on(self, **kwargs) -> None:
        await self._apply(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._apply(False)

    async def _apply(self, on: bool) -> None:
        kind = self._description.kind
        try:
            if kind == "privacy":
                await self._coordinator.async_set_privacy(self._channel, on)
            elif kind == "recording":
                await self._coordinator.async_set_recording_on(self._channel, on)
            else:
                await self._coordinator.async_set_detect_enabled(kind, self._channel, on)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error(
                "Failed to set %s ch%d to %s: %s",
                self._description.key, self._channel + 1, on, err,
            )

    @property
    def extra_restore_state_data(self) -> RestoredExtraData | None:
        # The state alone is not enough: it is "unavailable" when the device is
        # offline at shutdown, which would silently end privacy mode.
        if self._description.kind != "privacy":
            return None
        return RestoredExtraData({"private": bool(self.is_on)})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Privacy is HA-side state — restore it across restarts so the camera stays
        # hidden (the device already persists ClosedRecord on its own).
        if self._description.kind == "privacy":
            if (extra := await self.async_get_last_extra_data()) is not None:
                private = extra.as_dict().get("private") is True
            else:
                last = await self.async_get_last_state()
                private = last is not None and last.state == "on"
            if private:
                self._coordinator.private_channels.add(self._channel)
                # Camera entities were initialized before this restore ran;
                # refresh them so availability/WebRTC providers follow privacy.
                self._coordinator.notify_listeners()
                self.async_write_ha_state()
