"""
standby.py -- Keeps Wi-Fi ready while the camera is used over USB.

When the cable is pulled, the picture can only go on over Wi-Fi if the camera
is on the network at that moment. While USB is in use this checks that now and
then. A camera that is not there is put back on the Wi-Fi over Bluetooth,
without touching the USB picture.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Optional

from gomaxwebcam.transport_manager import ManagerState, TransportManager

log = logging.getLogger("gomaxwebcam.standby")

TICK_S = 1.0
SETTLE_S = 5.0  # Let the USB picture start before doing anything else
CHECK_INTERVAL_S = 30.0
#: Pauses between Bluetooth attempts that did not help
RETRY_PAUSES_S = (120.0, 600.0)

READY, PREPARING, UNAVAILABLE = "ready", "preparing", "unavailable"


class WifiStandby:
    """Watches whether the camera could go on over Wi-Fi.

    Args:
        manager: Its ``wifi_standby`` is kept up to date for the dashboard.
        join_wifi: Puts the camera on the Wi-Fi over Bluetooth and returns
            True if it then answers. None when Bluetooth may not be used.
    """

    def __init__(
        self, manager: TransportManager, join_wifi: Optional[Callable[[], Awaitable[bool]]] = None,
    ) -> None:
        self._manager = manager
        self._join_wifi = join_wifi
        self._was_on_usb = False
        self._failures = 0
        self._next_check = 0.0
        self._next_join = 0.0

    async def run(self) -> None:
        while True:
            await asyncio.sleep(TICK_S)
            try:
                await self.step(asyncio.get_running_loop().time())
            except Exception:
                log.exception("Checking Wi-Fi failed")

    async def step(self, now: float) -> None:
        manager = self._manager
        wifi = manager.registered_transports.get("COHN")
        usb = manager.active_transport if manager.active_transport_name == "USB" else None
        if wifi is None or getattr(wifi, "has_credentials", False) is not True:
            manager.wifi_standby = ""
            return
        if usb is not None and usb.is_streaming:
            if not self._was_on_usb:
                self._was_on_usb, self._failures = True, 0
                self._next_check, self._next_join = now + SETTLE_S, 0.0
            if now >= self._next_check:
                self._next_check = now + CHECK_INTERVAL_S
                await self._check(wifi, now)
            return
        if manager.state in (ManagerState.FAILING_OVER, ManagerState.ACTIVE) and usb is not None:
            return  # Being sorted out right now
        was_on_usb, self._was_on_usb = self._was_on_usb, False
        known, manager.wifi_standby = manager.wifi_standby, ""
        # A camera that was on the Wi-Fi a moment ago and is not now has been
        # switched off. Waking it again would only annoy.
        if was_on_usb and not known and manager.state == ManagerState.RECOVERING:
            log.info("USB is gone and the camera is not on the Wi-Fi; asking it over Bluetooth")
            await self._join(now)
            manager.wifi_standby = ""

    async def _check(self, wifi, now: float) -> None:
        if await wifi.answers():
            if self._manager.wifi_standby != READY:
                log.info("Wi-Fi is ready to take over from USB")
            self._manager.wifi_standby, self._failures = READY, 0
        elif now >= self._next_join:
            await self._join(now)
        else:
            self._manager.wifi_standby = UNAVAILABLE

    async def _join(self, now: float) -> None:
        if self._join_wifi is None:
            self._manager.wifi_standby = UNAVAILABLE
            return
        self._manager.wifi_standby = PREPARING
        joined = False
        try:
            joined = await self._join_wifi()
        finally:
            self._manager.wifi_standby = READY if joined else UNAVAILABLE
            if not joined:
                self._next_join = now + RETRY_PAUSES_S[min(self._failures, len(RETRY_PAUSES_S) - 1)]
                self._failures += 1
