"""Start MAVSDK's bundled gRPC server so that it listens on this machine only.

`mavsdk_server` is the bridge between AEGIS (a gRPC client) and the autopilot (MAVLink).
Its gRPC control port has no authentication: anything that can reach it can command the
autopilot without the operator token. By default the server listens on every IPv4
interface (0.0.0.0).

Newer server builds accept `--grpc-bind-address` (the server bundled with mavsdk-grpc
4.6.0 lists it in its --help), but the Python wrapper (`mavsdk_grpc.System`) does not pass
it. `LocalMavsdkSystem` passes it when the bundled server lists the option, and otherwise
starts the server exactly as the wrapper would. Either way, what the server actually
listens on is checked separately from the system's socket table (aegis.security), not
assumed from the arguments.
"""

from __future__ import annotations

import atexit
import functools
import logging
import os
import subprocess
import sys
from importlib.resources import files
from typing import Any

import mavsdk_grpc as mavsdk
from mavsdk_grpc import system as _wrapper

log = logging.getLogger(__name__)

GRPC_BIND_FLAG = "--grpc-bind-address"
LOCAL_ONLY = "127.0.0.1"


def bundled_server() -> str | None:
    """Path of the mavsdk_server binary shipped inside the mavsdk-grpc wheel, if any."""
    name = "mavsdk_server.exe" if sys.platform.startswith("win") else "mavsdk_server"
    try:
        path = str(files("mavsdk_grpc.bin").joinpath(name))
    except (ModuleNotFoundError, TypeError):
        return None
    return path if os.path.isfile(path) else None


@functools.cache
def supports_bind_address(binary: str) -> bool:
    """True if this server binary lists --grpc-bind-address in its help text."""
    try:
        result = subprocess.run(
            [binary, "--help"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return GRPC_BIND_FLAG in (result.stdout + result.stderr)


class LocalMavsdkSystem(mavsdk.System):  # type: ignore[misc]
    """mavsdk_grpc.System whose bundled server listens for gRPC on `bind_address` only.

    `grpc_bind` records what the running server was told: the address, or None when the
    server had to be started without the option (it then listens on all interfaces).
    """

    def __init__(self, *args: Any, bind_address: str = LOCAL_ONLY, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.bind_address = bind_address
        self.grpc_bind: str | None = None

    # The wrapper calls self._start_mavsdk_server(...), so this override is used for the
    # first start and for every restart after a crash.
    def _start_mavsdk_server(
        self, system_address: str | None, port: int, sysid: int, compid: int
    ) -> subprocess.Popen[bytes]:
        binary = bundled_server()
        if binary is None or not supports_bind_address(binary):
            self.grpc_bind = None
            log.warning(
                "This mavsdk_server has no %s option; its gRPC port %d listens on all "
                "network interfaces (see the security posture).",
                GRPC_BIND_FLAG,
                port,
            )
            process: subprocess.Popen[bytes] = mavsdk.System._start_mavsdk_server(
                system_address, port, sysid, compid
            )
            return process
        args = [binary, "-p", str(port), "--sysid", str(sysid), "--compid", str(compid)]
        args += [GRPC_BIND_FLAG, self.bind_address]
        if system_address:
            args.append(system_address)
        process = subprocess.Popen(
            args, shell=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        _wrapper._LoggingThread(process.stdout, logging.getLogger("mavsdk_server")).start()

        def cleanup() -> None:
            if process.poll() is None:
                process.kill()
                process.wait()

        atexit.register(cleanup)
        self.grpc_bind = self.bind_address
        log.info("mavsdk_server started with gRPC on %s:%d", self.bind_address, port)
        return process
