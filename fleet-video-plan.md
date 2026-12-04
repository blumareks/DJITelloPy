# Fleet video and recording plan

## Overview

Extend the drone service (`tello_api`) and the Fleet UI (`fleet_ui`) with:

1. **Live video per drone.** A button per drone opens a new browser tab with the live picture. The video
   can be stopped per drone.
2. **Remote recording per drone and for the whole fleet.** Start/stop recording per drone, plus
   **Start all recordings** / **Stop all recordings**. Recording files are named from the start time:
   `tello-YYYYMMDDHHMM.mp4`.
3. **Download of recordings** through a new service endpoint and a **Download** button per drone, so files
   can be fetched without logging into the Pi.

Recording already exists (`PUT /v1/recording`, `record on|off` script step); this plan adds the new file
name, the download endpoint and the buttons. Live video is new on both sides.

### Decisions already made with the user
- Recording file name `tello-YYYYMMDDHHMM.mp4` (start time); a same-minute collision on one Pi gets a
  `-2`, `-3` suffix. Files stay on the Pi in `RECORDINGS_DIR`.
- Download endpoint on the service plus a Download button per drone in the UI.
- **Relay through the Fleet UI** for live video: the UI process runs a small relay bound to `127.0.0.1`
  that reads each drone's MJPEG stream over HTTPS with the API key in the `X-API-Key` header and serves it
  to the browser. The key never reaches the browser and the browser does not need to trust the private CA.
- **Simpler variant, no video hub:** live view and recording are mutually exclusive on a drone. Starting one
  while the other is active is refused with `409`. You cannot watch a drone while it records.
- The per-drone "Open video" control is Streamlit's own **link button**, which opens a new browser **tab**
  (not a sized pop-up window). It needs no pop-up permission and no browser verification.
- The link carries a random per-process token, as the user chose (see the security note below).

### Why these constraints exist (evidence)
- The frame queue is single-consumer: `BackgroundFrameRead.get_queued_frame()` does `popleft()`
  (`djitellopy/tello.py:1099-1107`), and the recorder already consumes it (`tello_api/drone.py:68`).
  A second reader of the same queue would steal frames, hence the mutual exclusion.
- `Tello.get_frame_read()` caches the first reader and its `with_queue` choice
  (`djitellopy/tello.py:431-435`); `streamoff()` resets it (`612-620`). Recording uses `with_queue=True`,
  live view uses `with_queue=False` (newest frame only). Turning the stream off between the two modes keeps
  them from interfering.
- Turning the stream on or off is a drone command, so it takes the controller lock and gets `409` while a
  movement is running (`tello_api/drone.py:330`, `_session()`).
- Pillow is already a dependency (`requirements.txt:3`, needed by `frame.to_image()`), so JPEG encoding
  adds **no new package** on the service side. The relay uses stdlib HTTP plus the existing `requests`.
- The service authenticates through the `X-API-Key` header only (`tello_api/app.py:128-137`). Browsers cannot
  send that header from an image or video tag, which is why the relay exists.

### Security notes (project rules, not overridable)
- **Token in URL:** `.bob` security rules say never put secrets in URLs. The relay token is not an API key
  or a credential for another system. It is a random per-process token that protects a loopback-only
  listener. Mitigations: it is sent once; the relay exchanges it for an `HttpOnly`, `SameSite=Strict`
  cookie and redirects to a URL without the token; `Referrer-Policy: no-referrer`; never logged. This is
  a deliberate, documented deviation chosen by the user. A fully compliant alternative would be a
  single-use ticket per viewing; if wanted, only sub-tasks 4 and 5 change.
- Relay binds `127.0.0.1` only, checks the `Host` header (DNS-rebinding defence), sends no CORS headers,
  compares the token with `secrets.compare_digest`, and forwards only to drones registered by the UI
  (no free-form target, so no SSRF).
- Certificate validation stays on for every call to a drone (existing client behaviour is reused).
- Download names are validated against a strict pattern and resolved inside `RECORDINGS_DIR` (path
  traversal), and a file that is still being recorded is not served.
