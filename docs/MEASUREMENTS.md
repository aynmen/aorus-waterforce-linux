# Measurements on real hardware (Linux, no `e0` host report being sent)

Device: WATERFORCE X 360, 3 fans, /dev/hidraw7. Board Z790 AORUS ELITE AX.
All values read with `waterforce.py status`. CPU temp = `sensors` "Package id 0".

## Baseline (2026-12-20, read-only)
- modes: fan 1, pump 0 (raw bytes 1, 0)  <- ORIGINAL MODES, restore these
- status: fan 1096 rpm (42%), pump 2110 rpm (65%), liquid 21 C; CPU 29 C
- `curve fan` (0xD9 type 1): 0 C 900 | 40 C 1100 | 55 C 1800 | 65 C 2400 rpm
- `curve pump` (0xD9 type 2): 2810 rpm flat at 0/30/50/80 C
- Note: neither curve matches the GCC preset tables, and the pump runs at 2110 rpm,
  not 2810. So 0xD9 probably returns the stored *custom* curve, not the active preset.
  (Unverified.)

## Fan modes (set-mode fan N --apply, wait ~6 s, status twice)
| mode | fan rpm / duty (read 1) | read 2 | liquid C | CPU C | notes |
|------|-------------------------|--------|----------|-------|-------|
| 4 | 2508 / 100% | 2508 / 100% | 21 | 29 | worked without `--save` (b6 not needed); reacted within 3 s; pump unchanged 65% |
| 0 | 1716 / 61% (t+6s) | 1582 / 61% (t+12s); 1716 / 61% t+18s | 20 | 27-28 | from mode 4; not zero-rpm here. Matches capture 65.3s (61%). Capture 32.2s (from mode 7) gave 0% - unexplained |
| 2 | 2508 / 100% | 2574 / 100%; 2574 / 100% t+18s | 20 | 27 | full speed at idle (GCC table said 1200-1800). Matches capture 66.6s |
| 5 | 2277 / 80% | 2053 / 80%; 2178 / 80% t+18s | 20 | 27-28 | steady 80% duty at idle |
| 6 | 889 / 34% | 880 / 34%; 876 / 34% t+18s | 20 | 27 | quietest; matches capture 69.9s/72.6s (34%) |
| 1 | 1089 / 42% (restore) | see baseline: 1096 / 42% | 20-21 | 27-29 | original mode, restored at the end |

Order run: baseline mode 1 -> 4 (user also re-applied 4 by hand) -> 0 -> 2 -> 5 -> 6 -> 1.
All writes were `e5 01 <mode> 00` only, no `b6`; the cooler reacted within ~3 s each time.
Pump stayed at 65% / ~2100-2430 rpm in every fan mode.

### Fan summary at idle (liquid 20 C, CPU ~27 C, no `e0` sent)
| mode | duty | rpm |
|------|------|-----|
| 6 | 34% | ~880 |
| 1 | 42% | ~1090 |
| 0 | 61% | ~1600-1700 |
| 5 | 80% | ~2050-2280 |
| 2 | 100% | ~2550 |
| 4 | 100% | ~2550 |

Observations (not yet proven):
- The GCC rpm tables do not describe these modes (e.g. mode 2 is 100%, not 1200 rpm).
- Mode 1 at ~1090 rpm sits on the `curve fan` (0xD9) point "40 C -> 1100 rpm". Mode 1 may be
  the user-defined curve that 0xD9 returns, evaluated at some default temperature.
- At idle every mode gave a steady duty with no `e0` from the host, so the next step is
  puzzle B: whether these duties change with the `e0` temperature byte.

## Puzzle B test: `e0` host report (2026-12-20, fan mode 1, pump mode 0)
Sent `99 e0 01 <T> 1c 02 03 14 1d 00 02 08` (idle sample from the capture, only byte 3
changed) every 2 s, status read 2 s after each send. Liquid 20 C, real CPU 27-28 C.

| byte 3 sent | fan | pump |
|-------------|-----|------|
| (none, before) | 1121 rpm / 42% | 2150 rpm / 65% |
| 27 (x4) | 1069-1121 rpm / 41% | ~2120 rpm / 65% |
| 60 (x8) | 2114-2244 rpm / 84% (after ~4 s) | 2820-2900 rpm / 88% (after ~2 s) |
| 27 (x8) | 1028-1084 rpm / 41% (within 2 s) | ~2120 rpm / 65% |

