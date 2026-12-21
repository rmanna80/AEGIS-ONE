# AEGIS REPLAY

Records what AEGIS saw, preserves the record around an incident so it can be checked later,
and plays it back on the dashboard with a timeline.

It is part of the existing backend (`backend/aegis/replay/`, `recording.py`), not a separate
application. It reuses the flight recorder, the hub, the audit log and the dashboard.

## What it does today

| Piece | What it is |
| --- | --- |
| Session manifest | `session.json` written at start: software version and git commit, device, configuration (never the operator token), scenario and model hashes, clock domains |
| Flight log | `flight.jsonl`: every state at 10 Hz, including while the link is down; every alert, mission change and injected fault |
| Incident capture | Opens on any critical alert or when the operator marks one; closes 8 s after the alerts clear (or at 180 s) |
| Incident package | A folder with the slice of the flight log (15 s before the trigger to the close), the audit records for the period, the session manifest, an incident summary, the camera's frames in the same window when a camera was running, and a SHA-256 manifest |
| Camera evidence | `detections.jsonl` (labels, boxes, tracks per frame) and, when the session may save camera video, `video.mp4` with one frame per row. A physical camera keeps boxes only by default; the package says why it has no video |
| Anchor | The manifest's hash is written into the hash-chained audit log when the package is made |
| Signature | `MANIFEST.sig`: the manifest signed with this device's Ed25519 key (fingerprint in the session manifest and the audit log) |
| Export / import | Zip download from the dashboard or API; `scripts/incident_tool.py import` |
| Playback | Any flight log or incident slice, with pause, seek and speed, and event markers |

## Try it without flying

A package captured from a live PX4 SITL flight is in `data/sample/incident_link_loss/`.

```bash
python scripts/incident_tool.py verify data/sample/incident_link_loss
AEGIS_MODE=replay AEGIS_REPLAY_FILE=data/sample/incident_link_loss/events.jsonl bash scripts/run_backend.sh
```

Open http://localhost:8000. The bar under the 3D view has play/pause, a scrub bar, speed,
and markers for the injected fault, the link loss, the alert and the recovery. Click a
marker or a row in the list to jump there.

## Capture one yourself

```bash
bash scripts/run_px4.sh sih                                      # terminal 1
AEGIS_FAULT_INJECTION=true bash scripts/run_backend.sh           # terminal 2
python scripts/trust_run.py --token <token> trust/scenarios/link_loss_detection.json   # terminal 3
python scripts/incident_tool.py list
```

## Time

Three clocks are recorded side by side on every record and are never converted into one
another:

| Field | Clock |
| --- | --- |
| `t` | This computer's monotonic clock, seconds since the recording opened. Playback and the timeline use this one |
| `utc` | This computer's wall clock. Only as good as its synchronisation; the manifest records whether the OS reported it as synchronised, or `null` if that could not be read |
| `vehicle_time_s` | The autopilot's clock: simulation time in a simulator, time since boot on hardware |

In an incident slice `t` restarts at 0 and `t_session` keeps the original value. No offset
between this computer and any other device is estimated, so events from two computers
cannot yet be put on one timeline.

## What verification does and does not show

`incident_tool.py verify` recomputes every file's hash and compares it with the manifest.

- It shows the files are the ones that were packaged.
- It does **not** show that the measurements in them were accurate, or that their source was
  trustworthy. A hash proves nothing about the truth of what was hashed.
- Someone who edits a file and rewrites the manifest produces a package that verifies on its
  own. That is caught only by comparing the manifest hash with the `incident_packaged`
  record in the session's audit log. A unit test demonstrates both halves.
- Packages are signed with the device's key. A forger who edits a file and rewrites the
  manifest breaks the signature; one who re-signs with their own key is caught only when
  the package is checked against the device's known fingerprint
  (`incident_tool.py verify <package> --trust <fingerprint>`). Unit tests demonstrate all
  three cases.
- What a signature cannot do: it is only as good as the key's protection (anyone who can
  read the key file can sign anything), it carries no trusted time, and it says nothing
  about whether the measurements were right. The audit log's own last hash still has no
  external anchor.

## Cross-check against the autopilot's own log

