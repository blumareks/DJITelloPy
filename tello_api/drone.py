"""Thread-safe wrapper around :class:`djitellopy.Tello` used by the REST API."""
import logging
import io
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Callable, Optional

import av
from djitellopy import Tello, TelloException
from PIL import Image

logger = logging.getLogger("tello_api")

# Names of the Tello methods used for each supported direction.
_MOVES = {
    "up": "move_up",
    "down": "move_down",
    "left": "move_left",
    "right": "move_right",
    "forward": "move_forward",
    "back": "move_back",
}
_TURNS = {
    "right": "rotate_clockwise",
    "left": "rotate_counter_clockwise",
}


# tello-YYYYMMDDHHMM.mp4 (start time, -2/-3... if the same minute is reused); the older
# tello-YYYYMMDD-HHMMSS.mp4 form is still listed and downloadable.
RECORDING_NAME = re.compile(r"tello-(?:[0-9]{12}(?:-[0-9]{1,3})?|[0-9]{8}-[0-9]{6})\.mp4")
LIVE_FPS = 10                 # live view frame rate cap (the Pi has little CPU to spare)
LIVE_JPEG_QUALITY = 70
VIEWER_STALE_S = 5.0          # a viewer that has not asked for a frame this long is considered gone
MAX_LISTED_RECORDINGS = 1000
MAX_SAME_MINUTE_RECORDINGS = 99


class Conflict(Exception):
    """The request cannot be performed in the current state (busy, not flying, ...)."""


class NotFound(Exception):
    """The requested recording does not exist."""


class DroneCommandFailed(Exception):
    """The drone did not accept or did not answer a command."""


class VideoRecorder:
    """Encodes frames from a ``BackgroundFrameRead`` (created with ``with_queue=True``) to an H.264 mp4."""

    def __init__(self, reader, path: Path, fps: int = 30):
        self._reader = reader
        self.path = path
        self._fps = fps
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="video-recorder", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=10)

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def _run(self):
        # Fragmented mp4 stays playable if the process or the Pi loses power mid-recording.
        container = av.open(str(self.path), "w", options={"movflags": "frag_keyframe+empty_moov"})
        stream = None
        shape = None
        started = 0.0
        last_pts = -1
        try:
            while not self._stop.is_set():
                frame = self._reader.get_queued_frame()
                if frame is None:
                    time.sleep(0.005)
                    continue

                if stream is None:
                    shape = frame.shape
                    stream = container.add_stream("libx264", rate=self._fps)
                    stream.height, stream.width = shape[0], shape[1]
                    stream.pix_fmt = "yuv420p"
                    stream.options = {"preset": "veryfast", "crf": "28"}
                    # Millisecond timestamps keep the playback speed correct even if frames are dropped.
                    stream.codec_context.time_base = Fraction(1, 1000)
                    started = time.monotonic()
                elif frame.shape != shape:
                    continue

                video_frame = av.VideoFrame.from_ndarray(frame, format="rgb24")
                last_pts = max(last_pts + 1, int((time.monotonic() - started) * 1000))
                video_frame.pts = last_pts
                video_frame.time_base = Fraction(1, 1000)
                for packet in stream.encode(video_frame):
                    container.mux(packet)

            if stream is not None:
                for packet in stream.encode():
                    container.mux(packet)
        except Exception:
            logger.exception("Video recording failed")
        finally:
            container.close()


class LiveView:
    """One viewer of the live video. Hands out JPEG frames at most ``LIVE_FPS`` times per second."""

    def __init__(self, controller: "DroneController", reader, placeholder):
        self._controller = controller
        self._reader = reader
        self._placeholder = placeholder      # the black image the library shows before the first frame
        self._last = None
        self._next_at = 0.0
        self.last_seen = time.monotonic()
        self.closed = False

    def next_jpeg(self, wait: float = 1.0) -> Optional[bytes]:
        """JPEG of the next new frame; ``b""`` if none arrived within ``wait`` s; None when the
        live video has ended (turned off, viewer closed or service shutting down)."""
        deadline = time.monotonic() + wait
        while True:
            self.last_seen = time.monotonic()
            if self.closed or self._controller._live_reader is not self._reader or self._controller._stop.is_set():
                return None
            frame = self._reader.frame
            if frame is not None and frame is not self._placeholder and frame is not self._last:
                pause = self._next_at - time.monotonic()
                if pause > 0:
                    time.sleep(pause)
                self._last = frame
                self._next_at = time.monotonic() + 1.0 / LIVE_FPS
                buffer = io.BytesIO()
                Image.fromarray(frame).save(buffer, "JPEG", quality=LIVE_JPEG_QUALITY)
                return buffer.getvalue()
            if time.monotonic() >= deadline:
                return b""
            time.sleep(0.02)

    def close(self):
        self.closed = True
        self._controller._release_viewer(self)


