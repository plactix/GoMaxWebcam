"""
decode.py — UDP MPEG-TS decode pipeline

Receives H.264/H.265 video from the GoPro's UDP preview stream and decodes
frames into numpy arrays (BGR24, shape H×W×3, dtype uint8) suitable for
pyvirtualcam output via Unity Capture.

Architecture:
  - _UdpReceiver owns the UDP socket and queues packets on its own thread
  - UDPDecoder runs a blocking decode loop on a dedicated thread, reading that
    queue through PyAV's custom I/O
  - Frames are pushed to a callback (typically the virtual camera sink)
  - The decode thread is the ONLY thread that touches PyAV objects

Why the socket is ours and not FFmpeg's: a blocking FFmpeg read on a silent
socket cannot be interrupted, so stopping while the camera was unplugged used to
take seconds and could leave the port occupied. Owning the socket makes stop()
immediate, reports a port conflict clearly, needs no ffmpeg.exe on the PC, and
lets decoding simply continue when the camera starts sending again.

Usage:
    def on_frame(frame: np.ndarray):
        buffer.update(frame)

    decoder = UDPDecoder(
        udp_port=8554,
        width=1920,
        height=1080,
        on_frame=on_frame,
        on_error=lambda e: log.error("decode error: %s", e),
    )
    decoder.start()
    # ... later ...
    decoder.stop()

Thread model:
    Caller thread:  start() / stop() / property access
    Decode thread:  _run_decode_loop() — owns all PyAV objects
"""

import logging
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

import numpy as np

log = logging.getLogger("gomaxwebcam.pipeline.decode")


@dataclass(frozen=True)
class FrameMetadata:
    """Immutable metadata attached to each decoded frame.

    Tracks per-frame provenance information for diagnostics, dashboard
    display, and v1 parity validation. Created by the decoder on the
    decode thread and passed alongside the numpy frame data.

    Attributes:
        timestamp: Monotonic timestamp (time.monotonic()) when the frame
            was decoded and delivered. Used for inter-frame interval
            measurement and freeze-frame age tracking.
        sequence: Zero-based frame counter within the current decode
            session. Resets on decoder restart. Useful for detecting
            dropped frames and ordering.
        height: Frame height in pixels (e.g. 1080).
        width: Frame width in pixels (e.g. 1920).
        channels: Number of color channels (always 3 for BGR24/RGB24).
        nbytes: Total frame size in bytes (height * width * channels).
            Used for memory accounting and bandwidth estimation.
        pixel_format: Output pixel format string (e.g. "bgr24").
            Matches the decoder's configured format for v1 parity checks.
    """
    timestamp: float
    sequence: int
    height: int
    width: int
    channels: int
    nbytes: int
    pixel_format: str = "bgr24"


class FrameCallback(Protocol):
    """Protocol for frame delivery callbacks."""
    def __call__(self, frame: np.ndarray) -> None: ...


class FrameWithMetadataCallback(Protocol):
    """Protocol for frame delivery callbacks that include metadata."""
    def __call__(self, frame: np.ndarray, metadata: FrameMetadata) -> None: ...


class ErrorCallback(Protocol):
    """Protocol for error notification callbacks."""
    def __call__(self, error: Exception) -> None: ...


# -- Constants ---------------------------------------------------------------

# Largest UDP payload we expect (GoPro sends 1316-byte MPEG-TS datagrams)
_MAX_DATAGRAM = 65536

# Socket receive buffer. A 1080p key frame arrives as a burst of ~100 packets.
_SOCKET_BUFFER_BYTES = 4 * 1024 * 1024

# Packets waiting to be decoded. When decoding falls this far behind (about two
# seconds of video) the backlog is dropped so the picture stays live.
_MAX_BACKLOG_BYTES = 3 * 1024 * 1024

# How long to skip undecodable leading frames while waiting for a key frame.
_KEYFRAME_WAIT_S = 3.0

# Pause before reopening the stream after it could not be read.
_REOPEN_DELAY_S = 0.2

# Demuxer options: probe little, because the format is known, and add no delay.
# "nobuffer" is left out on purpose: it throws away the packets read while
# probing, often including the key frame, which delays the first picture.
_CONTAINER_OPTIONS = {
    "analyzeduration": "500000",
    "probesize": "500000",
    "fpsprobesize": "0",
    "fflags": "discardcorrupt",
    "flags": "low_delay",
    "max_delay": "0",
}


class PortInUseError(RuntimeError):
    """The UDP port for the video stream is taken by another program."""


