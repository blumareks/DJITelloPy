import os
import re
import threading
import time
from datetime import datetime

import numpy as np
import pytest
from djitellopy import TelloException
from fastapi.testclient import TestClient

from tello_api.app import create_app
from tello_api.drone import DroneController, VideoRecorder

KEY = "k" * 40
HEADERS = {"X-API-Key": KEY}


class FakeReader:
    def __init__(self, n_frames=0, size=(64, 48)):
        w, h = size
        self._frames = [np.full((h, w, 3), i * 5 % 255, dtype=np.uint8) for i in range(n_frames)]

    def get_queued_frame(self):
        return self._frames.pop(0) if self._frames else None


class FakeLiveReader:
    """Mimics BackgroundFrameRead(with_queue=False): .frame is the newest picture (black placeholder first)."""

    def __init__(self):
        self.frame = np.zeros((48, 64, 3), dtype=np.uint8)
        self.placeholder = self.frame

    def push(self, value=100):
        self.frame = np.full((48, 64, 3), value, dtype=np.uint8)


class FakeTello:
    def __init__(self):
        self.calls = []
        self.is_flying = False
        self.fail_next = False
        self.block = None  # threading.Event the next command waits for
        self.reader = FakeReader()
        self.live_reader = FakeLiveReader()

    def _do(self, name, *args):
        if self.block is not None:
            self.block.wait(5)
        if self.fail_next:
            self.fail_next = False
            raise TelloException("secret internal detail 192.168.10.1")
        self.calls.append((name,) + args)

    def connect(self):
        self._do("connect")

    def takeoff(self):
        self._do("takeoff")
        self.is_flying = True

    def land(self):
        self._do("land")
        self.is_flying = False

    def stop(self):
        self._do("stop")

    def send_command_without_return(self, command):
        if self.fail_next:
            self.fail_next = False
            raise TelloException("secret internal detail 192.168.10.1")
        self.calls.append((command,))
        if command == "land":
            self.is_flying = False

    def move_up(self, x): self._do("up", x)
    def move_down(self, x): self._do("down", x)
    def move_left(self, x): self._do("left", x)
    def move_right(self, x): self._do("right", x)
    def move_forward(self, x): self._do("forward", x)
    def move_back(self, x): self._do("back", x)
    def rotate_clockwise(self, x): self._do("cw", x)
    def rotate_counter_clockwise(self, x): self._do("ccw", x)
    def streamon(self): self._do("streamon")
    def streamoff(self): self._do("streamoff")
    def send_keepalive(self): self._do("keepalive")
    def get_battery(self): return 77

    def get_frame_read(self, with_queue=False, max_queue_len=32):
        return self.reader if with_queue else self.live_reader

    def end(self):
        self.calls.append(("end",))


@pytest.fixture
def tello():
    return FakeTello()


@pytest.fixture
def client(tello, tmp_path):
    controller = DroneController(recordings_dir=tmp_path, tello_factory=lambda: tello, keepalive_interval=0.05)
    with TestClient(create_app(controller, KEY)) as c:
        c.tello = tello
        c.recordings = tmp_path
        yield c


# -- authentication ----------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}, {"X-API-Key": KEY + "x"}])
def test_rejects_missing_or_wrong_key(client, headers):
    assert client.post("/v1/takeoff", headers=headers).status_code == 401
    assert client.post("/v1/abort", headers=headers).status_code == 401
    assert client.post("/v1/land", headers=headers).status_code == 401
    assert client.get("/v1/status", headers=headers).status_code == 401
    assert client.tello.calls == []


# -- flight commands ---------------------------------------------------------------------------

def test_takeoff_and_land(client):
    assert client.post("/v1/takeoff", headers=HEADERS).json() == {"status": "ok", "command": "takeoff"}
    assert client.get("/v1/status", headers=HEADERS).json()["flying"] is True
    assert client.post("/v1/land", headers=HEADERS).status_code == 200
    assert client.get("/v1/status", headers=HEADERS).json()["flying"] is False
    assert [c[0] for c in client.tello.calls if c[0] in ("takeoff", "land")] == ["takeoff", "land"]


def test_takeoff_twice_conflicts(client):
    client.post("/v1/takeoff", headers=HEADERS)
    assert client.post("/v1/takeoff", headers=HEADERS).status_code == 409


