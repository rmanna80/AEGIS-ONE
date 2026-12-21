"""AEGIS never overrides the autopilot's own failsafes, and injects autopilot failures
only into an attested simulator."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from mavsdk_grpc.failure import FailureError, FailureResult, FailureType, FailureUnit

from aegis.adapters import px4_sitl
from aegis.adapters.px4_sitl import PX4SITLAdapter
from aegis.missions import MissionPhase, MissionStatus


class FakeAction:
    def __init__(self) -> None:
        self.holds = 0

    async def hold(self) -> None:
        self.holds += 1


class FakeFailure:
    def __init__(self, refuse: str | None = None) -> None:
        self.calls: list[tuple[Any, Any, int]] = []
        self.refuse = refuse

    async def inject(self, unit: Any, kind: Any, instance: int) -> None:
        if self.refuse is not None:
            result = FailureResult(FailureResult.Result[self.refuse], "refused")
            raise FailureError(result, "inject()")
        self.calls.append((unit, kind, instance))


def flying_adapter(mode: str, attested: bool = True) -> tuple[PX4SITLAdapter, FakeAction]:
    adapter = PX4SITLAdapter()
    action = FakeAction()
    adapter._system = SimpleNamespace(action=action, failure=FakeFailure())
    adapter._t["flight_mode"] = SimpleNamespace(name=mode)
    adapter._last_rx = time.monotonic()
    adapter._attested_airframe = "sih_quadx" if attested else None

    async def heartbeat(timeout_s: float = 0.0) -> None:
        return None

    adapter._await_heartbeat = heartbeat  # type: ignore[method-assign]
    adapter._mission = SimpleNamespace(constraints=SimpleNamespace(leg_timeout_s=120.0))  # type: ignore[assignment]
    adapter._status = MissionStatus(
        phase=MissionPhase.ACTIVE, current_waypoint=1, total_waypoints=5
    )
    adapter._last_progress_at = time.monotonic()
    return adapter, action


async def run_supervisor(
    adapter: PX4SITLAdapter, checks: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the mission supervisor for `checks` one-second checks, without waiting."""
    count = 0

    async def fake_sleep(_: float) -> None:
        nonlocal count
        count += 1
        if count > checks:
            raise asyncio.CancelledError

    monkeypatch.setattr(px4_sitl.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await adapter._supervise_mission()


async def test_automatic_hold_is_refused_while_the_autopilot_runs_its_failsafe() -> None:
    adapter, action = flying_adapter("LAND")
    with pytest.raises(RuntimeError, match="Automatic Hold not sent"):
        await adapter.hold(reason="Too close to sim-2")
    assert action.holds == 0 and adapter.commands_sent == 0
    await adapter.hold()  # the operator's own Hold is always sent
    assert action.holds == 1 and adapter.commands_sent == 1


async def test_automatic_hold_is_sent_while_flying_the_mission() -> None:
    adapter, action = flying_adapter("MISSION")
    await adapter.hold(reason="Route blocked")
    assert action.holds == 1 and adapter._status.phase is MissionPhase.BLOCKED


async def test_supervisor_steps_back_when_the_autopilot_leaves_the_mission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, action = flying_adapter("MISSION")
    await run_supervisor(adapter, 1, monkeypatch)
    adapter._t["flight_mode"] = SimpleNamespace(name="LAND")  # PX4's battery failsafe
    adapter._last_progress_at = -1e9  # and the leg timeout has long passed
    await run_supervisor(adapter, 2, monkeypatch)
    assert adapter._status.phase is MissionPhase.INTERRUPTED
    assert "LAND" in adapter._status.message
    assert action.holds == 0 and adapter.commands_sent == 0  # nothing sent to the vehicle


async def test_return_at_the_end_of_the_mission_is_not_an_interruption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, _ = flying_adapter("MISSION")
    await run_supervisor(adapter, 1, monkeypatch)
    adapter._status = adapter._status.model_copy(update={"current_waypoint": 4})  # last leg
    adapter._t["flight_mode"] = SimpleNamespace(name="RETURN_TO_LAUNCH")
    await run_supervisor(adapter, 3, monkeypatch)
    assert adapter._status.phase is MissionPhase.ACTIVE


async def test_stalled_mission_still_holds_in_mission_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, action = flying_adapter("MISSION")
    adapter._last_progress_at = -1e9
    await run_supervisor(adapter, 1, monkeypatch)
    assert adapter._status.phase is MissionPhase.STALLED
    assert action.holds == 1 and adapter.commands_sent == 1


async def test_autopilot_failure_injection() -> None:
    adapter, _ = flying_adapter("MISSION")
    await adapter.inject_autopilot_failure_for_test("SYSTEM_BATTERY", "OFF")
    assert adapter._system.failure.calls == [(FailureUnit.SYSTEM_BATTERY, FailureType.OFF, 0)]
    assert adapter.commands_sent == 0  # test equipment, not vehicle control

    adapter._system.failure = FakeFailure(refuse="DISABLED")
    with pytest.raises(RuntimeError, match="SYS_FAILURE_EN"):
        await adapter.inject_autopilot_failure_for_test("SYSTEM_BATTERY", "OFF")

    unattested, _ = flying_adapter("MISSION", attested=False)
    with pytest.raises(RuntimeError):
        await unattested.inject_autopilot_failure_for_test("SYSTEM_BATTERY", "OFF")
    assert unattested._system.failure.calls == []


async def test_supervision_resumes_when_the_autopilot_resumes_the_mission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PX4 v1.18 resumed the mission by itself after a GNSS-loss failsafe ended."""
    adapter, action = flying_adapter("MISSION")
    adapter._t["armed"] = True
    await run_supervisor(adapter, 1, monkeypatch)
    adapter._t["flight_mode"] = SimpleNamespace(name="LAND")
    await run_supervisor(adapter, 2, monkeypatch)
    assert adapter._status.phase is MissionPhase.INTERRUPTED
    adapter._t["flight_mode"] = SimpleNamespace(name="MISSION")
    adapter._last_progress_at = -1e9  # must not count as a stall on resuming
    await run_supervisor(adapter, 2, monkeypatch)
    assert adapter._status.phase is MissionPhase.ACTIVE
    assert "resumed" in adapter._status.message
    assert action.holds == 0 and adapter.commands_sent == 0