class _UdpReceiver:
    """Receives datagrams on a thread and serves them as a readable stream."""

    def __init__(self, host: str, port: int) -> None:
        self._cond = threading.Condition()
        self._packets: deque[bytes] = deque()
        self._backlog = 0
        self._closed = False
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, _SOCKET_BUFFER_BYTES)
            self._sock.bind((host, port))
        except OSError as exc:
            self._sock.close()
            raise PortInUseError(
                f"Video port {port} is already in use by another program."
            ) from exc
        self._sock.settimeout(0.25)
        self._thread = threading.Thread(target=self._receive, name="udp-receive", daemon=True)
        self._thread.start()

    def _receive(self) -> None:
        while not self._closed:
            try:
                data = self._sock.recv(_MAX_DATAGRAM)
            except socket.timeout:
                continue
            except OSError:
                if self._closed:
                    break
                # Windows reports ICMP errors from earlier traffic here
                time.sleep(0.01)
                continue
            with self._cond:
                if self._backlog + len(data) > _MAX_BACKLOG_BYTES:
                    log.warning("Decoder is falling behind; skipping ahead to live video")
                    self._packets.clear()
                    self._backlog = 0
                self._packets.append(data)
                self._backlog += len(data)
                self._cond.notify()

    def wait_for_data(self) -> bool:
        """Block until a packet is available. False once closed."""
        with self._cond:
            while not self._packets and not self._closed:
                self._cond.wait()
            return not self._closed

    def read(self, size: int) -> bytes:
        """File-like read for PyAV: whatever has arrived, or b"" once closed."""
        with self._cond:
            while not self._packets:
                if self._closed:
                    return b""
                self._cond.wait()
            if self._closed:
                return b""
            chunks: list[bytes] = []
            room = size
            while self._packets and room > 0:
                packet = self._packets.popleft()
                if len(packet) > room:
                    self._packets.appendleft(packet[room:])
                    packet = packet[:room]
                chunks.append(packet)
                room -= len(packet)
            self._backlog -= size - room
            return b"".join(chunks)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        self._sock.close()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)


class DecodeStats:
    """Thread-safe decode statistics for dashboard display.

    All fields are updated atomically from the decode thread and read
    from the dashboard/API thread.

    Tracks per-frame decode latency (time from packet decode start to
    frame delivery), rolling FPS, inter-frame jitter, and cumulative
    error/drop counters.  These metrics are used by the dashboard for
    real-time diagnostics charts and by ``PipelineHealth`` for health
    assessment against v1 performance baselines.
    """

    #: v1 performance baselines for health assessment
    BASELINE_FPS_TARGET: float = 30.0
    BASELINE_FPS_MIN: float = 25.0          # Below this → degraded
    BASELINE_LATENCY_WARN_MS: float = 50.0  # Above this → degraded
    BASELINE_LATENCY_CRIT_MS: float = 100.0 # Above this → unhealthy
    BASELINE_DROP_RATE_WARN: float = 0.01   # 1% drop rate → degraded
    BASELINE_DROP_RATE_CRIT: float = 0.05   # 5% drop rate → unhealthy

    def __init__(self):
        self._lock = threading.Lock()
        self.frames_decoded: int = 0
        self.frames_dropped: int = 0
        self.errors: int = 0
        self.last_frame_time: Optional[float] = None
        self.decode_fps: float = 0.0
        self.codec_name: str = ""
        #: Width and height as sent by the camera, before scaling
        self.source_size: tuple[int, int] = (0, 0)
        self._fps_samples: list[float] = []
        self._fps_window: float = 1.0  # 1-second rolling window

        # Decode latency tracking (per-frame decode time in seconds)
        self._decode_start: Optional[float] = None
        self._latency_samples: list[float] = []  # rolling window of latencies (seconds)
        self._latency_window: float = 5.0  # 5-second rolling window for averaging
        self.last_decode_ms: float = 0.0   # Most recent frame decode time in ms

        # Inter-frame jitter tracking
        self._prev_frame_time: Optional[float] = None
        self._jitter_samples: list[float] = []  # rolling window of inter-frame intervals
        self.avg_jitter_ms: float = 0.0  # Average deviation from ideal 33.3ms interval

    def begin_decode(self) -> None:
        """Mark the start of a frame decode operation.

        Call this just before decoding a packet. The elapsed time between
        ``begin_decode()`` and the subsequent ``record_frame()`` is the
        per-frame decode latency reported to the dashboard. perf_counter,
        because monotonic only ticks every 16 ms on Windows.
        """
        self._decode_start = time.perf_counter()

    def record_frame(self) -> None:
        """Record a successfully decoded frame with latency measurement."""
        now = time.perf_counter()
        with self._lock:
            self.frames_decoded += 1
            self.last_frame_time = now
            self._fps_samples.append(now)
            # Trim to rolling window
            cutoff = now - self._fps_window
            self._fps_samples = [t for t in self._fps_samples if t > cutoff]
            self.decode_fps = len(self._fps_samples) / self._fps_window

            # Decode latency
            if self._decode_start is not None:
                latency = now - self._decode_start
                self.last_decode_ms = latency * 1000.0
                self._latency_samples.append((now, latency))
                # Trim latency samples to rolling window
                lat_cutoff = now - self._latency_window
                self._latency_samples = [
                    (t, latency) for t, latency in self._latency_samples if t > lat_cutoff
                ]
                self._decode_start = None

            # Inter-frame jitter
            if self._prev_frame_time is not None:
                interval = now - self._prev_frame_time
                ideal_interval = 1.0 / 30.0  # 33.3ms for 30fps
                jitter = abs(interval - ideal_interval)
                self._jitter_samples.append((now, jitter))
                # Trim jitter samples to rolling window
                jit_cutoff = now - self._latency_window
                self._jitter_samples = [
                    (t, j) for t, j in self._jitter_samples if t > jit_cutoff
                ]
                if self._jitter_samples:
                    self.avg_jitter_ms = (
                        sum(j for _, j in self._jitter_samples)
                        / len(self._jitter_samples)
                        * 1000.0
                    )
            self._prev_frame_time = now

    def record_error(self) -> None:
        """Record a decode error."""
        with self._lock:
            self.errors += 1

    def record_drop(self) -> None:
        """Record a dropped frame (e.g., wrong dimensions)."""
        with self._lock:
            self.frames_dropped += 1

    def set_codec(self, name: str) -> None:
        """Set the codec name (e.g., 'h264', 'hevc')."""
        with self._lock:
            self.codec_name = name

    def snapshot(self) -> dict:
        """Return a snapshot of stats for the dashboard.

        Includes decode latency, jitter, and drop rate metrics alongside
        the basic frame counters and FPS measurement.
        """
        with self._lock:
            age = None
            if self.last_frame_time is not None:
                age = round(time.perf_counter() - self.last_frame_time, 3)

            # Compute average decode latency over the rolling window
            avg_decode_ms = 0.0
            max_decode_ms = 0.0
            if self._latency_samples:
                latencies = [latency for _, latency in self._latency_samples]
                avg_decode_ms = (sum(latencies) / len(latencies)) * 1000.0
                max_decode_ms = max(latencies) * 1000.0

            # Compute drop rate
            total = self.frames_decoded + self.frames_dropped
            drop_rate = (self.frames_dropped / total) if total > 0 else 0.0

            return {
                "frames_decoded": self.frames_decoded,
                "frames_dropped": self.frames_dropped,
                "errors": self.errors,
                "decode_fps": round(self.decode_fps, 1),
                "codec": self.codec_name,
                "last_frame_age": age,
                "last_decode_ms": round(self.last_decode_ms, 2),
                "avg_decode_ms": round(avg_decode_ms, 2),
                "max_decode_ms": round(max_decode_ms, 2),
                "avg_jitter_ms": round(self.avg_jitter_ms, 2),
                "drop_rate": round(drop_rate, 4),
            }


