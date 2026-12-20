# AORUS WATERFORCE X protocol notes (USB 1044:7a4d)

Source: Windows USB capture (reference/aaa.pcapng) + decompiled GCC `ucCooler` code
(reference/waterforce_bundle.txt). "Verified" = seen in the capture and/or on the user's
real device on Linux. "From code" = read in GCC code, not yet seen on this device.

## Transport (verified)
- USB HID, device address varies. Linux: `/dev/hidrawN`, found through
  `/sys/class/hidraw/*/device/uevent` containing `HID_ID=0003:00001044:00007A4D`.
- Host to device (interrupt OUT, endpoint 0x02): **6144 bytes**, always padded with zeros.
- Device to host (interrupt IN, endpoint 0x81): **256 bytes**.
- Every report starts with `0x99` (it is the report ID), then a command byte.
- Replies echo `99 <cmd>` in the first two bytes.

## Commands
| cmd  | direction | meaning | status |
|------|-----------|---------|--------|
| 0xDA | query | status | verified (capture + device) |
| 0xDE | query | model: reply[2] = 0:X240, 1:X280, 2:X360 | verified on device (X 360) |
| 0xC7 | query | fan count: reply[2] | verified on device (3) |
| 0xDD | query | modes: reply[2]=fan mode, reply[3]=pump mode (GCC maps raw 3 to 0) | verified on device |
| 0xD9 | query | speed curve: send `99 d9 <type>`; 4 points at reply[4+3i]=temp C, [5+3i],[6+3i]=rpm hi,lo | from code |
| 0xE5 | write | set mode: `99 e5 <type> <mode> 00` | fan modes 0,1,2,4,5,6 verified from Linux (no 0xB6 needed); pump never sent from Linux |
| 0xB6 | write | save/commit (GCC sends it after mode changes) | seen in capture |
| 0xE6 | write | set custom curve, 84-byte report: [1]=e6, [3]=type, points at 4+3i (temp, rpm hi, rpm lo) | from code only, do NOT use |
| 0xC8 | write | set fan count | from code only, do NOT use |
| 0xE0 | write | host report every ~2 s: `99 e0 01 <temp C> <8 bytes>`; byte 3 = temperature for the fan/pump curves; the cooler keeps the last value | byte 3 verified on device; bytes 4..11 unknown (copied from the capture) |

`<type>`: 1 = fan, 2 = pump (inferred from the capture: `e5 01 xx` changed the fan,
`e5 02 xx` the pump; the vendor enum itself was not seen).

LCD related commands (out of scope): 0xE8, 0xE9, 0xDF, 0xE2, 0xFC, 0xC2, 0xCE, 0xEA, 0xE7.

## Status reply (0xDA, verified)
- bytes 2..4: fan rpm, little endian (24 bit)
- bytes 5..7: pump rpm, little endian
- byte 8: fan % ; byte 9: pump % (see "Pump percentage" below: byte 9 is NOT a PWM duty,
  it is the pump speed relative to ~3,230 rpm and goes above 100)
- byte 13: liquid temperature in C

## Mode tables from GCC (WRONG for this device: see docs/MEASUREMENTS.md for measured values)
Fan (X280/X360), rpm at 0/30/50/65 C:
0: 1500,1500,1800,1800 | 1: 2250 flat | 2: 1200,1200,1400,1800 | 4: 2500 flat |
5: 1800,1800,1800,2500 | 6: 900,900,1400,1600 | 7: zeros (probably customized)
Pump: 0: 2600,2600,2600,3150 | 1: 2800 flat | 4: 3150 flat

## What the capture shows about 0xE5 (time in s, duty before/after)
GCC always sent the fan and the pump packet together, then 0xB6. Zeros are stripped below.
- 28.2s: e5 01 07 / e5 02 00 -> fan duty unchanged (34%)
- 32.2s: e5 01 00 / e5 02 00 -> fan duty 34 -> 0 (fan about 50 rpm)
- 36.4s: e5 01 04 / e5 02 04 -> fan 100%, pump 65 -> 100%
- 50.4s: e5 01 04 / e5 02 00 -> pump 100 -> 65%
- 59.4s: e5 01 00 / e5 02 00 -> fan stays 100% for ~5 s, then 61%
- 66.6s: e5 01 02 -> fan 61 -> 100 after ~3 s
- 69.9s and 72.6s: e5 01 06 -> fan 100 -> 34% after ~3 s
- 76.6s: e5 01 04 ; 85.9s and 90.4s: e5 01 06 -> fan 100 -> 32%
Between these, the fan duty also moved with no mode command (see puzzle B).
Use tools/usbpcap_dump.py to see the exact packets and times.

## Impossible liquid readings (verified on device, 2026-12-20)
The status reply (0xDA) sometimes carries an impossible value in byte 13 (liquid C) while
the other fields look normal. Seen so far (real liquid about 22-28 C each time):

