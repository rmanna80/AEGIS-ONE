# AEGIS TRUST

Runs a written scenario against the running system, injects a fault, measures what
happened, and gives each pass criterion a verdict with the evidence behind it.

It is a script and a small package (`backend/aegis/trust/`, `scripts/trust_run.py`) that
drive the public API, the same one the dashboard uses. It reuses the fault injector, the
anomaly monitor, the demo mission and REPLAY's incident packages.

## Run

```bash
bash scripts/run_px4.sh sih                                      # terminal 1
AEGIS_FAULT_INJECTION=true bash scripts/run_backend.sh           # terminal 2
python scripts/trust_run.py --token <token> trust/scenarios/link_loss_detection.json
python scripts/trust_suite.py --token <token> trust/suites/core.json   # five scenarios x 3
python scripts/trust_suite.py --token <token> trust/suites/autopilot.json   # PX4 failure injection x 3
python scripts/compare_results.py <earlier suite result> <later suite result>
```

The `autopilot` suite needs PX4 started by `scripts/run_px4.sh`, which sets
`SYS_FAILURE_EN=1` and `COM_LOW_BAT_ACT=3` in the simulator; without them PX4 refuses the
failure or only warns, and the run is BLOCKED or fails.

Each scenario takes about 100 s: take off, fly the demo mission, 8 s of baseline, the
fault, measurement, Return and landing, evidence check. The suite takes about 40 minutes.

| Scenario | Fault | What it checks |
| --- | --- | --- |
| `link_loss_detection` | AEGIS's view of the link goes down for 6 s | `link.lost` alert, clears, evidence |
| `stale_telemetry_detection` | The same snapshot keeps arriving for 6 s | `telemetry.frozen` alert, labelled, evidence |
| `gnss_loss_detection` | No GNSS fix for 6 s | `gps.no_fix` alert, clears, evidence |
| `telemetry_delay_detection` | Data delivered 3 s late for 8 s | `telemetry.stale` alert, no false clock alarm |
| `bridge_crash_recovery` | AEGIS's MAVSDK bridge process is killed | data-stopped alert, restart, PX4 keeps flying, commands work after |
| `autopilot_battery_failsafe` | PX4's own failure injection empties the simulated battery for 60 s | `battery.critical` alert, PX4's own Land shown and attributed to its failsafe, mission `interrupted`, **AEGIS sends no command**, evidence, vehicle down |
| `autopilot_gnss_loss` (PX4 v1.18 only) | PX4's own failure injection stops the simulated GNSS receiver for 10 s | `gps.no_fix` alert and clearing, **AEGIS sends no command** while PX4 blind-lands and then resumes the mission, evidence, no unexplained alert |

Suites: `core` (the first five), `autopilot` (battery, PX4 v1.17 or v1.18) and
`autopilot_v1_18` (battery and GNSS; needs PX4 v1.18: on v1.17 the GNSS run ends
BLOCKED, with the vehicle brought home first).

The first five alter AEGIS's copy of the data (or kill AEGIS's own process). The last one
reaches the simulated vehicle, so PX4's own failsafe responds; it checks that AEGIS shows
that response and stays out of its way. New measures for it: `flight_mode_seen_within_s`
(the autopilot reports one of the listed modes in time) and `no_aegis_commands` (AEGIS's
command count, from `/api/health`, does not change while the fault is in force).

Every scenario also checks for alerts the fault should *not* cause, and that the
operator's Return works after the test. The result is printed and saved to
`data/generated/trust_results/`.

## Scenario file

`trust/scenarios/*.json`, schema `aegis.trust-scenario/1`. Unknown fields are rejected. A
scenario states its purpose, the environment it needs, initial conditions, the fault, the
expected behaviour, the pass criteria and its own limitations. The file's SHA-256 is stored
in the result, so a result always identifies the exact scenario text it was run from.

Scenarios have no randomised element yet (`random_seed` is `null`). The simulator is not
deterministic run to run, so timings vary slightly between runs.

## Verdicts

| Status | Meaning |
| --- | --- |
| PASS | Measured, and met the criterion |
| FAIL | Measured, and did not |
| INCONCLUSIVE | Ran, but the measurement needed for a verdict is missing |
| BLOCKED | Could not start: the environment does not match what the scenario requires |
| NOT RUN | Not attempted |
| SKIPPED | Deliberately left out |

Rules, each covered by a unit test:

- A scenario passes only if **every** criterion passes. One failure fails it however many
  others pass. There is no score and no average.
- A missing measurement is never a pass.
- "The alert cleared" cannot pass if the alert was never raised.
- The runner refuses (BLOCKED, nothing commanded, no fault injected) unless the vehicle has
  proved it is a simulator, the data is labelled `simulated`, the expected scenario is
  loaded, fault injection is on and recording is on.