class UDPDecoder:
    """PyAV-based UDP MPEG-TS decoder for GoPro preview streams.

    Opens a UDP MPEG-TS stream, finds the video track, and decodes each
    frame into an RGB24 numpy array. Decoded frames are delivered via
    the on_frame callback.

    The decoder runs on a dedicated thread and is fully self-contained —
    all PyAV objects are created and destroyed on that thread.

    Attributes:
        udp_port: UDP port to listen on (default 8554).
        width: Expected output frame width.
        height: Expected output frame height.
        is_running: True while the decode thread is active.
        stats: DecodeStats instance with live metrics.
    """

    #: Default pixel format — BGR24 matches v1's ffmpeg -pix_fmt bgr24 output
    #: which Unity Capture accepts natively without channel swapping.
    DEFAULT_PIXEL_FORMAT = "bgr24"

    def __init__(
        self,
        udp_port: int = 8554,
        width: int = 1920,
        height: int = 1080,
        pixel_format: str = "bgr24",
        on_frame: Optional[FrameCallback] = None,
        on_error: Optional[ErrorCallback] = None,
        on_stopped: Optional[Callable[[], None]] = None,
        host: str = "0.0.0.0",
    ):
        """Initialize the UDP decoder.

        Args:
            udp_port: UDP port for the MPEG-TS stream.
            width: Output frame width (other sizes are scaled to it). 0 keeps the camera's.
            height: Output frame height, likewise.
            pixel_format: Output pixel format for decoded frames. Default
                "bgr24" matches v1's ffmpeg output and Unity Capture's native
                format. Use "rgb24" if downstream expects RGB order.
            on_frame: Callback receiving decoded frames as numpy arrays
                      of shape (height, width, 3) dtype uint8.
            on_error: Callback for fatal decode errors (stream unrecoverable).
            on_stopped: Callback when the decode loop exits (normal or error).
            host: Local address to listen on.
        """
        self.host = host
        self.udp_port = udp_port
        self.width = width
        self.height = height
        self.pixel_format = pixel_format

        self._on_frame = on_frame
        self._on_error = on_error
        self._on_stopped = on_stopped

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._is_running = False
        self._receiver: Optional[_UdpReceiver] = None

        self.stats = DecodeStats()

    @property
    def is_running(self) -> bool:
        """True if the decode thread is actively running."""
        return self._is_running and self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        """Start the decode thread.

        Returns:
            True if the thread was started (or was already running).
        """
        if self.is_running:
            log.warning("[EVENT:decoder_start] Decoder already running")
            return True

        self._stop_event.clear()
        self._is_running = True

        self._thread = threading.Thread(
            target=self._run_decode_loop,
            name="pyav-decode",
            daemon=True,
        )
        self._thread.start()

        log.info(
            "[EVENT:decoder_start] Decode thread started — "
            "UDP port %d, target %dx%d",
            self.udp_port, self.width, self.height,
        )
        return True

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the decode thread and release resources.

        Args:
            timeout: Maximum seconds to wait for the thread to exit.
        """
        log.info("[EVENT:decoder_stop] Stopping decoder...")
        self._stop_event.set()
        self._is_running = False
        receiver = self._receiver
        if receiver is not None:
            receiver.close()  # Unblocks the decode thread at once

        if self._thread is not None:
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                log.warning(
                    "[EVENT:decoder_stop] Decode thread did not exit "
                    "within %.1fs — it will be cleaned up on process exit",
                    timeout,
                )
            self._thread = None

        log.info("[EVENT:decoder_stop] Decoder stopped")

    def _run_decode_loop(self) -> None:
        """Main decode loop — runs on the dedicated decode thread.

        Runs until stop(). Silence and damaged data are not fatal: the camera
        may be restarting, so the stream is reopened when packets return. The
        only fatal error is failing to get the port.
        """
        try:
            self._receiver = receiver = _UdpReceiver(self.host, self.udp_port)
        except PortInUseError as exc:
            log.error("[EVENT:decoder_error] %s", exc)
            if self._on_error is not None:
                self._on_error(exc)
        else:
            try:
                while not self._stop_event.is_set() and receiver.wait_for_data():
                    try:
                        self._decode_stream(receiver)
                    except Exception as exc:
                        if self._stop_event.is_set():
                            break
                        self.stats.record_error()
                        log.warning("[EVENT:decode_error] Reopening stream: %s", exc)
                    self._stop_event.wait(_REOPEN_DELAY_S)
            finally:
                receiver.close()

        self._is_running = False

        if self._on_stopped is not None:
            try:
                self._on_stopped()
            except Exception:
                log.exception("[EVENT:decoder_stop] on_stopped callback error")

        log.info(
            "[EVENT:decoder_exit] Decode loop exited — "
            "decoded=%d, dropped=%d, errors=%d",
            self.stats.frames_decoded,
            self.stats.frames_dropped,
            self.stats.errors,
        )

    def _decode_stream(self, receiver: _UdpReceiver) -> None:
        """Open the stream arriving at the receiver and decode until it ends."""
        import av

        with av.open(receiver, format="mpegts", options=_CONTAINER_OPTIONS) as container:
            if not container.streams.video:
                raise RuntimeError("no video in the stream yet")

            stream = container.streams.video[0]
            stream.thread_type = "NONE"
            self.stats.set_codec(stream.codec_context.name)
            self.stats.source_size = (stream.codec_context.width, stream.codec_context.height)
            log.info(
                "[EVENT:decoder_open] Receiving %s video, %dx%d",
                stream.codec_context.name,
                stream.codec_context.width,
                stream.codec_context.height,
            )

            opened_at = time.monotonic()
            seen_keyframe = False
            for packet in container.demux(stream):
                if self._stop_event.is_set():
                    return
                self.stats.begin_decode()
                try:
                    frames = packet.decode()
                except av.error.FFmpegError as exc:
                    # Lost packets damage single frames; the next ones recover
                    self.stats.record_error()
                    log.debug("[EVENT:decode_error] Skipping damaged packet: %s", exc)
                    continue
                for frame in frames:
                    if not seen_keyframe:
                        # Frames before the first key frame are grey smears
                        waited = time.monotonic() - opened_at
                        if not frame.key_frame and waited < _KEYFRAME_WAIT_S:
                            continue
                        seen_keyframe = True
                    self._deliver(frame)

    def _deliver(self, frame: Any) -> None:
        """Convert a decoded frame to the output size and hand it on."""
        self.stats.source_size = (frame.width, frame.height)  # Often still unknown when the stream opens
        image = frame.reformat(
            width=self.width or None, height=self.height or None, format=self.pixel_format,
        ).to_ndarray()
        if self._stop_event.is_set():
            return
        if self._on_frame is not None:
            self._on_frame(image)
        self.stats.record_frame()
