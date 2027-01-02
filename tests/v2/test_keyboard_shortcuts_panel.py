"""Keyboard shortcuts of the dashboard page.

The real dashboard script runs in Node with a stand-in for the browser, so that
pressing keys is tested, not the wording of the source.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[2] / "src/gomaxwebcam/dashboard/static/index.html"
pytestmark = pytest.mark.no_gopro_needed

HARNESS = r"""
const listeners = {}, posts = [];
globalThis.document = { addEventListener: (n, f) => (listeners[n] = listeners[n] || []).push(f), getElementById: () => ({ scrollIntoView() {} }) };
globalThis.window = globalThis; globalThis.location = { search: '?token=t', href: 'http://x/' };
globalThis.history = { replaceState() {} }; globalThis.sessionStorage = { getItem() {}, setItem() {} };
globalThis.setTimeout = () => 0; globalThis.setInterval = () => 0;
globalThis.fetch = (url, o) => { posts.push([url, o && o.body]); return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true }) }); };
SCRIPT
const d = dashboard(); d.$nextTick = f => f(); d.$refs = {};
d._setupKeyboard();
const press = (key, o = {}) => {
  const e = Object.assign({ key, target: { tagName: 'BODY' }, preventDefault() { this.stopped = true; } }, o);
  listeners.keydown.forEach(f => f(e)); return !!e.stopped;
};
const out = {};
TEST
console.log(JSON.stringify(out));
"""


def run(test: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is not installed")
    script = max(re.findall(r"<script>(.*?)</script>", PAGE.read_text(encoding="utf-8"), re.S), key=len)
    code = HARNESS.replace("SCRIPT", script).replace("TEST", test)
    done = subprocess.run([node, "-"], input=code, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr[-1500:]
    return json.loads(done.stdout.splitlines()[-1])


def test_the_page_starts_only_once():
    """Alpine calls init() itself. Calling it again made every key act twice."""
    assert "x-init" not in re.search(r"<body[^>]*>", PAGE.read_text(encoding="utf-8")).group()


def test_every_shortcut_does_something_and_has_its_own_key():
    out = run("""
      const keys = d.shortcutList.map(a => a.key); out.unique = new Set(keys).size === keys.length;
      out.unhandled = d.shortcutList.filter(a => !press(a.key)).map(a => a.id);
    """)
    assert out == {"unique": True, "unhandled": []}


def test_keys_act_once():
    out = run("""
      press('?'); out.help = d.showShortcuts; press('Escape'); out.closed = !d.showShortcuts;
      press('S'); out.page = d.page; press('p'); out.pauses = posts.filter(p => p[0].includes('pause')).length;
    """)
    assert out == {"help": True, "closed": True, "page": "settings", "pauses": 1}


def test_where_keys_are_left_alone():
    out = run("""
      const on = (tagName, type) => ({ target: { tagName, type } });
      out.text = press('s', on('INPUT', 'text')); out.slider = press('s', on('INPUT', 'range'));
      out.clicked = press('s', on('SELECT')); press('Tab'); out.tabbed = press('s', on('SELECT'));
      out.ctrl = press('s', { ctrlKey: true }); out.held = press('s', { repeat: true });
    """)
    assert out == {"text": False, "slider": True, "clicked": True, "tabbed": False, "ctrl": False, "held": False}


def test_changing_a_key():
    out = run("""
      d.capturing = 'pause'; press('Control', { ctrlKey: true }); out.waits = d.capturing;
      press('K', { ctrlKey: true, shiftKey: true }); out.key = d.keyFor('pause'); out.label = d.keyLabel('pause');
      out.saved = JSON.parse(posts.at(-1)[1]).shortcuts; out.old = press('p'); out.works = press('k', { ctrlKey: true });
      d.capturing = 'home'; press('s'); out.home = d.keyFor('home'); out.taken = d.keyFor('settings');
      d.capturing = 'media'; press('Escape'); out.cancelled = d.keyFor('media');
      d.resetShortcuts(); out.reset = d.keyFor('settings');
    """)
    assert out == {
        "waits": "pause", "key": "Ctrl+k", "label": "Ctrl + K", "saved": {"pause": "Ctrl+k"}, "old": False,
        "works": True, "home": "s", "taken": "", "cancelled": "m", "reset": "s",
    }


def test_basic_and_advanced_view():
    out = run("""
      out.first = d.advanced; press('a'); out.switched = d.advanced; out.saved = JSON.parse(posts.at(-1)[1]);
      press('d'); out.page = d.page; press('a'); out.left = [d.advanced, d.page]; press('d'); out.back = [d.advanced, d.page];
    """)
    assert out == {
        "first": False, "switched": True, "saved": {"advanced_view": True}, "page": "diagnostics",
        "left": [False, "home"], "back": [True, "diagnostics"],
    }


def test_webcam_and_camera_control_are_separate():
    out = run("""
      out.first = d.task; d.setTask('camera'); out.nothing_sent = posts.length;
    """)
    assert out == {"first": "webcam", "nothing_sent": 0}


def test_one_record_button_for_every_connection():
    """It uses the cable or Wi-Fi when the camera answers there, else Bluetooth."""
    out = run("""
      const sent = () => { const p = posts.filter(p => /shutter|remote.command/.test(p[0])).at(-1); return p[0] + (p[1].includes('record') ? ' record' : ''); };
      out.none = [d.link(), d.canCommand(), d.recordState()];
      d.remote.connected = true; d.remote.mode = 'photo';
      out.bluetooth = [d.link(), d.canCommand(), d.currentMode(), d.recordState()];
      d.toggleRecord(); out.over_bluetooth = sent(); d.remote.busy = false;
      d.status.off = true; d.camState.reachable = true; d.activeGroup = 1000;
      out.network = [d.link(), d.canCommand(), d.currentMode(), d.recordState()];
      d.toggleRecord(); out.over_network = sent(); d.busy = false;
      d.status.off = false; d.status.transport = 'USB';
      d.presetGroups = [{ id: 1002 }, { id: 7 }, { id: 1000 }, { id: 1001 }]; out.modes = d.modes().map(m => m.name);
      out.webcam = [d.canCommand(), d.recordState()];
    """)
    assert out == {
        "none": ["", False, "Not connected"],
        "bluetooth": ["bluetooth", True, "Photo", "Ready to take a photo"],
        "over_bluetooth": "/api/ble/remote/command record",
        "network": ["network", True, "Video", "Ready to record"],
        "over_network": "/api/camera/shutter/start",
        "modes": ["Video", "Photo", "Time lapse", "Other"],
        "webcam": [False, "Not while the webcam is on"],
    }


def test_choices_come_from_the_camera():
    out = run("""
      out.before = d.resolutionChoices(); d.supported.resolutions = ['720p', '1080p', '4K@31'];
      out.after = d.resolutionChoices(); out.label = d.resolutionLabel('4K@31');
      out.heavy = ['720p', '1080p', '1440p', '4K@31', '5.3K@100'].filter(d.isHeavy);
    """)
    assert out == {
        "before": ["1080p", "720p", "480p"], "after": ["4K@31", "1080p", "720p"], "label": "4K",
        "heavy": ["1440p", "4K@31", "5.3K@100"],
    }