| time | byte 13 | as unsigned | as signed | context | raw 16 bytes |
|------|---------|-------------|-----------|---------|--------------|
| 19:18:38 | 0xDF | 223 | -33 | start of a full CPU load, 1 reply | not captured (fan 2461 rpm / 96%, pump 4148 rpm / 129%) |
| 19:43:33-34 | 0xCF | 207 | -49 | idle after a load, 2 replies 1 s apart | not captured (fan 1128 rpm / 43%, pump 2430 and 2085 rpm / 65%) |
| 20:00:41 | 0xBF | 191 | -65 | 2 replies 1 s apart | `99da29040031080029413b3801bf0000` |
| 20:00:42 | 0xBF | 191 | -65 | | `99da2104002f080029413b3801bf0000` |
| 20:46:08 | 0xB7 | 183 | -73 | 2 replies 1 s apart, idle (real ~21 C) | `99da5e04007b0800294125fa00b70000` |
| 20:46:09 | 0xB7 | 183 | -73 | | `99da5e04007a0800294125fa00b70000` |
| normal (19:43:50) | 0x19 | 25 | | idle | `99da6a04006708002b4127f30019000000000000` |

Byte by byte, BF reply vs. normal reply:
- 0-1 `99 da`: same.
- 2-4 fan rpm: 0x000429 = 1065 / 0x000421 = 1057 rpm (normal 0x00046a = 1130): plausible.
- 5-7 pump rpm: 0x000831 = 2097 / 0x00082f = 2095 rpm (normal 0x000867 = 2151): plausible.
- 8 fan % 0x29 = 41, 9 pump % 0x41 = 65: same range as normal.
- 10: 0x3b (normal 0x27); 11-12: `38 01` (normal `f3 00`). Meaning unknown; these bytes
  also vary in normal replies (in the Windows capture byte 10 ranges 0x08-0x7b and 11-12 as
  a little-endian word ranges about 0x00c8-0x0142), so the BF values are not out of range.
- 13: 0xBF instead of ~0x1a.
- 14-15: zero, same as normal.

The B7 replies look the same way: fan 0x00045e = 1118 rpm, pump 0x00087b / 0x00087a =
2171 / 2170 rpm, fan 41 %, pump 65 %, bytes 10-12 `25 fa 00` (same range as normal), only
byte 13 = 0xB7 instead of ~0x15.

More bad frames after 21:00 (system service journal, raw bytes logged):

| time | byte 13 | value | replies | raw 16 bytes |
|------|---------|-------|---------|--------------|
| 21:11:06-07 | 0xAF | 175 | 2 | `99da1f0400d00700284124c800af0000`, `99da1f0400670800284124c800af0000` |
| 21:14:21-24 | 0xF0 | 240 | 4 in a row | `99da9306007e09003c4133f300f00000` (x2), `99da9306007708003c4133f300f00000`, `99daef03007f0800284144f300f00000` |
| 21:16:48-49 | 0x77 | 119 | 2 | `99dac00600000a004246500001770000`, `99da820600fb080042469e0001770000` |
| 21:45:00-01 | 0x7F | 127 | 2 | `99da2304004e0800294125fa007f0000`, `99da3404004c0800294125fa007f0000` |
| 21:45:24-25 | 0x7F | 127 | 2 | `99da4c04002308002b412bfa007f0000`, `99da4c04003308002b412bfa007f0000` |
| 21:28:39 | ? | **47** | 2 | not logged (only values > 100 were logged then); raised the liquid alarm |
| 21:37:46-47 | ? | **64** | 2 | not logged; raised the liquid alarm |

(The 47 and 64 pairs were wrong: a few seconds later the liquid read 21 and 29 C, and
liquid cannot move that fast.)

**Correction (twice):** earlier versions of this note said all bad values end in F, then
that all are >= 0x80. Both are wrong: 0xB7 and 0xF0 do not end in F, and 0x77 and 0x7F are
below 0x80; 47 (0x2F) and 64 (0x40) are not even out of range. Seen so far: 0x2F?, 0x40?,
0x77, 0x7F, 0xAF, 0xB7, 0xBF, 0xCF, 0xDF, 0xF0. **There is no pattern in the value.** What is
consistent: they come in **runs of 2 (once 4) replies 1 s apart**, and the value in a run
stays the same, while the other fields keep changing normally (fan/pump rpm differ inside
a run). There is **no evidence that byte 13 carries a different meaning** in these replies;
it looks like a stale or invalid value from the liquid sensor, but that is a guess.

**Is there a byte that marks a bad frame?** Compared with `tools/framecompare.py` (sends
nothing: takes the bad frames from the journal and listens read-only on hidraw to 100
normal status replies that the running service asked for, at idle, 2026-12-20 ~21:55):

