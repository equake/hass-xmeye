"""Shared fixtures."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from custom_components.xmeye import client as client_module, coordinator

from .fake_device import FakeDevice


@pytest.fixture(autouse=True)
def _enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from this repository."""


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_REPLY_TIMEOUT", 0.3)
    monkeypatch.setattr(client_module, "_PTZ_ACK_TIMEOUT", 0.1)
    monkeypatch.setattr(client_module, "_REBOOT_TIMEOUT", 0.3)
    monkeypatch.setattr(coordinator, "_RECHECK_DELAY", 0.01)
    monkeypatch.setattr(coordinator, "RECONNECT_DELAY", 0.05)


@pytest.fixture
async def device(socket_enabled: None) -> AsyncIterator[FakeDevice]:
    fake = FakeDevice()
    await fake.start()
    yield fake
    await fake.stop()
