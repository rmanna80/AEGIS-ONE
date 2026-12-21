"""Cross-check an AEGIS recording against the autopilot's own flight log (PX4 ULog).

AEGIS records what reached it over MAVLink. PX4 writes its own log on the autopilot. The
two can be compared: did AEGIS see the positions, arming and flight-mode changes that the
autopilot itself logged, and how late? This is a second witness, not proof. Both come
from the same autopilot estimate, and both are simulated when the autopilot is a
simulator. Agreement shows AEGIS's view matched the autopilot's own record; it does not
show that either matched the world.

Time: every AEGIS state carries ``vehicle_time_s``, the autopilot's boot clock taken from
the attitude sample (MAVLink ``time_boot_ms``). ULog timestamps use the same boot clock in
microseconds. The check aligns the two on that clock and reports the best-fit residual
lag, so the assumption is measured rather than taken on trust. Wall-clock time is only
used to pick which log file belongs to a recording.

Parsing uses pyulog (BSD-3-Clause, https://github.com/PX4/pyulog).
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

EARTH_RADIUS_M = 6_371_008.8
ARMED = 2  # vehicle_status.ARMING_STATE_ARMED in PX4 v1.17 and v1.18

# vehicle_status.nav_state (PX4 v1.17 and v1.18 msg/versioned/VehicleStatus.msg) ->
# (PX4 name, the MAVSDK FlightMode name AEGIS records for it). Over MAVLink PX4 reports
# some states with another state's custom mode (get_px4_custom_mode): DESCEND as AUTO_LAND,
# POSITION_SLOW and ORBIT as POSCTL. MAVSDK has no name for some modes (UNKNOWN).
NAV_STATES: dict[int, tuple[str, str]] = {
    0: ("MANUAL", "MANUAL"),
    1: ("ALTCTL", "ALTCTL"),
    2: ("POSCTL", "POSCTL"),
    3: ("AUTO_MISSION", "MISSION"),
    4: ("AUTO_LOITER", "HOLD"),
    5: ("AUTO_RTL", "RETURN_TO_LAUNCH"),
    6: ("POSITION_SLOW", "POSCTL"),
    7: ("GUIDED_COURSE", "UNKNOWN"),  # v1.18
    8: ("ALTITUDE_CRUISE", "UNKNOWN"),
    10: ("ACRO", "ACRO"),
    12: ("DESCEND", "LAND"),  # e.g. a blind landing after GNSS loss
    13: ("TERMINATION", "UNKNOWN"),
    14: ("OFFBOARD", "OFFBOARD"),
    15: ("STAB", "STABILIZED"),
    17: ("AUTO_TAKEOFF", "TAKEOFF"),
    18: ("AUTO_LAND", "LAND"),
    19: ("AUTO_FOLLOW_TARGET", "FOLLOW_ME"),
    20: ("AUTO_PRECLAND", "UNKNOWN"),
    21: ("ORBIT", "POSCTL"),
    22: ("AUTO_VTOL_TAKEOFF", "UNKNOWN"),
}

# Judgement thresholds, stated in every report.
POSITION_AGREE_P95_M = 1.0  # horizontal and vertical, outside injected faults
EVENT_WINDOW_S = 5.0  # an AEGIS event this long after the log's counts as the same event
EVENT_EARLY_S = 0.5  # ...or this much before it (sample timing)
LOG_START_S = 2.0  # PX4 starts a log at arming; its first samples can trail a mode change


@dataclass
class RecordingTrack:
    """The parts of an AEGIS flight.jsonl that the cross-check uses."""

    t: NDArray[np.float64]  # autopilot boot clock, s
    lat: NDArray[np.float64]
    lon: NDArray[np.float64]
    alt: NDArray[np.float64]
    armed: list[bool | None]
    mode: list[str | None]
    injected: NDArray[np.bool_]
    provenance: set[str]
    utc_start: float
    utc_end: float
    restarts: int
    messages: list[tuple[float, str, str]] = field(default_factory=list)  # (t, level, text)


@dataclass
class LogTrack:
    """The parts of a PX4 ULog that the cross-check uses."""

    path: str
    hardware: str
    software: str
    release: str
    pos_t: NDArray[np.float64]
    lat: NDArray[np.float64]
    lon: NDArray[np.float64]
    alt: NDArray[np.float64]
    status_t: NDArray[np.float64]
    nav_state: NDArray[np.int64]
    arming_state: NDArray[np.int64]
    messages: list[tuple[float, str, str]]  # (t, level, text), WARNING or worse
    start_s: float
    end_s: float

    @property
    def provenance(self) -> str:
        return "simulated" if self.hardware.upper().endswith("SITL") else "physical"


def _release(value: int) -> str:
    """PX4's ver_sw_release word (0xMMmmppTT) as text, e.g. v1.17.0."""
    major, minor, patch, kind = (
        (value >> 24) & 0xFF,
        (value >> 16) & 0xFF,
        (value >> 8) & 0xFF,
        value & 0xFF,
    )
    suffix = "" if kind == 0xFF else f" (pre-release type {kind})"
    return f"v{major}.{minor}.{patch}{suffix}"


