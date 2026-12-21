# Sample: an AEGIS recording and PX4's own log of the same flight

Demo 1 (open-field survey), flown on 2026-12-20 in PX4 v1.17.0 SITL (built-in simulator,
`PX4_SITL` in the log). **Simulated data.**

| File | What it is |
| --- | --- |
| `demo1_px4.ulg` | PX4's own flight log, trimmed with pyulog to two topics: `vehicle_status` (all samples) and `vehicle_global_position` (one sample per 0.2 s) |
| `demo1_aegis.jsonl` | AEGIS's recording of the same flight, trimmed to one state per 0.2 s and to the fields the cross-check reads |

Both were trimmed to keep the repository small; the untrimmed pair gave the same verdicts
(see docs/replay/README.md). Used by `backend/tests/test_ulog_check.py`.

```bash
.venv/bin/python scripts/ulog_check.py --recording data/sample/ulog_crosscheck/demo1_aegis.jsonl \
    --ulog data/sample/ulog_crosscheck/demo1_px4.ulg
```
