"""
transport_manager.py — Event-driven transport manager with USB→COHN failover.

Listens for USB transport disconnect events and automatically attempts
COHN transport connection as failover. Integrates with the EventBus for
SSE status updates and provides freeze-frame callbacks during transitions.

Architecture:
    TransportManager
      ├── USBTransport (primary)
      │     └── disconnect_listener → triggers COHN failover
      ├── COHNTransport (fallback)
      │     └── disconnect_listener → triggers USB recovery / exhausted
      ├── EventBus (SSE status publishing)
      └── Freeze-frame callbacks (cover the gap during hot-switch)

Thread model:
    All methods run on the asyncio event loop. Disconnect listeners are
    synchronous callbacks invoked on the event loop thread — they schedule
    async failover via asyncio.ensure_future.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Callable, Optional

from gomaxwebcam.events import (
    EventBus,
    connection_event,
    error_event,
    transport_event,
    usb_redetected_event,
)
from gomaxwebcam.transport.base import Transport

log = logging.getLogger("gomaxwebcam.transport_manager")

# Timeouts for failover operations
FAILOVER_DISCOVER_TIMEOUT_S = 10.0
FAILOVER_CONNECT_TIMEOUT_S = 15.0
FAILOVER_STREAM_TIMEOUT_S = 20.0

# Backoff for recovery retries when all transports exhausted
RECOVERY_BACKOFF_BASE_S = 2.0
RECOVERY_BACKOFF_CAP_S = 15.0

# While waiting to retry, how often to check whether a camera was plugged in.
# The check asks Windows for present devices and takes a few milliseconds.
PLUG_IN_CHECK_INTERVAL_S = 1.0

# USB re-detection polling (fail-back from COHN)
USB_POLL_INTERVAL_S = 5.0       # How often to check USB bus when COHN is active
USB_POLL_INITIAL_DELAY_S = 3.0  # Wait before first poll after failover settles
USB_RETRY_CAP_S = 30.0          # Longest pause between tries of a silent USB camera


def _current_task() -> Optional[asyncio.Task]:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


class ManagerState(Enum):
    """State of the transport manager."""
    IDLE = auto()           # Not started, no active transport
    ACTIVE = auto()         # A transport is connected and streaming
    FAILING_OVER = auto()   # Switching from one transport to another
    RECOVERING = auto()     # All transports failed, retrying with backoff
    STOPPED = auto()        # Manager shut down


@dataclass
class TransportManagerConfig:
    """Configuration for the transport manager."""
    # Ordered list of transport names to try (first = highest priority)
    priority: list[str] = field(default_factory=lambda: ["USB", "COHN"])
    # Timeouts for failover operations
    discover_timeout_s: float = FAILOVER_DISCOVER_TIMEOUT_S
    connect_timeout_s: float = FAILOVER_CONNECT_TIMEOUT_S
    stream_timeout_s: float = FAILOVER_STREAM_TIMEOUT_S
    # Backoff for recovery retries
    backoff_base_s: float = RECOVERY_BACKOFF_BASE_S
    backoff_cap_s: float = RECOVERY_BACKOFF_CAP_S
    # Enable automatic recovery retries when all transports exhausted
    auto_recovery: bool = True
    # USB re-detection polling interval when COHN is active
    usb_poll_interval_s: float = USB_POLL_INTERVAL_S


class TransportManager:
    """Event-driven transport manager with automatic USB→COHN failover.

    Registers as a disconnect listener on all transports. When the active
    transport reports an unexpected disconnection, the manager:

      1. Triggers freeze-frame (via on_freeze callback)
      2. Cleans up the failed transport
      3. Attempts to connect the next transport in priority order
      4. On success: unfreezes and publishes transport change event
      5. On failure: tries remaining transports, then enters recovery mode

    Usage::

        bus = EventBus()
        manager = TransportManager(bus)

        manager.register_transport("USB", usb_transport)
        manager.register_transport("COHN", cohn_transport)

        # Start with the highest-priority transport
        await manager.start()

        # On shutdown:
        await manager.stop()

    Args:
        event_bus: SSE event bus for publishing failover events.
        config: Optional manager configuration.
    """

    def __init__(
        self,
        event_bus: EventBus,
        config: Optional[TransportManagerConfig] = None,
    ) -> None:
        self._bus = event_bus
        self._config = config or TransportManagerConfig()

        # Registered transports by name
        self._transports: dict[str, Transport] = {}

        # Current active transport name
        self._active_name: str = ""

        # State machine
        self._state = ManagerState.IDLE

        # Backoff state for recovery
        self._backoff_attempt: int = 0

        # Background recovery task
        self._recovery_task: Optional[asyncio.Task] = None
        self._running: bool = False

        # Failover lock — prevents concurrent failover attempts
        self._failover_lock = asyncio.Lock()

        # Held while a camera is being started
        self._start_lock = asyncio.Lock()

        # USB re-detection polling task (active when COHN is the active transport)
        self._usb_poll_task: Optional[asyncio.Task] = None

        # Freeze-frame callbacks (set by orchestrator or pipeline)
        self.on_freeze: Optional[Callable[[], None]] = None
        self.on_unfreeze: Optional[Callable[[], None]] = None

        # Transport-switch callback (set by orchestrator to rewire pipeline)
        self.on_transport_switch: Optional[Callable[[str, Transport], Any]] = None

        #: Whether a GoPro was on USB at the last check (None = never checked)
        self.camera_present: Optional[bool] = None

        #: The user turned the webcam off; nothing connects until reconnect()
        self.suspended = False
        #: Awaited before the webcam starts again after suspend()
        self.on_resume: Optional[Callable[[], Any]] = None
        self._last_active = ""
        self._reconnects = 0

        #: The camera is plugged in but does not answer over USB, so the
        #: current connection is kept
        self.usb_silent = False

        #: How Wi-Fi stands by while USB is in use; see standby.py
        self.wifi_standby = ""

        # The user left USB with the cable in: stay until it is plugged in anew
        self._usb_declined = False

        # Stats
        self._failover_count: int = 0
        self._last_failover_time: float = 0.0
        self._start_time: float = 0.0

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register_transport(self, name: str, transport: Transport) -> None:
        """Register a transport and wire up the disconnect listener.

        The manager automatically listens for unexpected disconnections
        on all registered transports.

        Args:
            name: Transport name (e.g. "USB", "COHN"). Must match
                  a name in the priority list to participate in failover.
            transport: Transport instance to register.
        """
        self._transports[name] = transport
        transport.add_disconnect_listener(self._on_transport_disconnect)
        log.info("Registered transport '%s' for failover management", name)

    def unregister_transport(self, name: str) -> None:
        """Remove a transport from management.

        Note: disconnect listeners cannot be removed from the Transport
        base class, but the manager ignores events from unregistered transports.
        """
        self._transports.pop(name, None)
        log.info("Unregistered transport '%s'", name)

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def state(self) -> ManagerState:
        return self._state

    @property
    def active_transport_name(self) -> str:
        return self._active_name

    @property
    def active_transport(self) -> Optional[Transport]:
        return self._transports.get(self._active_name)

    @property
    def failover_count(self) -> int:
        return self._failover_count

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def registered_transports(self) -> dict[str, Transport]:
        """Return a copy of the registered transports dict."""
        return dict(self._transports)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, preferred: str = "") -> bool:
        """Start the transport manager.

        Attempts to connect the preferred transport (or the first in
        priority order). Returns True if a transport was successfully
        connected and streaming.

        Args:
            preferred: Name of the preferred transport to start with.
                       If empty, uses the first in the priority list.

        Returns:
            True if a transport is connected and streaming.
        """
        if self._running:
            return self._state == ManagerState.ACTIVE

        self._running = True
        self._start_time = time.monotonic()

        start_name = preferred or (
            self._config.priority[0] if self._config.priority else ""
        )

        if not start_name or start_name not in self._transports:
            log.error(
                "Cannot start: transport '%s' not registered (available: %s)",
                start_name,
                list(self._transports.keys()),
            )
            self._state = ManagerState.IDLE
            return False

        log.info("TransportManager starting with '%s'", start_name)

        # Publish CONNECTING state so tray icon turns yellow during startup
        self._bus.publish(connection_event(
            old_state="DISCONNECTED",
            new_state="CONNECTING",
            transport_name=start_name,
            detail="Initial transport startup",
        ))

        success = await self._try_start_transport(start_name)
        if success:
            self._active_name = start_name
            self._state = ManagerState.ACTIVE
            self._bus.publish(transport_event(
                old_transport="none",
                new_transport=start_name,
                reason="startup",
            ))

            # Notify orchestrator so CameraManager observes this transport
            await self._notify_transport_switch(start_name)

            # Publish STREAMING state so tray icon turns green
            self._bus.publish(connection_event(
                old_state="CONNECTING",
                new_state="STREAMING",
                transport_name=start_name,
            ))
            log.info("TransportManager active on '%s'", start_name)
            return True

        # Primary failed — try other transports
        for name in self._config.priority:
            if name == start_name or name not in self._transports:
                continue

            self._bus.publish(connection_event(
                old_state="CONNECTING",
                new_state="CONNECTING",
                transport_name=name,
                detail=f"Trying fallback transport '{name}'",
            ))

            success = await self._try_start_transport(name)
            if success:
                self._active_name = name
                self._state = ManagerState.ACTIVE
                self._bus.publish(transport_event(
                    old_transport="none",
                    new_transport=name,
                    reason="startup_fallback",
                ))

                # Notify orchestrator so CameraManager observes this transport
                await self._notify_transport_switch(name)

                # Publish STREAMING state so tray icon turns green
                self._bus.publish(connection_event(
                    old_state="CONNECTING",
                    new_state="STREAMING",
                    transport_name=name,
                ))
                log.info("TransportManager active on '%s' (fallback)", name)
                return True

        # Nothing yet: usually the camera is just not plugged in. Keep looking.
        log.warning("TransportManager: no camera at startup, waiting for one")
        self._bus.publish(connection_event(
            old_state="CONNECTING",
            new_state="DISCONNECTED",
            transport_name="none",
            detail="No camera found at startup",
        ))
        self._enter_recovery()
        return False

    def _enter_recovery(self) -> None:
        """Start retrying in the background (or go idle if that is disabled)."""
        self._active_name = ""
        if self._config.auto_recovery:
            self._state = ManagerState.RECOVERING
            self._backoff_attempt = 0
            self._start_recovery_loop()
        else:
            self._state = ManagerState.IDLE

    async def finish_starting(self, timeout: float = 5.0) -> None:
        """Let a camera start that is under way complete before shutting down.

        A camera whose start request is cut off begins streaming anyway and
        would be left running.
        """
        self._running = False
        try:
            async with asyncio.timeout(timeout):
                async with self._start_lock:
                    pass
        except TimeoutError:
            log.debug("The camera is still starting; shutting down anyway")

    async def stop(self) -> None:
        """Stop the transport manager and disconnect all transports."""
        old_name = self._active_name
        self._running = False
        self._state = ManagerState.STOPPED

        # Cancel USB poll task
        self._stop_usb_poll()

        # Cancel recovery task
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            try:
                await self._recovery_task
            except asyncio.CancelledError:
                pass
            self._recovery_task = None

        # Disconnect the active transport and any that was still starting
        for name, transport in self._transports.items():
            if name != old_name and not transport.is_connected:
                continue
            try:
                await transport.disconnect()
            except Exception as e:
                log.warning("Error disconnecting '%s': %s", name, e)

        self._active_name = ""

        # Publish STOPPED state so tray icon turns grey
        self._bus.publish(connection_event(
            old_state="STREAMING" if old_name else "DISCONNECTED",
            new_state="STOPPED",
            transport_name="none",
        ))

        log.info(
            "TransportManager stopped (failovers=%d)",
            self._failover_count,
        )

    # ------------------------------------------------------------------
    # Disconnect listener (synchronous callback from Transport)
    # ------------------------------------------------------------------

    def _on_transport_disconnect(self, transport: Transport, reason: str) -> None:
        """Called when a transport reports an unexpected disconnection.

        This is a synchronous callback invoked by the Transport base class.
        We schedule the async failover operation on the event loop.

        Args:
            transport: The transport that disconnected.
            reason: Human-readable reason (e.g. "health_check_failed").
        """
        if not self._running:
            return

        # Find the name of the disconnected transport
        disconnected_name = ""
        for name, t in self._transports.items():
            if t is transport:
                disconnected_name = name
                break

        if not disconnected_name:
            log.debug("Disconnect event from unregistered transport, ignoring")
            return

        # Only react if the disconnected transport is the active one
        if disconnected_name != self._active_name:
            log.info(
                "Transport '%s' disconnected (reason=%s) but it's not active ('%s'), ignoring",
                disconnected_name, reason, self._active_name,
            )
            return

        log.warning(
            "Active transport '%s' disconnected (reason=%s), initiating failover",
            disconnected_name, reason,
        )

        self._bus.publish(error_event(
            source=f"transport.{disconnected_name}",
            message=f"Transport disconnected: {reason}",
            recoverable=True,
        ))

        # Schedule async failover on the event loop
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            log.error("No running event loop — cannot schedule failover")
            return

        asyncio.ensure_future(
            self._handle_disconnect(disconnected_name, reason),
        )

    # ------------------------------------------------------------------
    # Failover logic
    # ------------------------------------------------------------------

    async def _handle_disconnect(self, failed_name: str, reason: str) -> None:
        """Handle a transport disconnect by failing over to the next transport.

        Uses a lock to prevent concurrent failover attempts (e.g. if
        multiple disconnect events fire in quick succession).
        """
        async with self._failover_lock:
            # Re-check state under lock
            if not self._running or self._active_name != failed_name:
                return

            if self._state == ManagerState.FAILING_OVER:
                log.debug("Failover already in progress, skipping")
                return

            self._state = ManagerState.FAILING_OVER
            self._failover_count += 1
            self._last_failover_time = time.monotonic()

            log.info(
                "Failover #%d: '%s' failed (%s), switching...",
                self._failover_count, failed_name, reason,
            )

            # Step 1: Trigger freeze-frame and publish FREEZE_FRAME state
            self._trigger_freeze()
            self._bus.publish(connection_event(
                old_state="STREAMING",
                new_state="FREEZE_FRAME",
                transport_name=failed_name,
                detail=f"Transport '{failed_name}' failed ({reason}), switching...",
            ))

            # Step 2: Clean up the failed transport. The camera is gone, so
            # there is nobody to say goodbye to.
            await self._release(failed_name)

            # Step 3: Try next transports in priority order
            next_name = await self._try_failover_chain(failed_name)

            if next_name is not None:
                # Success — new transport is connected and streaming
                old_name = self._active_name
                self._active_name = next_name
                self._state = ManagerState.ACTIVE
                self._backoff_attempt = 0

                self._bus.publish(transport_event(
                    old_transport=old_name,
                    new_transport=next_name,
                    reason="failover",
                ))

                # Notify orchestrator of transport switch
                await self._notify_transport_switch(next_name)

                # Step 4: Unfreeze and publish STREAMING state
                self._trigger_unfreeze()
                self._bus.publish(connection_event(
                    old_state="FREEZE_FRAME",
                    new_state="STREAMING",
                    transport_name=next_name,
                    detail=f"Failover to '{next_name}' succeeded",
                ))

                log.info(
                    "Failover complete: '%s' -> '%s' (took %.1fs)",
                    old_name, next_name,
                    time.monotonic() - self._last_failover_time,
                )
            else:
                # All transports exhausted
                log.error("All transports exhausted after failover")
                self._state = ManagerState.RECOVERING
                self._active_name = ""

                self._bus.publish(connection_event(
                    old_state="FREEZE_FRAME",
                    new_state="DISCONNECTED",
                    transport_name="none",
                    detail="All transports exhausted",
                ))
                self._bus.publish(error_event(
                    source="transport_manager",
                    message="All transports exhausted, entering recovery mode",
                    recoverable=True,
                ))

                # Start recovery retry loop
                if self._config.auto_recovery:
                    self._start_recovery_loop()

    def _others(self, name: str) -> list[str]:
        """Registered transports to try instead of this one, starting after it."""
        priority = self._config.priority
        start = priority.index(name) + 1 if name in priority else 0
        return [n for n in priority[start:] + priority[:start] if n != name and n in self._transports]

    async def _try_failover_chain(self, failed_name: str) -> Optional[str]:
        """Try each transport after the failed one in priority order.

        Returns the name of the transport that was successfully started,
        or None if all transports failed.
        """
        for name in self._others(failed_name):
            log.info("Attempting failover to '%s'", name)
            success = await self._try_start_transport(name)
            if success:
                return name
            log.warning("Failover to '%s' failed, trying next", name)

        return None

    async def _release(self, name: str) -> None:
        """Close a connection without sending the camera anything."""
        transport = self._transports.get(name)
        if transport is None:
            return
        try:
            await asyncio.wait_for(transport.release(), timeout=5.0)
        except Exception as e:
            log.debug("Error releasing '%s': %s", name, e)

    async def _connect_quietly(self, name: str) -> bool:
        """Connect a transport while another one may be in use.

        Never ends webcam mode: it is probably the same camera, and the picture
        over the other connection must go on.
        """
        transport = self._transports[name]
        try:
            if (await asyncio.wait_for(transport.discover(), self._config.discover_timeout_s)
                    and await asyncio.wait_for(transport.connect(), self._config.connect_timeout_s)):
                return True
        except Exception as e:
            log.info("No connection over '%s': %r", name, e)
        await self._release(name)
        return False

    async def _try_start_transport(self, name: str) -> bool:
        """Attempt to discover, connect, and start stream on a transport.

        Returns True if the transport is now streaming.
        """
        transport = self._transports.get(name)
        if transport is None:
            return False
        async with self._start_lock:
            return await self._start_transport(name, transport)

    async def _start_transport(self, name: str, transport: Transport) -> bool:
        cfg = self._config

        try:
            # Discover
            discovered = await asyncio.wait_for(
                transport.discover(),
                timeout=cfg.discover_timeout_s,
            )
            if not discovered:
                log.info("Transport '%s' discovery failed", name)
                return False

            # Connect
            connected = await asyncio.wait_for(
                transport.connect(),
                timeout=cfg.connect_timeout_s,
            )
            if not connected:
                log.info("Transport '%s' connect failed", name)
                return False

            return await self._start_video(name, transport)

        except asyncio.TimeoutError:
            log.warning("Transport '%s' timed out during startup", name)
            try:
                await transport.disconnect()
            except Exception:
                pass
            return False
        except Exception as e:
            log.warning("Transport '%s' startup error: %s", name, e)
            try:
                await transport.disconnect()
            except Exception:
                pass
            return False

    async def _start_video(self, name: str, transport: Transport) -> bool:
        """Start the stream of a connected transport."""
        # Start stream
        stream_info = await asyncio.wait_for(
            transport.start_stream(),
            timeout=self._config.stream_timeout_s,
        )
        if stream_info is None:
            log.warning("Transport '%s' start_stream failed", name)
            await transport.disconnect()
            return False

        log.info(
            "Transport '%s' started successfully (stream=%s:%d)",
            name, stream_info.host, stream_info.port,
        )
        return True

    async def _cleanup_transport(self, name: str) -> None:
        """Clean up a failed transport (stop stream, disconnect)."""
        transport = self._transports.get(name)
        if transport is None:
            return

        try:
            if transport.is_streaming:
                await asyncio.wait_for(transport.stop_stream(), timeout=5.0)
        except Exception as e:
            log.debug("Error stopping stream on '%s': %s", name, e)

        try:
            await asyncio.wait_for(transport.disconnect(), timeout=5.0)
        except Exception as e:
            log.debug("Error disconnecting '%s': %s", name, e)

    # ------------------------------------------------------------------
    # Recovery loop (backoff retries when all transports exhausted)
    # ------------------------------------------------------------------

    def _start_recovery_loop(self) -> None:
        """Start the background recovery retry loop."""
        if self._recovery_task is not None and not self._recovery_task.done():
            return

        self._recovery_task = asyncio.create_task(
            self._recovery_loop(),
            name="transport-manager-recovery",
        )

    async def _recovery_loop(self) -> None:
        """Retry all transports with exponential backoff."""
        while self._running and self._state == ManagerState.RECOVERING:
            delay = min(
                self._config.backoff_base_s * (2 ** self._backoff_attempt),
                self._config.backoff_cap_s,
            )
            log.info(
                "Recovery retry in %.1fs (attempt %d)",
                delay, self._backoff_attempt + 1,
            )
            if await self._wait_for_plug_in(delay):
                self._backoff_attempt = 0

            async with self._failover_lock:
                if not self._running or self._state != ManagerState.RECOVERING:
                    return
                if await self._recover_once():
                    return

            self._backoff_attempt += 1

    async def _wait_for_plug_in(self, delay: float) -> bool:
        """Wait before the next retry; return True at once if a camera appears."""
        deadline = time.monotonic() + delay
        was_present = await self._camera_plugged_in()
        while (remaining := deadline - time.monotonic()) > 0:
            await asyncio.sleep(min(remaining, PLUG_IN_CHECK_INTERVAL_S))
            present = await self._camera_plugged_in()
            if present and not was_present:
                log.info("Camera plugged in, connecting")
                return True
            was_present = present
        return False

    async def _camera_plugged_in(self) -> bool:
        if "USB" not in self._transports:
            return False
        try:
            self.camera_present = await self._check_usb_presence() is not None
            return self.camera_present
        except Exception as exc:
            log.debug("USB presence check failed: %s", exc)
            return False

    async def _recover_once(self) -> bool:
        """Try every transport once. Returns True if one is now streaming."""
        # Publish CONNECTING state so tray shows yellow during recovery
        self._bus.publish(connection_event(
            old_state="DISCONNECTED",
            new_state="CONNECTING",
            transport_name="",
            detail=f"Recovery attempt {self._backoff_attempt + 1}",
        ))

        # Try each transport in priority order
        for name in self._config.priority:
            if name not in self._transports:
                continue

            success = await self._try_start_transport(name)
            if success:
                self._active_name = name
                self._state = ManagerState.ACTIVE
                self._backoff_attempt = 0

                self._bus.publish(transport_event(
                    old_transport="none",
                    new_transport=name,
                    reason="recovery",
                ))

                # Notify orchestrator
                await self._notify_transport_switch(name)

                self._trigger_unfreeze()

                # Publish STREAMING state so tray turns green
                self._bus.publish(connection_event(
                    old_state="CONNECTING",
                    new_state="STREAMING",
                    transport_name=name,
                    detail="Recovery succeeded",
                ))

                log.info("Recovery succeeded: connected to '%s'", name)
                return True

        # All transports failed this round — back to DISCONNECTED
        self._bus.publish(connection_event(
            old_state="CONNECTING",
            new_state="DISCONNECTED",
            transport_name="",
            detail=f"Recovery attempt {self._backoff_attempt + 1} failed",
        ))
        return False

    # ------------------------------------------------------------------
    # Transport switch notification helper
    # ------------------------------------------------------------------

    async def _notify_transport_switch(self, name: str) -> None:
        """Notify the orchestrator of a transport switch (handles sync + async callbacks).

        Also manages the USB re-detection polling loop:
          - If switching TO a non-USB transport (e.g. COHN), starts USB polling
            so we can fail-back when the USB device reappears.
          - If switching TO USB, stops polling (USB is already active).
        """
        # Manage USB poll lifecycle based on new active transport
        if name == "USB":
            self._stop_usb_poll()
        else:
            self._start_usb_poll()

        if self.on_transport_switch is not None:
            try:
                result = self.on_transport_switch(name, self._transports[name])
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                log.exception("Error in on_transport_switch callback")

    # ------------------------------------------------------------------
    # Freeze-frame helpers
    # ------------------------------------------------------------------

    def _trigger_freeze(self) -> None:
        """Trigger freeze-frame mode via callback."""
        if self.on_freeze is not None:
            try:
                self.on_freeze()
                log.debug("Freeze-frame triggered")
            except Exception:
                log.exception("Error in on_freeze callback")

    def _trigger_unfreeze(self) -> None:
        """Release freeze-frame mode via callback."""
        if self.on_unfreeze is not None:
            try:
                self.on_unfreeze()
                log.debug("Freeze-frame released")
            except Exception:
                log.exception("Error in on_unfreeze callback")

    # ------------------------------------------------------------------
    # Manual failover
    # ------------------------------------------------------------------

    async def force_failover(self, target_name: str = "") -> bool:
        """Switch to a specific transport, or to the next one in priority order.

        The new connection is made first. Until it works the current one is not
        touched, so a switch that cannot work costs no picture.

        Returns True if the target is now in use.
        """
        if not self._running:
            return False

        if target_name and target_name not in self._transports:
            log.error("Cannot failover to '%s': not registered", target_name)
            return False

        async with self._failover_lock:
            old_name = self._active_name
            old = self._transports.get(old_name)
            if target_name and target_name == old_name and old is not None and old.is_streaming:
                return True
            if not old_name:
                # Nothing to protect
                self._state = ManagerState.FAILING_OVER

            new_name = ""
            for name in [target_name] if target_name else self._others(old_name):
                if await self._connect_quietly(name):
                    new_name = name
                    break

            if not new_name and old is not None and old.is_connected:
                log.info("'%s' does not answer, staying on '%s'", target_name or "another connection", old_name)
                return False

            self._state = ManagerState.FAILING_OVER
            self._trigger_freeze()
            self._bus.publish(connection_event(
                old_state="STREAMING",
                new_state="FREEZE_FRAME",
                transport_name=old_name,
                detail="Switching connection",
            ))

            if old_name and old_name != new_name:
                await self._cleanup_transport(old_name)

            switched = False
            if new_name:
                try:
                    async with self._start_lock:
                        switched = await self._start_video(new_name, self._transports[new_name])
                except Exception as e:
                    log.warning("Starting video over '%s' failed: %r", new_name, e)
                if not switched:
                    await self._cleanup_transport(new_name)

            # The switch did not work out: go back to what worked before
            if not switched:
                new_name = old_name if old_name and await self._try_start_transport(old_name) else ""
                if new_name:
                    log.warning("Could not switch, staying on '%s'", old_name)

            if not new_name:
                self._enter_recovery()
                self._bus.publish(connection_event(
                    old_state="FREEZE_FRAME",
                    new_state="DISCONNECTED",
                    transport_name="none",
                    detail="Manual failover failed",
                ))
                return False

            self._active_name = new_name
            if switched:
                self._bus.publish(transport_event(
                    old_transport=old_name,
                    new_transport=new_name,
                    reason="manual",
                ))
                if new_name != "USB" and target_name:
                    # The user chose this with the cable in: stay here
                    self._usb_declined = await self._usb_is_plugged_in()
            await self._notify_transport_switch(new_name)
            self._state = ManagerState.ACTIVE
            self._trigger_unfreeze()
            self._bus.publish(connection_event(
                old_state="FREEZE_FRAME",
                new_state="STREAMING",
                transport_name=new_name,
            ))
            return switched

    async def _usb_is_plugged_in(self) -> bool:
        if self._active_name == "USB":
            return False
        try:
            return await self._check_usb_presence() is not None
        except Exception as exc:
            log.debug("USB check failed: %s", exc)
            return False

    async def control_client(self) -> Any:
        """A connection for camera commands and files, or None.

        Also works while the webcam is turned off: the camera is then connected
        without starting its video.
        """
        active = self.active_transport
        if active is not None:
            return active.gopro_handle
        if not self.suspended or not self._running:
            return None
        async with self._failover_lock:
            for transport in self._transports.values():
                if transport.is_connected:
                    return transport.gopro_handle
            # What worked last first: a cable can be plugged in and still be silent
            for name in sorted(self._config.priority, key=lambda n: n != self._last_active):
                transport = self._transports.get(name)
                if transport is None or not self.suspended:
                    continue
                try:
                    if (await asyncio.wait_for(transport.discover(), self._config.discover_timeout_s)
                            and await asyncio.wait_for(transport.connect(), self._config.connect_timeout_s)):
                        return transport.gopro_handle
                except Exception as exc:
                    log.info("No connection for camera files over '%s': %s", name, exc)
                await self._cleanup_transport(name)
        return None

    async def drop_control_client(self) -> None:
        """Close what control_client() opened, after it stopped answering."""
        if not self.suspended:
            return
        async with self._failover_lock:
            for name, transport in self._transports.items():
                if self.suspended and transport.is_connected:
                    await self._cleanup_transport(name)

    async def suspend(self) -> None:
        """Leave webcam mode and stay disconnected until reconnect()."""
        self.suspended = True
        self._stop_usb_poll()
        task, self._recovery_task = self._recovery_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self._failover_lock:
            old_name, self._active_name = self._active_name, ""
            self._last_active = old_name or self._last_active
            self._state = ManagerState.IDLE
            for name, transport in self._transports.items():
                if name == old_name or transport.is_connected:
                    await self._cleanup_transport(name)
        self._bus.publish(connection_event(
            old_state="STREAMING" if old_name else "DISCONNECTED",
            new_state="STOPPED",
            transport_name="none",
            detail="Turned off by the user",
        ))

    async def reconnect(self) -> bool:
        """Start over: drop the connection and try every transport again.

        Unlike force_failover() this includes the current transport, so it
        works with a single camera connection. Returns True once streaming;
        otherwise retrying continues in the background.
        """
        if not self._running:
            return False

        was_suspended, self.suspended = self.suspended, False
        if was_suspended and self.on_resume is not None:
            await self.on_resume()
        before = self._reconnects
        async with self._failover_lock:
            if before != self._reconnects and self._state == ManagerState.ACTIVE:
                return True  # Another request did just this while we waited
            old_name = self._active_name
            self._state = ManagerState.FAILING_OVER
            self._trigger_freeze()
            self._bus.publish(connection_event(
                old_state="STREAMING" if old_name else "DISCONNECTED",
                new_state="CONNECTING",
                transport_name=old_name,
                detail="Reconnecting",
            ))
            for name, transport in self._transports.items():
                if name == old_name or transport.is_connected:
                    await self._cleanup_transport(name)
            if await self._recover_once():
                self._reconnects += 1
                return True
            self._enter_recovery()
            return False

    async def restart_stream(self) -> bool:
        """Restart the active stream, e.g. to apply a new resolution.

        If the camera does not start streaming again this falls back to a full
        reconnect.
        """
        async with self._failover_lock:
            transport = self.active_transport
            if not self._running or transport is None or self._state != ManagerState.ACTIVE:
                return False
            self._trigger_freeze()
            try:
                if transport.is_streaming:
                    await transport.stop_stream()
                async with self._start_lock:
                    info = await asyncio.wait_for(
                        transport.start_stream(), self._config.stream_timeout_s,
                    )
            except Exception as exc:
                log.warning("Restarting the stream failed: %s", exc)
                info = None
            if info is not None:
                await self._notify_transport_switch(self._active_name)
                self._trigger_unfreeze()
                return True
        return await self.reconnect()

    # ------------------------------------------------------------------
    # USB re-detection polling (fail-back from COHN to USB)
    # ------------------------------------------------------------------

    def _start_usb_poll(self) -> None:
        """Start background USB presence polling.

        Called when COHN becomes the active transport (after failover from
        USB).  Polls the USB bus periodically via ``find_gopro_device()``
        and, when a GoPro is detected, publishes a ``USB_REDETECTED`` event
        on the EventBus and triggers an automatic fail-back to USB.

        If the poll task is already running, this is a no-op.
        """
        if self._usb_poll_task is not None and not self._usb_poll_task.done():
            return  # Already polling

        # Only when USB is to be preferred over the connection in use
        priority = self._config.priority
        if "USB" not in self._transports or "USB" not in priority:
            return
        if self._active_name in priority and priority.index(self._active_name) < priority.index("USB"):
            return

        self._usb_poll_task = asyncio.create_task(
            self._usb_poll_loop(),
            name="usb-redetect-poll",
        )
        log.info("USB re-detection polling started (interval=%.1fs)", self._config.usb_poll_interval_s)

    def _stop_usb_poll(self) -> None:
        """Cancel the USB presence polling task."""
        task = self._usb_poll_task
        # The poll loop itself switches back to USB; cancelling it here would
        # abort that switch halfway, leaving the picture frozen.
        if task is not None and not task.done() and task is not _current_task():
            task.cancel()
            log.debug("USB re-detection polling stopped")
        self._usb_poll_task = None

    async def _usb_poll_loop(self) -> None:
        """Move to USB when a GoPro is plugged in, once it answers there.

        A camera can be on the USB bus without answering, for example right
        after plugging it in. Until it does answer, the current connection is
        left alone and trying again gets less frequent.
        """
        interval = min(self._config.usb_poll_interval_s, PLUG_IN_CHECK_INTERVAL_S)
        tries = 0
        retry_at = 0.0
        self.usb_silent = False
        try:
            # Initial delay — let failover settle before first poll
            await asyncio.sleep(USB_POLL_INITIAL_DELAY_S)

            while self._running and self._active_name not in ("USB", ""):
                try:
                    device = await self._check_usb_presence()
                except Exception as exc:
                    log.debug("USB poll error (non-fatal): %s", exc)
                    device = None

                if device is None:
                    tries, retry_at = 0, 0.0
                    self._usb_declined = self.usb_silent = False
                elif not self._usb_declined and time.monotonic() >= retry_at:
                    if tries == 0:
                        serial = getattr(device, "serial_number", "") or ""
                        ip = getattr(device, "camera_ip", "") or ""
                        log.info("USB device re-detected! serial=%s ip=%s", serial or "unknown", ip or "unknown")
                        self._bus.publish(usb_redetected_event(camera_serial=serial, camera_ip=ip))

                    if await self.force_failover("USB"):
                        log.info("USB fail-back succeeded")
                        return
                    tries += 1
                    self.usb_silent = tries > 1  # The first try is often too early
                    pause = min(self._config.usb_poll_interval_s * 2 ** (tries - 1), USB_RETRY_CAP_S)
                    retry_at = time.monotonic() + pause
                    log.info("USB does not answer yet, trying again in %.0fs", pause)

                await asyncio.sleep(interval)

        except asyncio.CancelledError:
            log.debug("USB poll loop cancelled")
            raise
        except Exception:
            log.exception("USB poll loop unexpected error")
        finally:
            self.usb_silent = False

    async def _check_usb_presence(self):
        """Check if a GoPro USB device is present on the bus.

        Returns a GoProDeviceInfo if found, None otherwise.
        Uses the discovery module's find_gopro_device() which runs
        WMI/pnputil via asyncio.to_thread().
        """
        from gomaxwebcam.discovery import find_gopro_device
        return await find_gopro_device()

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def get_status(self) -> dict:
        """Return current transport manager status as a dict."""
        active = self.active_transport
        return {
            "state": self._state.name,
            "active_transport": self._active_name,
            "active_transport_state": (
                active.state.name if active else "NONE"
            ),
            "registered_transports": list(self._transports.keys()),
            "priority": self._config.priority,
            "failover_count": self._failover_count,
            "last_failover_time": self._last_failover_time,
            "backoff_attempt": self._backoff_attempt,
            "usb_poll_active": (
                self._usb_poll_task is not None
                and not self._usb_poll_task.done()
            ),
            "uptime_s": (
                round(time.monotonic() - self._start_time, 1)
                if self._start_time else 0.0
            ),
        }
