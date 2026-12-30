"""
camera_api.py — Camera control for the dashboard.

Sends Open GoPro requests over the connection that is currently streaming, so
recording, presets and media work the same over USB and Wi-Fi.
"""

from __future__ import annotations

import logging
from typing import Any, AsyncIterator, Callable, Optional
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


class CameraNotConnected(Exception):
    pass


class CameraAPI:
    """Camera commands for the dashboard.

    Args:
        get_gopro: Returns the active CameraHttpClient, or None.
    """

    def __init__(self, get_gopro: Callable[[], Any]):
        self._get_gopro = get_gopro

    def _client(self) -> Any:
        client = self._get_gopro()
        if client is None:
            raise CameraNotConnected()
        return client

    async def _response(self, path: str, params: Optional[dict] = None) -> httpx.Response:
        return await self._client().request(path, params=params, timeout=REQUEST_TIMEOUT_S)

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

    # -- Media --

    async def get_media_list(self) -> dict:
        data = await self._get("/gopro/media/list")
        files = []
        for group in data.get("media") or []:
            directory = group.get("d", "")
            for f in group.get("fs", []):
                name = f.get("n", "")
                size = f.get("s", "0")
                files.append({
                    "directory": directory,
                    "filename": name,
                    "size": int(size) if str(size).isdigit() else 0,
                    "path": f"{directory}/{name}",
                })
        return {"ok": True, "files": files}

    async def get_thumbnail(self, path: str) -> Optional[bytes]:
        """JPEG thumbnail of a file, or None if the camera has none."""
        resp = await self._response("/gopro/media/thumbnail", {"path": path})
        return resp.content if resp.is_success else None

    async def stream_file(self, path: str) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
        """Open a media file. Returns (status code, headers, chunks).

        Videos are gigabytes, so the file is passed on piece by piece.
        """
        client = self._client()
        http = httpx.AsyncClient(
            base_url=client.base_url, auth=client.auth, verify=client.verify, trust_env=False,
            timeout=httpx.Timeout(30.0, connect=5.0),
        )
        try:
            request = http.build_request("GET", "/videos/DCIM/" + quote(path))
            resp = await http.send(request, stream=True)
        except BaseException:
            await http.aclose()
            raise

        async def _chunks() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_raw():
                    yield chunk
            finally:
                await resp.aclose()
                await http.aclose()

        return resp.status_code, dict(resp.headers), _chunks()

    async def get_media_info(self, path: str) -> dict:
        data = await self._get("/gopro/media/info", {"path": path})
        return {"ok": True, "metadata": data}

    async def delete_file(self, path: str) -> dict:
        await self._get("/gopro/media/delete/file", {"path": path})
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