Result: **CONFIRMED.** Byte 3 of `e0` is the temperature the cooler uses for its curves.
- The FAN follows it: in mode 1 the rpm fits the `curve fan` (0xD9) points
  (27 C -> ~1035 rpm expected, 60 C -> ~2100 rpm expected), so mode 1 is the stored
  curve that 0xD9 returns, driven by the host temperature.
- The PUMP in preset 0 follows it too (65% -> 88%). Pump preset 0 is temperature-based.
- With no `e0` at all the cooler acted as if the temperature were about 27-30 C. On Linux
  without `e0` the curves never react to CPU load. The tool must send `e0`.
- Meaning of the other bytes (4..11) is still unknown; the template was kept unchanged.

## Does the cooler keep the last `e0` value? (2026-12-20, fan 1, pump 0, CPU idle 27-29 C)
Sent byte 3 = 60 every 2 s for 10 s, then sent nothing and read status every 3 s for 30 s.

| phase | fan | pump |
|-------|-----|------|
| before | 1046 rpm / 41% | 2097 rpm / 65% |
| sending 60 (10 s) | 2183-2244 rpm / 84% (after ~6 s) | 2700-3030 rpm / 88% (after ~2 s) |
| stopped, t+3 .. t+30 s | 2145-2343 rpm / **84%** all 10 reads | 2834-3030 rpm / **88%** all 10 reads |

Result: **the cooler KEEPS the last received temperature** (at least 30 s, no timeout seen).
It does not fall back to a default. Consequence for the daemon: if it dies after sending
a low value, the curves stay low even when the CPU heats up. So the daemon must send a
safe (high) value when it stops or loses its sensor.

## Real-temperature run through `host-temp --apply` (2026-12-20)
Meant to run 10 s; it ran ~63 s (28 reports) because a background process in a
non-interactive shell ignores SIGINT, so it was stopped with SIGTERM. Sent values 27-46 C
(real CPU package temperature). Fan dropped from the held 84% back to 41% and the pump
from 88% to 65% within the first reports. Afterwards: fan mode 1, pump 0, 41% / 65%.

## NOT measured yet
- Fan modes 0, 2, 4, 5, 6: measured at idle only (host temp ~27 C, actually no `e0` sent).
  Whether they follow the host temperature is unknown.
- Fan mode 7 (probably "customized"): never applied from Linux, not offered by the tool.
- Fan mode 0 gave 0% / ~50 rpm in the Windows capture (32.2 s, right after mode 7) but 61%
  on Linux. Unexplained.
- Pump presets 1 and 4: never applied from Linux (step 5 skipped on purpose). Their
  descriptions are the vendor tables only.
- Pump preset 0 at other host temperatures than 27 and 60 C.
- `e0` bytes 4..11: copied unchanged from an idle Windows capture; meaning unknown
  (guesses only: GPU temperature, CPU clock, CPU load, power).
- Whether `e0` is ignored for a while after a mode change, and whether `b6` (save) is ever
  needed: every mode change worked without `b6`, but persistence across power loss was
  not tested.
- Whether the held `e0` temperature survives longer than 30 s (no timeout was seen).

## Service load test, attempt 0 (baseline code = waterforce.py.good), 2026-12-20 19:16
Diagnosis before the test: the "fan stays at medium speed after the load" was a load that
never stopped (84 orphaned `while :; do :; done` loops, CPU 81-84 C, liquid up to 35 C).
`hwmon8/temp1_input` is "Package id 0" and matched `sensors`. Fan mode 4 protection had not
triggered. After the loops were killed the fan was at 43% within seconds (CPU 38 C).

Test (tools/loadtest.py, 1 s samples): idle 120 s: CPU 32-35 C, fan 42-43%, pump 65%,
liquid 28->25 C. Load started at t=120 (28 workers): t=123 CPU 78 C, fan 2461 rpm / 96%,
pump 3895 rpm / 120%.
**t=~124 s: the cooler's status reply said liquid = 223 C** (byte 13 = 0xDF). The daemon and
the test script both received it at the same moment (hidraw gives every input report to
every reader). The kernel driver was NOT checked at that moment (an earlier note said it was). Next reading (3 s later): 28 C; then 26 C.
The test stopped itself and killed the load (0 workers left). The daemon's safety reacted
as designed: "CRITICAL: liquid 223 C", fan mode 4 for 3 s, then back to mode 1.
So one single bogus liquid reading from the cooler, right at the start of a full load.
Partial baseline: criterion 1 PASS (42-43% idle), criterion 2 PASS (fan 96% at the first
sample where CPU >= 60), criteria 3 and 4 not measured (test stopped).