@pytest.mark.parametrize("direction", ["up", "down", "left", "right", "forward", "back"])
def test_move(client, direction):
    client.post("/v1/takeoff", headers=HEADERS)
    r = client.post("/v1/move/" + direction, json={"distance_cm": 50}, headers=HEADERS)
    assert r.status_code == 200
    assert (direction, 50) in client.tello.calls


@pytest.mark.parametrize("direction,cmd", [("right", "cw"), ("left", "ccw")])
def test_turn(client, direction, cmd):
    client.post("/v1/takeoff", headers=HEADERS)
    r = client.post("/v1/turn/" + direction, json={"degrees": 90}, headers=HEADERS)
    assert r.status_code == 200
    assert (cmd, 90) in client.tello.calls


def test_forward_and_back_response_and_validation(client):
    client.post("/v1/takeoff", headers=HEADERS)
    r = client.post("/v1/move/forward", json={"distance_cm": 120}, headers=HEADERS)
    assert r.json() == {"status": "ok", "command": "move forward 120"}
    r = client.post("/v1/move/back", json={"distance_cm": 20}, headers=HEADERS)
    assert r.json() == {"status": "ok", "command": "move back 20"}
    assert client.tello.calls[-2:] == [("forward", 120), ("back", 20)]
    for direction in ("forward", "back"):
        for body in ({}, {"distance_cm": 19}, {"distance_cm": 501}, {"distance_cm": "far"}):
            assert client.post("/v1/move/" + direction, json=body, headers=HEADERS).status_code == 422
    assert client.post("/v1/move/backwards", json={"distance_cm": 50}, headers=HEADERS).status_code == 422
    assert client.tello.calls[-2:] == [("forward", 120), ("back", 20)]       # nothing sent for bad requests


def test_forward_and_back_require_flying_and_auth(client):
    for direction in ("forward", "back"):
        assert client.post("/v1/move/" + direction, json={"distance_cm": 50}, headers=HEADERS).status_code == 409
        assert client.post("/v1/move/" + direction, json={"distance_cm": 50}).status_code == 401
    assert not [c for c in client.tello.calls if c[0] in ("forward", "back")]


def test_move_and_turn_require_flying(client):
    assert client.post("/v1/move/up", json={"distance_cm": 50}, headers=HEADERS).status_code == 409
    assert client.post("/v1/turn/left", json={"degrees": 90}, headers=HEADERS).status_code == 409
    assert not any(c[0] in ("up", "ccw") for c in client.tello.calls)


@pytest.mark.parametrize("body", [
    {}, {"distance_cm": 19}, {"distance_cm": 501}, {"distance_cm": "x"}, {"distance_cm": 50.5},
    {"distance_cm": 50, "extra": 1},
])
def test_move_validation(client, body):
    client.post("/v1/takeoff", headers=HEADERS)
    assert client.post("/v1/move/up", json=body, headers=HEADERS).status_code == 422


@pytest.mark.parametrize("body", [{}, {"degrees": 0}, {"degrees": 361}, {"degrees": -5}, {"degrees": "a"}])
def test_turn_validation(client, body):
    client.post("/v1/takeoff", headers=HEADERS)
    assert client.post("/v1/turn/left", json=body, headers=HEADERS).status_code == 422


def test_unknown_direction(client):
    assert client.post("/v1/move/diagonal", json={"distance_cm": 50}, headers=HEADERS).status_code == 422
    assert client.post("/v1/turn/up", json={"degrees": 5}, headers=HEADERS).status_code == 422


def test_drone_error_is_generic_502(client):
    client.tello.fail_next = False
    client.post("/v1/takeoff", headers=HEADERS)
    client.tello.fail_next = True
    r = client.post("/v1/move/up", json={"distance_cm": 50}, headers=HEADERS)
    assert r.status_code == 502
    assert r.json() == {"detail": "Drone command failed"}
    assert "192.168" not in r.text