def normalise_text(text: str) -> str:
    """A status text as both sides carry it: PX4's log adds a "[module] " prefix and a
    trailing tab that the MAVLink status text does not have."""
    text = text.strip()
    if text.startswith("[") and "] " in text:
        text = text.split("] ", 1)[1]
    return text.strip()


def load_recording(path: Path) -> RecordingTrack:
    """Read the states of one vehicle's flight.jsonl. If the autopilot restarted during
    the recording (its boot clock went backwards), the longest stretch is kept."""
    segments: list[list[dict[str, Any]]] = [[]]
    messages: list[tuple[float, str, str]] = []
    last_t: float | None = None
    utc: list[float] = []
    for line in path.read_text().splitlines():
        record = json.loads(line)
        if "utc" in record:
            utc.append(float(record["utc"]))
        data = record.get("data", {})
        if record.get("kind") == "autopilot_message" and data.get("vehicle_time_s") is not None:
            messages.append((float(data["vehicle_time_s"]), data["level"], data["text"]))
        if record.get("kind") != "state" or data.get("vehicle_time_s") is None:
            continue
        t = float(data["vehicle_time_s"])
        if last_t is not None and t < last_t - 1.0:
            segments.append([])
        segments[-1].append(data)
        last_t = t
    states = max(segments, key=len)
    if not states:
        raise ValueError(f"{path} has no states with an autopilot clock (vehicle_time_s)")

    def geo(s: dict[str, Any], key: str) -> float:
        g = s.get("geodetic")
        return float(g[key]) if g and g.get(key) is not None else math.nan

    return RecordingTrack(
        t=np.array([float(s["vehicle_time_s"]) for s in states]),
        lat=np.array([geo(s, "latitude_deg") for s in states]),
        lon=np.array([geo(s, "longitude_deg") for s in states]),
        alt=np.array([geo(s, "altitude_amsl_m") for s in states]),
        armed=[s.get("armed") for s in states],
        mode=[s.get("flight_mode") for s in states],
        injected=np.array([bool(s.get("injected_faults")) for s in states]),
        provenance={str(s.get("provenance")) for s in states},
        utc_start=min(utc) if utc else math.nan,
        utc_end=max(utc) if utc else math.nan,
        restarts=len(segments) - 1,
        messages=messages,
    )


def load_ulog(path: Path) -> LogTrack:
    from pyulog import ULog  # imported here: only this check needs it

    log = ULog(str(path), ["vehicle_global_position", "vehicle_status"])
    topics = {d.name: d.data for d in log.data_list if d.multi_id == 0}
    if "vehicle_global_position" not in topics or "vehicle_status" not in topics:
        raise ValueError(f"{path} has no vehicle_global_position or vehicle_status")
    pos, status = topics["vehicle_global_position"], topics["vehicle_status"]
    info = log.msg_info_dict
    messages = [
        (m.timestamp / 1e6, m.log_level_str(), normalise_text(m.message))
        for m in log.logged_messages
        if m.log_level <= ord("4")  # ULog levels are ASCII digits: '0' EMERGENCY .. '4' WARNING
    ]
    release = info.get("ver_sw_release")
    return LogTrack(
        path=str(path),
        hardware=str(info.get("ver_hw", "unknown")),
        software=str(info.get("ver_sw", "unknown")),
        release=_release(int(release)) if isinstance(release, int) else "unknown",
        pos_t=pos["timestamp"] / 1e6,
        lat=np.asarray(pos["lat"], dtype=np.float64),
        lon=np.asarray(pos["lon"], dtype=np.float64),
        alt=np.asarray(pos["alt"], dtype=np.float64),
        status_t=status["timestamp"] / 1e6,
        nav_state=np.asarray(status["nav_state"], dtype=np.int64),
        arming_state=np.asarray(status["arming_state"], dtype=np.int64),
        messages=messages,
        start_s=log.start_timestamp / 1e6,
        end_s=log.last_timestamp / 1e6,
    )