## Bogus liquid readings: concurrency test (2026-12-20, after a reboot)
Hypothesis: the test script and the service read status from hidraw at the same time and
the replies get mixed. Test (read-only `da` only): 1 reader at 20 Hz for 30 s: 450 replies,
0 implausible; 3 readers at ~50 Hz each + the service, 30 s: 3 x 765 replies, 0
implausible, 0 timeouts. Every reader receives every reply (hidraw), but the data is
always valid. **Not confirmed** as the cause. Changes made anyway:
- tools/loadtest.py now only LISTENS to the replies the service asks for (sends nothing).
- the daemon ignores liquid readings > 100 C and starts the liquid alarm (fan mode 4) only
  after 2 readings in a row >= 45 C (class LiquidGuard, tested offline).

## Service load test, attempt 0 (glitch fix only, raw temperature every 2 s), 19:30
idle 120 s: CPU 29-35 C, fan 42% | load 60 s (28 workers): CPU 72-78 C, fan 96%, pump
115-129%, liquid 22 -> 28 C | after: fan 43% 3 s after CPU < 45.
| criterion | result | detail |
|---|---|---|
| 1 | PASS | max fan 42% in idle |
| 2 | FAIL | CPU 60 C at t=122 s, fan >= 80% 7.0 s later |
| 3 | PASS | fan <= 50% 3 s after CPU < 45 C |
| 4 | FAIL | ~2.6 changes per 10 s (estimate from the raw CPU temperature every 2 s) |
Cause of 2: one send every 2 s + ~4 s fan ramp in the cooler. Cause of 4: raw value jitters.

## Attempt 1 (TempFilter + hard limits, CPU read every 0.5 s, status every 1 s), 19:39
Change: rise sent at once (0.5 s tick), drop only after 10 s, hard limits applied last
(>= real-8; >= real from 60 C; >= real+5 from 75 C). Offline: 200,000 random steps, 0
limit violations; replay of attempt 0's trace: 0.17 changes per 10 s.
On hardware (stopped at t=212 s, see below):
- idle: a background CPU spike to 54 C (19:40:07) -> sent 56 C -> fan up to 74% for ~12 s.
  Outside the spike fan 42-43%. The idle window was not "CPU < 45 C all the time".
- load: t=121 CPU 30 C fan 43% -> t=124 CPU 72 C, fan 96% (same 3 s sample); pump 115-145%,
  liquid 22 -> 28 C. Criterion 2: PASS (< 3 s at the table resolution).
- after the load: CPU < 45 C at t=184; sent 85 -> 63 (19:43:12) -> 36 C (19:43:22); fan
  96 -> 91 -> 43% at t=205. Criterion 3: PASS (21 s).
- sent changes 19:39:48-19:43:33: 11 in 225 s = 0.49 per 10 s. Criterion 4: PASS.
- **t=212-213 s: liquid = 207 C in two replies in a row** (byte 13 = 0xCF), 1 s apart, at
  idle after the load, while the script sent nothing. Next reply 25 C. The service logged
  "ignored implausible liquid reading 207 C" twice and did NOT force fan mode 4. The test
  stopped by its rule (2 readings > 45 C). 30 s of passive listening afterwards: 30
  replies, all 24-25 C.
So the bogus values come from the cooler itself (0xDF = 223 once, 0xCF = 207 twice), not
from two processes reading at once.