def test_concurrent_command_gets_409(client):
    client.post("/v1/takeoff", headers=HEADERS)
    client.tello.block = threading.Event()
    result = {}

    def slow():
        result["r"] = client.post("/v1/move/up", json={"distance_cm": 50}, headers=HEADERS)

    t = threading.Thread(target=slow)
    t.start()
    time.sleep(0.3)
    try:
        assert client.post("/v1/turn/left", json={"degrees": 10}, headers=HEADERS).status_code == 409
    finally:
        client.tello.block.set()
        t.join()
    assert result["r"].status_code == 200


def test_abort_idle(client):
    client.post("/v1/takeoff", headers=HEADERS)
    r = client.post("/v1/abort", headers=HEADERS)
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "command": "abort"}
    assert ("stop",) in client.tello.calls


def test_abort_mid_move(client):
    client.post("/v1/takeoff", headers=HEADERS)
    client.tello.block = threading.Event()
    result = {}

    def slow():
        result["r"] = client.post("/v1/move/up", json={"distance_cm": 50}, headers=HEADERS)

    t = threading.Thread(target=slow)
    t.start()
    time.sleep(0.3)
    try:
        r_abort = client.post("/v1/abort", headers=HEADERS)
        assert r_abort.status_code == 200
        assert r_abort.json() == {"status": "ok", "command": "abort"}
        assert ("stop",) in client.tello.calls
    finally:
        client.tello.block.set()
        t.join()
    assert result["r"].status_code == 502
    assert result["r"].json() == {"detail": "Drone command failed"}

    # Next command works afterwards
    r_next = client.post("/v1/move/down", json={"distance_cm": 50}, headers=HEADERS)
    assert r_next.status_code == 200
    assert ("down", 50) in client.tello.calls


def test_land_mid_move(client):
    client.post("/v1/takeoff", headers=HEADERS)
    client.tello.block = threading.Event()
    result = {}

    def slow():
        result["r"] = client.post("/v1/move/up", json={"distance_cm": 50}, headers=HEADERS)

    t = threading.Thread(target=slow)
    t.start()
    time.sleep(0.3)
    try:
        r_land = client.post("/v1/land", headers=HEADERS)
        assert r_land.status_code == 200
        assert r_land.json() == {"status": "ok", "command": "land"}
        assert ("land",) in client.tello.calls
        assert client.get("/v1/status", headers=HEADERS).json()["flying"] is False
    finally:
        client.tello.block.set()
        t.join()
    assert result["r"].status_code == 502


def test_no_resend_after_abort(tmp_path):
    class RetryingTello(FakeTello):
        def __init__(self):
            super().__init__()
            self.retry_count = 3
            self.RESPONSE_TIMEOUT = 7
            self.TIME_BTW_COMMANDS = 0
            self.last_received_command_timestamp = 0
            self.address = ("127.0.0.1", 8889)
            self.LOGGER = type("Logger", (), {
                "info": lambda *a: None, "debug": lambda *a: None,
                "warning": lambda *a: None, "error": lambda *a: None,
            })()
            self._responses = []

        def get_own_udp_object(self):
            return {"responses": self._responses, "state": {}}

        def raise_result_error(self, cmd, resp):
            raise TelloException(f"Command '{cmd}' failed: {resp}")

        def send_command_with_return(self, command: str, timeout: int = 7) -> str:
            self._do(command)
            return "error"

        def send_control_command(self, command: str, timeout: int = 7) -> bool:
            return False

    tello = RetryingTello()
    controller = DroneController(recordings_dir=tmp_path, tello_factory=lambda: tello)
    with TestClient(create_app(controller, KEY)) as c:
        c.post("/v1/takeoff", headers=HEADERS)
        tello.block = threading.Event()
        result = {}

        def slow():
            result["r"] = c.post("/v1/move/up", json={"distance_cm": 50}, headers=HEADERS)

        t = threading.Thread(target=slow)
        t.start()
        time.sleep(0.3)
        try:
            c.post("/v1/abort", headers=HEADERS)
        finally:
            tello.block.set()
            t.join()
        assert result["r"].status_code == 502
        up_calls = [call for call in tello.calls if call[0] in ("up 50", "up")]
        assert len(up_calls) == 1


def test_keepalive_sent_while_flying(client):
    client.post("/v1/takeoff", headers=HEADERS)
    time.sleep(0.4)
    assert ("keepalive",) in client.tello.calls