class DroneController:
    """Serialises all access to one Tello and tracks flight/recording state.

    Tello commands share a single UDP response channel, so only one command may run
    at a time. A request that arrives while another is running gets :class:`Conflict`.
    """

    def __init__(
        self,
        recordings_dir: Path = Path("recordings"),
        tello_factory: Callable[[], Tello] = Tello,
        keepalive_interval: float = 5.0,
    ):
        self._recordings_dir = recordings_dir
        self._factory = tello_factory
        self._keepalive_interval = keepalive_interval
        self._tello: Optional[Tello] = None
        self._connected = False
        self._recorder: Optional[VideoRecorder] = None
        self._live_reader = None                      # frame reader while live video is on
        self._live_placeholder = None
        self._viewer: Optional[LiveView] = None
        self._viewer_guard = threading.Lock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._aborted = threading.Event()
        self._keepalive_thread: Optional[threading.Thread] = None

    # -- lifecycle ---------------------------------------------------------------------------

    def start(self):
        """Start the keepalive thread (the Tello lands by itself after 15 s without commands)."""
        self._keepalive_thread = threading.Thread(target=self._keepalive_loop, name="keepalive", daemon=True)
        self._keepalive_thread.start()

    def shutdown(self):
        self._stop.set()
        if self._keepalive_thread is not None:
            self._keepalive_thread.join(timeout=self._keepalive_interval + 1)
        with self._lock:
            if self._recorder is not None:
                self._recorder.stop()
                self._recorder = None
            self._live_reader = None
            if self._tello is not None:
                self._tello.end()  # lands if flying, stops the video stream
                self._tello = None
                self._connected = False

    def _keepalive_loop(self):
        while not self._stop.wait(self._keepalive_interval):
            tello = self._tello
            if tello is None or not tello.is_flying:
                continue
            if not self._lock.acquire(blocking=False):
                continue  # a command is running, which counts as activity
            try:
                # Lock held means no command is in flight, so a leftover abort flag (set by
                # POST /v1/abort while hovering) must not block the keepalive; otherwise the
                # hovering drone would auto-land after 15 s without anyone asking for it.
                self._aborted.clear()
                tello.send_keepalive()
            except TelloException:
                logger.warning("Keepalive failed", exc_info=True)
            finally:
                self._lock.release()

    # -- helpers -----------------------------------------------------------------------------

    def _drain_responses(self):
        if self._tello is not None and hasattr(self._tello, "get_own_udp_object"):
            try:
                udp_obj = self._tello.get_own_udp_object()
                if isinstance(udp_obj, dict) and "responses" in udp_obj:
                    udp_obj["responses"].clear()
            except Exception:
                pass

    def _wrap_tello(self, tello):
        """Wrap command sending methods to respect self._aborted without retrying after abort."""
        if not hasattr(tello, "send_control_command") or not hasattr(tello, "send_command_with_return"):
            return

        def wrapped_send_command_with_return(command: str, timeout: int = getattr(tello, "RESPONSE_TIMEOUT", 7)) -> str:
            if self._aborted.is_set():
                raise TelloException(f"Command '{command}' aborted")

            diff = time.time() - tello.last_received_command_timestamp
            if diff < tello.TIME_BTW_COMMANDS:
                tello.LOGGER.debug("Waiting {} seconds to execute command: {}...".format(diff, command))
                time.sleep(diff)

            if self._aborted.is_set():
                raise TelloException(f"Command '{command}' aborted")

            tello.LOGGER.info("Send command: '{}'".format(command))
            timestamp = time.time()

            from djitellopy.tello import client_socket
            client_socket.sendto(command.encode("utf-8"), tello.address)

            responses = tello.get_own_udp_object()["responses"]

            while not responses:
                if self._aborted.is_set():
                    raise TelloException(f"Command '{command}' aborted")
                if time.time() - timestamp > timeout:
                    message = "Aborting command '{}'. Did not receive a response after {} seconds".format(command, timeout)
                    tello.LOGGER.warning(message)
                    return message
                time.sleep(0.05)

            if self._aborted.is_set():
                raise TelloException(f"Command '{command}' aborted")

            tello.last_received_command_timestamp = time.time()
            first_response = responses.pop(0)
            try:
                response = first_response.decode("utf-8")
            except UnicodeDecodeError as e:
                tello.LOGGER.error(e)
                return "response decode error"
            response = response.rstrip("\r\n")
            tello.LOGGER.info("Response {}: '{}'".format(command, response))
            return response

        def wrapped_send_control_command(command: str, timeout: int = getattr(tello, "RESPONSE_TIMEOUT", 7)) -> bool:
            if self._aborted.is_set():
                raise TelloException(f"Command '{command}' aborted")
            response = "max retries exceeded"
            for i in range(0, tello.retry_count):
                if self._aborted.is_set():
                    raise TelloException(f"Command '{command}' aborted")
                response = tello.send_command_with_return(command, timeout=timeout)
                if self._aborted.is_set():
                    raise TelloException(f"Command '{command}' aborted")
                if "ok" in response.lower():
                    return True
                tello.LOGGER.debug("Command attempt #{} failed for command: '{}'".format(i, command))

            tello.raise_result_error(command, response)
            return False

        tello.send_command_with_return = wrapped_send_command_with_return
        tello.send_control_command = wrapped_send_control_command

    @contextmanager
    def _session(self):
        if not self._lock.acquire(blocking=False):
            raise Conflict("Another command is still running")
        try:
            self._aborted.clear()
            if self._tello is None:
                self._tello = self._factory()
                self._wrap_tello(self._tello)
            if not self._connected:
                self._tello.connect()
                self._connected = True
            self._drain_responses()
            yield self._tello
            if self._aborted.is_set():
                raise TelloException("Command aborted")
        except TelloException as exc:
            logger.error("Drone command failed: %s", exc)
            raise DroneCommandFailed() from exc
        finally:
            self._lock.release()

    def _recording_active(self) -> bool:
        return self._recorder is not None and self._recorder.is_alive()

    def _live_active(self) -> bool:
        return self._live_reader is not None

    def _release_viewer(self, viewer: "LiveView"):
        with self._viewer_guard:
            if self._viewer is viewer:
                self._viewer = None

    def open_viewer(self) -> "LiveView":
        """Attach the single viewer of the live video. Conflict if video is off or already watched."""
        with self._viewer_guard:
            reader = self._live_reader
            if reader is None:
                raise Conflict("Live video is not on")
            current = self._viewer
            if (current is not None and not current.closed
                    and time.monotonic() - current.last_seen < VIEWER_STALE_S):
                raise Conflict("Live video is already being watched")
            if current is not None:
                current.closed = True
            self._viewer = LiveView(self, reader, self._live_placeholder)
            return self._viewer

    def _new_recording_path(self) -> Path:
        """tello-YYYYMMDDHHMM.mp4 from the start time; never overwrites an existing file."""
        stem = "tello-{}".format(datetime.now().strftime("%Y%m%d%H%M"))
        path = self._recordings_dir / (stem + ".mp4")
        for number in range(2, MAX_SAME_MINUTE_RECORDINGS + 2):
            try:
                # The recorder thread creates the real file a moment later, so reserve the name now
                # (O_EXCL fails if it exists) or two quick starts would pick the same one.
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                return path
            except FileExistsError:
                path = self._recordings_dir / "{}-{}.mp4".format(stem, number)
        raise Conflict("Too many recordings were started in the same minute")

    def list_recordings(self) -> list:
        """Names of finished recordings, newest first (the one being recorded is not listed)."""
        if not self._recordings_dir.is_dir():
            return []
        active = self._recorder.path.name if self._recording_active() else None
        found = []
        for path in self._recordings_dir.iterdir():
            if (RECORDING_NAME.fullmatch(path.name) and path.name != active
                    and path.is_file() and not path.is_symlink()):
                found.append((path.stat().st_mtime, path.name))
        found.sort(reverse=True)
        return [name for _mtime, name in found[:MAX_LISTED_RECORDINGS]]

    def recording_path(self, name: str) -> Path:
        """Path of a finished recording. Raises NotFound (unknown or unsafe name) or Conflict."""
        if not RECORDING_NAME.fullmatch(name):
            raise NotFound()
        path = self._recordings_dir / name
        if (path.is_symlink() or not path.is_file()
                or path.resolve().parent != self._recordings_dir.resolve()):
            raise NotFound()
        if self._recording_active() and self._recorder.path.name == name:
            raise Conflict("This recording is still in progress")
        return path

    # -- commands ----------------------------------------------------------------------------

    def takeoff(self):
        with self._session() as tello:
            if tello.is_flying:
                raise Conflict("Drone is already flying")
            tello.takeoff()

    def abort(self):
        """Hover immediately. Can be called at any time, even while another command runs."""
        self._aborted.set()
        tello = self._tello
        if tello is not None:
            if hasattr(tello, "send_command_without_return"):
                tello.send_command_without_return("stop")
            elif hasattr(tello, "stop"):
                tello.stop()

    def land(self):
        # Always sent, even if we think the drone is on the ground: our flag could be stale.
        # If another command is currently running, preempt it without waiting for return.
        if not self._lock.acquire(blocking=False):
            self._aborted.set()
            tello = self._tello
            if tello is not None:
                if hasattr(tello, "send_command_without_return"):
                    tello.send_command_without_return("land")
                elif hasattr(tello, "land"):
                    tello.land()
                if hasattr(tello, "is_flying"):
                    tello.is_flying = False
            return

        try:
            self._aborted.clear()
            if self._tello is None:
                self._tello = self._factory()
                self._wrap_tello(self._tello)
            if not self._connected:
                self._tello.connect()
                self._connected = True
            self._drain_responses()
            self._tello.land()
        except TelloException as exc:
            logger.error("Drone command failed: %s", exc)
            raise DroneCommandFailed() from exc
        finally:
            self._lock.release()

    def move(self, direction: str, distance_cm: int):
        with self._session() as tello:
            if not tello.is_flying:
                raise Conflict("Drone is not flying")
            getattr(tello, _MOVES[direction])(distance_cm)

    def turn(self, direction: str, degrees: int):
        with self._session() as tello:
            if not tello.is_flying:
                raise Conflict("Drone is not flying")
            getattr(tello, _TURNS[direction])(degrees)

    def set_recording(self, enabled: bool) -> Optional[str]:
        """Start or stop recording. Returns the file name of the active/finished recording, if any."""
        with self._session() as tello:
            if enabled:
                if self._recording_active():
                    return self._recorder.path.name
                if self._live_active():
                    raise Conflict("Live video is on; turn it off before recording")
                self._recordings_dir.mkdir(parents=True, exist_ok=True)
                path = self._new_recording_path()
                try:
                    tello.streamon()
                    reader = tello.get_frame_read(with_queue=True)
                except TelloException:
                    try:
                        tello.streamoff()
                    except TelloException:
                        pass
                    path.unlink(missing_ok=True)       # the reserved, still empty file
                    raise
                self._recorder = VideoRecorder(reader, path)
                self._recorder.start()
                return path.name

            recorder, self._recorder = self._recorder, None
            if recorder is None:
                return None
            recorder.stop()
            tello.streamoff()
            return recorder.path.name

    def set_live_video(self, enabled: bool) -> bool:
        """Turn the live video on or off. Returns whether it is on afterwards. Idempotent."""
        with self._session() as tello:
            if enabled:
                if self._live_active():
                    return True
                if self._recording_active():
                    raise Conflict("A recording is active; stop it before starting live video")
                try:
                    tello.streamon()
                    reader = tello.get_frame_read(with_queue=False)
                except TelloException:
                    try:
                        tello.streamoff()
                    except TelloException:
                        pass
                    raise
                self._live_placeholder = reader.frame      # black image shown before the first frame
                self._live_reader = reader
                return True

            if not self._live_active():
                return False
            self._live_reader = None                       # viewers notice this and end their stream
            tello.streamoff()
            return False

    def status(self) -> dict:
        battery = None
        if self._tello is not None:
            try:
                battery = self._tello.get_battery()
            except TelloException:
                pass
        recorder = self._recorder if self._recording_active() else None
        return {
            "connected": self._connected,
            "flying": bool(self._tello is not None and self._tello.is_flying),
            "recording": recorder is not None,
            "recording_file": recorder.path.name if recorder else None,
            "live_video": self._live_active(),
            "battery": battery,
        }
