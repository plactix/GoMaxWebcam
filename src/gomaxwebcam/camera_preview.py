"""The camera's own preview, shown in the dashboard while the webcam is off.

A GoPro cannot record while it is a webcam, but outside webcam mode it sends a
preview that goes on during recordings. It runs only while somebody looks at
it, so that a camera nobody watches can cool down and sleep.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

import httpx

from gomaxwebcam.pipeline.decode import UDPDecoder

log = logging.getLogger("gomaxwebcam.camera_preview")

#: Cameras send the preview here. The HERO13 accepts another port but then sends nothing.
PREVIEW_PORT = 8554
#: Stop this long after the last request for a picture
IDLE_AFTER_S = 6.0
#: Ask again when no picture came for this long
SILENT_AFTER_S = 5.0
KEEP_ALIVE_INTERVAL_S = 3.0
RETRY_PAUSE_S = 2.0

NO_CAMERA = "The camera does not answer. Is it switched on?"
NO_PREVIEW = "This camera sends no picture while the webcam is off."
NO_PICTURE = "No picture has arrived yet. Another program may be using the camera's video, or a firewall blocks it."
ASLEEP = "The camera is asleep."


class CameraPreview:
    """Runs the preview on demand.

    Args:
        manager: TransportManager, which provides the connection for commands.
        port: UDP port to receive on. Real cameras only use the default.
    """

    def __init__(self, manager: Any, port: int = PREVIEW_PORT) -> None:
        self._manager = manager
        self._port = port
        self._task: Optional[asyncio.Task] = None
        self._wanted_at = 0.0
        self._frame: Any = None
        self._frame_at = 0.0
        self._camera_left = False
        #: The camera was sent to sleep; asking for pictures would wake it
        self.asleep = False
        #: Why there is no picture, fit to show to the user
        self.error = ""

    def watch(self) -> Any:
        """The newest picture, or None. Starts the preview if it is not running."""
        if not self._manager.suspended or self.asleep:
            return None
        self._wanted_at = time.monotonic()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="camera-preview")
        return self._frame

    def sleep(self) -> None:
        self.asleep, self.error, self._camera_left = True, ASLEEP, False

    def camera_answered(self, answered: bool) -> None:
        """Notice a camera that was switched on by hand after it slept."""
        if not answered:
            self._camera_left = True
        elif self._camera_left:
            self.wake()

    def wake(self) -> None:
        self.asleep = self._camera_left = False
        self.error = ""

    async def stop(self) -> None:
        """End the preview and free the port, before the webcam starts."""
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @property
    def _wanted(self) -> bool:
        return (self._manager.suspended and not self.asleep
                and time.monotonic() - self._wanted_at < IDLE_AFTER_S)

    def _on_frame(self, frame: Any) -> None:  # On the decoder's thread
        self._frame, self._frame_at = frame, time.monotonic()
        self.error = ""

    async def _run(self) -> None:
        client: Any = None
        decoder: Optional[UDPDecoder] = None
        try:
            while self._wanted:
                client = await self._manager.control_client()
                if client is None:
                    self.error = NO_CAMERA
                    await asyncio.sleep(RETRY_PAUSE_S)
                    continue
                if decoder is None or not decoder.is_running:
                    local = getattr(client, "ip_address", "") in ("127.0.0.1", "localhost")
                    decoder = UDPDecoder(
                        udp_port=self._port, width=0, height=0, on_frame=self._on_frame,
                        host="127.0.0.1" if local else "0.0.0.0",
                    )
                    decoder.start()
                try:
                    params = {"port": self._port} if self._port != PREVIEW_PORT else None
                    resp = await client.request("/gopro/camera/stream/start", params)
                    if resp.is_success:
                        log.info("Showing the camera's preview while the webcam is off")
                        await self._watch_over(client, decoder)
                    else:
                        self.error = NO_PREVIEW
                        await asyncio.sleep(RETRY_PAUSE_S)
                except httpx.HTTPError as exc:
                    log.debug("Preview request failed: %r", exc)
                    self.error = NO_CAMERA
                    await self._manager.drop_control_client()
                    await asyncio.sleep(RETRY_PAUSE_S)
        finally:
            self._frame = None
            if decoder is not None:
                decoder._on_frame = None
                await asyncio.to_thread(decoder.stop)
            if client is not None and not self.asleep:
                try:
                    await client.request("/gopro/camera/stream/stop", timeout=2.0)
                except httpx.HTTPError as exc:
                    log.debug("Stopping the preview failed: %r", exc)
            log.info("Preview ended")

    async def _watch_over(self, client: Any, decoder: UDPDecoder) -> None:
        """Keep the camera awake. Returns when the preview has to be started again."""
        started = pinged = time.monotonic()
        while self._wanted:
            await asyncio.sleep(0.25)
            now = time.monotonic()
            if not decoder.is_running:
                self.error = NO_PICTURE  # The port is still in use
                return
            if now - max(started, self._frame_at) > SILENT_AFTER_S:
                self.error = NO_PICTURE
                return
            if now - pinged >= KEEP_ALIVE_INTERVAL_S:
                pinged = now
                if await self._manager.control_client() is not client:
                    return  # Connected another way in the meantime
                await client.request("/gopro/camera/keep_alive")
