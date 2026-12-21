# AORUS WATERFORCE X 360 – RGB USB protocol (from GCC captures)

Device: USB `1044:7A4D` (GIGABYTE), HID-class interface. Source: a USB capture of Gigabyte Control Center (GCC)
on Windows (USBPcap, GCC's "RGB Fusion" page), with a written list of the steps clicked in GCC. The raw captures
are not published.
Status: **static colour and the software effects are decoded. The firmware-mode command `99 c9` is only partly decoded:
2 mode values seen.** Results on real hardware under Linux: section 8.

## 1. Transport

| | |
|---|---|
| OUT | interrupt **EP 0x02**, every transfer **6144 bytes**, zero padded |
| IN | interrupt EP 0x81, 256-byte reports, echoes `99 <cmd>` (only for `99 da` so far) |
| Framing | byte 0 = `0x99`, byte 1 = command, then arguments, then zeros up to 6144 |
| Checksum | **none**: the frames contain only the argument bytes, with zeros after them |
| Commit / "Apply" packet | **none**. GCC's Apply sends just the command frame. Nothing follows it. |

**`0x99` is the HID report ID** (resolved on Linux from the device's report descriptor in sysfs,
`/sys/class/hidraw/hidrawN/device/report_descriptor`: `85 99`, one output report of 6143 data bytes and one input
report of 255 data bytes). So the 6144-byte frame above, written as is to `/dev/hidrawN`, is exactly what goes on the
wire. No extra leading byte is needed.

## 2. Commands

| Cmd | Direction | Meaning | Layout |
|---|---|---|---|
| `99 cd` | OUT | **Set ring colour now** | `99 cd RR GG BB` |
| `99 c9` | OUT | **Select firmware mode** | `99 c9 MM 64 SS cc [cc]`, see §4 |
| `99 da` | OUT→IN | status poll (background, ~2 s, ×2). Reply has LE rpm-like values (fan ~1122, pump ~2114) | `99 da` |
| `99 e0` | OUT | sensor/LCD push (background, ~2 s), e.g. `99 e0 01 2a 1c 04 09 14 1a 00 08 2c` | |

## 3. `99 cd RR GG BB`: direct colour

- RR GG BB is the colour **already scaled by brightness on the host**: `out = floor(c × brightness / 100)`.
  The user never moved the slider, so GCC used its default of **80 %**: `FF0000` → `cc 00 00`, `FFF700` → `cc c5 00`.
- It takes effect immediately and stays until the next frame.
- `99 cd 00 00 00` = dark. GCC's Flash, DFlash and Pulse use this for their "off" phases.

### GCC's effects are run on the host
Flash, DFlash, Pulse and Cycle **do not use a firmware mode**. GCC streams `99 cd` frames on a timer. Switching between
them sends no mode command. Measured timings at default speed (speed variants not captured yet):

| GCC mode | Pattern (default speed) |
|---|---|
| Static | one `99 cd` frame per change |
| Flash | colour 0.315 s, then black until the period ends (≈1.345 s). GCC writes black twice per period. |
| DFlash | colour .33 s, black .31, colour .31, black ≈1.23 s (period ≈2.18 s) |
| Pulse | 24 frames of ≈0.2415 s: level 1..9/10, 10/10 ×3, 9..1/10, 0 ×3 (period ≈5.8 s). Peak is **100 %**; GCC disables the brightness control in Pulse (effect ID 2: `SupportBright=false`). A colour change restarts the fade at 9/10. |
| Cycle | hue wheel R→Y→G→C→B→M→R at 80 %: 10 steps per segment, 0.297 s per step (≈3 s per segment). One channel ramps in steps of ≈0x14. |

## 4. `99 c9`: firmware mode

| Seen | When |
|---|---|
| `99 c9 08 64 09 cc cc` | "Rainbow Wave" selected. After it: **no `99 cd` frames for 9 s**, so the cooler runs the effect itself. |
| `99 c9 01 64 0a cc` | leaving Rainbow Wave for DFlash. `99 cd` streaming resumes 23 ms later. |

- `MM` = mode. `08` = Rainbow Wave. That matches GCC effect ID 8, a multi-colour mode with no colour select in
  GCC. `01` is likely Static/direct, i.e. GCC effect ID 1, the mode `99 cd` writes need.
- `64` = 100: brightness or a fixed field, unknown. `SS` = `09` / `0a`: perhaps speed, unknown. `cc` = 204 (80 %?), unknown.
- **The other mode IDs are unknown and are never sent.** waterforce only sends the two `99 c9` frames above.

## 5. Session matching (the clicked steps ↔ the frames in the capture)

Times are seconds into the capture. "Carried" = the colour GCC re-sends when the mode changes.

| Step | Events | Observed | Count check |
|---|---|---|---|
| 1 Static, 8 swatches | E01–E08 (5.7–29.1) | red, yellow, green, cyan, blue, purple, orange, white: one write each | 8 = 8 ✓ |
| 2 Flash, white + 7 reversed | E09–E16 (32.9–63.0) | white (carried at the mode switch), orange, purple, blue, cyan, green, yellow, red | 8 = 8 ✓ |
| 3 Cycle, stopped partway | E17 (64.1–72.6) | R→Y→G→C, then `00 00 00` at 72.63 | ✓ |
| 4 Rainbow Wave | E18 (75.9) | `99 c9 08 …` | ✓ |
| 5 DFlash, 7 colours | E19–E26 + DFlash white at 93.19 | `99 c9 01`, red (carried, last Flash colour), then yellow, green, cyan, blue, purple, orange, white | 7 clicks ✓ |
| 6 Pulse, 7 colours ending on red | E27(pulse part)–E33 (94.3–119) | white (carried), orange, blue, cyan, green, yellow, red, **red again at 106.40** (fade restarts with no colour change) | **6 distinct colours: purple missing, red duplicated** |

Note: the grouping into events merged the DFlash white (93.19–94.13) and the Pulse white (from 94.33) into E27, because they have the
same hue and no pause between them. Check the timestamps above.

## 6. Colour values (inferred; the hex shown in GCC was not recorded for this session)

The palette is inferred by inverting `floor(c × 0.8)` (and ×0.9 … in Pulse):

| Swatch | Sent at 80 % | Inferred GCC hex |
|---|---|---|
| red | `cc 00 00` | `FF0000` |
| yellow | `cc c5 00` | `FFF700` (unique) |
| green | `00 cc 00` | `00FF00` |
| cyan | `00 a7 cc` (Static/Flash/DFlash) | `00D1FF`. **In Pulse the levels fit `00D2FF`**: GCC may round differently there. Unresolved. |
| blue | `00 00 cc` | `0000FF` |
| purple | `a3 00 cc` | `CC00FF` (unique) |
| orange | `cc 48 00` | `FF5A00` (Pulse `e5 51 00` confirms `5A`) |
| white | `cc cc cc` | `FFFFFF` |

## 7. Open points
1. **Pump head: not a lighting zone.** The round screen on the pump head is an LCD, which the lighting commands do
   not control. On the tested cooler, only the radiator fan rings are confirmed to follow `99 cd` (section 8).
2. `99 c9` field meanings, and all mode IDs other than 01/08 (never sent by waterforce).
3. Brightness and speed were not changed in the capture session: the brightness scaling is only confirmed at 80 %,
   and the GCC speed → timing mapping of the streamed effects is unknown (waterforce uses the default speed).
4. Firmware rainbow wave: its speed and brightness bytes are unknown.
5. Off was not in the session (waterforce sends `99 cd 00 00 00`; whether GCC also sends a `99 c9` mode is unknown).
6. Whether one `99 cd` frame is enough, and whether `99 c9 01 64 0a cc` is needed first (section 8).
7. Cyan `00D1FF` vs `00D2FF`.
8. Resolved: `0x99` is the HID report ID (section 1).

## 8. Results on real hardware (Linux)

One WATERFORCE X 360, Linux `hidraw`, no kernel driver detached, the waterforce service running alongside. Only
`99 cd` and the two `99 c9` frames above were sent.

| Test | Result |
|---|---|
| one `99 cd cc 00 00` | no visible change (the colour before was not known) |
| `99 c9 01 64 0a cc`, then `99 cd cc 00 00` 38 ms later | not recorded |
| `99 cd cc 00 00` every 0.3 s for 10 s | the three radiator fan rings red; the pump-head LCD unchanged |
| `99 cd 00 ff 00` / `00 00 ff` / `ff ff ff`, each every 0.3 s for 10 s | the fan rings green, blue, white; the pump-head LCD unchanged |

The round screen on the pump head is an LCD, not a lighting zone: the lighting commands do not control it. Only the
fan rings are confirmed. Every write returned 6144 bytes. The fan, pump and liquid readings were unaffected. Not yet
tested on the hardware: off, the streamed effects, rainbow wave, brightness values other than 100 % and 80 %.
