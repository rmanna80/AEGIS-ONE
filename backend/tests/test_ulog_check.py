"""Cross-checking AEGIS recordings against PX4's own flight log."""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pytest

from aegis.replay.ulog_check import (
    LogTrack,
    RecordingTrack,
    _release,
    compare_events,
    compare_messages,
    compare_positions,
    cross_check,
    find_logs,
    load_recording,
    log_start_utc,
    normalise_text,
)

pytest.importorskip("pyulog")

SAMPLE = Path(__file__).resolve().parents[2] / "data/sample/ulog_crosscheck"


def _log(**overrides: object) -> LogTrack:
    t = np.arange(0.0, 100.0, 0.1)
    base: dict[str, object] = {
        "path": "x.ulg",
        "hardware": "PX4_SITL",
        "software": "abc",
        "release": "v1.17.0",
        "pos_t": t,
        "lat": 47.0 + t * 1e-5,  # moving north at about 1.1 m/s
        "lon": np.full_like(t, 8.0),
        "alt": np.full_like(t, 500.0),
        "status_t": np.array([0.0, 10.0, 60.0, 90.0]),
        "nav_state": np.array([4, 3, 5, 4]),  # HOLD, MISSION, RETURN, HOLD
        "arming_state": np.array([1, 2, 2, 1]),
        "messages": [(30.0, "WARNING", "Low battery"), (40.0, "WARNING", "Console only")],
        "start_s": 0.0,
        "end_s": 100.0,
    }
    base.update(overrides)
    return LogTrack(**base)  # type: ignore[arg-type]


def _recording(lag: float = 0.0, delay: float = 0.4, **overrides: object) -> RecordingTrack:
    """What AEGIS would have recorded of _log(): positions `lag` s late, mode and arming
    changes `delay` s late."""
    t = np.arange(1.0, 99.0, 0.1)
    modes = [
        "HOLD"
        if x < 10 + delay
        else "MISSION"
        if x < 60 + delay
        else "RETURN_TO_LAUNCH"
        if x < 90 + delay
        else "HOLD"
        for x in t
    ]
    base: dict[str, object] = {
        "t": t,
        "lat": 47.0 + (t - lag) * 1e-5,
        "lon": np.full_like(t, 8.0),
        "alt": np.full_like(t, 500.0),
        "armed": [10 + delay <= x < 90 + delay for x in t],
        "mode": modes,
        "injected": np.zeros(t.size, dtype=bool),
        "provenance": {"simulated"},
        "utc_start": 0.0,
        "utc_end": 100.0,
        "restarts": 0,
        "messages": [(30.1, "WARNING", "Low battery")],
    }
    base.update(overrides)
    return RecordingTrack(**base)  # type: ignore[arg-type]


def test_matching_views_agree_and_report_the_delay() -> None:
    log, rec = _log(), _recording()
    positions = compare_positions(rec, log)
    assert positions["status"] == "AGREE"
    assert positions["horizontal"]["p95_m"] < 0.01 and positions["best_fit_lag_s"] == 0.0
    events = compare_events(rec, log)
    assert events["status"] == "AGREE"
    assert [m["event"] for m in events["matched"]] == [
        "armed",
        "mode MISSION",
        "mode RETURN_TO_LAUNCH",
        "disarmed",
        "mode HOLD",
    ]
    assert events["delay_s"]["median"] == pytest.approx(0.4, abs=0.11)


def test_a_clock_offset_shows_up_as_lag_and_disagreement() -> None:
    log, rec = _log(), _recording(lag=1.5)  # AEGIS positions 1.5 s (about 1.7 m) behind
    positions = compare_positions(rec, log, lag_search_s=2.0)
    assert positions["status"] == "DISAGREE"
    assert positions["best_fit_lag_s"] == pytest.approx(-1.5, abs=0.03)


def test_injected_faults_are_compared_separately() -> None:
    log = _log()
    injected = np.zeros(980, dtype=bool)
    injected[300:350] = True
    rec = _recording(injected=injected)
    rec.lat = rec.lat.copy()
    rec.lat[300:350] += 0.001  # AEGIS's copy altered by about 111 m on purpose
    positions = compare_positions(rec, log)
    assert positions["status"] == "AGREE"  # outside the injected faults
    assert positions["during_injected_faults"]["horizontal"]["max_m"] > 100