PX4 writes its own flight log (ULog) for each arming: in SITL under
`$PX4_DIR/build/px4_sitl_default/rootfs/log/<date>/`, on hardware on the SD card.
`scripts/ulog_check.py` compares an AEGIS recording with that log, using pyulog
(BSD-3-Clause):

```bash
.venv/bin/python scripts/ulog_check.py                       # newest session, logs from the same time
.venv/bin/python scripts/ulog_check.py --session data/generated/sessions/<id> --save
.venv/bin/python scripts/ulog_check.py --recording flight.jsonl --ulog 04_27_55.ulg
```

- **Time:** the two are aligned on the autopilot's boot clock (`vehicle_time_s` in AEGIS,
  the ULog timestamp in the log), never on wall-clock time. The check also searches for
  the shift that best matches the positions and reports it (`best_fit_lag_s`), so the
  alignment is measured, not assumed. Wall-clock time is used only to find which log
  files belong to a recording.
- **Positions:** AEGIS's positions against the log's, at AEGIS's sample times, outside any
  injected fault (median, 95th percentile, maximum). Samples taken while a fault was
  injected are reported separately: there the difference is the fault.
- **Arming and flight-mode changes:** every change the log holds while AEGIS was
  recording must appear in AEGIS's recording within 5 s; the delay is reported. Changes
  missing from either side are listed.
- **Autopilot warnings:** informational only. PX4 sends some warnings over MAVLink and
  keeps others in its own log, so a warning missing from AEGIS's recording is not by
  itself a fault. Recordings made before December 2026 hold no autopilot messages at all
  (they were kept in memory only); AEGIS now records them.
- **What agreement means:** AEGIS's view matched the autopilot's own record. Both come from
  the same autopilot estimate, so it says nothing about whether that estimate matched the
  world, and in a simulator both are simulated (the log's hardware field says `PX4_SITL`).

First results (PX4 v1.17.0 SITL, December 2026): Demo 1's recording against PX4's log
agreed to 6 cm (95th percentile, horizontal) with a best-fit lag of 0.00 s, and all 5
arming and mode changes appeared in AEGIS 0.5 s (median) to 0.7 s (max) after PX4 logged
them; the mode reaches AEGIS in the 1 Hz heartbeat, which accounts for most of that.
During Demo 6's injected position faults AEGIS's copy differed from PX4's log by up to
47 m, as intended. A trimmed copy of the Demo 1 pair is in `data/sample/ulog_crosscheck/`.

## Limits

- **Playback is not reproduction.** It shows what was recorded. It does not re-run the
  software, and a recording of a physical event would not be a deterministic reproduction
  of that event.
- **No root cause.** Packages say "Not determined". The timeline shows order and timing,
  which establishes correlation at most.
- A record made while the link is down holds the last values received, marked
  `connected=false`. It is not a measurement of the vehicle.
- One vehicle. Fleet sessions record the first vehicle only.
- Camera frames are kept in memory for the 15 s before a trigger and while the incident is
  open (at most 3000 frames; the package records any it had to leave out). The session
  video cannot be cut while it is being written, so packages carry their own copy.
- Camera times are this computer's wall clock when the frame reached AEGIS, the same clock
  as the flight log's `utc`, which is what lets both be cut to one window. They are not the
  exposure time.
- Not in a package: maps, raw MAVLink, application logs, resource use over time. The
  package lists what it omits.
- Alerts shown during playback are re-derived from the replayed states by the current
  software, and are labelled `replayed`. The alerts raised at the time are the `alert`
  records on the timeline. The two can differ if detection logic has changed since.
- Playback controls need no token. They change what every viewer of that backend sees and
  touch no vehicle.
- No report generator yet; `incident.json` is the report.

## API

| Endpoint | Purpose |
| --- | --- |
| `GET /api/replay/session` | The running session's manifest |
| `GET /api/replay/timeline` | Position, speed and event markers (replay mode) |
| `POST /api/replay/control` | `{"action": "play" \| "pause" \| "seek" \| "speed", "value": n}` |
| `GET /api/incidents` | Incidents this session |
| `POST /api/incidents` | Operator marks an incident (operator token) |
| `GET /api/incidents/{id}` | Summary, incident document, verification result |
| `GET /api/incidents/{id}/export` | Zip of the package |
