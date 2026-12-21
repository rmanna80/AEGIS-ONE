# Research notes: what was checked on the web, and what AEGIS took from it

December 2026. The aim was to find current tools, documentation and practice that bear on
AEGIS ONE, and to build the useful parts into AEGIS **in its own code**, with sources. No
third-party code or text was copied in. The one external library added (pyulog) is used
as a normal dependency under its own licence.

Each finding says what was checked, what changed in AEGIS, and what was deliberately left
alone. "Verified" means it was run or read in this repository's own environment, not just
read on a web page.

## 1. PX4 has moved on: v1.18.0 is the current stable release

* **Found:** PX4's release index lists v1.18 after v1.17, and the v1.18.0 release notes
  describe it as the stable release
  ([release notes](https://docs.px4.io/main/zh/releases/1.18.html)). The PX4 git
  repository has the `v1.18.0` tag (verified with `git ls-remote`).
* **What v1.18 brings that matters to AEGIS:**
  * Standard MAVLink 2 message signing (see 2).
  * Failure injection applied by the simulated GNSS receiver (see 3). Verified in the
    v1.18.0 source: `SensorGpsSim` applies injected failures; the v1.17.0 source does not.
  * In-flight failsafes for losing GNSS, Remote ID or a parachute
    ([release notes](https://docs.px4.io/main/zh/releases/1.18.html)).
* **Tried, not just read:** PX4 v1.18.0 was built from source here and AEGIS was run
  against it. Three things came out of that:
  * AEGIS refused it as "may be real hardware": v1.18 removed `SIM_BAT_ENABLE`, one of the
    parameters AEGIS uses to prove it is talking to a simulator. AEGIS failed safe
    (read-only, no commands). It now checks `SIM_BAT_DRAIN`, which v1.17 and v1.18 both
    have. With that, Demo 1 passed 5 of 5 on v1.18.0.
  * PX4's GNSS failure injection reaches v1.18's simulated receiver (it does not in
    v1.17's built-in simulator), so a real GNSS-loss scenario is now possible
    (`autopilot-gnss-loss`). Its runs found three more problems, all fixed (docs/trust).
  * PX4 v1.18 resumes a mission by itself when a failsafe condition clears; AEGIS now
    follows that instead of leaving the mission marked interrupted.
* **Not changed:** the pin in `scripts/versions.env` stays v1.17.0, which every Raspberry
  Pi and Gazebo result so far was measured with. AEGIS now runs with either version;
  moving the pin is the owner's call (see `docs/ROADMAP.md`).

## 2. MAVLink signing exists in PX4 v1.18, but AEGIS cannot use it yet

* **Found:** v1.18 implements MAVLink 2 signing as the MAVLink specification describes:
  a 32-byte key provisioned with `SETUP_SIGNING`, stored on the SD card, refused while
  armed, and one shared key for every system on the link
  ([PX4 message signing](https://docs.px4.io/main/en/mavlink/message_signing),
  [MAVLink guide](https://mavlink.io/en/guide/message_signing.html)). The older
  `MAV_SIGN_CFG` parameter was removed. Signing authenticates; it does not encrypt.
* **Verified:** the v1.17.0 source has no signing code in its MAVLink module, and the
  MAVSDK server bundled with mavsdk-grpc 4.6.0 lists no signing option in `--help`.
* **Changed:** the security posture text now says this precisely (v1.17 has none; v1.18
  has it; AEGIS's bridge cannot sign yet). Hazard H-5 keeps "unsigned MAVLink" as an open
  cause.

## 3. PX4's own failure injection reaches the simulated vehicle

* **Found:** PX4 can inject failures itself (`MAV_CMD_INJECT_FAILURE`, the `failure`
  console command, or MAVSDK's Failure plugin); it is off unless `SYS_FAILURE_EN` is set,
  and which failures take effect depends on the simulator
  ([PX4 failure injection](https://docs.px4.io/main/en/debug/failure_injection.html)).
* **Verified in the v1.17.0 source:** with the built-in simulator (SIH) only the battery
  failure (the battery simulator forces an empty pack) and motor failures are applied;
  GNSS failures are not. `MAV_CMD_INJECT_FAILURE` is answered DENIED unless
  `SYS_FAILURE_EN=1`. With PX4's default `COM_LOW_BAT_ACT=0` an empty battery only
  produces a warning; with 3 PX4 returns at critical and lands at emergency.
* **Changed:**
  * New fault kinds `autopilot_battery_empty` and `autopilot_gps_off`. Unlike AEGIS's
    own telemetry faults, these reach the simulated autopilot, so PX4's failsafes
    respond. Refused unless the vehicle is an attested simulator; PX4 also refuses unless
    `SYS_FAILURE_EN=1`, which `scripts/run_px4.sh` now sets (simulation only), together
    with `COM_LOW_BAT_ACT=3`.
  * New TRUST scenario `autopilot-battery-failsafe` and suite `trust/suites/autopilot.json`.
  * **Thinking this scenario through exposed a real defect**, now fixed (requirement
    R-FS-1, hazard H-11): AEGIS's stalled-mission check and the fleet's separation Hold
    could send Hold while PX4 was in one of its own failsafes, for example stopping an
    emergency landing on an empty battery. AEGIS now sends automatic Holds only while the
    autopilot is flying AEGIS's mission, and marks the mission "interrupted" (sending
    nothing) when the autopilot leaves it by itself. The old code was run against the
    case and sent the Hold; the new code does not.

## 4. The MAVSDK bridge can now be kept off the network

* **Found / verified:** the `mavsdk_server` bundled with mavsdk-grpc 4.6.0 accepts
  `--grpc-bind-address` (its `--help` says so). The Python wrapper does not pass it, so the
  server still listened on 0.0.0.0. Searching the web found no documentation of when
  the option was added, so AEGIS checks for it at run time instead of assuming a version.
* **Changed:** AEGIS starts the server itself with `--grpc-bind-address 127.0.0.1` when
  the option is listed (`backend/aegis/adapters/mavsdk_bridge.py`), and the security
  posture reads which addresses the port really listens on from the kernel's socket
  table, instead of a fixed warning. Requirement R-SEC-4. The firewall script stays as a
  second layer and for older servers.

## 5. The autopilot's own flight log as a second witness

* **Found:** PX4 writes a ULog file for each arming on the SD card (in SITL under
  `build/px4_sitl_default/rootfs/log`), and the pyulog library parses it
  ([PX4 logging](https://docs.px4.io/main/en/dev_log/logging),
  [pyulog](https://github.com/PX4/pyulog), BSD-3-Clause, verified from the installed
  package's metadata).
* **Changed:** `aegis.replay.ulog_check` and `scripts/ulog_check.py` compare an AEGIS
  recording with the autopilot's log on the autopilot's own boot clock: positions,
  arming and flight-mode changes, and autopilot warnings. The best-fit lag is measured,
  so the time alignment is checked rather than assumed. Requirement R-EVID-4. AEGIS now
  also records the autopilot's status texts in its recordings, which it previously kept
  in memory only (found by this cross-check).

## 6. The detector model: integrity and licence

* **Found:** Ultralytics states that YOLO models, including trained weights, are under
  AGPL-3.0, and that using them without open-sourcing the whole project needs their
  Enterprise License ([Ultralytics licensing](https://ultralytics.com/license)). This is
  not legal advice; it is what the vendor says.
* **Changed:** `scripts/get_detector_model.sh` now checks the model's SHA-256 against a
  pin and refuses a mismatch (verified: a tampered copy and a wrong pin are both refused).
  The pin is the digest of two downloads made weeks apart that matched; it is
  trust-on-first-use, not a signature from Ultralytics.
* **Not changed:** the default model. If AEGIS is ever used commercially or kept closed,
  replace it (any Ultralytics-export-compatible ONNX works through
  `AEGIS_DETECTOR_MODEL`) or obtain a licence.

## 7. Considered and deliberately not adopted

* **Run-time assurance with a switch to a recovery controller** (ASTM F3269, a published
  practice for bounding complex functions with a safety monitor and a switch to a
  recovery function: [ASTM F3269-21](https://store.astm.org/f3269-21.html)). AEGIS's
  monitors are kept advisory by design: they must never take control or bypass the flight
  controller. AEGIS borrows only the vocabulary of monitors and evidence, not the switch.
* **Goal Structuring Notation** (GSN Community Standard v3,
  [SCSC-141C](https://scsc.uk/scsc-141c)) for drawing the assurance argument. The
  traceability in `docs/assurance/` already links hazards, requirements and evidence;
  drawing it as GSN would be presentation, not new evidence. Listed in the roadmap.
* **Bulk copying of other projects' code or documents**: not done, for licence and
  copyright reasons. Everything above is AEGIS's own implementation, written from the
  documented behaviour and checked against the source where it matters.