- A successful start-up is not a test. Every criterion is a measurement taken during the run.

## Results on record

Suite `core`, 5 scenarios × 3 runs, PX4 v1.17.0 SITL (built-in simulator), development
machine (x86, 2 vCPU), 2026-11-14, clean commit `aa95493`. **All 15 runs passed; every
criterion passed 3 of 3.** Saved in `data/sample/trust_results/` (the suite summary and
each run). The MAVSDK-port firewall rule was in place from the 2nd run on.

| Scenario | Safety-critical criterion | Limit | Observed (min / median / max) |
| --- | --- | --- | --- |
| Link loss | `link.lost` raised | 3 s | 0.20 / 0.20 / 0.20 s |
| Frozen data | `telemetry.frozen` raised | 4 s | 2.01 / 2.02 / 2.23 s |
| GNSS loss | `gps.no_fix` raised | 1 s | 0.20 / 0.20 / 0.20 s |
| Delayed data (3 s) | `telemetry.stale` raised | 2.5 s from onset | 2.22 / 2.22 / 2.22 s |
| Bridge crash | data-stopped alert raised | 3 s | 2.22 / 2.22 / 2.23 s |
| Bridge crash | operator's Return works after recovery | lands | 3 of 3 |

Every scenario also passed, in all three runs: no monitored alert before the fault; no
other alert caused by the fault; the mission not interrupted by the monitors (the crash
scenario instead checks that AEGIS reports it lost track of the mission, and that PX4
kept flying it); an incident package produced, verifying, with 100% of the expected state
records; the operator's Return accepted and the vehicle landed. Alerts cleared within
0.27 s of the fault ending (link, GNSS, delay) and within 4.04 s for the bridge crash,
whose restart takes about 2 s.

Detection times are sampled every 0.2 s, so 0.20 s means "by the first sample". The
2.2 s figures for stale data follow from the design: data is flagged once it is older than
2 s.

### December 2026 re-test

Suite `core` again, same machine, 2026-12-20, commit `b90c4c2` plus two type-annotation
edits with no run-time effect (committed next as `42245dc`): **15 of 15 runs passed.**
`scripts/compare_results.py` against the November suite: no verdict changed, no
regression. Every timing was within or next to the November spread; the one median
outside it (GNSS alert clearing, 0.25 to 0.26 s) moved by 0.01 s, well inside the runner's
0.2 s sampling.

Suite `autopilot`, 3 runs, clean commit `27ffd64`: **3 of 3 passed.** Critical battery
alerted after 1.82 s in every run; PX4 held, then landed (Land seen after 8.1 to 8.7 s);
the mode change was attributed to PX4's failsafe after 3.0 to 3.4 s; AEGIS sent **0
commands** during the fault in every run; mission `interrupted`; packages verified with
100% of expected records. All runs, including the failed ones below, are in
`data/sample/trust_results/`.

Suite `autopilot_v1_18` on **PX4 v1.18.0** SITL (built from source here), clean commit
`0336fa9`: **6 of 6 passed.** Battery: critical alert after 1.82 to 2.03 s, PX4's own
failsafe shown and attributed, 0 AEGIS commands. GNSS: `gps.no_fix` after 1.01 s in every
run and cleared 0.29 to 0.32 s after the receiver returned; PX4 blind-landed, then
resumed the mission by itself once GNSS was back, and AEGIS followed; 0 AEGIS commands.

## Runs that did not pass, and what they found

**December 2026, `autopilot_gnss_loss` on PX4 v1.18** (3 of 4 runs did not pass before
the fixes):

- **First run: FAIL on C8.** When GNSS returned, PX4's estimator pulled its dead-reckoned
  position back within about a second, and AEGIS raised `nav.position_jump` and
  `nav.position_drift`. The flight-log cross-check showed the same positions in PX4's own
  log (95th percentile 5 cm), so these are real effects of the GNSS loss; C8 now allows
  them, with the reason written in the scenario. The same run showed PX4 resuming the
  mission by itself after its failsafe cleared, while AEGIS still said `interrupted`
  (fixed: AEGIS now supervises again), and that the cross-check mapped PX4's Descend
  state wrongly (fixed: PX4 reports it over MAVLink as Land).
- **Suite runs 2 and 3: FAIL on C1, and therefore C5 to C7.** A `nav.position_jump` alert
  before the fault. The GNSS loss of the previous flight had left PX4's home altitude
  6.8 m off; PX4 reset home when it armed again, the height above home stepped on the
  ground, and AEGIS called it a jump. PX4's own log showed no position step (largest
  0.44 m). The jump and drift checks now run only in the air; the next suite passed 6 of 6
  (`compare_results.py`: C1 and C5 to C7 FIXED, 0 regressions).


