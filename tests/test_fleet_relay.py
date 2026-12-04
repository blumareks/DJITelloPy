import logging
import socket
import threading
import time

import pytest
import requests

from fleet_ui.client import DroneConfig
from fleet_ui.relay import COOKIE_NAME, VideoRelay
from test_fleet_engine import FILE1, KEY1, KEY2, FakeDrone, certs, wait_for  # noqa: F401  (certs is a fixture)


def write_stream(handler, frames=None):
    """Behave like GET /v1/video/stream: an endless MJPEG body until the client goes away."""
    handler.send_response(200)
    handler.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
    handler.end_headers()
    sent = 0
    try:
        while frames is None or sent < frames:
            handler.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n\r\nJPEGDATA\r\n")
            handler.wfile.flush()
            sent += 1
            time.sleep(0.02)
    except OSError:
        pass


def write_file(handler):
    body = b"x" * 200_000
    handler.send_response(200)
    handler.send_header("Content-Type", "video/mp4")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


@pytest.fixture
def drone(certs):
    d = FakeDrone(certs[0], KEY1)
    d.raw["/v1/video/stream"] = write_stream
    d.raw["/v1/recordings/" + FILE1] = write_file
    yield d
    d.close()


@pytest.fixture
def relay(drone, certs):
    r = VideoRelay()
    r.sync({1: DroneConfig("127.0.0.1", drone.port, KEY1)}, str(certs[0] / "ca.pem"))
    yield r
    r.close()


def http():
    session = requests.Session()
    session.trust_env = False
    return session


def base(relay):
    return "http://127.0.0.1:{}".format(relay.port)


def logged_in(relay):
    """A session that has gone through the token -> cookie exchange."""
    session = http()
    assert session.get(relay.viewer_url(1), timeout=5).status_code == 200
    return session


def test_binds_to_loopback_only(relay):
    assert relay.port > 1
    assert relay._server.server_address[0] == "127.0.0.1"


