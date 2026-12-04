"""Local relay that lets the browser show a drone's live video and download its recordings.

The browser cannot send the ``X-API-Key`` header from an image tag and should not know the key, so
this small HTTP server (inside the Fleet UI process) fetches the stream/file from the drone's HTTPS
service with the key in the header and passes the bytes on.

Security:
  * listens on 127.0.0.1 only (free port), the ``Host`` header must match (DNS-rebinding defence),
    no CORS headers are ever sent;
  * every request needs a random per-process token. The first request carries it in the link
    (``?t=...``); the relay swaps it for an ``HttpOnly`` + ``SameSite=Strict`` cookie and redirects to
    the same path without it. The token is not an API key, is never logged, and ``Referrer-Policy:
    no-referrer`` keeps it from leaking. (A deliberate, documented deviation from "no secrets in URLs";
    the alternative would be a single-use ticket per viewing.)
  * only drones registered by the UI can be reached (no free-form target), file names are validated;
  * calls to a drone follow the same rules as ``TelloApiClient``: certificate validation on,
    no redirects, no environment proxies, bounded timeouts. Errors are short and generic.
No Streamlit imports, so it can be tested alone.
"""
import http.cookies
import logging
import re
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

import requests

from .client import CONNECT_TIMEOUT_S, DroneConfig, valid_recording_name

logger = logging.getLogger(__name__)

HOST = "127.0.0.1"
COOKIE_NAME = "fleet_ui_relay"
STREAM_READ_TIMEOUT_S = 10      # the drone sends ~10 frames per second; silence means it is gone
DOWNLOAD_READ_TIMEOUT_S = 30
CHUNK = 64 * 1024
STREAM_TYPE = "multipart/x-mixed-replace; boundary=frame"

ROUTE = re.compile(r"/(?P<kind>[vs])/(?P<n>[0-9]{1,3})|/(?P<dkind>d)/(?P<dn>[0-9]{1,3})/(?P<file>[A-Za-z0-9._-]{1,64})")

VIEWER_PAGE = ("<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
               "<title>Drone {n} live video</title></head><body>"
               "<img src=\"/s/{n}\" alt=\"Live video from drone {n}\"></body></html>")
VIEWER_CSP = "default-src 'none'; img-src 'self'"

ERRORS = {
    403: "Forbidden", 404: "Not found", 405: "Method not allowed",
    409: "Not available now", 502: "Drone unavailable",
}


def _chunks(response):
    """Yield the bytes as they arrive (``iter_content`` would wait for a full chunk, which stalls a
    live stream made of small frames). The body is passed on unchanged."""
    while True:
        data = response.raw.read1(CHUNK, decode_content=False)
        if not data:
            return
        yield data


class _Viewer:
    """One open connection that is being fed from a drone; can be closed from another thread."""

    def __init__(self, connection: socket.socket):
        self.stop = threading.Event()
        self._connection = connection

    def close(self) -> None:
        self.stop.set()
        try:
            self._connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class VideoRelay:
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self._lock = threading.Lock()
        self._drones: Dict[int, Tuple[DroneConfig, Optional[str]]] = {}
        self._viewers: Dict[int, List[_Viewer]] = {}
        self._closed = False
        self._server = ThreadingHTTPServer((HOST, 0), _Handler)
        self._server.daemon_threads = True
        self._server.relay = self                    # type: ignore[attr-defined]
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": 0.1}, name="fleet-relay", daemon=True)
        self._thread.start()

    # ----- used by the page -----
    def sync(self, drones: Mapping[int, DroneConfig], ca_bundle: Optional[str] = None) -> None:
        """Make exactly these drones reachable (number -> config). Viewers of drones that were
        removed or changed are closed. Nothing is written to disk."""
        stale: List[_Viewer] = []
        with self._lock:
            new = {int(n): (cfg, ca_bundle) for n, cfg in drones.items()}
            for n, old in self._drones.items():
                if new.get(n) != old:
                    stale.extend(self._viewers.pop(n, []))
            self._drones = new
        for viewer in stale:
            viewer.close()

    def close_viewers(self, number: int) -> None:
        """Close every open viewer of one drone (used when its live video is stopped)."""
        with self._lock:
            viewers = self._viewers.pop(int(number), [])
        for viewer in viewers:
            viewer.close()

    def is_registered(self, number: int) -> bool:
        with self._lock:
            return int(number) in self._drones

    def viewer_url(self, number: int) -> str:
        return self._url("v", number)

    def download_url(self, number: int, file_name: str) -> str:
        if not valid_recording_name(file_name):
            raise ValueError("invalid recording name")
        return self._url("d", number, file_name)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            viewers = [v for group in self._viewers.values() for v in group]
            self._viewers.clear()
            self._drones = {}
        for viewer in viewers:
            viewer.close()
        self._server.shutdown()
        self._server.server_close()

    # ----- used by the request handler -----
    def _url(self, kind: str, number: int, file_name: Optional[str] = None) -> str:
        path = "/{}/{}".format(kind, int(number)) + ("/" + file_name if file_name else "")
        return "http://{}:{}{}?t={}".format(HOST, self.port, path, self.token)

    def _host_ok(self, host: Optional[str]) -> bool:
        return host in ("{}:{}".format(HOST, self.port), "localhost:{}".format(self.port))

    def _token_ok(self, supplied: Optional[str]) -> bool:
        return bool(supplied) and secrets.compare_digest(supplied.encode("utf-8", "replace"),
                                                         self.token.encode())

    def _drone(self, number: int) -> Optional[Tuple[DroneConfig, Optional[str]]]:
        with self._lock:
            return self._drones.get(number)

    def _add_viewer(self, number: int, viewer: _Viewer) -> bool:
        with self._lock:
            if self._closed or number not in self._drones:
                return False
            self._viewers.setdefault(number, []).append(viewer)
            return True

    def _remove_viewer(self, number: int, viewer: _Viewer) -> None:
        with self._lock:
            group = self._viewers.get(number)
            if group and viewer in group:
                group.remove(viewer)