**December 2026, `autopilot_battery_failsafe`** (6 of 9 runs did not pass before the
fixes; every one found something real):

- **Suite 1 (commit `82c40d4`), 3 of 3 FAIL on C9 (no other alert).** PX4's battery
  failsafe first holds for 5 s, and AEGIS raised `control.unexpected_mode` ("something
  else may be commanding the vehicle"). PX4 had announced "Failsafe activated: entering
  Hold for 5 seconds" about 0.2 s earlier. A false accusation teaches operators to ignore
  the alert (hazard H-8). Fixed: a mode change preceded by an announced failsafe now
  raises `control.autopilot_failsafe` instead; an unannounced change still raises the
  unexpected-mode alert (Demo 6's outside Hold still does). Criterion C11 added for the
  new alert.
- **Suite 2 (commit `1afe785`), 2 of 3 FAIL on C2 (critical battery within 3 s),** at 3.03
  and 3.44 s. The recording showed the battery value changing only every 2.0 s: PX4 sends
  battery data at 0.5 Hz on this link. AEGIS now asks for 2 Hz once the simulator is
  attested. The 3 s limit was kept. Suite 3: 1.82 s in all three runs
  (`compare_results.py`: C2 FIXED, 1 of 3 to 3 of 3).
- **Before any run, designing the scenario exposed a defect in AEGIS itself**
  (requirement R-FS-1, hazard H-11): the stalled-mission check, the fleet's separation
  Hold and the blocked-route Hold could command Hold while PX4 was flying one of its own
  failsafes, for example stopping an emergency landing. Running the previous adapter
  against that case sent the Hold; the fixed one does not, and marks the mission
  `interrupted`. In this scenario the landing ends long before the 120 s leg timeout, so
  the old defect would not have shown in these runs; the unit tests cover it.

**November 2026:**

Before the suite, each new scenario was run once. Two did not pass, and both found real
problems that were then fixed:

- **Bridge crash, first run: FAIL.** No data-stopped alert appeared; `telemetry.frozen`
  did. The PX4 adapter stamped every state with the time AEGIS *sampled* it, so the age of
  the data was always zero and stale data could never be detected; the stall looked like
  frozen data. Fixed in the adapter, and the frozen check no longer counts a stall. The
  scenario also expected the wrong alert (`link.lost`): the outage was shorter than the
  3 s link timeout. It now accepts either data-stopped alert, and fails on the
  misdiagnosis.
- **Delayed data, first run: FAIL** on "no other alert": a clock-reversal alert. That was
  a defect in the fault, not in AEGIS: it jumped the view back 3 s at onset, and AEGIS was
  right to flag it. The fault now goes quiet, then delivers late, never backwards. The
  detection limit was rewritten from the requirement (data older than 2 s flagged within
  0.5 s), since data under a 3 s delay only becomes 2 s old at the 2 s mark.

Earlier, the first link-loss run found that nothing was recorded while the link was down
(79% of expected records); one run was INCONCLUSIVE because a new criterion had no
measurement wired to it; and one frozen-data run failed its baseline on a false battery
alert. All fixed.

## What these results do not show

- In the `core` suite the fault is injected into AEGIS's copy of the telemetry. The
  vehicle keeps receiving correct data and flies on. This tests AEGIS's detection and
  evidence handling, not the vehicle's behaviour under a real link loss or a real sensor
  fault. The bridge crash is real (the process is killed).
- The `autopilot` suite reaches the simulated vehicle, but PX4 v1.17's battery simulator
  just forces the battery empty: no discharge curve, no voltage sag, no cell fault. It
  shows AEGIS's reporting and restraint, not whether PX4's response suits a mission.
- The failsafe attribution relies on the words PX4 v1.17 uses ("Failsafe activated").
  Another autopilot version may word it differently; the alert then falls back to
  "unexpected mode".
- One simulator, one machine, one vehicle, three runs each. The spread is of these runs
  only; it is not a statistical guarantee.
- The limits (3 s, 5 s, 95%) were written by the developers. They are not derived from a
  hazard analysis and are not a standard.
- Written and run by the same party. This is not independent validation and not a safety
  certification.

## Not built yet

More fault kinds (packet loss, sensor dropout, storage full, CPU and memory pressure),
more failures inside the simulated vehicle (GNSS loss needs PX4 v1.18 SITL: v1.17's
built-in simulator ignores it), crashes of the backend itself and of the camera bridge, a
results view on the dashboard, and running the suites automatically (they need PX4 SITL,
which CI does not build).
