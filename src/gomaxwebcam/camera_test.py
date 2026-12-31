"""
camera_test.py -- Runs the guided "Help test with your GoPro" checks.

Works on the running app, so it tests exactly what users get. Every step ends
in pass, fail or skipped. A failure never stops the run, because failures are
the most useful results.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from typing import Any, Awaitable, Callable, Optional

from gomaxwebcam import driver, paths
from gomaxwebcam.camera_report import (
    FAIL,
    PASS,
    SKIPPED,
    build_report,
    recent_warnings,
)
from gomaxwebcam.discovery import enumerate_usb_gopro_devices_sync

log = logging.getLogger("gomaxwebcam.camera_test")

RESOLUTION_NAMES = {12: "1080p", 7: "720p", 4: "480p"}
FOV_NAMES = {0: "Wide", 4: "Linear", 2: "Narrow", 3: "SuperView"}

#: For testers whose camera is not detected
MODELS = (
    "HERO13 Black", "HERO12 Black", "HERO11 Black", "HERO11 Black Mini",
    "HERO10 Black", "HERO9 Black", "HERO8 Black", "MAX", "MAX2", "HERO (2024)", "Other",
)

DETECT_S = 20.0
CONNECT_S = 25.0
FIRST_FRAME_S = 12.0
MEASURE_S = 2.5
STABILITY_S = 60.0
UNPLUG_S = 60.0
REPLUG_S = 90.0
#: A gap in the video longer than this counts as an interruption
GAP_S = 1.0
MIN_FPS = 20.0

STEPS = (
    ("detect", "Camera found on USB"),
    ("identify", "Model and firmware read"),
    ("start", "Webcam mode starts"),
    ("frames", "Video arrives"),
    ("modes", "Resolutions and views"),
    ("windows", "Visible to other apps"),
    ("stability", "One minute without interruption"),
    ("replug", "Recovers after unplugging"),
)

HINTS = {
    "detect": "Use a cable that carries data, plug it straight into the PC, and turn the camera on. "
              "On the camera, set Preferences > Connections > USB Connection to GoPro Connect.",
    "identify": "Turn the camera off and on, close any menu open on it, then plug it in again.",
    "start": "Stop any recording, close menus on the camera, and close other GoPro programs.",
    "frames": "If Windows asks about network access for GoMaxWebcam or Python, choose Allow. "
              "Security programs with their own firewall can also block the video.",
    "modes": "Nothing to do. It helps us to know which ones fail.",
    "windows": "Install the virtual camera from the main screen, then run the test again.",
    "stability": "Try another cable or USB port, and check that the camera is not very hot.",
    "replug": "Turn the camera off and on. It should come back by itself.",
}


class _Skip(Exception):
    """Raised inside a step that cannot be judged; the text says why."""


class CameraTest:
    """One guided run. Poll state() while it is running."""

    def __init__(self, orchestrator: Any) -> None:
        self._orch = orchestrator
        self._tm = orchestrator.transport_manager
        self._task: Optional[asyncio.Task[None]] = None
        self._skip = asyncio.Event()
        self._started_log = time.strftime("%Y-%m-%d %H:%M:%S")
        self.current = ""
        self.prompt = ""
        self.progress = 0.0
        self.finished = False
        self.camera: dict[str, Any] = {"model": "", "model_source": "", "firmware": ""}
        self.connection: dict[str, Any] = {}
        self.virtual_camera: dict[str, Any] = {"name": ""}
        self.steps: list[dict[str, Any]] = [
            {"id": step_id, "title": title, "result": "", "detail": "", "hint": "", "seconds": 0.0}
            for step_id, title in STEPS
        ]

    # -- Control --------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="camera-test")

    def skip_step(self) -> None:
        self._skip.set()

    async def cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    def set_model(self, model: str) -> None:
        """Model named by the tester; what the camera itself says wins."""
        if self.camera["model_source"] != "camera":
            self.camera.update(model=model.strip()[:40], model_source="tester")

    def state(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "finished": self.finished,
            "current": self.current,
            "prompt": self.prompt,
            "progress": round(self.progress, 2),
            "steps": self.steps,
            "camera": self.camera,
            "needs_model": not self.camera["model"],
        }

    def report(self, answers: Any) -> dict[str, Any]:
        steps = [
            {key: value for key, value in step.items() if key != "hint"}
            | {"result": step["result"] or SKIPPED}
            for step in self.steps
        ]
        warnings = recent_warnings(paths.log_dir() / "gomaxwebcam.log", self._started_log)
        return build_report(
            self.camera, self.connection, self.virtual_camera, steps, answers, warnings,
        )

    # -- Running --------------------------------------------------------------

    async def _run(self) -> None:
        video = self._video_settings()
        checks: dict[str, Callable[[dict[str, Any]], Awaitable[str]]] = {
            step_id: getattr(self, f"_check_{step_id}") for step_id, _title in STEPS
        }
        try:
            for step in self.steps:
                await self._run_step(step, checks[step["id"]])
            self.finished = True
        finally:
            self.current = self.prompt = ""
            # Give the user back the settings they had
            if self._video_settings() != video:
                self._orch.run_in_background(
                    self._orch.apply_video(resolution=video[0], fov=video[1]), "restore-video",
                )

    async def _run_step(self, step: dict[str, Any], check: Callable[[dict], Awaitable[str]]) -> None:
        self._skip.clear()
        self.current, self.prompt, self.progress = step["id"], "", 0.0
        began = time.monotonic()
        job = asyncio.ensure_future(check(step))
        skip = asyncio.ensure_future(self._skip.wait())
        try:
            await asyncio.wait({job, skip}, return_when=asyncio.FIRST_COMPLETED)
            if not job.done():
                raise _Skip("Skipped by the tester.")
            step["detail"] = job.result()
            step["result"] = PASS
        except _Skip as exc:
            step["detail"], step["result"] = str(exc), SKIPPED
        except AssertionError as exc:
            step["detail"], step["result"] = str(exc), FAIL
            step["hint"] = HINTS[step["id"]]
        except Exception as exc:
            log.exception("Camera test step '%s' failed", step["id"])
            step["detail"], step["result"] = f"Unexpected {type(exc).__name__}.", FAIL
            step["hint"] = HINTS[step["id"]]
        finally:
            for task in (job, skip):
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await task
            step["seconds"] = round(time.monotonic() - began, 1)
        log.info("Camera test: %s -> %s", step["id"], step["result"])

    # -- Helpers --------------------------------------------------------------

    @property
    def _transport(self) -> Any:
        return self._tm.active_transport

    @property
    def _pipeline(self) -> Any:
        return self._orch.pipeline

    def _video_settings(self) -> tuple[Any, Any]:
        for transport in self._tm.registered_transports.values():
            return getattr(transport, "resolution", None), getattr(transport, "fov", None)
        return None, None

    async def _wait(self, condition: Callable[[], bool], seconds: float) -> bool:
        began = time.monotonic()
        while not condition():
            elapsed = time.monotonic() - began
            if elapsed >= seconds:
                return False
            self.progress = elapsed / seconds
            await asyncio.sleep(0.1)
        return True

    async def _need_camera(self) -> None:
        """Skip the step without a camera; wait if one is just reconnecting."""
        seen = self.camera["model_source"] == "camera"
        if not await self._wait(lambda: self._transport is not None, CONNECT_S if seen else 0):
            raise _Skip("No camera connected.")

    def _live(self) -> bool:
        pipeline = self._pipeline
        return (
            self._transport is not None and self._transport.is_streaming
            and pipeline is not None and not pipeline.waiting_for_first_frame
            and pipeline.seconds_without_video < GAP_S
        )

    def _decode_stats(self) -> Any:
        decoder = self._pipeline and self._pipeline.decoder
        assert decoder, "The video stopped."
        return decoder.stats

    async def _measure(self) -> tuple[str, float]:
        """Size and rate of the video as it arrives, before any scaling."""
        stats = self._decode_stats()
        first, began = stats.frames_decoded, time.monotonic()
        await asyncio.sleep(MEASURE_S)
        stats = self._decode_stats()
        fps = max(0, stats.frames_decoded - first) / (time.monotonic() - began)
        width, height = stats.source_size
        return f"{width}x{height}", round(fps, 1)

    # -- Steps ----------------------------------------------------------------

    async def _check_detect(self, step: dict[str, Any]) -> str:
        self.prompt = "Turn your GoPro on and plug it in with a USB cable."
        began = time.monotonic()
        while True:
            devices = await asyncio.to_thread(enumerate_usb_gopro_devices_sync)
            if devices or self._transport is not None:
                break
            assert time.monotonic() - began < DETECT_S, "No GoPro found on USB."
            self.progress = (time.monotonic() - began) / DETECT_S
            await asyncio.sleep(1.0)
        if self._transport is not None:
            self.connection["type"] = self._tm.active_transport_name
        if devices:
            self.connection.setdefault("type", "USB")
            self.connection["usb_id"] = devices[0].usb_id_str
            self.connection["usb_driver"] = await asyncio.to_thread(
                driver.usb_network_driver, devices[0].vendor_id, devices[0].product_id)
        return ", ".join(v for v in self.connection.values() if v)

    async def _check_identify(self, step: dict[str, Any]) -> str:
        if not self.connection:
            raise _Skip("No camera connected.")
        if not await self._wait(lambda: self._transport is not None, CONNECT_S):
            usb = self._tm.registered_transports.get("USB")
            raise AssertionError((usb and usb.stats.last_error) or "The camera did not answer.")
        info = getattr(self._transport.gopro_handle, "info", None) or {}
        model, firmware = info.get("model_name"), info.get("firmware_version")
        if model:
            self.camera.update(model=str(model)[:40], model_source="camera")
        self.camera["firmware"] = str(firmware or "")[:40]
        with suppress(Exception):  # Nice to know, never a reason to fail
            self.camera["lens"] = await self._transport.gopro_handle.lens()
        assert model and firmware, "The camera answered but did not say its model and firmware."
        return f"{model}, firmware {firmware}"

    async def _restart(self, resolution: Optional[int] = None, fov: Optional[int] = None) -> float:
        """Restart the video; returns how long the camera took to accept it."""
        began = time.monotonic()
        ok = await self._orch.apply_video(resolution=resolution, fov=fov)
        if self._transport is None:  # Still down from an earlier failure
            ok = await self._tm.reconnect()
        assert ok and self._transport is not None, (
            (self._transport and self._transport.stats.last_error) or "The camera did not start its video."
        )
        if resolution is not None:
            used = getattr(self._transport, "active_settings", (resolution, fov))
            assert used == (resolution, fov), "The camera refused this setting."
        return time.monotonic() - began

    async def _check_start(self, step: dict[str, Any]) -> str:
        await self._need_camera()
        seconds = await self._restart()
        step["data"] = {"start_s": round(seconds, 1)}
        return f"{seconds:.1f} s"

    async def _check_frames(self, step: dict[str, Any]) -> str:
        await self._need_camera()
        began = time.monotonic()
        if not await self._wait(self._live, FIRST_FRAME_S):
            raise AssertionError(
                (self._pipeline and self._pipeline.last_error)
                or "The camera says it is sending video, but none arrived.")
        first = time.monotonic() - began
        size, fps = await self._measure()
        step["data"] = {"size": size, "fps": fps, "first_frame_s": round(first, 1)}
        assert fps >= MIN_FPS, f"{size}, only {fps} fps"
        return f"{size}, {fps} fps, first picture after {first:.1f} s"

    async def _check_modes(self, step: dict[str, Any]) -> str:
        await self._need_camera()
        transport = self._transport
        original = self._video_settings()
        resolutions = transport.supported_resolutions or list(RESOLUTION_NAMES)
        fovs = transport.supported_fovs or list(FOV_NAMES)
        modes = [(r, f) for r in RESOLUTION_NAMES if r in resolutions for f in FOV_NAMES if f in fovs]
        listed = bool(transport.supported_resolutions)
        data: dict[str, str] = {}
        step["data"] = {"modes": data, "listed_by_camera": listed}
        bad: list[str] = []
        for index, (resolution, fov) in enumerate(modes):
            name = f"{RESOLUTION_NAMES[resolution]} {FOV_NAMES[fov]}"
            self.prompt = f"Trying {name}. The picture will change."
            self.progress = index / len(modes)
            try:
                await self._restart(resolution, fov)
                assert await self._wait(self._live, FIRST_FRAME_S), "no video"
                size, fps = await self._measure()
                data[name] = f"{size} {fps} fps"
                expected = RESOLUTION_NAMES[resolution][:-1]
                assert size.endswith("x" + expected), f"got {size}"
                assert fps >= MIN_FPS, f"only {fps} fps"
            except AssertionError as exc:
                data[name] = f"failed: {exc}"
                bad.append(f"{name} ({str(exc).rstrip('.')})")
        with suppress(AssertionError):  # Settings that fail must not spoil the next steps
            await self._restart(*original)
        note = "" if listed else " (the camera gave no list, so all were tried)"
        if bad:
            raise AssertionError(f"{len(modes) - len(bad)} of {len(modes)} work{note}. Failed: {'; '.join(bad)}")
        return f"All {len(modes)} work{note}: {', '.join(data)}"

    async def _check_windows(self, step: dict[str, Any]) -> str:
        pipeline = self._pipeline
        if pipeline is None:
            await self._need_camera()
            raise AssertionError("The video output is not running.")
        name = pipeline.output_device
        assert pipeline.output_available and name, "No virtual camera is installed."
        self.virtual_camera["name"] = name
        devices = await asyncio.to_thread(driver.video_devices)
        if devices:
            assert any(d.name == name and d.usable for d in devices), f"Windows does not list {name}."
        return name

    async def _check_stability(self, step: dict[str, Any]) -> str:
        await self._need_camera()
        self.prompt = "Leave the camera alone for a minute."
        if not await self._wait(self._live, FIRST_FRAME_S):
            raise AssertionError("There was no video to watch.")
        reconnects = self._tm.failover_count
        began = time.monotonic()
        rates: list[float] = []
        gaps, longest, in_gap = 0, 0.0, False
        while (elapsed := time.monotonic() - began) < STABILITY_S:
            self.progress = elapsed / STABILITY_S
            await asyncio.sleep(0.25)
            silent = self._pipeline.seconds_without_video if self._transport else GAP_S
            longest = max(longest, silent)
            if silent >= GAP_S:
                gaps += not in_gap
                in_gap = True
            else:
                in_gap = False
                rates.append(self._decode_stats().decode_fps)
        reconnects = self._tm.failover_count - reconnects
        fps = round(sum(rates) / len(rates), 1) if rates else 0.0
        step["data"] = {
            "seconds": round(STABILITY_S), "fps": fps, "interruptions": gaps,
            "reconnects": reconnects, "longest_gap_s": round(longest, 2),
        }
        text = f"{fps} fps, {gaps} interruptions, {reconnects} reconnects, longest gap {longest:.1f} s"
        assert not gaps and not reconnects, text
        return text

    async def _check_replug(self, step: dict[str, Any]) -> str:
        await self._need_camera()
        if not await self._wait(self._live, FIRST_FRAME_S):
            raise _Skip("There was no video to interrupt.")
        self.prompt = "Unplug the USB cable from the camera now."
        if not await self._wait(lambda: not self._live(), UNPLUG_S):
            raise _Skip("The camera was not unplugged.")
        self.prompt = "Now plug it back in, and turn the camera on if it went off."
        began = time.monotonic()
        assert await self._wait(self._live, REPLUG_S), f"No picture {REPLUG_S:.0f} s after unplugging."
        seconds = time.monotonic() - began
        step["data"] = {"back_after_s": round(seconds, 1)}
        return f"picture back {seconds:.0f} s after unplugging, including the time to plug it in"
