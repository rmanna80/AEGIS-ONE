"""The MAVSDK bridge is started listening on 127.0.0.1, and the posture reads what it
actually listens on from the socket table."""

from __future__ import annotations

import stat
import time
from pathlib import Path
from typing import Any

import pytest

from aegis.adapters import mavsdk_bridge
from aegis.security import _proc_address, listening_addresses, posture


def _fake_server(tmp_path: Path, help_text: str) -> Path:
    """A stand-in for mavsdk_server: prints help_text for --help, otherwise records argv."""
    script = tmp_path / "mavsdk_server"
    record = tmp_path / "argv.txt"
    script.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "--help" ]; then echo "{help_text}"; exit 0; fi\n'
        f'echo "$@" > "{record}"\n'
        "sleep 30\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_server_started_with_local_bind_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _fake_server(tmp_path, "Options: --grpc-bind-address : set the address")
    monkeypatch.setattr(mavsdk_bridge, "bundled_server", lambda: str(server))
    mavsdk_bridge.supports_bind_address.cache_clear()
    system = mavsdk_bridge.LocalMavsdkSystem(port=50999)
    process = system._start_mavsdk_server("udpin://127.0.0.1:14540", 50999, 245, 190)
    try:
        record = tmp_path / "argv.txt"
        deadline = time.monotonic() + 5
        while not record.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        args = record.read_text().split()
        assert args[args.index("--grpc-bind-address") + 1] == "127.0.0.1"
        assert args[args.index("-p") + 1] == "50999"
        assert args[-1] == "udpin://127.0.0.1:14540"
        assert system.grpc_bind == "127.0.0.1"
    finally:
        process.kill()
        process.wait()
        mavsdk_bridge.supports_bind_address.cache_clear()


def test_old_server_falls_back_to_the_wrappers_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _fake_server(tmp_path, "Options: -p : set the port")
    monkeypatch.setattr(mavsdk_bridge, "bundled_server", lambda: str(server))
    mavsdk_bridge.supports_bind_address.cache_clear()
    calls: list[tuple[Any, ...]] = []

    def wrapper_start(*args: Any) -> str:
        calls.append(args)
        return "started-by-wrapper"

    monkeypatch.setattr(mavsdk_bridge.mavsdk.System, "_start_mavsdk_server", wrapper_start)
    system = mavsdk_bridge.LocalMavsdkSystem(port=50999)
    result = mavsdk_bridge.LocalMavsdkSystem._start_mavsdk_server(
        system, "udpin://127.0.0.1:14540", 50999, 245, 190
    )
    assert result == "started-by-wrapper"
    assert calls == [("udpin://127.0.0.1:14540", 50999, 245, 190)]
    assert system.grpc_bind is None  # it listens on all interfaces; the posture says so
    mavsdk_bridge.supports_bind_address.cache_clear()


def test_socket_table_parsing(tmp_path: Path) -> None:
    assert _proc_address("0100007F") == "127.0.0.1"
    assert _proc_address("00000000") == "0.0.0.0"
    assert _proc_address("00000000000000000000000001000000") == "::1"
    assert _proc_address("0000000000000000FFFF00000100007F") == "127.0.0.1"  # v4-mapped
    header = "  sl  local_address rem_address   st tx_queue rx_queue\n"
    (tmp_path / "tcp").write_text(
        header
        + "   0: 0100007F:C383 00000000:0000 0A 00000000:00000000\n"  # 127.0.0.1:50051 LISTEN
        + "   1: 00000000:1F40 00000000:0000 0A 00000000:00000000\n"  # 0.0.0.0:8000 LISTEN
        + "   2: 0100007F:C383 0100007F:D000 01 00000000:00000000\n"  # established, ignored
    )
    (tmp_path / "tcp6").write_text(header)
    assert listening_addresses([50051], tmp_path) == ["127.0.0.1:50051"]
    assert listening_addresses([50052], tmp_path) == []
    assert listening_addresses([50051], tmp_path / "missing") is None


def test_posture_reports_what_the_bridge_listens_on() -> None:
    base: dict[str, Any] = {
        "operator_token": "x" * 40,
        "token_generated": False,
        "px4_url": "udpin://127.0.0.1:14540",
        "cors_origins": [],
        "fault_injection": False,
        "mode": "simulation",
        "grpc_ports": [50051],
    }

    def grpc(listening: list[str] | None) -> dict[str, str]:
        checks = posture(**base, grpc_listening=listening)
        return next(c for c in checks if c["id"] == "mavsdk_grpc")

    assert grpc(["127.0.0.1:50051"])["level"] == "ok"
    exposed = grpc(["0.0.0.0:50051"])
    assert exposed["level"] == "warning" and "0.0.0.0:50051" in exposed["text"]
    assert grpc(["127.0.0.1:50051", "::1:50051"])["level"] == "ok"
    assert grpc([])["level"] == "info"
    assert grpc(None)["level"] == "warning"