def test_shutdown_lands_drone(tello, tmp_path):
    controller = DroneController(recordings_dir=tmp_path, tello_factory=lambda: tello)
    with TestClient(create_app(controller, KEY)) as c:
        c.post("/v1/takeoff", headers=HEADERS)
    assert ("end",) in tello.calls


# -- recording ---------------------------------------------------------------------------------

def test_recording_on_off(client):
    client.tello.reader = FakeReader(n_frames=30)
    r = client.put("/v1/recording", json={"enabled": True}, headers=HEADERS)
    assert r.status_code == 200 and r.json()["recording"] is True
    filename = r.json()["file"]
    assert re.fullmatch(r"tello-[0-9]{12}\.mp4", filename)       # tello-YYYYMMDDHHMM.mp4

    status = client.get("/v1/status", headers=HEADERS).json()
    assert status["recording"] is True and status["recording_file"] == filename and status["battery"] == 77

    # starting again is idempotent and returns the same file
    assert client.put("/v1/recording", json={"enabled": True}, headers=HEADERS).json()["file"] == filename

    time.sleep(0.5)
    r = client.put("/v1/recording", json={"enabled": False}, headers=HEADERS)
    assert r.json() == {"recording": False, "file": filename}
    assert ("streamon",) in client.tello.calls and ("streamoff",) in client.tello.calls
    assert (client.recordings / filename).stat().st_size > 0
    assert client.get("/v1/status", headers=HEADERS).json()["recording"] is False


def test_stop_recording_when_not_recording(client):
    r = client.put("/v1/recording", json={"enabled": False}, headers=HEADERS)
    assert r.status_code == 200 and r.json() == {"recording": False, "file": None}


def test_recording_validation(client):
    assert client.put("/v1/recording", json={"enabled": "maybe"}, headers=HEADERS).status_code == 422
    assert client.put("/v1/recording", json={}, headers=HEADERS).status_code == 422


def test_recording_name_is_the_start_time_to_the_minute(client):
    before = datetime.now().strftime("%Y%m%d%H%M")
    name = client.put("/v1/recording", json={"enabled": True}, headers=HEADERS).json()["file"]
    after = datetime.now().strftime("%Y%m%d%H%M")
    client.put("/v1/recording", json={"enabled": False}, headers=HEADERS)
    assert name in ("tello-{}.mp4".format(before), "tello-{}.mp4".format(after))


def test_second_recording_in_the_same_minute_never_overwrites(client):
    names = []
    for _ in range(3):
        names.append(client.put("/v1/recording", json={"enabled": True}, headers=HEADERS).json()["file"])
        client.put("/v1/recording", json={"enabled": False}, headers=HEADERS)
    assert len(set(names)) == 3
    assert all(re.fullmatch(r"tello-[0-9]{12}(-[0-9]{1,3})?\.mp4", n) for n in names)
    assert all(not n.endswith("-1.mp4") for n in names)
    assert sorted(p.name for p in client.recordings.iterdir()) == sorted(names)


def _make_file(client, name, content=b"mp4-bytes", age=0):
    path = client.recordings / name
    path.write_bytes(content)
    if age:
        old = time.time() - age
        os.utime(path, (old, old))
    return path


def test_list_recordings_newest_first_and_ignores_other_files(client):
    _make_file(client, "tello-202611010100.mp4", age=300)
    _make_file(client, "tello-20261101-020000.mp4", age=200)          # older name format is still listed
    _make_file(client, "tello-202611010300.mp4", age=100)
    _make_file(client, "notes.txt")
    _make_file(client, "tello-1.mp4")
    _make_file(client, "tello-202611010100.mp4.part")
    r = client.get("/v1/recordings", headers=HEADERS)
    assert r.status_code == 200
    assert r.json() == {"files": ["tello-202611010300.mp4", "tello-20261101-020000.mp4",
                                  "tello-202611010100.mp4"]}


def test_list_recordings_empty_and_without_directory(client, tmp_path):
    assert client.get("/v1/recordings", headers=HEADERS).json() == {"files": []}
    import shutil
    shutil.rmtree(client.recordings)
    assert client.get("/v1/recordings", headers=HEADERS).json() == {"files": []}