- API keys are never logged and never sent to the browser.

### Assumptions (to confirm)
- Live view is capped at about 10 frames per second, JPEG quality about 70, one viewer per drone
  (a second viewer gets `409`). Values are constants that can be tuned.
- A Pi's own clock names its file; clocks of different Pis may differ by minutes, so the file names of one
  fleet recording may not match each other.
- While a script run is in progress the video/recording buttons are disabled: a button press would take
  the drone's command lock and make the script's next command fail with `409`, halting the run. Start live
  video **before** Execute; the open live view keeps working during the run.
- A script `record on` step while live video is active fails with `409` and halts the run (mutual
  exclusion); stop the video first.
- Stopping live video needs the command channel, so it returns `409` while a movement is running (same as
  stopping a recording today).

## Sub-tasks

### 1. API: new recording file name, list and download endpoints
- **Intent**: name recordings by start time as requested and let a client fetch the files.
- **Expected Outcomes**:
  - `PUT /v1/recording {"enabled": true}` creates `tello-YYYYMMDDHHMM.mp4` (minute resolution, local time of
    the Pi); a second recording in the same minute becomes `tello-YYYYMMDDHHMM-2.mp4`, never overwriting.
  - `GET /v1/recordings` lists available recording file names (newest first).
  - `GET /v1/recordings/{name}` downloads one file (`video/mp4`, attachment). `404` for unknown names,
    `422` for names that do not match the allowed pattern, `409` for the file currently being recorded.
  - Older files named `tello-YYYYMMDD-HHMMSS.mp4` remain listed and downloadable.
  - Both endpoints appear in Swagger with summaries, descriptions and error responses; committed
    `tello_api/docs/openapi.json` is regenerated.
- **Todo List**:
  1. Change the file-name format and add collision handling where the path is built.
  2. Add a recordings listing and a safe file lookup to the controller (strict name pattern, resolved path
     must stay inside `RECORDINGS_DIR`, refuse the active file).
  3. Add the two endpoints (auth, tags, descriptions, a `404` response entry for downloads) and models.
  4. Update API tests: name format and collision, list, download content and headers, bad names including
     path traversal attempts, active-file `409`, auth required; update the expected endpoint set in the
     OpenAPI test; regenerate `openapi.json` with `python -m tello_api.export_openapi`.
  5. README: endpoint table and a `curl` download example.
- **Relevant Context**: `tello_api/drone.py:335` (file name), `328-354` (`set_recording`), `264`
  (`_recording_active`); `tello_api/app.py:94-100` (`ERROR_RESPONSES`), `189-197` (recording endpoint);
  `tests/test_api.py:346` (name assertions), `380-398` (OpenAPI test and expected endpoint set, every
  endpoint must document 200/401/409/502), `419-423` (committed spec must match).
- **Status**: `[x] done`

### 2. API: live video (MJPEG) with start/stop
- **Intent**: let a client watch the drone's camera over HTTPS, one viewer at a time.
- **Expected Outcomes**:
  - `PUT /v1/video {"enabled": true|false}` turns the live video on or off (stream on/off on the drone).
    Idempotent. `409` if a recording is active, or if a movement is running; `502` if the drone does not
    deliver video.
  - `GET /v1/video/stream` returns a `multipart/x-mixed-replace` MJPEG stream of the newest frames
    (about 10 fps). `409` if live video is not on or another viewer is connected. The stream ends when live
    video is turned off, when the client disconnects, or when the service shuts down.
  - `PUT /v1/recording {"enabled": true}` returns `409` while live video is on.
  - `GET /v1/status` also reports whether live video is on (`live_video`).
  - The placeholder frame (the initial black image) is never sent.
  - Swagger and the committed `openapi.json` document both endpoints and the new status field.