def test_missed_and_extra_events_are_listed() -> None:
    log = _log()
    rec = _recording()
    rec.mode = ["HOLD" if x < 10.4 else "MISSION" for x in rec.t]  # never saw the Return
    events = compare_events(rec, log)
    assert events["status"] == "DISAGREE"
    assert [m["event"] for m in events["missed_by_aegis"]] == [
        "mode RETURN_TO_LAUNCH",
        "mode HOLD",
    ]
    rec = _recording()
    rec.armed = [x >= 10.4 for x in rec.t]
    rec.armed[500] = False  # a disarm the autopilot never logged
    events = compare_events(rec, log)
    assert [m["event"] for m in events["only_in_aegis"]] == ["disarmed", "armed"]


def test_messages_are_informational() -> None:
    report = compare_messages(_recording(), _log())
    assert report["status"] == "COMPARED"
    assert [m["text"] for m in report["also_recorded_by_aegis"]] == ["Low battery"]
    assert [m["text"] for m in report["not_recorded_by_aegis"]] == ["Console only"]
    assert compare_messages(_recording(messages=[]), _log())["status"] == "NOT RECORDED"


def test_recording_loader_keeps_the_longest_boot(tmp_path: Path) -> None:
    def state(t: float, mode: str) -> str:
        data = {
            "vehicle_time_s": t,
            "geodetic": {"latitude_deg": 47.0, "longitude_deg": 8.0, "altitude_amsl_m": 500},
            "armed": False,
            "flight_mode": mode,
            "injected_faults": [],
            "provenance": "simulated",
        }
        return json.dumps({"kind": "state", "t": t, "utc": 1000 + t, "data": data})

    lines = [state(100 + i, "HOLD") for i in range(3)]  # before an autopilot restart
    lines += [state(5 + i, "HOLD") for i in range(6)]
    message = {"vehicle_time_s": 7.0, "level": "WARNING", "text": "hi"}
    lines.append(json.dumps({"kind": "autopilot_message", "t": 9, "utc": 1009, "data": message}))
    path = tmp_path / "flight.jsonl"
    path.write_text("\n".join(lines) + "\n")
    rec = load_recording(path)
    assert rec.restarts == 1 and rec.t.tolist() == [5, 6, 7, 8, 9, 10]
    assert rec.messages == [(7.0, "WARNING", "hi")]


def test_helpers(tmp_path: Path) -> None:
    assert normalise_text("[failsafe] Failsafe activated\t") == "Failsafe activated"
    assert normalise_text("Low battery") == "Low battery"
    assert _release(0x011100FF) == "v1.17.0"
    assert _release(0x01120001).startswith("v1.18.0 (pre-release")
    folder = tmp_path / "2026-12-21"
    folder.mkdir()
    log = folder / "04_27_55.ulg"
    log.write_bytes(b"")
    assert log_start_utc(log) == pytest.approx(1797827275.0)
    assert log_start_utc(tmp_path / "x.ulg") is None
    state = {"vehicle_time_s": 1.0, "geodetic": None, "provenance": "simulated"}
    rec_path = tmp_path / "flight.jsonl"
    rec_path.write_text(
        json.dumps({"kind": "state", "t": 0, "utc": 1797827280.0, "data": state})
        + "\n"
        + json.dumps({"kind": "state", "t": 9, "utc": 1797827290.0, "data": state})
        + "\n"
    )
    os.utime(log, (1797827300.0, 1797827300.0))  # the log was written until then
    assert find_logs(rec_path, tmp_path) == [log]
    os.utime(log, (1797827270.0, 1797827270.0))  # closed before the recording began
    assert find_logs(rec_path, tmp_path) == []


def test_real_px4_log_from_demo1() -> None:
    """A simulated Demo 1 flight: PX4 v1.17.0 SITL's own log against AEGIS's recording
    (both trimmed to about 5 samples per second; see data/sample/ulog_crosscheck)."""
    report = cross_check(SAMPLE / "demo1_aegis.jsonl", SAMPLE / "demo1_px4.ulg")
    assert report["autopilot_log"]["provenance"] == "simulated"
    assert report["autopilot_log"]["software_release"] == "v1.17.0"
    assert "provenance_mismatch" not in report
    assert report["positions"]["status"] == "AGREE"
    assert report["positions"]["best_fit_lag_s"] == 0.0
    assert report["events"]["status"] == "AGREE"
    assert len(report["events"]["matched"]) == 5
    assert report["events"]["delay_s"]["max"] < 1.5