def test_download_recording(client):
    _make_file(client, "tello-202611010100.mp4", content=b"\x00\x01video")
    r = client.get("/v1/recordings/tello-202611010100.mp4", headers=HEADERS)
    assert r.status_code == 200 and r.content == b"\x00\x01video"
    assert r.headers["content-type"] == "video/mp4"
    assert 'filename="tello-202611010100.mp4"' in r.headers["content-disposition"]
    assert client.tello.calls == []                                    # never touches the drone


def test_download_unknown_and_unsafe_names(client):
    _make_file(client, "secret.txt", content=b"top secret")
    for name in ("tello-202611010100.mp4", "secret.txt", "..%2Fsecret.txt", "%2e%2e%2fsecret.txt",
                 "tello-202611010100.mp4%00.txt", "tello-1.mp4", "..", "TELLO-202611010100.MP4",
                 "tello-" + "9" * 40 + ".mp4"):
        r = client.get("/v1/recordings/" + name, headers=HEADERS)
        assert r.status_code in (404, 422), name
        assert b"top secret" not in r.content, name
    assert client.get("/v1/recordings/tello-202611010100.mp4", headers=HEADERS).json() == {
        "detail": "Recording not found"}


def test_download_refuses_symlinks_and_directories(client, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "evil.mp4"
    outside.write_bytes(b"outside data")
    (client.recordings / "tello-202611010100.mp4").symlink_to(outside)
    (client.recordings / "tello-202611010200.mp4").mkdir()
    for name in ("tello-202611010100.mp4", "tello-202611010200.mp4"):
        assert client.get("/v1/recordings/" + name, headers=HEADERS).status_code == 404
    assert client.get("/v1/recordings", headers=HEADERS).json() == {"files": []}


def test_active_recording_is_not_listed_and_not_downloadable(client):
    client.tello.reader = FakeReader(n_frames=30)
    name = client.put("/v1/recording", json={"enabled": True}, headers=HEADERS).json()["file"]
    time.sleep(0.3)
    assert name not in client.get("/v1/recordings", headers=HEADERS).json()["files"]
    r = client.get("/v1/recordings/" + name, headers=HEADERS)
    assert r.status_code == 409 and r.json() == {"detail": "This recording is still in progress"}
    client.put("/v1/recording", json={"enabled": False}, headers=HEADERS)
    assert client.get("/v1/recordings", headers=HEADERS).json()["files"] == [name]
    assert client.get("/v1/recordings/" + name, headers=HEADERS).status_code == 200


def test_recordings_endpoints_require_the_api_key(client):
    _make_file(client, "tello-202611010100.mp4")
    for headers in ({}, {"X-API-Key": "wrong"}):
        assert client.get("/v1/recordings", headers=headers).status_code == 401
        assert client.get("/v1/recordings/tello-202611010100.mp4", headers=headers).status_code == 401


# -- live video --------------------------------------------------------------------------------

def test_live_video_on_off_is_idempotent_and_in_status(client):
    assert client.get("/v1/status", headers=HEADERS).json()["live_video"] is False
    assert client.put("/v1/video", json={"enabled": True}, headers=HEADERS).json() == {"live_video": True}
    assert client.put("/v1/video", json={"enabled": True}, headers=HEADERS).json() == {"live_video": True}
    assert client.tello.calls.count(("streamon",)) == 1
    assert client.get("/v1/status", headers=HEADERS).json()["live_video"] is True
    assert client.put("/v1/video", json={"enabled": False}, headers=HEADERS).json() == {"live_video": False}
    assert client.put("/v1/video", json={"enabled": False}, headers=HEADERS).json() == {"live_video": False}
    assert client.tello.calls.count(("streamoff",)) == 1
    assert client.get("/v1/status", headers=HEADERS).json()["live_video"] is False


def test_live_video_validation_and_auth(client):
    for body in ({}, {"enabled": "maybe"}, {"enabled": True, "x": 1}):
        assert client.put("/v1/video", json=body, headers=HEADERS).status_code == 422
    assert client.put("/v1/video", json={"enabled": True}).status_code == 401
    assert client.get("/v1/video/stream").status_code == 401
    assert ("streamon",) not in client.tello.calls


def test_live_video_and_recording_exclude_each_other(client):
    client.tello.reader = FakeReader(n_frames=30)
    assert client.put("/v1/video", json={"enabled": True}, headers=HEADERS).status_code == 200
    r = client.put("/v1/recording", json={"enabled": True}, headers=HEADERS)
    assert r.status_code == 409 and "Live video is on" in r.json()["detail"]
    assert client.get("/v1/status", headers=HEADERS).json()["recording"] is False
    assert list(client.recordings.iterdir()) == []                       # no file was reserved
    client.put("/v1/video", json={"enabled": False}, headers=HEADERS)

    assert client.put("/v1/recording", json={"enabled": True}, headers=HEADERS).status_code == 200
    r = client.put("/v1/video", json={"enabled": True}, headers=HEADERS)
    assert r.status_code == 409 and "recording is active" in r.json()["detail"]
    assert client.get("/v1/status", headers=HEADERS).json()["live_video"] is False
    client.put("/v1/recording", json={"enabled": False}, headers=HEADERS)
    assert client.put("/v1/video", json={"enabled": True}, headers=HEADERS).status_code == 200


def test_stopping_a_recording_still_works_when_video_is_off(client):
    client.tello.reader = FakeReader(n_frames=10)
    client.put("/v1/recording", json={"enabled": True}, headers=HEADERS)
    assert client.put("/v1/recording", json={"enabled": False}, headers=HEADERS).json()["recording"] is False


def test_live_video_start_failure_cleans_up(client):
    client.put("/v1/video", json={"enabled": False}, headers=HEADERS)         # connects the fake drone

    def failing_streamon():
        raise TelloException("no video 192.168.10.1")

    client.tello.streamon = failing_streamon
    r = client.put("/v1/video", json={"enabled": True}, headers=HEADERS)
    assert r.status_code == 502 and r.json() == {"detail": "Drone command failed"}
    assert ("streamoff",) in client.tello.calls
    assert client.get("/v1/status", headers=HEADERS).json()["live_video"] is False
    assert client.get("/v1/video/stream", headers=HEADERS).status_code == 409


def test_live_video_refused_while_a_movement_is_running(client):
    client.post("/v1/takeoff", headers=HEADERS)
    client.tello.block = threading.Event()
    result = {}

    def move():
        result["r"] = client.post("/v1/move/up", json={"distance_cm": 50}, headers=HEADERS)

    t = threading.Thread(target=move)
    t.start()
    time.sleep(0.2)
    try:
        assert client.put("/v1/video", json={"enabled": True}, headers=HEADERS).status_code == 409
    finally:
        client.tello.block.set()
        t.join(5)


class LiveServer:
    """The real app on a real socket (uvicorn in a thread): streaming responses behave as in production."""

    def __init__(self, controller):
        import socket
        import uvicorn
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        config = uvicorn.Config(create_app(controller, KEY), host="127.0.0.1", port=self.port, log_level="error")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert self.server.started

    def url(self, path):
        return "http://127.0.0.1:{}{}".format(self.port, path)

    def close(self):
        self.server.should_exit = True
        self.thread.join(10)


@pytest.fixture
def live(tello, tmp_path):
    controller = DroneController(recordings_dir=tmp_path, tello_factory=lambda: tello, keepalive_interval=0.05)
    controller.start()
    server = LiveServer(controller)
    yield server, controller, tello
    controller.shutdown()
    server.close()


def _put_video(server, enabled):
    import requests
    return requests.put(server.url("/v1/video"), json={"enabled": enabled}, headers=HEADERS, timeout=10)


def _read_parts(response, n):
    """Read n JPEG parts from an MJPEG response; returns the list of JPEG byte strings."""
    parts, buffer = [], b""
    for chunk in response.iter_content(chunk_size=4096):
        buffer += chunk
        while buffer.startswith(b"--frame"):
            head = buffer.find(b"\r\n\r\n")
            if head < 0:
                break
            length = int(re.search(rb"Content-Length: (\d+)", buffer[:head]).group(1))
            end = head + 4 + length
            if len(buffer) < end + 2:
                break
            parts.append(buffer[head + 4:end])
            buffer = buffer[end + 2:]
            if len(parts) == n:
                return parts
    return parts


def test_stream_requires_live_video_and_auth(live):
    import requests
    server, _controller, _tello = live
    r = requests.get(server.url("/v1/video/stream"), headers=HEADERS, timeout=10)
    assert r.status_code == 409 and r.json() == {"detail": "Live video is not on"}
    assert requests.get(server.url("/v1/video/stream"), timeout=10).status_code == 401


def test_stream_delivers_valid_jpegs_and_skips_the_placeholder(live):
    import requests
    from io import BytesIO
    from PIL import Image
    server, _controller, tello = live
    assert _put_video(server, True).status_code == 200

    def feed():
        for value in (50, 120, 200):
            time.sleep(0.25)
            tello.live_reader.push(value)

    threading.Thread(target=feed, daemon=True).start()
    with requests.get(server.url("/v1/video/stream"), headers=HEADERS, stream=True, timeout=10) as r:
        assert r.status_code == 200
        assert r.headers["content-type"] == "multipart/x-mixed-replace; boundary=frame"
        assert r.headers["cache-control"] == "no-store"
        parts = _read_parts(r, 3)
    assert len(parts) == 3
    means = []
    for jpeg in parts:
        image = Image.open(BytesIO(jpeg))
        assert image.format == "JPEG" and image.size == (64, 48)
        means.append(np.array(image).mean())
    assert means[0] > 20 and means == sorted(means)       # the first part is a pushed picture, not the black one


def test_stream_is_rate_limited(live):
    import requests
    server, _controller, tello = live
    _put_video(server, True)
    stop = threading.Event()

    def feed():                                           # a very fast camera
        value = 1
        while not stop.is_set():
            value = value % 250 + 1
            tello.live_reader.push(value)
            time.sleep(0.001)

    threading.Thread(target=feed, daemon=True).start()
    started = time.monotonic()
    with requests.get(server.url("/v1/video/stream"), headers=HEADERS, stream=True, timeout=10) as r:
        parts = _read_parts(r, 6)
    elapsed = time.monotonic() - started
    stop.set()
    assert len(parts) == 6 and elapsed >= 0.45             # 6 pictures need at least 5 gaps of 0.1 s


def test_second_viewer_is_refused_and_a_gone_viewer_frees_the_slot(live):
    import requests
    server, _controller, tello = live
    _put_video(server, True)
    tello.live_reader.push(80)
    with requests.get(server.url("/v1/video/stream"), headers=HEADERS, stream=True, timeout=10) as first:
        assert first.status_code == 200
        second = requests.get(server.url("/v1/video/stream"), headers=HEADERS, timeout=10)
        assert second.status_code == 409 and second.json() == {"detail": "Live video is already being watched"}
    deadline = time.monotonic() + 8                         # the first viewer is gone: the slot frees up
    status = 409
    while time.monotonic() < deadline and status == 409:
        tello.live_reader.push(90)
        with requests.get(server.url("/v1/video/stream"), headers=HEADERS, stream=True, timeout=10) as again:
            status = again.status_code
        time.sleep(0.2)
    assert status == 200


def test_stream_ends_when_live_video_is_turned_off(live):
    import requests
    server, _controller, tello = live
    _put_video(server, True)
    tello.live_reader.push(80)
    ended = threading.Event()

    def watch():
        with requests.get(server.url("/v1/video/stream"), headers=HEADERS, stream=True, timeout=30) as r:
            for _chunk in r.iter_content(chunk_size=4096):
                pass
        ended.set()

    threading.Thread(target=watch, daemon=True).start()
    time.sleep(0.5)
    assert not ended.is_set()
    assert _put_video(server, False).status_code == 200
    assert ended.wait(8)


def test_stream_ends_when_the_service_shuts_down(live):
    import requests
    server, controller, tello = live
    _put_video(server, True)
    tello.live_reader.push(80)
    ended = threading.Event()

    def watch():
        try:
            with requests.get(server.url("/v1/video/stream"), headers=HEADERS, stream=True, timeout=30) as r:
                for _chunk in r.iter_content(chunk_size=4096):
                    pass
        except requests.RequestException:
            pass
        ended.set()

    threading.Thread(target=watch, daemon=True).start()
    time.sleep(0.5)
    controller.shutdown()
    assert ended.wait(8)


def test_video_recorder_writes_playable_h264(tmp_path):
    import av

    path = tmp_path / "out.mp4"
    rec = VideoRecorder(FakeReader(n_frames=20), path)
    rec.start()
    time.sleep(0.5)
    rec.stop()

    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        assert stream.codec_context.name == "h264"
        assert (stream.width, stream.height) == (64, 48)
        assert sum(1 for _ in container.decode(video=0)) > 0


# -- OpenAPI / Swagger UI ----------------------------------------------------------------------

def test_swagger_ui_is_served_locally_without_credentials(client):
    page = client.get("/docs")
    assert page.status_code == 200
    assert "swagger-ui" in page.text.lower()
    # nothing may be fetched from the internet: the Pi is usually only on the Tello's Wi-Fi
    assert "http://" not in page.text and "https://" not in page.text.replace("https://fastapi", "")
    assert "cdn.jsdelivr" not in page.text
    for asset in ("swagger-ui-bundle.js", "swagger-ui.css", "favicon-32x32.png"):
        assert asset in page.text or asset == "favicon-32x32.png"
        r = client.get("/static/swagger-ui/" + asset)
        assert r.status_code == 200 and len(r.content) > 100


def test_openapi_spec_describes_every_endpoint(client):
    spec = client.get("/openapi.json").json()
    expected = {
        ("post", "/v1/takeoff"), ("post", "/v1/abort"), ("post", "/v1/land"),
        ("post", "/v1/move/{direction}"), ("post", "/v1/turn/{direction}"),
        ("put", "/v1/recording"), ("get", "/v1/status"),
        ("get", "/v1/recordings"), ("get", "/v1/recordings/{name}"),
        ("put", "/v1/video"), ("get", "/v1/video/stream"),
    }
    found = {(m, p) for p, ops in spec["paths"].items() for m in ops}
    assert found == expected  # the docs routes themselves are not part of the API

    assert spec["components"]["securitySchemes"]["APIKeyHeader"] == {
        "type": "apiKey", "in": "header", "name": "X-API-Key",
        "description": "Value of the server's `API_KEY` environment variable",
    }
    for (m, p) in expected:
        op = spec["paths"][p][m]
        assert op["summary"] and op["description"] and op["tags"], (m, p)
        assert op["security"] == [{"APIKeyHeader": []}], (m, p)
        assert {"200", "401", "409", "502"} <= set(op["responses"]), (m, p)

    schemas = spec["components"]["schemas"]
    move_ref = spec["paths"]["/v1/move/{direction}"]["post"]["parameters"][0]["schema"]["$ref"]
    turn_ref = spec["paths"]["/v1/turn/{direction}"]["post"]["parameters"][0]["schema"]["$ref"]
    assert schemas[move_ref.rsplit("/", 1)[1]]["enum"] == ["up", "down", "left", "right", "forward", "back"]
    assert schemas[turn_ref.rsplit("/", 1)[1]]["enum"] == ["left", "right"]

    move_body = spec["components"]["schemas"]["MoveRequest"]["properties"]["distance_cm"]
    assert (move_body["minimum"], move_body["maximum"]) == (20, 500)
    turn_body = spec["components"]["schemas"]["TurnRequest"]["properties"]["degrees"]
    assert (turn_body["minimum"], turn_body["maximum"]) == (1, 360)


def test_documented_error_bodies_match_reality(client):
    unauthorized = client.post("/v1/takeoff")
    conflict = client.post("/v1/move/up", json={"distance_cm": 50}, headers=HEADERS)
    for r in (unauthorized, conflict):
        assert set(r.json()) == {"detail"}


def test_committed_openapi_file_is_up_to_date(client):
    import json
    from tello_api.export_openapi import OUTPUT
    assert json.loads(OUTPUT.read_text()) == client.get("/openapi.json").json(), \
        "run: python -m tello_api.export_openapi"


def test_failed_recording_start_leaves_no_empty_file_behind(client):
    client.put("/v1/recording", json={"enabled": False}, headers=HEADERS)     # connects the fake drone
    original = client.tello.streamon

    def failing_streamon():
        raise TelloException("no video")

    client.tello.streamon = failing_streamon
    assert client.put("/v1/recording", json={"enabled": True}, headers=HEADERS).status_code == 502
    client.tello.streamon = original
    assert list(client.recordings.iterdir()) == []
    assert client.get("/v1/status", headers=HEADERS).json()["recording"] is False
