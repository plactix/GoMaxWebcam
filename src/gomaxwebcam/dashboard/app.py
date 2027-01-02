"""
dashboard/app.py — FastAPI application with SSE endpoint for camera status.

Creates a FastAPI app with:
  - GET /api/status/stream — SSE endpoint for live status events (tracker-based)
  - GET /api/events/stream — SSE endpoint for typed reactive events (EventBus)
  - GET /api/status — Single JSON snapshot of current camera status
  - Startup token auth via query parameter or Authorization header

The /api/events/stream endpoint is the primary real-time channel, streaming
typed events (connection, transport, battery, pipeline, error, status) from
the reactive EventBus. Each event carries its own type and data payload.

The /api/status/stream endpoint streams CameraStatus snapshots for backward
compatibility — each event is a complete status snapshot.

Architecture:
    EventBus receives typed events from CameraManager, TransportFailover,
    and other components. SSE subscribers receive events as they happen
    with no polling delay.

    CameraStatusTracker polls Transport + Pipeline every ~1 second for the
    legacy /api/status/stream endpoint and /api/status REST snapshot.

Security:
    A random token is generated at startup and required for all API access.
    Pass it as ?token=<value> or Authorization: Bearer <value>.
    The token is displayed in the system tray / logs for the local user.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import sys
from pathlib import Path
from typing import Any, AsyncGenerator, Awaitable, Callable, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from gomaxwebcam import __version__
from gomaxwebcam.dashboard.status_tracker import CameraStatus, CameraStatusTracker
from gomaxwebcam.dashboard.wizard import WizardState, create_wizard_router
from gomaxwebcam.events import EventBus, EventType

log = logging.getLogger("gomaxwebcam.dashboard.app")

#: Shown when the camera answers a command with an error or not at all
CAMERA_FAILED = "The camera did not accept that. Check that it is on and not showing a menu."

#: Camera files a browser can show
MEDIA_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "mp4": "video/mp4", "lrv": "video/mp4"}

#: Stored when no certificate is known, so the camera's identity is not checked
NO_CERTIFICATE = "none"
REJOIN_TRIES = 4    # A second or more each, until the camera answers over Wi-Fi

# Directory containing static frontend files (index.html, etc.)
STATIC_DIR = Path(__file__).parent / "static"


def _wireless_available() -> bool:
    """Whether the Bluetooth package is there. The Windows .exe build leaves it out."""
    from importlib.util import find_spec
    return find_spec("bleak") is not None


def create_app(
    tracker: Optional[CameraStatusTracker] = None,
    event_bus: Optional[EventBus] = None,
    auth_token: Optional[str] = None,
    wizard_state: Optional[WizardState] = None,
) -> FastAPI:
    """Create the FastAPI dashboard application.

    Args:
        tracker: CameraStatusTracker instance. If None, creates a new one.
        event_bus: EventBus for reactive SSE events. If None, creates a new one.
        auth_token: Startup auth token. If None, generates a random one.
        wizard_state: WizardState for BLE setup wizard. If None, creates a new one.

    Returns:
        Configured FastAPI app with SSE, REST, and wizard endpoints.
    """
    if tracker is None:
        tracker = CameraStatusTracker()

    if event_bus is None:
        event_bus = EventBus()

    if auth_token is None:
        auth_token = secrets.token_urlsafe(32)

    if wizard_state is None:
        wizard_state = WizardState(event_bus=event_bus)
    elif wizard_state._event_bus is None:
        wizard_state.set_event_bus(event_bus)

    app = FastAPI(
        title="GoMaxWebcam Dashboard",
        version=__version__,
        openapi_url=None,
        docs_url=None,    # Disable Swagger UI in production
        redoc_url=None,
    )

    # Store on app state for access in dependencies
    app.state.tracker = tracker
    app.state.event_bus = event_bus
    app.state.auth_token = auth_token
    app.state.wizard = wizard_state
    app.state.bluetooth = None  # BluetoothRemote, once it is used
    app.state.joining_wifi = asyncio.Lock()  # Held while Bluetooth puts a camera on the Wi-Fi

    # -- Auth dependency --

    async def verify_token(
        request: Request,
        token: Optional[str] = Query(None),
    ) -> None:
        """Verify the startup auth token.

        Accepts token via:
          - Query parameter: ?token=<value>
          - Authorization header: Bearer <value>
        """
        expected = request.app.state.auth_token

        # Check query parameter first
        if token and secrets.compare_digest(token, expected):
            return

        # Check Authorization header
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            bearer_token = auth_header[7:]
            if secrets.compare_digest(bearer_token, expected):
                return

        raise HTTPException(status_code=401, detail="Invalid or missing auth token")

    # -- Reactive SSE endpoint (EventBus) --

    @app.get("/api/events/stream")
    async def events_stream(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> StreamingResponse:
        """Server-Sent Events endpoint for real-time typed events.

        Streams typed events from the reactive EventBus as they occur.
        Event types: connection, transport, battery, pipeline, error, status.

        SSE format:
            event: connection
            data: {"old_state": "DISCONNECTED", "new_state": "CONNECTING", ...}

            event: battery
            data: {"level": 85, "charging": false}

            event: transport
            data: {"old_transport": "USB", "new_transport": "COHN", "reason": "failover"}

        Clients receive events immediately — no polling delay.
        Use include_history=true query parameter to replay recent events on connect.
        """
        bus: EventBus = request.app.state.event_bus
        include_history = request.query_params.get("include_history", "").lower() == "true"

        # Parse optional event type filter from query parameter
        # e.g. ?types=connection,battery,pipeline
        types_param = request.query_params.get("types", "")
        event_types: Optional[set[EventType]] = None
        if types_param:
            try:
                event_types = {EventType(t.strip()) for t in types_param.split(",") if t.strip()}
            except ValueError:
                pass  # Invalid type names are ignored, subscribe to all

        # Support Last-Event-ID header for resuming after reconnection.
        # The browser EventSource API sends this header automatically whenever
        # the connection is re-established after a drop, using the last ``id:``
        # field received from the server.
        since_event_id: Optional[int] = None
        last_event_id_header = request.headers.get("last-event-id", "").strip()
        if last_event_id_header:
            try:
                since_event_id = int(last_event_id_header)
            except ValueError:
                log.debug("Ignoring invalid Last-Event-ID header: %r", last_event_id_header)

        async def event_generator() -> AsyncGenerator[str, None]:
            subscription = bus.subscribe(
                event_types=event_types,
                include_history=include_history,
                since_event_id=since_event_id,
            )
            try:
                async for event in subscription:
                    # Check if client disconnected
                    if await request.is_disconnected():
                        break
                    yield event.to_sse()
            except Exception:
                log.debug("SSE events client disconnected")
            finally:
                bus.unsubscribe(subscription)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",  # Disable nginx buffering
            },
        )

    # -- Legacy SSE endpoint (tracker-based) --

    @app.get("/api/status/stream")
    async def status_stream(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> StreamingResponse:
        """Server-Sent Events endpoint for live camera status snapshots.

        Streams camera status as JSON events whenever the status changes.
        Each event contains a complete CameraStatus snapshot.

        SSE format:
            event: status
            data: {"transport_type": "USB", "connection_state": "STREAMING", ...}

        The first event is sent immediately with current status.
        Subsequent events are sent on status change (typically every 1s if changed).

        Note: Prefer /api/events/stream for real-time typed events.
        This endpoint is kept for backward compatibility.
        """
        tracker_: CameraStatusTracker = request.app.state.tracker

        async def event_generator() -> AsyncGenerator[str, None]:
            subscription = tracker_.subscribe()
            try:
                async for status in subscription:
                    # Check if client disconnected
                    if await request.is_disconnected():
                        break
                    yield format_sse_event("status", status.to_sse_data())
            except Exception:
                log.debug("SSE client disconnected")
            finally:
                subscription._cleanup()

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",  # Disable nginx buffering
            },
        )

    # -- REST endpoints --

    @app.get("/api/status")
    async def status_snapshot(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Return current camera status as JSON.

        Single snapshot — use /api/events/stream for live updates.
        """
        tracker_: CameraStatusTracker = request.app.state.tracker
        status = tracker_.current
        return JSONResponse(
            content={"status": _status_to_dict(status)},
        )

    @app.get("/api/events/recent")
    async def recent_events(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Return recent event history from the EventBus.

        Returns the last N events (up to 100) as a JSON array.
        Useful for clients that want to catch up on missed events.
        """
        bus: EventBus = request.app.state.event_bus
        events = [e.to_dict() for e in bus.recent_events]
        return JSONResponse(
            content={"events": events, "count": len(events)},
        )

    # -- Dashboard HTML --

    @app.get("/")
    async def dashboard_page(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> HTMLResponse:
        """Serve the main dashboard HTML page.

        The page uses htmx + Alpine.js + Pico CSS + uPlot (all from CDN,
        no build step). The auth token is injected so JS can connect to SSE.
        """
        index_path = STATIC_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="Dashboard HTML not found")
        html = index_path.read_text(encoding="utf-8")
        # Inject the auth token so the frontend can authenticate API calls
        html = html.replace("__AUTH_TOKEN__", request.app.state.auth_token)
        html = html.replace("__APP_VERSION__", __version__)
        # The address holds the access token: never pass it on or keep a copy
        return HTMLResponse(content=html, headers={
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        })

    # -- Pipeline metrics endpoints --

    @app.get("/api/pipeline/health")
    async def pipeline_health(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Return pipeline health assessment against v1 performance baselines.

        Evaluates decode FPS, latency, drop rate, and jitter against
        thresholds derived from v1 proven behavior.

        Returns:
            JSON with health status (healthy/degraded/unhealthy/unknown)
            and per-metric breakdown.
        """
        from dataclasses import asdict

        orch = getattr(request.app.state, "orchestrator", None)
        pipeline = getattr(orch, "pipeline", None) if orch else None

        if pipeline is None:
            return JSONResponse(content={
                "health": {
                    "status": "unknown",
                    "details": "Pipeline not available",
                    "fps_ok": True,
                    "latency_ok": True,
                    "drop_rate_ok": True,
                },
            })

        health = pipeline.get_health()
        return JSONResponse(content={"health": asdict(health)})

    @app.get("/api/pipeline/stats")
    async def pipeline_stats(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Return detailed pipeline statistics for diagnostics.

        Includes decoder stats, vcam stats, latency metrics, and health
        assessment. Used by the dashboard diagnostics panel.
        """
        orch = getattr(request.app.state, "orchestrator", None)
        pipeline = getattr(orch, "pipeline", None) if orch else None

        if pipeline is None:
            return JSONResponse(content={"stats": None, "detail": "Pipeline not running"})

        detailed = pipeline.get_detailed_stats()
        return JSONResponse(content={"stats": detailed})

    # -- Camera control POST endpoints --

    @app.post("/api/camera/resolution")
    async def set_resolution(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Set camera resolution (e.g. 1080p, 720p, 480p).

        Persists to config.toml and applies if orchestrator is available.
        """
        body = await request.json()
        resolution = body.get("resolution", "")
        from gomaxwebcam.config import VideoSection
        if not VideoSection.is_resolution(resolution):
            return JSONResponse(
                status_code=400,
                content={"error": f"Invalid resolution. Must be one of: {tuple(VideoSection._RESOLUTION_CODES)}"},
            )

        # Persist to config
        cfg = _load_config(request)
        if cfg:
            cfg.video.resolution = resolution
            cfg.save()

        # Apply via orchestrator if available
        orch = getattr(request.app.state, "orchestrator", None)
        if orch and hasattr(orch, "set_resolution"):
            if not await orch.set_resolution(resolution):
                return JSONResponse(
                    status_code=502,
                    content={"error": "The camera did not restart its video with this setting."},
                )

        log.info("Resolution set to %s", resolution)
        return JSONResponse(content={"ok": True, "resolution": resolution})

    @app.post("/api/camera/fov")
    async def set_fov(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Set camera field of view (wide, linear, narrow, superview)."""
        body = await request.json()
        fov = body.get("fov", "")
        valid = ("wide", "linear", "narrow", "superview")
        if fov not in valid:
            return JSONResponse(
                status_code=400,
                content={"error": f"Invalid FOV. Must be one of: {valid}"},
            )

        cfg = _load_config(request)
        if cfg:
            cfg.video.fov = fov
            cfg.save()

        orch = getattr(request.app.state, "orchestrator", None)
        if orch and hasattr(orch, "set_fov"):
            if not await orch.set_fov(fov):
                return JSONResponse(
                    status_code=502,
                    content={"error": "The camera did not restart its video with this setting."},
                )

        log.info("FOV set to %s", fov)
        return JSONResponse(content={"ok": True, "fov": fov})

    @app.post("/api/transport/priority")
    async def set_transport_priority(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Reorder transport priority list.

        Body: {"priority": ["USB", "COHN", "WiFi AP"]}
        Persists to config.toml and updates TransportManager.
        """
        body = await request.json()
        priority = body.get("priority", [])
        if not isinstance(priority, list) or not priority:
            return JSONResponse(
                status_code=400,
                content={"error": "priority must be a non-empty list"},
            )

        # Normalize to lowercase for config storage
        priority_lower = [p.lower().replace(" ", "_") for p in priority]

        cfg = _load_config(request)
        if cfg:
            cfg.transport.priority = priority_lower
            cfg.save()

        # Update TransportManager config if available
        orch = getattr(request.app.state, "orchestrator", None)
        if orch:
            tm = getattr(orch, "transport_manager", None)
            if tm:
                registered = tm.registered_transports
                names = [p.upper() for p in priority_lower if p.upper() in registered]
                if names:
                    tm._config.priority = names

        log.info("Transport priority set to %s", priority_lower)
        return JSONResponse(content={"ok": True, "priority": priority_lower})

    @app.post("/api/transport/switch")
    async def switch_transport(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Manually switch to a specific transport.

        Body: {"transport": "USB"} or {"transport": "COHN"}
        """
        body = await request.json()
        transport_name = body.get("transport", "")
        if not transport_name:
            return JSONResponse(
                status_code=400,
                content={"error": "transport name is required"},
            )

        # Normalize name to match registered transport names
        name_map = {
            "usb": "USB",
            "cohn": "COHN",
            "wifi_ap": "WiFi AP",
            "wifi ap": "WiFi AP",
        }
        normalized = name_map.get(transport_name.lower(), transport_name.upper())

        orch = getattr(request.app.state, "orchestrator", None)
        if not orch:
            return JSONResponse(
                status_code=503,
                content={"error": "Orchestrator not available"},
            )

        tm = getattr(orch, "transport_manager", None)
        if not tm:
            return JSONResponse(
                status_code=503,
                content={"error": "TransportManager not available"},
            )

        success = await tm.force_failover(normalized)
        log.info("Transport switch to '%s': %s", normalized, "success" if success else "failed")
        content = {"ok": success, "transport": normalized}
        if not success:
            content["error"] = (
                "Could not connect over Wi\u2011Fi. Is the camera set up for it and switched on?"
                if normalized == "COHN" else
                "The camera does not answer over USB. Unplug the cable, wait a few seconds and plug it in again."
            )
        return JSONResponse(content=content)

    @app.post("/api/settings/auto-start")
    async def set_auto_start(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Toggle auto-start on login.

        Body: {"enabled": true/false}
        Persists to config.toml.
        """
        body = await request.json()
        enabled = bool(body.get("enabled", False))

        from gomaxwebcam import autostart
        if autostart.is_supported() and not await asyncio.to_thread(autostart.set_enabled, enabled):
            return JSONResponse(
                status_code=500,
                content={"error": "Windows did not allow changing the startup setting."},
            )

        cfg = _load_config(request)
        if cfg:
            cfg.dashboard.auto_start = enabled
            cfg.save()

        log.info("Auto-start set to %s", enabled)
        return JSONResponse(content={"ok": True, "auto_start": enabled})

    @app.post("/api/settings")
    async def update_settings(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Update miscellaneous settings and persist to config.toml.

        Body: any combination of setting keys:
          - ble_wake_mode: "always_on" or "battery_saver"
          - debug_logging: true/false
          - auto_start: true/false
        """
        body = await request.json()
        cfg = _load_config(request)
        if not cfg:
            return JSONResponse(
                status_code=503,
                content={"error": "Config not available"},
            )

        valid_ble_wake_modes = {"always_on", "battery_saver"}
        if "ble_wake_mode" in body:
            mode = body["ble_wake_mode"]
            if mode in valid_ble_wake_modes:
                cfg.transport.ble_wake_mode = mode
            else:
                log.warning("Ignoring invalid ble_wake_mode=%r", mode)
        if "debug_logging" in body:
            cfg.logging.debug = bool(body["debug_logging"])
            logging.getLogger("gomaxwebcam").setLevel(
                logging.DEBUG if cfg.logging.debug else logging.INFO)
        if "open_browser_on_start" in body:
            cfg.dashboard.open_browser_on_start = bool(body["open_browser_on_start"])
        if "advanced_view" in body:
            cfg.dashboard.advanced_view = bool(body["advanced_view"])
        if "auto_start" in body:
            cfg.dashboard.auto_start = bool(body["auto_start"])
        if isinstance(body.get("shortcuts"), dict):
            cfg.dashboard.shortcuts = [
                f"{action}={key}" for action, key in body["shortcuts"].items()
                if re.fullmatch(r"[a-z]{1,20}", str(action)) and isinstance(key, str) and len(key) <= 30
            ]

        cfg.save()
        log.info("Settings updated: %s", list(body.keys()))
        return JSONResponse(content={"ok": True, "updated": list(body.keys())})

    @app.get("/api/settings")
    async def get_settings(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Return current settings from config.toml."""
        cfg = _load_config(request)
        if not cfg:
            return JSONResponse(content={"settings": {}})

        orch = getattr(request.app.state, "orchestrator", None)
        tm_status = {}
        if orch:
            tm = getattr(orch, "transport_manager", None)
            if tm:
                tm_status = tm.get_status()

        return JSONResponse(content={
            "settings": {
                "resolution": cfg.video.resolution,
                "fov": cfg.video.fov,
                "transport_priority": cfg.transport.priority,
                "ble_wake_mode": cfg.transport.ble_wake_mode,
                "debug_logging": cfg.logging.debug,
                "auto_start": cfg.dashboard.auto_start,
                "advanced_view": cfg.dashboard.advanced_view,
                "shortcuts": dict(
                    item.split("=", 1) for item in cfg.dashboard.shortcuts
                    if isinstance(item, str) and "=" in item
                ),
                "open_browser_on_start": cfg.dashboard.open_browser_on_start,
                "udp_port": cfg.advanced.udp_port,
            },
            "wireless": _wireless_available(),
            "wireless_command": "" if getattr(sys, "frozen", False)
            else f'"{sys.executable}" -m pip install bleak',
            "transport_status": tm_status,
        })

    # -- Keyboard shortcut action endpoints --

    @app.post("/api/camera/pause")
    async def toggle_pause(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Toggle stream pause / resume via the keyboard shortcut (P key).

        - paused=true  → other apps keep seeing the current picture
        - paused=false → live video again

        Body: {"paused": true|false}

        If no pipeline is active (camera not connected), returns ok=true with a
        detail message so the frontend can display a friendly toast.
        """
        body = await request.json()
        want_pause = bool(body.get("paused", True))

        orch = getattr(request.app.state, "orchestrator", None)
        pipeline = getattr(orch, "pipeline", None) if orch else None

        if pipeline is None:
            return JSONResponse(content={
                "ok": True,
                "paused": want_pause,
                "detail": "No active pipeline — connect a camera first",
            })

        if want_pause:
            pipeline.pause()
            log.info("Stream paused")
        else:
            pipeline.resume()
            log.info("Stream resumed")

        return JSONResponse(content={"ok": True, "paused": want_pause})

    @app.post("/api/camera/reconnect")
    async def reconnect_camera(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Force a camera reconnect via the keyboard shortcut (R key).

        Triggers a transport failover cycle so the app re-discovers and
        reconnects the best available transport (USB → COHN → WiFi AP).

        Returns immediately — the reconnect happens asynchronously and
        status updates arrive via the SSE stream.
        """
        orch = getattr(request.app.state, "orchestrator", None)
        if not orch:
            return JSONResponse(
                status_code=503,
                content={"error": "App not fully started yet — try again in a moment"},
            )

        tm = getattr(orch, "transport_manager", None)
        if not tm:
            return JSONResponse(
                status_code=503,
                content={"error": "Transport manager not available"},
            )

        # Fire the failover asynchronously so we return immediately.
        # Empty string → use the priority list rather than a specific transport.
        async def _safe_reconnect():
            try:
                await tm.reconnect()
            except Exception as e:
                log.error("Keyboard reconnect failed: %s", e, exc_info=True)

        task = asyncio.create_task(_safe_reconnect(), name="kbd-reconnect")
        request.app.state.reconnect_task = task  # Keeps it from being collected
        log.info("Reconnect triggered via keyboard shortcut")
        return JSONResponse(content={"ok": True, "detail": "Reconnecting…"})

    @app.post("/api/usb/refresh")
    async def refresh_usb(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        """Look for a GoPro on USB now, say whether there is one, and connect to it."""
        from gomaxwebcam.discovery import find_gopro_device
        tm = getattr(getattr(request.app.state, "orchestrator", None), "transport_manager", None)
        if tm is None:
            return JSONResponse(status_code=503, content={"error": "The app is still starting."})
        try:
            device = await find_gopro_device()
        except Exception as e:
            log.error("USB search failed: %s", e, exc_info=True)
            return JSONResponse(status_code=500, content={"error": "Could not search USB. Try again."})
        log.info("USB refresh: %s", "GoPro found" if device else "no GoPro")
        if device is None:
            return JSONResponse(content={"ok": True, "found": False, "message": (
                "This PC does not see a GoPro on USB. Check that the camera is on and not frozen, "
                "then try another cable or USB port. Some cables only charge."
            )})

        async def connect() -> None:
            try:
                if tm.active_transport is not None:
                    await tm.force_failover("USB")  # Keeps the current picture until USB works
                else:
                    await tm.reconnect()
            except Exception as e:
                log.error("Connecting after the USB refresh failed: %s", e, exc_info=True)

        request.app.state.reconnect_task = asyncio.create_task(connect(), name="usb-refresh")
        return JSONResponse(content={"ok": True, "found": True, "message": "GoPro found on USB. Connecting\u2026"})

    @app.post("/api/camera/webcam")
    async def turn_webcam(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        """Turn the webcam on or off without quitting. Body: {"running": true|false}"""
        running = bool((await request.json()).get("running", True))
        orch = getattr(request.app.state, "orchestrator", None)
        if orch is None:
            return JSONResponse(status_code=503, content={"error": "The app is still starting."})
        await orch.set_running(running)
        return JSONResponse(content={"ok": True, "running": running})

    @app.post("/api/camera/visibility")
    async def toggle_visibility(
        request: Request,
        _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """Toggle virtual camera output visibility (V key).

        When hidden the virtual camera outputs a blank (black) frame so apps
        like OBS still see a connected camera but receive no live content.
        When visible the live GoPro feed is restored to the virtual camera.

        This is distinct from pause (P key), which holds the last frame.
        Visibility lets the user blank the virtual camera without stopping
        decode or disconnecting the GoPro.

        Body: {"hidden": true|false}

        If no pipeline is active, returns ok=true with an explanatory detail
        so the frontend can display a friendly toast.
        """
        body = await request.json()
        want_hidden = bool(body.get("hidden", True))

        orch = getattr(request.app.state, "orchestrator", None)
        pipeline = getattr(orch, "pipeline", None) if orch else None

        if pipeline is None:
            return JSONResponse(content={
                "ok": True,
                "hidden": want_hidden,
                "detail": "No active pipeline — connect a camera first",
            })

        if want_hidden:
            pipeline.hide()
            log.info("Virtual camera hidden via keyboard shortcut")
        else:
            pipeline.show()
            log.info("Virtual camera shown via keyboard shortcut")

        return JSONResponse(content={"ok": True, "hidden": want_hidden})

    # -- Camera control API (open-gopro SDK passthrough) --

    from gomaxwebcam.camera_api import CameraAPI, CameraNotConnected, CameraRefused

    def _transport_manager():
        return getattr(getattr(app.state, "orchestrator", None), "transport_manager", None)

    def _get_gopro_handle():
        tm = _transport_manager()
        if not tm:
            return None
        return tm.active_transport.gopro_handle if tm.active_transport else tm.control_client()

    async def _camera_lost() -> None:
        tm = _transport_manager()
        if tm:
            await tm.drop_control_client()

    app.state.camera_api = CameraAPI(get_gopro=_get_gopro_handle, on_lost=_camera_lost)
    # Cameras hang when a whole page of thumbnails is asked for at once
    thumbnail_slots = asyncio.Semaphore(2)

    async def _camera_call(request: Request, method: str, **kwargs) -> JSONResponse:
        api: CameraAPI = request.app.state.camera_api
        try:
            result = await getattr(api, method)(**kwargs)
            return JSONResponse(content=result)
        except CameraNotConnected:
            return JSONResponse(status_code=503, content={"ok": False, "error": "Camera not connected"})
        except CameraRefused as e:
            return JSONResponse(status_code=409, content={"ok": False, "error": str(e)})
        except Exception as e:
            log.error("Camera API error (%s): %r", method, e)
            return JSONResponse(status_code=502, content={"ok": False, "error": CAMERA_FAILED})

    @app.post("/api/camera/shutter/start")
    async def start_recording(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        return await _camera_call(request, "start_recording")

    @app.post("/api/camera/shutter/stop")
    async def stop_recording(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        return await _camera_call(request, "stop_recording")

    @app.post("/api/camera/highlight")
    async def highlight(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        return await _camera_call(request, "highlight")

    @app.get("/api/camera/presets")
    async def get_presets(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        return await _camera_call(request, "get_presets")

    @app.post("/api/camera/preset")
    async def load_preset(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        body = await request.json()
        return await _camera_call(request, "load_preset", preset_id=body.get("id", 0))

    @app.post("/api/camera/preset-group")
    async def load_preset_group(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        body = await request.json()
        return await _camera_call(request, "load_preset_group", group_id=body.get("id", 0))

    @app.get("/api/camera/state")
    async def camera_state(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        answer = await _camera_call(request, "get_state")
        preview = _preview(request)
        if preview is not None:
            preview.camera_answered(answer.status_code == 200)
        return answer

    @app.get("/api/camera/recording-settings")
    async def recording_settings(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        return await _camera_call(request, "get_recording_settings")

    @app.post("/api/camera/recording-settings")
    async def set_recording_setting(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        body = await request.json()
        setting, option = body.get("setting"), body.get("option")
        if type(setting) is not int or type(option) is not int:
            return JSONResponse(status_code=400, content={"error": "setting and option must be numbers"})
        return await _camera_call(request, "set_recording_setting", setting=setting, option=option)

    @app.get("/api/camera/info")
    async def camera_info(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        return await _camera_call(request, "get_info")

    @app.get("/api/media/list")
    async def media_list(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        return await _camera_call(request, "get_media_list")

    @app.get("/api/media/info")
    async def media_info(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        path = request.query_params.get("path", "")
        if not path:
            return JSONResponse(status_code=400, content={"error": "path required"})
        return await _camera_call(request, "get_media_info", path=path)

    @app.delete("/api/media/file")
    async def delete_media(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        body = await request.json()
        path = body.get("path", "")
        if not path:
            return JSONResponse(status_code=400, content={"error": "path required"})
        return await _camera_call(request, "delete_file", path=path)

    @app.get("/api/media/thumbnail")
    async def media_thumbnail(request: Request, _auth: None = Depends(verify_token)):
        """Pass on a thumbnail from the camera."""
        path = request.query_params.get("path", "")
        if not path:
            return JSONResponse(status_code=400, content={"error": "path required"})
        api: CameraAPI = request.app.state.camera_api
        try:
            async with thumbnail_slots:
                image = await api.get_thumbnail(path, large=request.query_params.get("large") == "1")
        except CameraNotConnected:
            return JSONResponse(status_code=503, content={"error": "Camera not connected"})
        except Exception as e:
            log.debug("Thumbnail failed: %r", e)
            return JSONResponse(status_code=502, content={"error": CAMERA_FAILED})
        if not image:
            return JSONResponse(status_code=404, content={"error": "Thumbnail not found"})
        return Response(content=image, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/media/view")
    async def view_media(request: Request, _auth: None = Depends(verify_token)):
        """Pass on a photo or video to show in the page. Supports jumping within a video."""
        path = request.query_params.get("path", "")
        kind = MEDIA_TYPES.get(path.rsplit(".", 1)[-1].lower())
        if kind is None:
            return JSONResponse(status_code=400, content={"error": "This kind of file cannot be shown."})
        api: CameraAPI = request.app.state.camera_api
        try:
            status, headers, chunks = await api.stream_file(path, request.headers.get("range", ""))
        except CameraNotConnected:
            return JSONResponse(status_code=503, content={"error": "Camera not connected"})
        except Exception as e:
            log.debug("Showing a file failed: %r", e)
            return JSONResponse(status_code=502, content={"error": CAMERA_FAILED})
        if status not in (200, 206):
            await chunks.aclose()
            return JSONResponse(status_code=404, content={"error": "File not found"})
        passed_on = {k: headers[k] for k in ("content-length", "content-range", "accept-ranges") if k in headers}
        return StreamingResponse(chunks, status_code=status, media_type=kind, headers=passed_on)

    @app.get("/api/media/download")
    async def download_media(request: Request, _auth: None = Depends(verify_token)):
        """Pass on a media file from the camera."""
        path = request.query_params.get("path", "")
        if not path:
            return JSONResponse(status_code=400, content={"error": "path required"})
        api: CameraAPI = request.app.state.camera_api
        try:
            status, headers, chunks = await api.stream_file(path)
        except CameraNotConnected:
            return JSONResponse(status_code=503, content={"error": "Camera not connected"})
        except Exception as e:
            log.debug("Download failed: %r", e)
            return JSONResponse(status_code=502, content={"error": CAMERA_FAILED})
        if status != 200:
            await chunks.aclose()
            return JSONResponse(status_code=404, content={"error": "File not found"})
        filename = re.sub(r"[^A-Za-z0-9._-]", "_", path.rsplit("/", 1)[-1])
        out = {"Content-Disposition": f'attachment; filename="{filename}"'}
        if "content-length" in headers:
            out["Content-Length"] = headers["content-length"]
        return StreamingResponse(chunks, media_type="application/octet-stream", headers=out)

    @app.post("/api/camera/reboot")
    async def reboot_camera(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        return await _camera_call(request, "reboot")

    @app.post("/api/camera/sleep")
    async def sleep_camera(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        answer = await _camera_call(request, "sleep")
        if answer.status_code == 200 and _preview(request) is not None:
            _preview(request).sleep()
        return answer

    @app.post("/api/ble/wake")
    async def ble_wake(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        """Wake a sleeping camera. Connecting over Bluetooth is enough."""
        if _preview(request) is not None:
            _preview(request).wake()
        return await _remote_call(request, lambda remote: _wake(remote))

    # -- Bluetooth remote --

    @app.get("/api/ble/remote")
    async def ble_remote(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        remote = request.app.state.bluetooth
        if remote is None or not remote.connected:
            return JSONResponse(content={"ok": True, "connected": False})
        return await _remote_call(request, lambda remote: remote.status())

    @app.post("/api/ble/remote/connect")
    async def ble_remote_connect(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        return await _remote_call(request, lambda remote: remote.connect())

    @app.post("/api/ble/remote/disconnect")
    async def ble_remote_disconnect(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        await release_bluetooth(request.app)
        return JSONResponse(content={"ok": True, "connected": False})

    @app.post("/api/ble/remote/command")
    async def ble_remote_command(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        """Run one command of ble/remote.py. Body: {"command": "record"}"""
        from gomaxwebcam.ble.remote import COMMANDS
        command = (await request.json()).get("command")
        if command not in COMMANDS:
            return JSONResponse(status_code=400, content={"ok": False, "error": "Unknown command"})
        if command == "sleep" and _preview(request) is not None:
            _preview(request).sleep()
        return await _remote_call(request, lambda remote: remote.command(command))

    @app.post("/api/camera/zoom")
    async def set_zoom(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        body = await request.json()
        percent = int(body.get("percent", 0))
        if not 0 <= percent <= 100:
            return JSONResponse(status_code=400, content={"error": "percent must be 0-100"})
        return await _camera_call(request, "set_zoom", percent=percent)

    @app.post("/api/ble/auto-connect")
    async def ble_auto_connect(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        """Wake a camera that was set up before, put it back on the Wi-Fi, and use it."""
        from gomaxwebcam.ble.gatt_client import BluetoothError

        try:
            async with request.app.state.joining_wifi:
                await release_bluetooth(request.app)
                camera, ip, info = await _bluetooth_to_wifi(request.app)
        except BluetoothError as e:
            return JSONResponse(content={"ok": False, "error": str(e)})
        except Exception as e:
            log.error("Bluetooth connection failed: %s", e, exc_info=True)
            return JSONResponse(content={"ok": False, "error": "Could not connect over Bluetooth. Is Bluetooth on?"})
        return JSONResponse(content={
            "ok": True, "ip": ip, "camera_name": camera.name, "model": info.get("model_name", "GoPro"),
        })

    @app.post("/api/cohn/credentials")
    async def set_cohn_credentials(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        """Set or update COHN credentials for direct camera access."""
        body = await request.json()
        ip = body.get("ip", "")
        user = body.get("username", "gopro")
        password = body.get("password", "")
        if not ip or not password:
            return JSONResponse(status_code=400, content={"error": "ip and password required"})
        from gomaxwebcam.transport.cohn_persistence import StoredCOHNCredentials
        error, info = await _verify_and_use(request.app, StoredCOHNCredentials(
            ip_address=ip, username=user, password=password,
            certificate=body.get("certificate") or NO_CERTIFICATE,
            camera_serial=str(body.get("serial") or "") or "GoPro",
        ))
        if error:
            return JSONResponse(status_code=502, content={"ok": False, "error": error})
        return JSONResponse(content={"ok": True, "ip": ip, "model": info.get("model_name", "GoPro")})

    # -- Live preview snapshot (the actual virtual-camera output) --

    @app.get("/api/preview/frame.jpg")
    async def preview_frame(request: Request, _auth: None = Depends(verify_token)):
        """Return the latest decoded webcam frame as a JPEG.

        This is the exact image GoMaxWebcam is sending to the virtual camera
        (i.e. what Zoom/Teams/OBS see), so the dashboard's Live Preview shows
        the real feed. While the webcam is off it is the camera's own preview. Returns 503
        when no frame is available yet (pipeline not streaming).
        """
        orch = getattr(request.app.state, "orchestrator", None)
        pipeline = getattr(orch, "pipeline", None) if orch else None
        sink = getattr(pipeline, "vcam_sink", None) if pipeline else None
        frame = getattr(sink, "last_frame", None) if sink else None
        preview = _preview(request) if pipeline is None else None
        if preview is not None:
            frame = preview.watch()
        if frame is None and preview is not None:
            reason = {"ok": False, "error": preview.error, "asleep": preview.asleep}
            return JSONResponse(status_code=503, content=reason)
        if frame is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "No live frame yet"},
            )

        try:
            jpeg = await asyncio.to_thread(_encode_frame_jpeg, frame)
        except Exception as exc:  # pragma: no cover - encoder edge cases
            log.debug("Preview JPEG encode failed: %s", exc)
            return JSONResponse(
                status_code=500,
                content={"ok": False, "error": "Could not encode frame"},
            )
        if jpeg is None:
            return JSONResponse(
                status_code=500,
                content={"ok": False, "error": "No JPEG encoder available"},
            )
        return Response(
            content=jpeg,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    # -- Guided camera test --

    def _camera_test(request: Request) -> Any:
        return getattr(request.app.state, "camera_test", None)

    @app.get("/api/test")
    async def camera_test_state(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        from gomaxwebcam.camera_test import MODELS
        test = _camera_test(request)
        return JSONResponse(content={
            "models": MODELS, "test": test.state() if test is not None else None,
        })

    @app.post("/api/test/start")
    async def camera_test_start(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        from gomaxwebcam.camera_test import CameraTest
        orch = getattr(request.app.state, "orchestrator", None)
        if orch is None:
            return JSONResponse(status_code=503, content={"error": "The app is still starting."})
        test = _camera_test(request)
        if test is not None:
            await test.cancel()
        test = request.app.state.camera_test = CameraTest(orch)
        test.start()
        return JSONResponse(content={"ok": True, "test": test.state()})

    @app.post("/api/test/{action}")
    async def camera_test_action(
        action: str, request: Request, _auth: None = Depends(verify_token),
    ) -> JSONResponse:
        """skip the current step, cancel the run, or build the report."""
        from gomaxwebcam import camera_report
        test = _camera_test(request)
        if test is None:
            return JSONResponse(status_code=409, content={"error": "Start the test first."})
        if action == "skip":
            test.skip_step()
        elif action == "cancel":
            await test.cancel()
            request.app.state.camera_test = None
        elif action == "report":
            body = await request.json()
            if isinstance(body.get("model"), str) and body["model"].strip():
                test.set_model(body["model"])
            report = test.report(body.get("answers"))
            return JSONResponse(content={
                "address": camera_report.ADDRESS,
                "subject": camera_report.subject(report),
                "text": camera_report.as_text(report),
                "mailto": camera_report.mailto(report),
                "file_name": camera_report.file_name(report),
                "report": report,
            })
        else:
            return JSONResponse(status_code=404, content={"error": "Unknown action"})
        return JSONResponse(content={"ok": True})

    # -- Virtual camera, updates, quitting --

    @app.get("/api/driver")
    async def driver_status(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        """Whether other apps can see our camera, and whether we can fix it if not."""
        from gomaxwebcam import driver
        return JSONResponse(content={
            "can_install": driver.can_install(),
            "available": request.app.state.tracker.current.output_available,
            "device": request.app.state.tracker.current.output_device,
        })

    @app.post("/api/driver/install")
    async def install_driver(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        """Install the bundled virtual camera. Windows asks the user first."""
        from gomaxwebcam import driver
        error = await asyncio.to_thread(driver.install)
        if error:
            return JSONResponse(status_code=500, content={"ok": False, "error": error})
        return JSONResponse(content={"ok": True})

    @app.get("/api/update")
    async def check_update(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        """Look for a newer release. Only runs when the user asks."""
        from gomaxwebcam.update_checker import fetch_latest_release
        return JSONResponse(content=await fetch_latest_release())

    @app.post("/api/quit")
    async def quit_app(request: Request, _auth: None = Depends(verify_token)) -> JSONResponse:
        request_quit = getattr(request.app.state, "request_quit", None)
        if request_quit is None:
            return JSONResponse(status_code=503, content={"error": "Not available"})
        request_quit()
        return JSONResponse(content={"ok": True})

    # -- Health (no auth required) --

    @app.get("/health")
    async def health() -> JSONResponse:
        """Health check endpoint (no auth required)."""
        return JSONResponse(content={"ok": True})

    # -- Wizard router (BLE setup endpoints) --
    wizard_router = create_wizard_router()
    # Wizard endpoints use the same auth dependency
    app.include_router(wizard_router, dependencies=[Depends(verify_token)])

    # -- Static file mount --
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    return app


async def release_bluetooth(app: FastAPI) -> None:
    """Close the Bluetooth remote: a connected camera cannot be found or used otherwise."""
    if app.state.bluetooth is not None:
        await app.state.bluetooth.disconnect()


async def _wake(remote: Any) -> None:
    if remote.connected:
        return  # Awake already, and in use
    await remote.connect()
    await asyncio.sleep(2)  # The camera needs a moment, and sleeps again if we leave too early
    await remote.disconnect()


def _preview(request: Request) -> Any:
    """The camera's own preview, or None while the webcam is on."""
    orch = getattr(request.app.state, "orchestrator", None)
    manager = getattr(orch, "transport_manager", None)
    return orch.preview if getattr(manager, "suspended", False) is True else None


async def _remote_call(request: Request, action: Callable[[Any], Awaitable[Any]]) -> JSONResponse:
    """Run something on the Bluetooth remote and answer with its state."""
    from gomaxwebcam.ble.gatt_client import BluetoothError
    from gomaxwebcam.ble.remote import BluetoothRemote

    remote = request.app.state.bluetooth
    if remote is None:
        remote = request.app.state.bluetooth = BluetoothRemote()
    try:
        result = await action(remote)
    except BluetoothError as e:
        return JSONResponse(content={"ok": False, "error": str(e), "connected": remote.connected})
    return JSONResponse(content={
        "ok": True, "connected": remote.connected, "camera_name": remote.camera_name, **(result or {}),
    })


async def _bluetooth_to_wifi(app: FastAPI, known: Optional[set[str]] = None) -> tuple[Any, str, dict]:
    """Find a camera over Bluetooth and use it over Wi-Fi. Raises BluetoothError.

    With ``known`` (serial number endings) any other camera is left alone, and
    nothing new is created on the camera.
    """
    from gomaxwebcam.ble.gatt_client import BluetoothError
    from gomaxwebcam.ble.remote import connect_to, find_camera

    camera = await find_camera()
    if known is not None and camera.serial_suffix not in known:
        raise BluetoothError("The camera found over Bluetooth was not set up before.")
    client = await connect_to(camera.address)
    try:
        ip, info = await _connect_known_camera(
            app, client, camera.serial_suffix or "GoPro", may_renew=known is None)
    finally:
        await client.disconnect()
    return camera, ip, info


async def join_wifi(app: FastAPI) -> bool:
    """Put the known camera back on the Wi-Fi without being asked; True if it then answers."""
    from gomaxwebcam.ble.gatt_client import BluetoothError
    from gomaxwebcam.transport.cohn_persistence import CohnCredentialStore

    remote = app.state.bluetooth
    if app.state.joining_wifi.locked() or (remote is not None and remote.connected):
        return False  # Bluetooth is in use
    known = {c.camera_serial[-4:] for c in CohnCredentialStore().list_cameras() if c.camera_serial != "GoPro"}
    if not known:
        return False
    async with app.state.joining_wifi:
        try:
            await _bluetooth_to_wifi(app, known)
            return True
        except BluetoothError as e:
            log.info("Could not get Wi-Fi ready over Bluetooth: %s", e)
        except Exception as e:
            log.warning("Getting Wi-Fi ready over Bluetooth failed: %r", e)
    return False


async def _connect_known_camera(
    app: FastAPI, client, serial: str, may_renew: bool = True,
) -> tuple[str, dict]:
    """Return the address and info of a camera set up before. Raises BluetoothError."""
    from gomaxwebcam.ble.cohn import COHNProvisioner
    from gomaxwebcam.ble.gatt_client import BluetoothError
    from gomaxwebcam.transport.cohn import find_gopro_on_network
    from gomaxwebcam.transport.cohn_persistence import CohnCredentialStore, StoredCOHNCredentials

    async def use(creds, ip: str) -> tuple[str, dict]:
        return await _verify_and_use(app, StoredCOHNCredentials(
            ip_address=ip, username=creds.username, password=creds.password,
            certificate=creds.certificate or NO_CERTIFICATE, camera_serial=serial,
        ))

    camera = COHNProvisioner(client)
    creds = await camera.get_credentials()
    if not creds.password:
        raise BluetoothError("This camera has not joined your Wi\u2011Fi yet. Press Set up the camera.")
    ip = creds.ip_address
    if ip.count(".") == 3 and not ip.endswith(".") and ip != "0.0.0.0":
        error, info = await use(creds, ip)
    else:
        if not await camera.rejoin_wifi():
            raise BluetoothError(
                "The camera is not on your network now. "
                "Press Set up the camera to put it on the same Wi\u2011Fi as this PC."
            )
        # It often does not tell its address now, but routers mostly give the same one again
        saved = [c.ip_address for c in CohnCredentialStore().list_cameras() if c.password == creds.password]
        ip = (saved[-1] if saved else await find_gopro_on_network(5.0)) or ""
        error, info = "No address", {}
        for _ in range(REJOIN_TRIES if ip else 0):
            error, info = await use(creds, ip)
            if not error:
                break
            await asyncio.sleep(1.0)
    if error and may_renew:
        # New access makes the camera tell its address
        log.info("Asking the camera for new access: %s", error)
        creds = await camera.get_credentials(create=True, renew=True)
        ip = creds.ip_address
        error, info = await use(creds, ip)
    if error:
        raise BluetoothError(error)
    return ip, info


async def _verify_and_use(app: FastAPI, creds) -> tuple[str, dict]:
    """Check Wi-Fi credentials against the camera, then save and use them.

    Returns (error message or "", camera info).
    """
    from gomaxwebcam.transport.camera_http import CameraHttpClient, CameraHttpError
    from gomaxwebcam.transport.cohn_persistence import CohnCredentialStore

    host, _, port = creds.ip_address.partition(":")
    try:
        client = CameraHttpClient(
            host, int(port) if port else 443, https=True, username=creds.username,
            password=creds.password, certificate=creds.certificate,
        )
        try:
            await client.open()
            info = client.info
        finally:
            await client.close()
    except CameraHttpError as exc:
        hint = "" if exc.credentials else " Check that the PC and the camera are on the same Wi-Fi network."
        return f"{exc}{hint}", {}
    except ValueError:
        return "That address or certificate is not valid.", {}

    if creds.camera_serial == "GoPro" and info.get("serial_number"):
        creds.camera_serial = str(info["serial_number"])[-4:]
    CohnCredentialStore().store_credentials(creds)
    orch = getattr(app.state, "orchestrator", None)
    if orch is not None:
        orch.use_cohn_credentials(creds)
    return "", info


def format_sse_event(event: str, data: str) -> str:
    """Format a server-sent event string.

    Args:
        event: Event type name.
        data: JSON data string.

    Returns:
        SSE-formatted string with event type and data fields.
    """
    return f"event: {event}\ndata: {data}\n\n"


def _load_config(request: Request):
    """Load the Config instance from app state or from disk.

    Returns a Config object, or None if config loading fails.
    """
    # Check if config is already cached on app state
    cfg = getattr(request.app.state, "config", None)
    if cfg is not None:
        return cfg

    try:
        from gomaxwebcam.config import Config
        cfg = Config.load()
        request.app.state.config = cfg
        return cfg
    except Exception:
        log.debug("Failed to load config", exc_info=True)
        return None


def _status_to_dict(status: CameraStatus) -> dict:
    """Convert CameraStatus to a JSON-serializable dict."""
    return status.to_dict()


def _encode_frame_jpeg(frame, quality: int = 70) -> Optional[bytes]:
    """Encode a BGR24 numpy frame to JPEG bytes for the live preview.

    The virtual-camera sink stores frames in BGR24 (OpenCV/Unity Capture
    order). We convert to RGB and JPEG-encode with Pillow (already present
    via pystray). Returns None if no encoder is available so the caller can
    return a clean error instead of crashing.
    """
    try:
        from PIL import Image
    except Exception:
        return None

    # The dashboard shows it at half size at most
    if frame.shape[1] >= 1280:
        frame = frame[::2, ::2]

    # BGR24 → RGB by reversing the last axis; .copy() makes it contiguous.
    rgb = frame[:, :, ::-1].copy()
    img = Image.fromarray(rgb)
    import io
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()