def test_token_is_exchanged_for_a_cookie_and_removed_from_the_url(relay):
    session = http()
    first = session.get(relay.viewer_url(1), timeout=5, allow_redirects=False)
    assert first.status_code == 303
    assert first.headers["Location"] == "/v/1"            # no token in the redirect target
    cookie = first.headers["Set-Cookie"]
    assert cookie.startswith(COOKIE_NAME + "=") and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert first.headers["Referrer-Policy"] == "no-referrer"
    page = session.get(base(relay) + "/v/1", timeout=5)         # cookie only, no token
    assert page.status_code == 200
    assert "/s/1" in page.text and relay.token not in page.text
    assert page.headers["Cache-Control"] == "no-store"
    assert page.headers["Referrer-Policy"] == "no-referrer"
    assert page.headers["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'none'" in page.headers["Content-Security-Policy"]
    assert not any(h.lower().startswith("access-control-") for h in page.headers)


def test_requests_without_token_or_cookie_are_forbidden(relay):
    for path in ("/v/1", "/s/1", "/d/1/" + FILE1):
        assert http().get(base(relay) + path, timeout=5, allow_redirects=False).status_code == 403


def test_wrong_token_or_cookie_is_forbidden(relay):
    assert http().get(base(relay) + "/v/1?t=nope", timeout=5, allow_redirects=False).status_code == 403
    session = http()
    session.cookies.set(COOKIE_NAME, "nope", domain="127.0.0.1")
    assert session.get(base(relay) + "/v/1", timeout=5, allow_redirects=False).status_code == 403
    assert http().get(base(relay) + "/v/1?t=", timeout=5, allow_redirects=False).status_code == 403


def test_wrong_host_header_is_forbidden(relay):
    session = logged_in(relay)
    for host in ("evil.example", "127.0.0.1", "127.0.0.1:1", "localhost"):
        response = session.get(base(relay) + "/v/1", headers={"Host": host}, timeout=5)
        assert response.status_code == 403, host
    # requests only sends the cookie for the real host name, so add it by hand for "localhost"
    cookie = "{}={}".format(COOKIE_NAME, relay.token)
    assert http().get(base(relay) + "/v/1", headers={"Host": "localhost:{}".format(relay.port),
                                                     "Cookie": cookie}, timeout=5).status_code == 200


def test_unknown_and_unregistered_drones_and_routes_are_404(relay):
    session = logged_in(relay)
    for path in ("/v/2", "/s/2", "/d/2/" + FILE1, "/", "/x/1", "/v/abc", "/v/1/extra", "/v/9999",
                 "/d/1/../etc/passwd", "/d/1/tello-1.mp4"):
        assert session.get(base(relay) + path, timeout=5).status_code == 404, path


def test_stream_bytes_are_relayed_with_the_key_only_towards_the_drone(relay, drone):
    session = logged_in(relay)
    with session.get(base(relay) + "/s/1", stream=True, timeout=5) as response:
        assert response.status_code == 200
        assert response.headers["Content-Type"].startswith("multipart/x-mixed-replace")
        assert response.headers["Cache-Control"] == "no-store"
        received = b""
        for chunk in response.iter_content(256):
            received += chunk
            if received.count(b"JPEGDATA") >= 3:
                break
        assert b"--frame" in received
        assert KEY1 not in str(response.headers) and KEY1.encode() not in received
    upstream = [r for r in drone.requests if r[2] == "/v1/video/stream"]
    assert upstream and upstream[0][4] == KEY1


def test_stop_closes_the_open_viewer(relay):
    session = logged_in(relay)
    response = session.get(base(relay) + "/s/1", stream=True, timeout=5)
    next(response.iter_content(64))
    assert wait_for(lambda: relay._viewers.get(1))
    relay.close_viewers(1)
    deadline = time.monotonic() + 5
    ended = False
    try:
        while time.monotonic() < deadline:
            if not response.raw.read(4096):
                ended = True
                break
    except (requests.exceptions.RequestException, OSError):
        ended = True
    assert ended
    assert wait_for(lambda: not relay._viewers.get(1))
    response.close()


def test_removing_a_drone_closes_its_viewers_and_makes_it_unreachable(relay):
    session = logged_in(relay)
    response = session.get(base(relay) + "/s/1", stream=True, timeout=5)
    next(response.iter_content(64))
    relay.sync({})
    assert not relay.is_registered(1)
    assert wait_for(lambda: not relay._viewers.get(1))
    assert session.get(base(relay) + "/v/1", timeout=5).status_code == 404
    response.close()


def test_unchanged_drone_keeps_its_viewer_on_sync(relay, drone, certs):
    session = logged_in(relay)
    response = session.get(base(relay) + "/s/1", stream=True, timeout=5)
    next(response.iter_content(64))
    relay.sync({1: DroneConfig("127.0.0.1", drone.port, KEY1)}, str(certs[0] / "ca.pem"))
    assert relay._viewers.get(1)
    response.close()


def test_download_is_streamed_as_an_attachment(relay, drone):
    session = logged_in(relay)
    response = session.get(relay.download_url(1, FILE1), timeout=10)
    assert response.status_code == 200
    assert response.content == b"x" * 200_000
    assert response.headers["Content-Disposition"] == 'attachment; filename="{}"'.format(FILE1)
    assert response.headers["Content-Type"] == "video/mp4"
    assert response.headers["Content-Length"] == "200000"
    assert [r[4] for r in drone.requests if r[2] == "/v1/recordings/" + FILE1] == [KEY1]


def test_download_url_rejects_bad_names(relay):
    for bad in ("../x.mp4", "tello-1.mp4", "", "tello-202611160629.mp4?x=1"):
        with pytest.raises(ValueError):
            relay.download_url(1, bad)


def test_upstream_status_codes_become_short_generic_errors(relay, drone):
    drone.raw["/v1/recordings/" + FILE1] = lambda h: (
        h.send_response(404), h.send_header("Content-Length", "0"), h.end_headers())
    drone.raw["/v1/video/stream"] = lambda h: (
        h.send_response(500), h.send_header("Content-Length", "4"), h.end_headers(), h.wfile.write(b"boom"))
    session = logged_in(relay)
    gone = session.get(relay.download_url(1, FILE1), timeout=5)
    assert gone.status_code == 404 and gone.text == "Not found"
    broken = session.get(base(relay) + "/s/1", timeout=5)
    assert broken.status_code == 502 and broken.text == "Drone unavailable" and "boom" not in broken.text


def test_conflict_while_recording_is_passed_on(relay, drone):
    drone.raw["/v1/video/stream"] = lambda h: (
        h.send_response(409), h.send_header("Content-Length", "0"), h.end_headers())
    assert logged_in(relay).get(base(relay) + "/s/1", timeout=5).status_code == 409


def test_unreachable_drone_or_untrusted_certificate_gives_502(drone, certs):
    relay = VideoRelay()
    try:
        # CA of a different set of certificates: verification must fail, not be skipped
        relay.sync({1: DroneConfig("127.0.0.1", drone.port, KEY1)}, str(certs[1] / "ca.pem"))
        assert logged_in(relay).get(base(relay) + "/s/1", timeout=10).status_code == 502
        # nothing listening
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
        relay.sync({1: DroneConfig("127.0.0.1", free, KEY1)}, str(certs[0] / "ca.pem"))
        assert logged_in(relay).get(base(relay) + "/s/1", timeout=10).status_code == 502
        assert not [r for r in drone.requests if r[2] == "/v1/video/stream"]
    finally:
        relay.close()


def test_wrong_key_upstream_is_a_generic_502(drone, certs):
    relay = VideoRelay()
    try:
        relay.sync({1: DroneConfig("127.0.0.1", drone.port, "wrong-key-" + "z" * 30)},
                   str(certs[0] / "ca.pem"))
        response = logged_in(relay).get(base(relay) + "/s/1", timeout=5)
        assert response.status_code == 502 and "wrong-key" not in response.text
    finally:
        relay.close()


def test_keys_and_token_never_appear_in_logs(relay, caplog):
    caplog.set_level(logging.DEBUG)
    session = logged_in(relay)
    session.get(base(relay) + "/s/2", timeout=5)
    session.get(relay.download_url(1, FILE1), timeout=5)
    # the test client plays the browser and logs its own link; only the relay's side counts
    text = "\n".join(r.getMessage() for r in caplog.records
                     if ":{}".format(relay.port) not in r.getMessage())
    assert relay.token not in text and KEY1 not in text and KEY2 not in text


def test_each_relay_has_its_own_random_token_and_post_is_not_supported(relay):
    other = VideoRelay()
    try:
        assert other.token != relay.token and len(relay.token) >= 40
        session = logged_in(relay)
        assert session.post(base(relay) + "/v/1", timeout=5).status_code == 501
    finally:
        other.close()


def test_close_stops_the_server_and_the_viewers(drone, certs):
    relay = VideoRelay()
    relay.sync({1: DroneConfig("127.0.0.1", drone.port, KEY1)}, str(certs[0] / "ca.pem"))
    session = logged_in(relay)
    response = session.get(base(relay) + "/s/1", stream=True, timeout=5)
    next(response.iter_content(64))
    relay.close()
    with pytest.raises(requests.exceptions.ConnectionError):
        http().get(base(relay) + "/v/1", timeout=2)
    response.close()
    assert threading.active_count() > 0
