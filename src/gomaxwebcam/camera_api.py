"""
camera_api.py — Camera control for the dashboard.

Sends Open GoPro requests over the connection that is currently streaming, so
recording, presets and media work the same over USB and Wi-Fi.
"""

from __future__ import annotations

import inspect
import logging
import re
from typing import Any, AsyncIterator, Awaitable, Callable, Optional
from urllib.parse import quote

import httpx

log = logging.getLogger("gomaxwebcam.camera_api")

REQUEST_TIMEOUT_S = 10.0

# GoPro status key IDs (from Open GoPro spec)
ST_ENCODING = "10"
ST_BATTERY = "70"
ST_REMAINING_PHOTOS = "34"
ST_REMAINING_VIDEO_SEC = "35"
ST_VIDEO_DURATION = "39"
ST_CURRENT_PRESET_GROUP = "96"
ST_CURRENT_PRESET = "97"
ST_WIFI_SSID = "29"
ST_AP_SSID = "30"
ST_REMAINING_SPACE_KB = "54"

# Preset group numeric IDs
PRESET_GROUP_VIDEO = 1000
PRESET_GROUP_PHOTO = 1001
PRESET_GROUP_TIMELAPSE = 1002


#: Settings for recording, in the order shown. Cameras differ in which of the
#: two frame rate settings they have.
RECORDING_SETTINGS = ((2, "Resolution"), (234, "Frames per second"), (3, "Frames per second"),
                      (121, "Lens"), (135, "HyperSmooth"))
#: Shapes of the resolutions that cameras list under the same name, such as "4K"
RESOLUTION_SHAPES = {
    1: "16:9", 4: "16:9", 6: "4:3", 9: "16:9", 18: "4:3", 25: "4:3", 26: "8:7", 27: "4:3", 28: "8:7", 35: "21:9",
    36: "21:9", 37: "1:1", 100: "16:9", 107: "8:7", 108: "8:7", 109: "9:16", 110: "9:16", 111: "4:3", 112: "4:3",
    113: "4:3",
}
#: An option no camera has. Asking for it makes the camera list the real ones.
NO_SUCH_OPTION = 254


class CameraNotConnected(Exception):
    pass


class CameraRefused(Exception):
    """The camera said no. The message is fit to show to the user."""


def _name_options(setting: int, options: list[dict]) -> list[dict]:
    """Add the shape to resolutions, which otherwise look the same."""
    if setting == 2:
        for option in options:
            shape = RESOLUTION_SHAPES.get(option["id"], "")
            if shape and ":" not in option["name"]:
                option["name"] += f" {shape}"
    return options


def proxy_path(directory: str, name: str) -> str:
    """Path of the small version the camera keeps of a video, or ""."""
    match = re.fullmatch(r"G[A-Z](\d{6})\.MP4", name, re.IGNORECASE)
    return f"{directory}/GL{match[1]}.LRV" if match else ""


def group_members(item: dict) -> list[str]:
    """File names of a burst or time lapse, which the camera lists as one item."""
    name = str(item.get("n", ""))
    match = re.fullmatch(r"(G\d{3})(\d{4})(\.\w+)", name)
    try:
        first, last = int(item["b"]), int(item["l"])
    except (KeyError, TypeError, ValueError):
        return []
    if match is None or not 0 <= last - first < 10_000:
        return []
    deleted = {str(m) for m in item.get("m") or []}
    return [f"{match[1]}{i:04d}{match[3]}" for i in range(first, last + 1) if str(i) not in deleted]


def _media_url(command: str, path: str) -> str:
    """Address of a command for one file. Cameras do not find "100GOPRO%2FGX010001.MP4"."""
    return f"/gopro/media/{command}?path={quote(path)}"


def _number(value: Any) -> int:
    return int(value) if str(value).lstrip("-").isdigit() else 0


