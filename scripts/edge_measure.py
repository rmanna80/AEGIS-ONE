#!/usr/bin/env python3
"""Measure how this computer is coping while AEGIS runs on it (Raspberry Pi or any Linux).

    .venv/bin/python scripts/edge_measure.py --seconds 120 --peer 192.168.1.7

Run it on the computer that runs the backend, while a flight (or a replay) is in
progress. It samples once a second and reports, for the whole period:

  * processor use, memory available, processor temperature, throttling flags;
  * how late the backend's 10 Hz loop ran;
  * how often fresh autopilot data arrived, and the longest silence;
  * the time an API request takes on this machine;
  * camera frame rate and detection time, when perception is on;
  * network round-trip time to --peer (the simulator PC), when given.

It only reads. Nothing is sent to the vehicle. A measurement that is not available
is reported as not available, with the reason; it is never filled in.

What it cannot measure: the one-way delay from the autopilot to this computer. That
needs both clocks synchronised to better than the delay itself. The round trip to the
peer and the arrival rate of autopilot data are reported instead.

Results are saved under data/generated/edge_measurements/.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]


def get(base: str, path: str) -> tuple[Any, float]:
    started = time.perf_counter()
    with urllib.request.urlopen(base + path, timeout=5) as response:
        body = json.loads(response.read())
    return body, (time.perf_counter() - started) * 1000.0


def cpu_times() -> tuple[int, int] | None:
    try:
        fields = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    except (OSError, ValueError, IndexError):
        return None
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
    return sum(fields), idle


def process_ticks() -> dict[int, tuple[str, int]]:
    """CPU time used so far by every process: pid -> (what it is, clock ticks)."""
    out: dict[int, tuple[str, int]] = {}
    for folder in Path("/proc").iterdir():
        if not folder.name.isdigit():
            continue
        try:
            stat = (folder / "stat").read_text()
            cmdline = (
                (folder / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            )
        except OSError:
            continue
        name = stat[stat.index("(") + 1 : stat.rindex(")")]
        fields = stat[stat.rindex(")") + 2 :].split()  # from field 3 (state) on
        out[int(folder.name)] = (describe(name, cmdline), int(fields[11]) + int(fields[12]))
    return out


def describe(name: str, cmdline: str) -> str:
    """A readable label for a process, grouping the ones that belong together."""
    for needle, label in (
        ("uvicorn", "AEGIS backend"),
        ("aegis.api", "AEGIS backend"),
        ("mavsdk_server", "MAVSDK server"),
        ("edge_measure", "this measurement script"),
        ("demo", "demo script"),
        ("chromium", "web browser (dashboard?)"),
        ("firefox", "web browser (dashboard?)"),
        ("px4", "PX4 simulator"),
    ):
        if needle in cmdline or needle in name:
            return label
    return name


def memory_available_mb() -> float | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024.0
    except (OSError, ValueError):
        pass
    return None


def ping_ms(peer: str) -> float | None:
    try:
        out = subprocess.run(
            ["ping", "-c", "1", "-W", "1", peer], capture_output=True, text=True, timeout=3
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"time[=<]([0-9.]+) ms", out)
    return float(match.group(1)) if match else None


class Pinger(threading.Thread):
    """Pings the peer once a second on its own thread. A peer that does not answer makes
    each ping wait up to a second; done inline, that stalled the 10 Hz sampling (found
    on the first Pi run, which sampled once a second)."""

    def __init__(self, peer: str) -> None:
        super().__init__(daemon=True, name="ping")
        self.peer = peer
        self.results: list[float] = []
        self.attempts = 0
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            self.attempts += 1
            rtt = ping_ms(self.peer)
            if rtt is not None:
                self.results.append(rtt)
            self._stop_event.wait(1.0)

    def stop(self) -> None:
        self._stop_event.set()


def summary(values: list[float], unit: str, digits: int = 1) -> dict[str, Any]:
    if not values:
        return {"available": False}
    ordered = sorted(values)
    return {
        "available": True,
        "unit": unit,
        "samples": len(values),
        "median": round(statistics.median(values), digits),
        "p95": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], digits),
        "min": round(ordered[0], digits),
        "max": round(ordered[-1], digits),
    }


def unavailable(reason: str) -> dict[str, Any]:
    return {"available": False, "reason": reason}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--seconds", type=float, default=120.0)
    parser.add_argument("--peer", help="address of the simulator PC, for round-trip time")
    parser.add_argument("--label", default="", help="a note stored with the result")
    args = parser.parse_args()

    try:
        system, _ = get(args.api, "/api/system")
    except (urllib.error.URLError, OSError) as exc:
        print(f"Cannot reach the backend at {args.api}: {exc}")
        print("Start it first (bash scripts/run_backend.sh), then run this again.")
        return 2

    series: dict[str, list[float]] = {
        k: []
        for k in (
            "cpu_percent",
            "memory_available_mb",
            "temperature_c",
            "backend_lag_ms",
            "api_round_trip_ms",
            "state_age_ms",
            "fresh_state_interval_ms",
            "ping_ms",
            "camera_delivered_fps",
            "processed_fps",
            "inference_ms_p50",
            "inference_ms_p95",
        )
    }
    throttled: set[str] = set()
    connected_samples = samples = 0
    provenances: set[str] = set()
    previous_cpu = cpu_times()
    first_cpu = previous_cpu
    first_ticks = process_ticks()
    last_vehicle_time: float | None = None
    last_fresh_at: float | None = None
    perception_on: bool | None = None
    camera_counts: tuple[int, int] | None = None
    device_seen = False
    errors = 0

    print(
        f"Measuring for {args.seconds:.0f} s against {args.api} "
        f"(mode {system.get('mode')}, data {system.get('provenance')}) ..."
    )
    pinger = Pinger(args.peer) if args.peer else None
    if pinger is not None:
        pinger.start()
    started = time.monotonic()
    next_slow = started + 1.0
    while time.monotonic() - started < args.seconds:
        tick = time.monotonic()
        try:
            snapshot, round_trip = get(args.api, "/api/state")
        except (urllib.error.URLError, OSError, ValueError):
            errors += 1
            time.sleep(0.2)
            continue
        samples += 1
        series["api_round_trip_ms"].append(round_trip)
        state = snapshot.get("state")
        if state:
            provenances.add(str(state.get("provenance")))
            if state.get("connected"):
                connected_samples += 1
                received = state.get("received_at_unix_s")
                if received:
                    series["state_age_ms"].append(max(0.0, (time.time() - received) * 1000.0))
                vehicle_time = state.get("vehicle_time_s")
                if vehicle_time is not None and vehicle_time != last_vehicle_time:
                    if last_fresh_at is not None:
                        series["fresh_state_interval_ms"].append((tick - last_fresh_at) * 1000.0)
                    last_vehicle_time, last_fresh_at = vehicle_time, tick

        if tick >= next_slow:  # once a second
            next_slow = tick + 1.0
            now_cpu = cpu_times()
            if previous_cpu and now_cpu and now_cpu[0] > previous_cpu[0]:
                total, idle = now_cpu[0] - previous_cpu[0], now_cpu[1] - previous_cpu[1]
                series["cpu_percent"].append(100.0 * (1.0 - idle / total))
            previous_cpu = now_cpu
            memory = memory_available_mb()
            if memory is not None:
                series["memory_available_mb"].append(memory)
            try:
                health, _ = get(args.api, "/api/health")
                lag = health.get("backend_lag_s")
                if lag is not None:
                    series["backend_lag_ms"].append(lag * 1000.0)
                device, _ = get(args.api, "/api/device")
                device_seen = True
                if device.get("temperature_c") is not None:
                    series["temperature_c"].append(device["temperature_c"])
                throttled.update(device.get("throttled") or [])
                perception, _ = get(args.api, "/api/perception")
                perception_on = bool(perception.get("enabled"))
                if perception_on:
                    for key, name in (
                        ("fps", "processed_fps"),
                        ("inference_latency_ms_p50", "inference_ms_p50"),
                        ("inference_latency_ms_p95", "inference_ms_p95"),
                    ):
                        if perception.get(key) is not None:
                            series[name].append(float(perception[key]))
                    camera = perception.get("camera") or {}
                    if camera.get("delivered_fps") is not None:
                        series["camera_delivered_fps"].append(float(camera["delivered_fps"]))
                    if camera.get("frames_delivered"):
                        dropped = camera["frames_dropped_before_processing"]
                        delivered = camera["frames_delivered"]
                        camera_counts = (dropped, delivered)
            except (urllib.error.URLError, OSError, ValueError):
                errors += 1
        time.sleep(max(0.0, 0.1 - (time.monotonic() - tick)))

    duration = time.monotonic() - started
    last_ticks, last_cpu = process_ticks(), cpu_times()
    hz = os.sysconf("SC_CLK_TCK")
    cores = os.cpu_count() or 1
    by_label: dict[str, float] = {}
    for pid, (label, ticks) in last_ticks.items():
        before = first_ticks.get(pid)
        used = ticks - before[1] if before is not None and before[0] == label else ticks
        by_label[label] = by_label.get(label, 0.0) + used
    every = {label: 100.0 * used / hz / duration / cores for label, used in by_label.items()}
    shares = {label: share for label, share in every.items() if share >= 0.1}
    total_share = None
    if first_cpu and last_cpu and last_cpu[0] > first_cpu[0]:
        total, idle = last_cpu[0] - first_cpu[0], last_cpu[1] - first_cpu[1]
        total_share = 100.0 * (1.0 - idle / total)
    top = sorted(shares.items(), key=lambda item: -item[1])[:8]
    accounted = sum(shares.values())
    if pinger is not None:
        pinger.stop()
        series["ping_ms"] = list(pinger.results)
    sampling_hz = samples / duration if duration else 0.0
    fresh = series["fresh_state_interval_ms"]
    fresh_reliable = sampling_hz >= 8.0
    results: dict[str, Any] = {
        "cpu_percent_all_cores": summary(series["cpu_percent"], "%")
        if series["cpu_percent"]
        else unavailable("/proc/stat could not be read"),
        "memory_available_mb": summary(series["memory_available_mb"], "MB", 0)
        if series["memory_available_mb"]
        else unavailable("/proc/meminfo could not be read"),
        "temperature_c": summary(series["temperature_c"], "degC")
        if series["temperature_c"]
        else unavailable(
            "this computer reports no processor temperature"
            if device_seen
            else "/api/device did not answer"
        ),
        "throttling_flags_seen": sorted(throttled),
        "backend_loop_lag_ms": summary(series["backend_lag_ms"], "ms")
        if series["backend_lag_ms"]
        else unavailable("/api/health reported no loop lag"),
        "api_round_trip_ms": summary(series["api_round_trip_ms"], "ms", 2),
        "vehicle_state_age_ms": summary(series["state_age_ms"], "ms")
        if series["state_age_ms"]
        else unavailable("no vehicle was connected"),
        "fresh_autopilot_data": {
            **(
                summary(fresh, "ms between updates")
                if fresh
                else unavailable("no vehicle was connected, or its clock never advanced")
            ),
            "updates_per_second": round(len(fresh) / duration, 2) if fresh else None,
            "longest_silence_ms": round(max(fresh), 0) if fresh else None,
            "reliable": fresh_reliable,
            "note": f"Sampled {sampling_hz:.1f} times per second, so faster updates cannot "
            "be seen."
            + ("" if fresh_reliable else " TOO SLOW to judge the update rate: ignore it."),
        },
        "network_round_trip_to_peer_ms": summary(series["ping_ms"], "ms", 2)
        if series["ping_ms"]
        else unavailable(
            "no --peer given"
            if not args.peer
            else "the ping command is not installed"
            if shutil.which("ping") is None
            else f"{args.peer} did not answer a ping (Windows blocks ping by default)"
        ),
        "camera_delivered_fps": summary(series["camera_delivered_fps"], "frames/s")
        if series["camera_delivered_fps"]
        else unavailable(
            "no camera configured (AEGIS_CAMERA)"
            if perception_on is False
            else "this camera does not report it (only USB cameras do)"
        ),
        "detector_processed_fps": summary(series["processed_fps"], "frames/s")
        if series["processed_fps"]
        else unavailable(
            "no camera configured (AEGIS_CAMERA)"
            if perception_on is False
            else "no frames were processed"
        ),
        "camera_frames_not_processed": {
            "available": camera_counts is not None,
            "frames": camera_counts[0] if camera_counts else None,
            "of": camera_counts[1] if camera_counts else None,
            "note": "Frames the camera delivered that the detector had no time for "
            "(counted since the backend started).",
        },
        "inference_latency_ms_p50": summary(series["inference_ms_p50"], "ms")
        if series["inference_ms_p50"]
        else unavailable("perception is off or idle"),
        "inference_latency_ms_p95": summary(series["inference_ms_p95"], "ms")
        if series["inference_ms_p95"]
        else unavailable("perception is off or idle"),
        "cpu_by_process": {
            "available": bool(top),
            "unit": "% of all cores, averaged over the run",
            "top": [{"process": label, "percent": round(share, 1)} for label, share in top],
            "all_processes_percent": round(accounted, 1),
            "whole_computer_percent": None if total_share is None else round(total_share, 1),
            "note": "Processes that ended before the run did are not counted; the difference "
            "to the whole computer is the kernel, interrupts and those processes.",
        },
        "one_way_vehicle_to_computer_delay": unavailable(
            "needs clocks synchronised better than the delay; not attempted"
        ),
    }
    document = {
        "schema": "aegis.edge-measurement/1",
        "label": args.label,
        "measured_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "duration_s": round(duration, 1),
        "host": {
            "machine": platform.machine(),
            "platform": platform.platform(),
            "python": platform.python_version(),
        },
        "backend": {
            k: system.get(k)
            for k in ("version", "mode", "provenance", "source", "operation_class", "scenario_id")
        },
        "data_provenance_seen": sorted(provenances),
        "vehicle_connected_fraction": round(connected_samples / samples, 3) if samples else None,
        "samples": samples,
        "samples_per_second": round(sampling_hz, 2),
        "pings_attempted": pinger.attempts if pinger is not None else 0,
        "request_errors": errors,
        "results": results,
    }
    folder = REPO_ROOT / "data/generated/edge_measurements"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"edge_{time.strftime('%Y%m%dT%H%M%S')}.json"
    path.write_text(json.dumps(document, indent=2))

    print(
        f"\n{duration:.0f} s, {samples} samples, vehicle connected "
        f"{100 * (connected_samples / samples if samples else 0):.0f}% of the time, "
        f"data: {', '.join(sorted(provenances)) or 'none'}"
    )
    print(f"  sampled {sampling_hz:.1f} times per second")
    for name, value in results.items():
        if isinstance(value, list):
            print(f"  {name:36s} {', '.join(value) or 'none'}")
        elif name == "cpu_by_process":
            print(f"  {name:36s} (% of all cores, whole run)")
            for row in value["top"]:
                print(f"      {row['percent']:5.1f}  {row['process']}")
        elif name == "camera_frames_not_processed":
            if value["available"]:
                share = 100 * value["frames"] / max(1, value["of"])
                print(f"  {name:36s} {value['frames']} of {value['of']} ({share:.0f}%)")
        elif value.get("available"):
            extra = ""
            if "updates_per_second" in value:
                extra = f"  ({value['updates_per_second']} per second)"
                if not value["reliable"]:
                    extra += "  UNRELIABLE: sampling too slow"
            print(
                f"  {name:36s} median {value['median']}  p95 {value['p95']}  "
                f"max {value['max']} {value['unit']}{extra}"
            )
        else:
            print(f"  {name:36s} not available: {value.get('reason')}")
    print(f"\nsaved: {path.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