class _Handler(BaseHTTPRequestHandler):
    server_version = "FleetRelay"
    sys_version = ""

    def log_message(self, *args):          # request lines contain the token; never log them
        pass

    def log_error(self, *args):
        pass

    # ----- responses -----
    def _headers(self, status: int, content_type: str, extra: Optional[Mapping[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def _error(self, status: int) -> None:
        body = ERRORS.get(status, "Error").encode()
        self._headers(status, "text/plain; charset=utf-8", {"Content-Length": str(len(body))})
        self.wfile.write(body)

    # ----- routing -----
    def do_GET(self):
        relay: VideoRelay = self.server.relay            # type: ignore[attr-defined]
        if not relay._host_ok(self.headers.get("Host")):
            return self._error(403)
        parsed = urlsplit(self.path)
        match = ROUTE.fullmatch(parsed.path)
        if match is None:
            return self._error(404)
        supplied = parse_qs(parsed.query).get("t", [None])[0]
        if supplied is not None:
            if not relay._token_ok(supplied):
                return self._error(403)
            # swap the token in the link for a cookie, then continue without it in the URL
            self._headers(303, "text/plain; charset=utf-8", {
                "Location": parsed.path, "Content-Length": "0",
                "Set-Cookie": "{}={}; Path=/; HttpOnly; SameSite=Strict".format(COOKIE_NAME, relay.token)})
            return
        if not relay._token_ok(self._cookie()):
            return self._error(403)
        number = int(match.group("n") or match.group("dn"))
        drone = relay._drone(number)
        if drone is None:
            return self._error(404)
        if match.group("kind") == "v":
            body = VIEWER_PAGE.format(n=number).encode()
            return self._send_page(body)
        if match.group("kind") == "s":
            return self._relay_stream(relay, number, drone)
        name = match.group("file")
        if not valid_recording_name(name):
            return self._error(404)
        return self._relay_download(drone, name)

    def _cookie(self) -> Optional[str]:
        try:
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return None
        morsel = jar.get(COOKIE_NAME)
        return morsel.value if morsel else None

    def _send_page(self, body: bytes) -> None:
        self._headers(200, "text/html; charset=utf-8", {
            "Content-Length": str(len(body)), "Content-Security-Policy": VIEWER_CSP})
        self.wfile.write(body)

    # ----- upstream -----
    @staticmethod
    def _open(drone: Tuple[DroneConfig, Optional[str]], path: str, read_timeout: int):
        config, ca_bundle = drone
        session = requests.Session()
        session.trust_env = False
        try:
            response = session.get(
                "https://{}:{}{}".format(config.ip, config.port, path),
                headers={"X-API-Key": config.api_key}, stream=True,
                timeout=(CONNECT_TIMEOUT_S, read_timeout), verify=ca_bundle or True,
                allow_redirects=False)
        except requests.exceptions.RequestException:
            session.close()
            return None, None
        return session, response

    @staticmethod
    def _upstream_error(status: int) -> int:
        return status if status in (404, 409) else 502

    def _relay_stream(self, relay: VideoRelay, number: int, drone) -> None:
        viewer = _Viewer(self.connection)
        if not relay._add_viewer(number, viewer):
            return self._error(404)
        session, response = self._open(drone, "/v1/video/stream", STREAM_READ_TIMEOUT_S)
        try:
            if response is None:
                return self._error(502)
            if response.status_code != 200:
                return self._error(self._upstream_error(response.status_code))
            self._headers(200, STREAM_TYPE)
            for chunk in _chunks(response):
                if viewer.stop.is_set():
                    break
                if chunk:
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (OSError, requests.exceptions.RequestException):
            pass                                # browser closed the tab, or the stream ended/failed
        finally:
            relay._remove_viewer(number, viewer)
            if response is not None:
                response.close()
            if session is not None:
                session.close()
            self.close_connection = True

    def _relay_download(self, drone, name: str) -> None:
        session, response = self._open(drone, "/v1/recordings/" + name, DOWNLOAD_READ_TIMEOUT_S)
        try:
            if response is None:
                return self._error(502)
            if response.status_code != 200:
                return self._error(self._upstream_error(response.status_code))
            extra = {"Content-Disposition": "attachment; filename=\"{}\"".format(name)}
            length = response.headers.get("Content-Length", "")
            if length.isascii() and length.isdigit():
                extra["Content-Length"] = length
            self._headers(200, "video/mp4", extra)
            for chunk in _chunks(response):
                if chunk:
                    self.wfile.write(chunk)
        except (OSError, requests.exceptions.RequestException):
            self.close_connection = True        # cut the connection so the browser sees a failed download
        finally:
            if response is not None:
                response.close()
            if session is not None:
                session.close()