class CameraAPI:
    """Camera commands for the dashboard.

    Args:
        get_gopro: Returns the CameraHttpClient to use or None, or an awaitable of that.
        on_lost: Called when the camera does not answer.
    """

    def __init__(self, get_gopro: Callable[[], Any], on_lost: Optional[Callable[[], Awaitable[None]]] = None):
        self._get_gopro = get_gopro
        self._on_lost = on_lost

    async def _client(self) -> Any:
        client = self._get_gopro()
        if inspect.isawaitable(client):
            client = await client
        if client is None:
            raise CameraNotConnected()
        return client

    async def _response(self, path: str, params: Optional[dict] = None) -> httpx.Response:
        client = await self._client()
        try:
            try:
                return await client.request(path, params=params, timeout=REQUEST_TIMEOUT_S)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # A camera leaving webcam mode may not take a connection at first. It never
                # received this command, so asking again cannot do anything twice.
                return await client.request(path, params=params, timeout=REQUEST_TIMEOUT_S)
        except httpx.TransportError:
            if self._on_lost is not None:
                await self._on_lost()
            raise

    async def _get(self, path: str, params: Optional[dict] = None) -> dict:
        resp = await self._response(path, params)
        resp.raise_for_status()
        if "json" not in resp.headers.get("content-type", ""):
            return {"raw": resp.text}
        data = resp.json()
        return data if isinstance(data, dict) else {"raw": data}

    # -- Recording --

    async def start_recording(self) -> dict:
        await self._get("/gopro/camera/shutter/start")
        return {"ok": True, "recording": True}

    async def highlight(self) -> dict:
        """Mark this moment in the running recording."""
        await self._get("/gopro/media/hilight/moment")
        return {"ok": True}

    async def stop_recording(self) -> dict:
        await self._get("/gopro/camera/shutter/stop")
        return {"ok": True, "recording": False}

    # -- Presets --

    async def get_presets(self) -> dict:
        data = await self._get("/gopro/camera/presets/get")
        groups = []
        group_name_map = {
            "PRESET_GROUP_ID_VIDEO": PRESET_GROUP_VIDEO,
            "PRESET_GROUP_ID_PHOTO": PRESET_GROUP_PHOTO,
            "PRESET_GROUP_ID_TIMELAPSE": PRESET_GROUP_TIMELAPSE,
        }
        title_map = {
            "PRESET_TITLE_VIDEO": "Video",
            "PRESET_TITLE_PHOTO": "Photo",
            "PRESET_TITLE_BURST": "Burst",
            "PRESET_TITLE_NIGHT": "Night",
            "PRESET_TITLE_TIME_LAPSE": "Time Lapse",
            "PRESET_TITLE_NIGHT_LAPSE": "Night Lapse",
            "PRESET_TITLE_TIME_WARP": "TimeWarp",
            "PRESET_TITLE_STAR_TRAIL": "Star Trail",
            "PRESET_TITLE_LIGHT_PAINTING": "Light Painting",
            "PRESET_TITLE_LIGHT_TRAIL": "Light Trail",
            "PRESET_TITLE_BURST_SLOMO": "Slo-Mo",
            "PRESET_TITLE_BIKE": "Bike",
            "PRESET_TITLE_SUPER_PHOTO": "Super Photo",
        }
        for group in data.get("presetGroupArray", []):
            raw_id = group.get("id", 0)
            gid = group_name_map.get(str(raw_id), raw_id)
            if isinstance(gid, str):
                gid = group_name_map.get(gid, 0)
            g = {"id": gid, "presets": []}
            for preset in group.get("presetArray", []):
                raw_title = preset.get("titleId", "")
                title = (
                    preset.get("customName")
                    or title_map.get(str(raw_title))
                    or str(raw_title).removeprefix("PRESET_TITLE_").replace("_", " ").title()
                    or "Preset"
                )
                g["presets"].append({
                    "id": preset.get("id", 0),
                    "title": title,
                    "is_modified": preset.get("isModified", False),
                })
            groups.append(g)
        return {"ok": True, "groups": groups}

    async def load_preset(self, preset_id: int) -> dict:
        await self._get("/gopro/camera/presets/load", {"id": preset_id})
        return {"ok": True, "preset": preset_id}

    async def load_preset_group(self, group_id: int) -> dict:
        await self._get("/gopro/camera/presets/set_group", {"id": group_id})
        return {"ok": True, "group": group_id}

    # -- Camera State --

    async def get_state(self) -> dict:
        data = await self._get("/gopro/camera/state")
        raw_status = data.get("status", {})
        raw_settings = data.get("settings", {})
        friendly = {
            "encoding": raw_status.get(ST_ENCODING, 0) == 1,
            "battery": raw_status.get(ST_BATTERY, -1),
            "remaining_photos": raw_status.get(ST_REMAINING_PHOTOS, 0),
            "remaining_video_sec": raw_status.get(ST_REMAINING_VIDEO_SEC, 0),
            "video_duration": raw_status.get(ST_VIDEO_DURATION, 0),
            "current_preset_group": raw_status.get(ST_CURRENT_PRESET_GROUP, 0),
            "current_preset": raw_status.get(ST_CURRENT_PRESET, 0),
            "wifi_ssid": raw_status.get(ST_WIFI_SSID, ""),
            "ap_ssid": raw_status.get(ST_AP_SSID, ""),
            "remaining_space_kb": raw_status.get(ST_REMAINING_SPACE_KB, 0),
        }
        return {"ok": True, "status": friendly, "settings": raw_settings, "raw_status": raw_status}

    # -- Recording settings --

    async def _setting(self, setting: int, option: int) -> tuple[int, dict]:
        resp = await self._response("/gopro/camera/setting", {"setting": setting, "option": option})
        try:
            body = resp.json()
        except ValueError:
            body = {}
        return resp.status_code, body if isinstance(body, dict) else {}

    async def get_recording_settings(self) -> dict:
        """What this camera can record right now, asked from the camera itself.

        The choices depend on the model, the mode and the other settings.
        """
        state = await self._get("/gopro/camera/state")
        current = state.get("settings") or {}
        found: list[dict] = []
        for setting, name in RECORDING_SETTINGS:
            if any(s["name"] == name for s in found):
                continue
            _status, body = await self._setting(setting, NO_SUCH_OPTION)
            options = [
                {"id": o["id"], "name": str(o.get("display_name") or o["id"])}
                for o in body.get("supported_options") or []
                if isinstance(o, dict) and isinstance(o.get("id"), int)
            ]
            if options:
                found.append({"id": setting, "name": name, "value": current.get(str(setting)),
                              "options": _name_options(setting, options)})
        return {"ok": True, "settings": found,
                "recording": (state.get("status") or {}).get(ST_ENCODING, 0) == 1}

    async def set_recording_setting(self, setting: int, option: int) -> dict:
        if setting not in {s for s, _ in RECORDING_SETTINGS}:
            raise CameraRefused("Unknown setting.")
        status, body = await self._setting(setting, option)
        if status == 403 and body.get("supported_options"):
            raise CameraRefused("The camera does not offer this together with its other settings.")
        if status >= 400:
            raise CameraRefused("The camera did not accept this. Turn the webcam off first, then try again.")
        return {"ok": True}

    # -- Media --

    async def get_media_list(self) -> dict:
        data = await self._get("/gopro/media/list")
        files = []
        for group in data.get("media") or []:
            directory = group.get("d", "")
            for f in group.get("fs", []):
                name = f.get("n", "")
                has_proxy = _number(f.get("ls")) > 0 or _number(f.get("glrv")) > 0
                files.append({
                    "directory": directory,
                    "filename": name,
                    "size": _number(f.get("s", 0)),
                    "path": f"{directory}/{name}",
                    "created": _number(f.get("cre", 0)),
                    "video": name.upper().endswith((".MP4", ".360")),
                    "proxy": proxy_path(directory, name) if has_proxy else "",
                    "members": [f"{directory}/{member}" for member in group_members(f)],
                })
        return {"ok": True, "files": files}

    async def get_thumbnail(self, path: str, large: bool = False) -> Optional[bytes]:
        """JPEG preview of a file, or None if the camera has none. Large ones exist for photos only."""
        kind = "screennail" if large else "thumbnail"
        resp = await self._response(_media_url(kind, path))
        return resp.content if resp.is_success else None

    async def stream_file(self, path: str, byte_range: str = "") -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
        """Open a media file. Returns (status code, headers, chunks).

        Videos are gigabytes, so the file is passed on piece by piece.
        ``byte_range`` is a browser's Range header, used to jump in a video.
        """
        client = await self._client()
        http = httpx.AsyncClient(
            base_url=client.base_url, auth=client.auth, verify=client.verify, trust_env=False,
            timeout=httpx.Timeout(30.0, connect=5.0),
        )
        try:
            headers = {"Range": byte_range} if byte_range else None
            request = http.build_request("GET", "/videos/DCIM/" + quote(path), headers=headers)
            resp = await http.send(request, stream=True)
        except BaseException:
            await http.aclose()
            raise

        if resp.status_code not in (200, 206):
            await resp.aclose()
            await http.aclose()

        async def _chunks() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_raw():
                    yield chunk
            finally:
                await resp.aclose()
                await http.aclose()

        return resp.status_code, dict(resp.headers), _chunks()

    async def get_media_info(self, path: str) -> dict:
        data = await self._get(_media_url("info", path))
        return {"ok": True, "metadata": data}

    async def delete_file(self, path: str) -> dict:
        await self._get(_media_url("delete/file", path))
        return {"ok": True, "deleted": path}

    # -- Camera Info --

    async def get_info(self) -> dict:
        data = await self._get("/gopro/camera/info")
        return {"ok": True, "info": data}

    # -- Power --

    async def reboot(self) -> dict:
        try:
            await self._get("/gopro/camera/reboot")
        except Exception:
            pass
        return {"ok": True}

    # -- Digital Zoom --

    async def set_zoom(self, percent: int) -> dict:
        await self._get("/gopro/camera/digital_zoom", {"percent": percent})
        return {"ok": True, "zoom": percent}

    # -- Sleep (via HTTP) --

    async def sleep(self) -> dict:
        try:
            await self._get("/gopro/camera/sleep")
        except Exception:
            pass  # Camera drops connection when sleeping
        return {"ok": True}

    # -- Keep Alive --

    async def keep_alive(self) -> dict:
        await self._get("/gopro/camera/keep_alive")
        return {"ok": True}
