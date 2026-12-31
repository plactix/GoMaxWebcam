"""The guided "Help test with your GoPro" run, on a stand-in for the running app."""

import asyncio
from types import SimpleNamespace

import pytest

from gomaxwebcam import camera_test, driver
from gomaxwebcam.camera_report import subject
from gomaxwebcam.camera_test import CameraTest


class App:
    """Just enough of the orchestrator, transport manager and pipeline."""

    def __init__(self, model="HERO13 Black", plugged=True, bad_resolution=None, listed=True):
        self.model, self.plugged = model, plugged
        self.bad_resolution = bad_resolution
        self.starts = 0
        self.settings = [12, 0]
        self.background = []
        self.on_start = lambda: None
        self.transport = SimpleNamespace(
            is_streaming=True, resolution=12, fov=0,
            stats=SimpleNamespace(last_error=""),
            supported_resolutions=[7, 12] if listed else [], supported_fovs=[0, 4] if listed else [],
            gopro_handle=SimpleNamespace(info={"model_name": model, "firmware_version": "H1.2"}),
        )
        app = self

        class Manager:
            active_transport_name = "USB"
            failover_count = 0
            registered_transports = {"USB": app.transport}
            active_transport = property(lambda _s: app.transport if app.plugged else None)

            async def reconnect(self):
                return app.plugged
        self.transport_manager = Manager()

        class Stats:
            decode_fps = 25.0
            frames_decoded = property(lambda _s: int(asyncio.get_running_loop().time() * 25))
            source_size = property(lambda _s: {12: (1920, 1080), 7: (1280, 720), 4: (854, 480)}[app.settings[0]])

        class Pipeline:
            waiting_for_first_frame = False
            last_error = ""
            output_device, output_available = "GoMaxWebcam", True
            decoder = SimpleNamespace(stats=Stats())
            seconds_without_video = property(lambda _s: 0.0 if app.plugged else 99.0)
        self.pipeline = Pipeline()

    async def apply_video(self, resolution=None, fov=None):
        self.starts += 1
        self.on_start()
        if resolution is not None:
            self.settings = [resolution, fov]
            self.transport.resolution, self.transport.fov = resolution, fov
        if self.settings[0] == self.bad_resolution or not self.plugged:
            self.transport.stats.last_error = "The camera did not accept this resolution."
            return False
        return True

    def run_in_background(self, coro, name):
        self.background.append(name)
        coro.close()


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    for name, value in dict(DETECT_S=0.2, CONNECT_S=0.2, FIRST_FRAME_S=0.3, MEASURE_S=0.2,
                            STABILITY_S=0.6, UNPLUG_S=0.6, REPLUG_S=2.0).items():
        monkeypatch.setattr(camera_test, name, value)
    usb = SimpleNamespace(usb_id_str="2672:0059", vendor_id=0x2672, product_id=0x59)
    monkeypatch.setattr(camera_test, "enumerate_usb_gopro_devices_sync", lambda: [usb])
    monkeypatch.setattr(driver, "usb_network_driver", lambda *a: "UsbNcm")
    monkeypatch.setattr(driver, "video_devices",
                        lambda: [driver.VideoDevice("GoMaxWebcam", "{x}", True, 64)])


async def run(app, during=None):
    test = CameraTest(app)
    test.start()
    while test.running:
        if during:
            during(test)
        await asyncio.sleep(0.02)
    assert test.finished
    return test, {step["id"]: step["result"] for step in test.steps}


def replugger(app):
    def during(test):
        if test.current == "replug":
            app.plugged = "Unplug" not in test.prompt
    return during


@pytest.mark.parametrize("model", ["HERO13 Black", "HERO12 Black", "HERO9 Black"])
async def test_everything_passes(model):
    app = App(model, listed=model != "HERO9 Black")
    test, results = await run(app, replugger(app))
    assert set(results.values()) == {"pass"}, test.steps
    report = test.report({})
    assert report["camera"]["model"] == model
    assert subject(report) == f"GoMaxWebcam test: {model}, fw H1.2, 8/8 passed"


async def test_no_camera_still_gives_a_report(monkeypatch):
    monkeypatch.setattr(camera_test, "enumerate_usb_gopro_devices_sync", lambda: [])
    test, results = await run(App(plugged=False))
    assert results.pop("detect") == "fail"
    assert results.pop("windows") == "pass"
    assert set(results.values()) == {"skipped"}
    assert test.steps[0]["hint"]
    assert test.state()["needs_model"]
    test.set_model("HERO10 Black")
    camera = test.report({})["camera"]
    assert (camera["model"], camera["model_source"]) == ("HERO10 Black", "tester")


async def test_failure_in_the_middle_does_not_stop_the_run():
    app = App(bad_resolution=7)
    test, results = await run(app, replugger(app))
    assert results["modes"] == "fail"
    assert "2 of 4 work" in test.steps[4]["detail"]
    assert results["stability"] == results["replug"] == "pass"
    assert app.settings == [12, 0]


async def test_unplugged_in_the_middle():
    app = App()
    app.on_start = lambda: setattr(app, "plugged", app.starts < 4)
    _, results = await run(app)
    assert results["frames"] == "pass" and results["modes"] == "fail"
    assert results["stability"] == results["replug"] == "skipped"


async def test_steps_can_be_skipped_and_the_run_cancelled():
    app = App()
    _, results = await run(app, lambda t: t.skip_step() if t.current == "stability" else None)
    assert results["stability"] == "skipped"
    assert results["replug"] == "skipped"  # Nobody unplugged it

    test = CameraTest(App())
    test.start()
    await asyncio.sleep(0.05)
    await test.cancel()
    assert not test.running and not test.finished


async def test_unexpected_errors_become_a_failed_step(monkeypatch):
    def broken(*_args):
        raise OSError(r"C:\Users\someone\secret")
    monkeypatch.setattr(driver, "video_devices", broken)
    app = App()
    test, results = await run(app, replugger(app))
    assert results["windows"] == "fail"
    assert test.steps[5]["detail"] == "Unexpected OSError."


async def test_the_camera_knows_its_model_better_than_the_tester():
    app = App()
    test, _ = await run(app, replugger(app))
    test.set_model("MAX")
    assert test.camera["model"] == "HERO13 Black"


async def test_the_report_names_the_lens_and_works_without_it():
    app = App()

    async def lens():
        return "Macro"

    app.transport_manager.active_transport.gopro_handle.lens = lens
    test, _ = await run(app, replugger(app))
    assert test.report({})["camera"]["lens"] == "Macro"

    app = App()  # A camera connection that cannot say
    test, results = await run(app, replugger(app))
    assert results["identify"] == "pass"
    assert "lens" not in test.report({})["camera"]