def _errors(
    rec: RecordingTrack, log: LogTrack, mask: NDArray[np.bool_], lag_s: float
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Horizontal and vertical differences, AEGIS minus log, at AEGIS sample times."""
    t = rec.t[mask] + lag_s
    lat = np.interp(t, log.pos_t, log.lat)
    lon = np.interp(t, log.pos_t, log.lon)
    alt = np.interp(t, log.pos_t, log.alt)
    north = np.radians(rec.lat[mask] - lat) * EARTH_RADIUS_M
    east = np.radians(rec.lon[mask] - lon) * EARTH_RADIUS_M * np.cos(np.radians(lat))
    return np.hypot(north, east), rec.alt[mask] - alt


def _stats(values: NDArray[np.float64]) -> dict[str, float | int]:
    a = np.abs(values)
    return {
        "samples": int(a.size),
        "median_m": round(float(np.median(a)), 3),
        "p95_m": round(float(np.percentile(a, 95)), 3),
        "max_m": round(float(a.max()), 3),
    }


def compare_positions(
    rec: RecordingTrack, log: LogTrack, lag_search_s: float = 1.0
) -> dict[str, Any]:
    inside = (rec.t >= log.pos_t[0]) & (rec.t <= log.pos_t[-1]) & np.isfinite(rec.lat)
    clean = inside & ~rec.injected
    if clean.sum() < 10:
        return {
            "status": "INCONCLUSIVE",
            "reason": "Fewer than 10 AEGIS positions fall inside the log's time span.",
            "samples_inside_log": int(inside.sum()),
        }
    lags = np.round(np.arange(-lag_search_s, lag_search_s + 1e-9, 0.02), 3)
    scores = []
    for lag in lags:
        h, v = _errors(rec, log, clean, float(lag))
        scores.append(float(np.median(np.hypot(h, v))))
    best = float(lags[int(np.argmin(scores))])
    horizontal, vertical = _errors(rec, log, clean, 0.0)
    report: dict[str, Any] = {
        "samples_inside_log": int(inside.sum()),
        "samples_compared": int(clean.sum()),
        "samples_during_injected_faults": int((inside & rec.injected).sum()),
        "horizontal": _stats(horizontal),
        "vertical": _stats(vertical),
        "best_fit_lag_s": best,
        "best_fit_lag_note": (
            "Shift of the AEGIS samples that best matches the log (positive: AEGIS's value "
            "at autopilot time t matches the log at t + lag). Near zero means the shared "
            "boot clock aligns the two."
        ),
    }
    if (inside & rec.injected).any():
        h, v = _errors(rec, log, inside & rec.injected, 0.0)
        report["during_injected_faults"] = {
            "horizontal": _stats(h),
            "vertical": _stats(v),
            "note": "AEGIS altered its own copy of the telemetry here on purpose; the "
            "autopilot's log shows what the vehicle really reported.",
        }
    agree = (
        report["horizontal"]["p95_m"] <= POSITION_AGREE_P95_M
        and report["vertical"]["p95_m"] <= POSITION_AGREE_P95_M
    )
    report["status"] = "AGREE" if agree else "DISAGREE"
    return report


def _changes(times: Iterable[float], values: Iterable[Any]) -> list[tuple[float, Any]]:
    """(time, new value) for every change of value, the first known value excluded."""
    out: list[tuple[float, Any]] = []
    previous: Any = None
    for t, value in zip(times, values, strict=True):
        if value is None:
            continue
        if previous is not None and value != previous:
            out.append((float(t), value))
        previous = value
    return out


def compare_events(rec: RecordingTrack, log: LogTrack) -> dict[str, Any]:
    """Arming and flight-mode changes in the log, matched to the ones AEGIS recorded."""
    start, end = float(rec.t[0]), float(rec.t[-1])
    log_events = [
        (t, "armed" if a == ARMED else "disarmed")
        for t, a in _changes(log.status_t, log.arming_state.tolist())
    ] + [
        (t, f"mode {NAV_STATES.get(n, (f'nav_state {n}', 'UNKNOWN'))[1]}")
        for t, n in _changes(log.status_t, log.nav_state.tolist())
    ]
    rec_events = [
        (t, "armed" if a else "disarmed") for t, a in _changes(rec.t.tolist(), rec.armed)
    ] + [(t, f"mode {m}") for t, m in _changes(rec.t.tolist(), rec.mode)]
    log_events.sort()
    rec_events.sort()
    # Only log events AEGIS could have seen: inside the recording, with a margin.
    in_view = [e for e in log_events if start + EVENT_EARLY_S <= e[0] <= end - EVENT_WINDOW_S]
    unused = list(rec_events)
    matched: list[dict[str, Any]] = []
    missed: list[dict[str, Any]] = []
    log_begins = float(log.status_t[0])
    for t, what in in_view:
        # Right after the log begins, the change may have happened before logging did, so
        # AEGIS may legitimately have seen it earlier.
        at_start = t - log_begins < LOG_START_S
        early = EVENT_WINDOW_S if at_start else EVENT_EARLY_S
        candidates = [e for e in unused if e[1] == what and t - early <= e[0] <= t + EVENT_WINDOW_S]
        if candidates:
            hit = candidates[0]
            unused.remove(hit)
            entry = {"event": what, "log_s": round(t, 3), "delay_s": round(hit[0] - t, 3)}
            if at_start:
                entry["at_log_start"] = True  # not used for the delay statistics
            matched.append(entry)
        else:
            missed.append({"event": what, "log_s": round(t, 3)})
    extra = [
        {"event": what, "aegis_s": round(t, 3)}
        for t, what in unused
        if log.status_t[0] + EVENT_WINDOW_S <= t <= log.status_t[-1]
    ]
    delays = [m["delay_s"] for m in matched if not m.get("at_log_start")]
    report: dict[str, Any] = {
        "log_events_in_view": len(in_view),
        "matched": matched,
        "missed_by_aegis": missed,
        "only_in_aegis": extra,
    }
    if delays:
        report["delay_s"] = {
            "median": round(float(np.median(delays)), 3),
            "max": round(float(np.max(delays)), 3),
        }
    if not in_view:
        report["status"] = "INCONCLUSIVE"
        report["reason"] = "No arming or mode change in the log falls inside the recording."
    else:
        report["status"] = "AGREE" if not missed and not extra else "DISAGREE"
    return report


def compare_messages(rec: RecordingTrack, log: LogTrack) -> dict[str, Any]:
    """Warnings the autopilot logged, and which of them AEGIS recorded.

    Informational, not pass/fail: PX4 logs some warnings to its console and log only,
    never sending them over MAVLink, so AEGIS cannot be expected to have all of them."""
    start, end = float(rec.t[0]), float(rec.t[-1])
    in_view: list[dict[str, Any]] = [
        {"t": round(t, 3), "level": level, "text": text}
        for t, level, text in log.messages
        if start <= t <= end
    ]
    if not rec.messages:
        return {
            "status": "NOT RECORDED",
            "log_warnings_in_view": in_view,
            "note": "This recording holds no autopilot messages (AEGIS recordings made "
            "before December 2026 kept them in memory only).",
        }
    recorded = {normalise_text(text) for _, _, text in rec.messages}
    found = [m for m in in_view if normalise_text(m["text"]) in recorded]
    return {
        "status": "COMPARED",
        "log_warnings_in_view": len(in_view),
        "also_recorded_by_aegis": found,
        "not_recorded_by_aegis": [m for m in in_view if m not in found],
        "note": "PX4 sends some warnings over MAVLink and keeps others in its own log "
        "only, so a warning missing from AEGIS's recording is not by itself a fault.",
    }


def cross_check(recording: Path, ulog: Path) -> dict[str, Any]:
    rec = load_recording(recording)
    log = load_ulog(ulog)
    overlap = max(0.0, min(rec.t[-1], log.end_s) - max(rec.t[0], log.start_s))
    rec_provenance = sorted(rec.provenance - {"unknown"})
    report: dict[str, Any] = {
        "recording": str(recording),
        "ulog": str(ulog),
        "autopilot_log": {
            "hardware": log.hardware,
            "software_release": log.release,
            "software_commit": log.software,
            "provenance": log.provenance,
            "boot_clock_span_s": [round(log.start_s, 3), round(log.end_s, 3)],
        },
        "aegis_recording": {
            "provenance": rec_provenance or ["unknown"],
            "boot_clock_span_s": [round(float(rec.t[0]), 3), round(float(rec.t[-1]), 3)],
            "autopilot_restarts_seen": rec.restarts,
        },
        "overlap_s": round(overlap, 3),
        "time_alignment": "autopilot boot clock (AEGIS vehicle_time_s = ULog timestamp)",
        "thresholds": {
            "position_agree_p95_m": POSITION_AGREE_P95_M,
            "event_window_s": EVENT_WINDOW_S,
        },
    }
    if rec_provenance and rec_provenance != [log.provenance]:
        report["provenance_mismatch"] = (
            f"The recording says {rec_provenance} but the autopilot log's hardware "
            f"({log.hardware}) says {log.provenance}. These may not be the same flight."
        )
    if overlap <= 0:
        report["status"] = "INCONCLUSIVE"
        report["reason"] = (
            "The log and the recording do not overlap on the autopilot's boot clock: "
            "different flights, or the autopilot restarted in between."
        )
        return report
    report["positions"] = compare_positions(rec, log)
    report["events"] = compare_events(rec, log)
    report["messages"] = compare_messages(rec, log)
    return report


def log_start_utc(path: Path) -> float | None:
    """UTC start of a PX4 log named <YYYY-MM-DD>/<HH_MM_SS>.ulg, as PX4 names them when
    it knows the time (SITL takes it from the computer's clock)."""
    try:
        moment = datetime.strptime(f"{path.parent.name} {path.stem}", "%Y-%m-%d %H_%M_%S")
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC).timestamp()


def find_logs(recording: Path, log_dir: Path) -> list[Path]:
    """Logs in log_dir whose wall-clock span overlaps the recording's, earliest first.

    A log's span runs from the start time in its name to the file's last modification
    (PX4 writes to it until the log closes)."""
    rec = load_recording(recording)
    found = []
    for path in sorted(log_dir.rglob("*.ulg")):
        start = log_start_utc(path)
        if start is None:
            continue
        end = path.stat().st_mtime
        if start <= rec.utc_end and end >= rec.utc_start:
            found.append(path)
    return found


def to_text(report: dict[str, Any]) -> str:
    lines = [
        f"Autopilot log: {report['ulog']}",
        f"  {report['autopilot_log']['hardware']} {report['autopilot_log']['software_release']}"
        f" -> {report['autopilot_log']['provenance']}",
        f"AEGIS recording: {report['recording']} "
        f"({', '.join(report['aegis_recording']['provenance'])})",
        f"Overlap on the autopilot clock: {report['overlap_s']} s",
    ]
    if "provenance_mismatch" in report:
        lines.append("WARNING: " + report["provenance_mismatch"])
    if report.get("status") == "INCONCLUSIVE":
        lines.append("INCONCLUSIVE: " + report["reason"])
        return "\n".join(lines)
    pos = report["positions"]
    if pos["status"] == "INCONCLUSIVE":
        lines.append(f"Positions: INCONCLUSIVE ({pos['reason']})")
    else:
        lines.append(
            f"Positions: {pos['status']} over {pos['samples_compared']} samples; horizontal "
            f"median {pos['horizontal']['median_m']} m, p95 {pos['horizontal']['p95_m']} m; "
            f"vertical p95 {pos['vertical']['p95_m']} m; best-fit lag {pos['best_fit_lag_s']} s"
        )
        if "during_injected_faults" in pos:
            f = pos["during_injected_faults"]
            lines.append(
                f"  during injected faults ({pos['samples_during_injected_faults']} samples): "
                f"horizontal p95 {f['horizontal']['p95_m']} m, max {f['horizontal']['max_m']} m"
            )
    ev = report["events"]
    lines.append(
        f"Arming and mode changes: {ev['status']}; {len(ev['matched'])} of "
        f"{ev['log_events_in_view']} matched"
        + (
            f", AEGIS saw them {ev['delay_s']['median']} s (median) / {ev['delay_s']['max']} s "
            "(max) after the autopilot logged them"
            if "delay_s" in ev
            else ""
        )
    )
    for m in ev["missed_by_aegis"]:
        lines.append(f"  missed by AEGIS: {m['event']} at {m['log_s']} s")
    for m in ev["only_in_aegis"]:
        lines.append(f"  only in AEGIS: {m['event']} at {m['aegis_s']} s")
    msg = report["messages"]
    if msg["status"] == "COMPARED":
        lines.append(
            f"Autopilot warnings in the log: {msg['log_warnings_in_view']}, of which AEGIS "
            f"recorded {len(msg['also_recorded_by_aegis'])}"
        )
        for m in msg["not_recorded_by_aegis"]:
            lines.append(f"  log only: [{m['level']}] {m['text']} at {m['t']} s")
    else:
        lines.append(
            f"Autopilot warnings: {msg['status']} ({len(msg['log_warnings_in_view'])} in the log)"
        )
    return "\n".join(lines)