## Attempt 2 (below 60 C a rise goes to real - 6), 2026-12-20 19:51
Changes: TempFilter.wanted() below 60 C = real - 6 (2 C inside the hard "real - 8" limit);
from 60 C unchanged (required + 2). First value after start = the real temperature.
Liquid readings > 100 C are logged with the first 16 bytes of the reply; 5 in a row give a
"liquid sensor fault?" critical message. Test script: readings > 100 C ignored and logged,
stop after 2 plausible readings in a row in 46..100 C, 0 rpm stops at once.
Offline: 200,000 random steps, 0 hard-limit violations; LiquidGuard fault path tested.
On hardware: idle CPU 29-32 C, fan 41% | load (28 workers, 60 s): CPU 70-76 C, fan 96%,
pump up to 138%, liquid 22 -> 28 C | no impossible liquid readings during this run.
Sent (journal): 26 (real 32), 72 (70), 76 (74), 82 (75), 29 (35), 49 (55), 50 (56), 30 (32),
26 (32), 27 (33).
| criterion | result | detail |
|---|---|---|
| 1 | PASS | max fan 41% over 119 idle samples, CPU < 45 C all the time |
| 2 | PASS | CPU 60 C at t=121 s, fan >= 80% 1.0 s later |
| 3 | PASS | CPU < 45 C at t=181 s, fan <= 50% 11 s later |
| 4 | PASS | 9 changes in 358 s = 0.25 per 10 s (from the service journal) |

### Summary of the tuning (attempts 0-2)
| criterion | attempt 0 (raw, 2 s) | attempt 1 (filter) | attempt 2 (final) |
|---|---|---|---|
| 1 idle fan <= 50% | PASS 42% | n/a (CPU spike to 54 C: 74%) | PASS 41% |
| 2 >= 80% within 6 s of 60 C | FAIL 7.0 s | PASS < 3 s | PASS 1.0 s |
| 3 <= 50% within 180 s of < 45 C | PASS 3 s | PASS 21 s | PASS 11 s |
| 4 <= 1 change per 10 s | FAIL ~2.6 | PASS 0.49 | PASS 0.25 |
Known limit: a short CPU spike above ~56 C still raises the fan above 50% for ~10 s,
because the hard limit "sent >= real - 8" must hold.

## Watchdog kill after suspend/resume: cause and fix (2026-12-20)
Your test: stop and kill -9 OK; after resume at 20:03:35 the watchdog (10 s) killed the
service (ABRT), then "cooler not found" for ~7 s until the kernel re-enumerated the cooler
(20:03:43; kernel: `usb 1-12.4: usb_dev_resume returns -5`).
Cause: a hidraw write can block in the kernel for seconds even with O_NONBLOCK (usbhid
output report timeout ~5 s, longer while the USB device is resuming); each loop did
several writes, so the loop went past 10 s without a watchdog ping.
Fix: every hidraw open/write runs in a short-lived thread with a 2 s timeout (IOTimeout,
an OSError -> close + re-discover); reads were already non-blocking (select); all I/O of
one loop must finish within 6 s (also re-discovery); the loop keeps pinging the watchdog
while it retries; only if 5 I/O threads are stuck in the kernel does it stop pinging so
systemd restarts it. "cooler error" is logged at most every 10 s per message.
Offline simulation (fake device on a socketpair, no hardware): device stops answering
(each write/open blocks), then disappears, then returns:
| version | write blocks | largest gap between watchdog pings | result |
|---|---|---|---|
| before (installed attempt 2) | 6 s | 6.5 s | survives |
| before | 12 s | 12.5 s | would be killed (like the real case) |
| after | 6 s | 2.5 s | re-discovered the device, 90 C on stop |
| after | 12 s | 2.5 s | re-discovered the device, 90 C on stop |
| after | forever | pings stop after 5 stuck threads | systemd restarts it (intended) |
Not yet tested with a real suspend after the fix.

## Stop rule: shutdown/reboot exception (decision 2026-12-20, not yet seen on hardware)
Observed: after a reboot the fans ran at 96% (pump 156%) through the whole boot, because
the cooler kept the 90 C sent at shutdown until the service started again.
Rule now: every stop leaves 90 C, except a clean stop (daemon: SIGTERM; ExecStopPost:
SERVICE_RESULT=success) while `systemctl is-system-running` says `stopping`, with a readable
CPU sensor: real + 5 C (never below real). Query timeout 2 s; error/timeout/other state ->
90 C. The unit has After=dbus.service so the query still works during shutdown.
Checked: the query works inside the unit's sandbox (systemd-run --user with the same 23
options: answer "running", decision 90 C); 4 offline tests (state parsing incl. a hanging
and a missing systemctl, the rule table, ExecStopPost per SERVICE_RESULT, daemon and
ExecStopPost agree). The real "stopping" case can only be seen in a real reboot:
`journalctl -u waterforce -b -1 | tail` should show "stopping: sent NN C [system shutdown/reboot ...]".