- **Todo List**:
  1. Add live-video state and start/stop to the controller, with the same failure cleanup as recording
     (stream off again if the reader cannot be created) and shutdown handling.
  2. Add the mutual exclusion in both directions.
  3. Add a frame source for the stream endpoint (newest frame, JPEG encode with Pillow, frame-rate cap,
     skip the placeholder), a single-viewer guard, and the endpoints with tags, descriptions and the
     `Content-Type` documented for Swagger.
  4. Add `live_video` to the status model and controller status.
  5. Extend the fake Tello in `tests/test_api.py` (its `get_frame_read` currently asserts
     `with_queue=True`) and add tests: on/off, idempotence, exclusion both ways, stream yields valid JPEG
     parts and stops on off/disconnect, second viewer `409`, auth required, error cleanup, status field.
  6. Regenerate `openapi.json`; README section for the video endpoints.
- **Relevant Context**: `tello_api/drone.py:39-99` (`VideoRecorder`), `101-143` (controller, lifecycle),
  `328-370` (recording and status); `djitellopy/tello.py:425-435`, `596-620`, `1051-1130`;
  `tests/test_api.py:71-77` (fake `streamon`, `get_frame_read`), `380-423`; `requirements.txt`.
- **Status**: `[x] done`

### 3. Fleet UI client and engine: video and recording calls
- **Intent**: give the UI layer the operations it needs, per drone and for all drones, with the same
  logging and error handling as the existing calls.
- **Expected Outcomes**:
  - Per-drone and all-drone **start/stop recording** and **start/stop live video** calls, each logged as
    `drone N, ip, command, response` (the recording response shows the new file name).
  - "All" operations run on all valid drones at once; one drone failing does not stop the others, and the
    result per drone is returned.
  - The last recording file name per drone is remembered (from the stop/start response and the recordings
    list) for the Download button.
  - `DroneInfo` (from status) also carries "recording" and "live video" flags so buttons can show the
    real state after a UI reload.
  - These operations are refused (not sent) while a script run is in progress.
- **Todo List**:
  1. Add client calls for the video endpoint and the recordings list; extend status parsing for the new
     fields (tolerant if a service is older and does not send them).
  2. Add engine operations (single and fan-out) reusing the existing fan-out and logging helpers, plus the
     run-in-progress guard and the last-file memory.
  3. Extend the fake HTTPS drone in `tests/test_fleet_engine.py` with the new endpoints and add tests:
     per-drone and all, partial failure, log lines, no key in logs, refused during a run, old-service
     status without the new fields.
- **Relevant Context**: `fleet_ui/client.py` (`TelloApiClient`, `status()`, `DroneInfo`,
  `info_from_result`), `fleet_ui/engine.py` (`_fan_out`, `_poll_status`, `read_status`, `_emergency`),
  `tests/test_fleet_engine.py` (`FakeDrone`, `configs`, `wait_for`).
- **Status**: `[x] done`

### 4. Fleet UI relay: local video and download proxy
- **Intent**: make a drone's stream and recordings viewable from the browser without exposing the key.
- **Expected Outcomes**:
  - One relay per Fleet UI process, started once, listening on `127.0.0.1` on a free port, with a random
    token created at start.
  - `GET /v/<n>` serves a small viewer page with the live image for registered drone `n`;
    `GET /s/<n>` relays the drone's MJPEG stream; `GET /d/<n>/<file>` relays a recording download.
  - A first request with the token sets an `HttpOnly`, `SameSite=Strict` cookie and redirects to the same
    path without the token; requests without a valid token or cookie get `403`.
  - Requests with a wrong `Host` header get `403`; unknown or unregistered drones get `404`.
  - Drones are registered when video is started from the UI and unregistered when it is stopped; stopping
    closes the open viewer connection. Registration holds the drone's address, key and CA bundle in memory
    only.
  - Upstream calls use the existing HTTPS client rules (certificate validation on, no redirects, no
    environment proxies, bounded timeouts); upstream errors become short, generic messages.
  - Response headers: `Cache-Control: no-store`, `Referrer-Policy: no-referrer`,
    `X-Content-Type-Options: nosniff`, and a restrictive content security policy on the viewer page. No CORS
    headers.