| byte | normal (100 frames, idle) | bad (16 frames) | verdict |
|------|---------------------------|-----------------|---------|
| 0-1 | `99 da` | `99 da` | same |
| 2-4 fan rpm | 0x03xx-0x04xx | some 0x06xx | the 0x06xx frames were taken under load; others in range |
| 5-7 pump rpm | 0x0810-0x09ac | 0x07d0-0x0afb | under-load frames outside, others in range |
| 8 fan %, 9 pump % | 40-43 %, 65 % | 40-66 %, 65-70 % | under load outside, others in range |
| 10 | 0x20-0x3e | 0x24-0x9e | 0x44, 0x50, 0x9e in frames taken under load |
| 11-12 (LE word) | 188-250 | 200-312 | 256 and 312 in two runs, others in range |
| 13 liquid | 21 (0x15) | listed above | **the only byte always different** |
| 14-15 | 0 | 0 | same |

Every byte that differs belongs to frames taken under load, so the difference comes from
the load, not from the frame being bad: the 21:45 frames (idle) have bytes 2-12 fully
inside the normal range. **No byte marks a bad frame; only byte 13 itself, compared with
its neighbours in time, gives it away.** Normal frames collected under load would be
needed to rule out a marker in bytes 10-12 completely.

Not caused by several programs reading hidraw at once (3,000 replies from 4 concurrent
readers were all valid).

**Handling in the daemon (from 2026-12-20, after two false alarms):**
- A liquid reading is ignored if it is > 100 C **or differs from the last accepted reading
  by more than 4 C** (real liquid changes far slower). Its first 16 bytes are logged.
- At service start (and after a sensor fault) the first reading is accepted only after
  **3 readings in a row within 4 C** of each other.
- Liquid alarm (fan mode 4): **5 accepted readings in a row >= 45 C** (about 5 s); it clears
  at an accepted reading < 40 C.
- 5 ignored readings in a row: "liquid sensor fault?" message. **No accepted reading for
  30 s: "liquid sensor fault" (CRITICAL) and fan mode 4 as a precaution** until 3 close
  readings come again. This is state only: the loop and the watchdog never wait for it.

## Zero rpm readings (seen on device, 2026-12-20; cause unknown)
The status reply has twice reported **pump rpm = 0** (bytes 5-7 = 0) while everything else
looked normal:

| time | service | readings in a row | duration | other fields in the same reply | nearest implausible liquid reading |
|------|---------|-------------------|----------|-------------------------------|------------------------------------|
| 20:47:24 | user service | 1 | < ~2 s (status every 1 s, next reading normal) | fan 1065 rpm / 40 %, **pump % still 65**, liquid 21 C | 0xB7 at 20:46:08-09, 75 s earlier |
| 20:54:49-50 | system service | 2 | ~1-2 s (next reading at 20:54:51 normal) | fan 1076 rpm / 40 %, **pump % still 65**, liquid 21 C | 0xB7 at 20:46:09, ~8.7 min earlier |

The older code logged every zero reading but not the raw bytes; durations above come from
the gaps between those log lines (one status request per second), so they are only
precise to about 1 s. Afterwards the pump read 2080-2172 rpm, and the kernel driver read
the same.
- **Not in the same reply as an implausible liquid value** in either case, and the liquid
  value in the zero replies was normal (21 C). So the two symptoms are not (yet) seen
  together; whether they share a cause is unknown.
- Byte 9 stayed at 65 % in the zero replies, and the liquid did not warm up (it could not
  in 1-2 s anyway). If byte 9 is computed from the measured speed, a real stop should have
  lowered it too, which would point to a bad speed reading; but byte 9 may be the target
  speed, which would not change. So it is **not known** whether the pump really stopped.
- The daemon now logs **every** zero reading (fan or pump) with its number in the run, the
  time since the first, the first 16 raw bytes, and whether the same reply has an
  implausible liquid value (or how long ago the last one was); and one line when the
  readings are normal again, with the count and the duration. Behaviour is unchanged
  (the critical message stays; no mode change or other action on 0 rpm).

## Pump percentage (byte 9) is not a duty (verified on device, 2026-12-20)
69 status lines from the service journal: byte 9 ranged 65..156 while the pump ran
2000..5044 rpm. rpm / byte 9 = 30.8..37.4, median 32.7, i.e. byte 9 is roughly
`pump_rpm / 32.3`, the pump speed as a percentage of about 3,230 rpm. A PWM duty cannot
exceed 100 %, and the device reported 156 % at 5044 rpm (right after a service restart,
when 90 C is sent). Ranges seen: 65 % = 2000-2430 rpm, 115-124 % = 3940-3975 rpm,
134-145 % = 4310-4644 rpm, 156 % = 5028-5044 rpm. Read byte 9 as "relative pump speed",
not as a duty. Byte 8 (fan) stayed between 34 and 100, with rpm / % = 19-29 (median 26,
i.e. ~2,600 rpm = 100 %); whether it is a duty or also a relative speed is not known.