- **Todo List**:
  1. Implement the relay with the standard-library threaded HTTP server and `requests` streaming; keep it
     independent of Streamlit so it can be tested alone.
  2. Implement token/cookie exchange, Host check, registry with register/unregister, stream and download
     relaying, and clean shutdown of viewer connections.
  3. Tests with the fake HTTPS drone: token and cookie flow, `403` without token, bad `Host`, unregistered
     drone `404`, stream bytes arrive, key never appears in any response or log, stop closes the viewer,
     download streamed with an attachment header, upstream failure handled.
- **Relevant Context**: `fleet_ui/client.py` (`TelloApiClient._call` rules to mirror: `verify`,
  `allow_redirects=False`, `trust_env=False`); `tests/test_fleet_engine.py` (`FakeDrone`, `certs`
  fixture, `make_certs.sh` usage); `tello_api/__main__.py` (loopback binding conventions).
- **Status**: `[x] done`

### 5. Fleet UI page: per-drone controls and "all" buttons
- **Intent**: expose everything in the page.
- **Expected Outcomes**:
  - A new section below the drone table, one row per drone (same "drone N" numbering and colour label),
    with: **Start video**, **Stop video**, **Open video** (link button, new tab), **Start recording**,
    **Stop recording**, **Download** (link button, latest recording of that drone).
  - Above or below the rows: **Start all recordings** and **Stop all recordings** (on all valid drones).
  - The real state (live video on, recording on with file name) is shown per drone and comes from the
    drone's status, so it is correct after a page reload; the **Status** button and the status checks
    during a run refresh it.
  - Buttons that need the command channel are disabled while a script runs; open live views keep
    playing; Download stays enabled.
  - Results and errors (`409` mutual exclusion, busy drone, no answer) appear as short messages and in the
    log. Invalid drone rows are skipped with a warning, as for Abort.
  - Saved setup (`drones.txt`) is unchanged; relay token and port are not saved.
- **Todo List**:
  1. Start the relay once with the engine (`st.cache_resource`) and register/unregister drones on
     start/stop video.
  2. Add the controls section and the two "all" buttons; wire them to the engine operations; build the link
     URLs from the relay's port and token.
  3. Disable the right buttons while running; show states and messages.
  4. Page tests (`AppTest`, recording engine/relay stand-ins): button wiring, "all" fan-out, disabled while
     running, skipped invalid rows, link URLs point to `127.0.0.1`, no key in any rendered element.
  5. README section "Video and recordings" (flow, exclusion rule, token note, clock note) and update this
     plan's statuses.
  6. Final verification: full test suite, `pip-audit` on `fleet_ui/requirements.txt` (no new packages
     expected), start the real Streamlit server and check the health endpoint and the relay port is bound
     to `127.0.0.1` only.
- **Relevant Context**: `fleet_ui/fleet_ui.py` (drone rows, button row, `_drone_label`, `live_panel`
  fragment, save section), `tests/test_fleet_page.py` (`RecordingEngine`, `fill_drone`, `button`,
  `label_text`), `README.md` "Fleet UI" section.
- **Status**: `[x] done`

## Non-goals
- No audio, no pointing/controlling the drone from the video, no snapshots.
- No simultaneous live view and recording on the same drone (video hub deliberately not built).
- No several viewers of one drone, no recording on the UI machine, no deleting recordings.
- No sized pop-up window (link button opens a tab).
- No new script instructions for video; `record on|off` stays as is.

## Risks
- Real-drone behaviour is unverified: how long the first frame takes after `streamon`, whether
  `av.open` on the UDP stream fails (existing `FRAME_GRAB_TIMEOUT = 5`, `djitellopy/tello.py:38`), and the
  achievable frame rate on a Raspberry Pi. Tests use fakes, so a real-flight check is needed.
- Running the video stream and the control link over the same Tello Wi-Fi may reduce range or responsiveness.
- The token-in-URL deviation described above needs the user's explicit acceptance.
