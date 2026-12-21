# waterforce — Linux control for AORUS WATERFORCE X AIO coolers

An unofficial Linux tool for the Gigabyte **AORUS WATERFORCE X 240 / 280 / 360** AIO liquid
coolers (USB `1044:7a4d`). It replaces the parts of Gigabyte Control Center (Windows only)
that matter for cooling: reading the status, choosing the fan mode, and — most important —
**feeding the CPU temperature to the cooler**. It also sets the **RGB lighting**
(colour, brightness, effects; experimental, see [Lighting](#lighting-rgb)) from the same service
and the same GUI.

Single Python 3 file, standard library only, talks to `/dev/hidraw*`. The service and the
command line have **no third-party dependencies**. The optional GUI needs PySide6
(see [GUI](#gui-optional)).

> **Disclaimer:** this is an **unofficial** project. It is **not affiliated with, endorsed
> by, or supported by Gigabyte**. The protocol was worked out from USB traffic and tested on
> one WATERFORCE X 360. Wrong settings can make a CPU overheat. **Use it at your own risk**;
> there is no warranty (see the "no warranty" clause of the license).

### Supported hardware

| cooler | USB id | status |
|--------|--------|--------|
| Gigabyte AORUS WATERFORCE X 360 | `1044:7a4d` | **tested** (3 fans, CachyOS, Linux 7.3) |
| AORUS WATERFORCE X 240 / 280 | `1044:7a4d` (expected) | untested: same protocol expected, reports welcome |

Other AORUS coolers (for example the WATERFORCE II series) use different devices and are
not supported. The LCD screen of the cooler is not supported (out of scope).

### Features

- Sends the real CPU temperature to the cooler (the cooler's fan/pump curves need it; see
  below) from a sandboxed systemd service with a watchdog.
- Reads fan rpm, pump rpm and liquid temperature; sets fan modes; pump limited to the known
  presets (no custom pump curves).
- Safety fallbacks: a high temperature when the CPU sensor fails or the service stops, fan
  mode 4 on a liquid alarm or a liquid sensor fault, glitch-filtered liquid readings.
- RGB lighting (experimental; verified on the radiator fan rings): static colour, brightness,
  off, flash, double flash, pulse, colour cycle and the cooler's own rainbow wave. Effects run
  inside the service, so they keep going when the GUI is closed, and the last setting comes
  back after a restart (see
  [Lighting](#lighting-rgb)). Lighting never delays the cooling: it only gets the device when
  the cooling loop does not need it.
- Optional tray icon and window (PySide6) in 12 languages: a monitor tab and a Lighting
  tab. Apart from lighting requests it never sends anything.
- No third-party dependencies for the service and the command line.

### Screenshots

| | |
|---|---|
| ![Normal operation](docs/screenshots/en-light-ok.png) | ![Service stopped](docs/screenshots/en-dark-stopped.png) |
| ![Liquid alarm, Arabic, right-to-left](docs/screenshots/ar-light-liquid.png) | ![Sensor fault, German](docs/screenshots/de-dark-sensor.png) |
| ![Lighting tab, static colour](docs/screenshots/en-light-lighting-static.png) | ![Lighting tab, rainbow wave preview](docs/screenshots/en-dark-lighting-rainbow.png) |

The Lighting tab screenshots show the GUI's own preview drawing, not a photo or capture of the
cooler.

All states and the Lighting tab, light and dark, in several languages: [`docs/screenshots/`](docs/screenshots/).

### The one thing you must know

The cooler's fan and pump curves follow a temperature that **the computer must send** to it
(report `0xE0`, every ~2 s). The cooler has no CPU sensor of its own.

- **The cooler keeps the last temperature it received.** It does not fall back to a default
  value (measured: no change for 30 s after the last report, see `docs/MEASUREMENTS.md`).
- On Linux nothing sends that report, so the cooler behaves as if the CPU were at ~27–30 °C
  forever: **the fans and pump do not speed up under load.**
- So the **service is required**, not optional. It sends the real CPU temperature every 2 s.
  When it stops — `systemctl stop`/`restart`, crash, killed, watchdog — it leaves **90 °C**
  (the daemon on SIGTERM, then `ExecStopPost`), so the cooler is never left holding a low
  value.
- **One narrow exception:** a *clean* stop while the **whole system is shutting down or
  rebooting** (`systemctl is-system-running` answers `stopping`) leaves the **real CPU
  temperature + 5 °C** instead (never below the real value). Why: after a reboot nothing
  updates the cooler until the service starts again (~30 s into the boot), and a held
  90 °C runs the fans at full speed through the whole boot. If the state cannot be read
  (error, 2 s timeout), the stop was not clean (kill, crash, watchdog), or the CPU sensor
  is unreadable, it is 90 °C. The daemon and `ExecStopPost` make the same decision, so the
  last write agrees with the first.

About the `0xE0` report: only **byte 3 (the temperature) is understood**. Bytes 4 to 11
are **copied unchanged from a Windows USB capture; their meaning is unknown** (guesses:
GPU temperature, CPU clock, CPU load, power). The cooler worked correctly with them on the
test machine, but this is not guaranteed for other firmware versions.

### Install (recommended: system service)

The system service starts at boot, before anyone logs in, keeps running at the login
screen and after logout, and gets access to the cooler through its own `waterforce`
group, so it never loses access when a session ends. Run from the project folder:

```
# get the code
git clone https://github.com/aynmen/aorus-waterforce-linux.git
cd aorus-waterforce-linux

# 0. only if you used the old user service: stop and disable it first
#    (otherwise skip this line)
systemctl --user disable --now waterforce.service

# 1. system user and group "waterforce"
sudo install -Dm644 sysusers/waterforce.conf /etc/sysusers.d/waterforce.conf
sudo systemd-sysusers

# 2. udev rule: group "waterforce" (the service) + uaccess (you, for the command-line tool)
sudo install -Dm644 udev/70-waterforce.rules /etc/udev/rules.d/70-waterforce.rules
sudo udevadm control --reload
sudo udevadm trigger --action=add --subsystem-match=hidraw

# 3. the program and the service
sudo install -Dm755 waterforce.py /usr/local/bin/waterforce.py
sudo install -Dm644 systemd/waterforce.service /etc/systemd/system/waterforce.service
sudo systemctl daemon-reload
sudo systemctl enable --now waterforce.service

# 4. check
systemctl status waterforce
journalctl -u waterforce -f
python3 waterforce.py status        # as your user (uaccess)

# 5. optional, to change the RGB lighting (GUI or `waterforce.py rgb`) as your user:
#    join the group "waterforce", then log out and back in
sudo usermod -aG waterforce $USER
```

The service runs as the unprivileged user `waterforce` in a sandbox (no capabilities,
read-only system, only hidraw devices allowed, no network). `Type=notify` with
`WatchdogSec=10`, `Restart=always`, `RestartSec=1`. It writes its state every second to
`/run/waterforce/status.json` (readable by everyone) for the GUI. It listens for lighting
requests on `/run/waterforce/control.sock` (mode 0660, group `waterforce`) and keeps the last
lighting setting in `/var/lib/waterforce/lighting.json` (`StateDirectory=`).

**Upgrading** (from the new source folder):

- The program: `sudo install -Dm755 waterforce.py /usr/local/bin/waterforce.py` (user
  service: `install -Dm755 waterforce.py ~/.local/bin/waterforce.py`).
- The unit file, if it changed (it did in 0.6.0: `StateDirectory=`):
  `sudo install -Dm644 systemd/waterforce.service /etc/systemd/system/waterforce.service` and
  `sudo systemctl daemon-reload`. With the **user service** instead:
  `install -Dm644 systemd/user/waterforce.service ~/.config/systemd/user/waterforce.service`
  and `systemctl --user daemon-reload`.
- Then `sudo systemctl restart waterforce` (user service: `systemctl --user restart waterforce`).
- If you use the GUI, install its files again, including `gui/lighting_client.py` (new in
  0.6.0) and the translations; see the install commands in [GUI (optional)](#gui-optional).
- Coming from a version before 0.6.0: to change the lighting from the GUI or with
  `waterforce.py rgb --apply`, join the group `waterforce` (step 5 above:
  `sudo usermod -aG waterforce $USER`, then log out and back in). Not needed with the user
  service, whose socket belongs to your user.

Undo (back to the user service):

```
sudo systemctl disable --now waterforce.service
sudo rm /etc/systemd/system/waterforce.service /usr/local/bin/waterforce.py
sudo systemctl daemon-reload
sudo install -Dm644 udev/70-waterforce-user-only.rules /etc/udev/rules.d/70-waterforce.rules
sudo udevadm control --reload
sudo udevadm trigger --action=add --subsystem-match=hidraw
sudo rm /etc/sysusers.d/waterforce.conf
sudo userdel waterforce
install -Dm755 waterforce.py ~/.local/bin/waterforce.py
install -Dm644 systemd/user/waterforce.service ~/.config/systemd/user/waterforce.service
systemctl --user daemon-reload
systemctl --user enable --now waterforce.service
```

#### Alternative: user service (not recommended)

`systemd/user/waterforce.service` with `udev/70-waterforce-user-only.rules` (no sudo for
the service itself, sudo once for the udev rule). Limits: it starts only when you log in,
so after a reboot the cooler keeps the 90 C it got at shutdown (loud fans) until login;
and when the session ends logind removes the device permission, so the `ExecStopPost`
safety send fails (the main process still sends 90 C through its open handle).

### What the daemon does (`waterforce.py daemon --apply`)

- At start: sends the real CPU temperature immediately, then checks the modes. It expects
  **fan mode 1** (the stored curve, follows the temperature) and **pump preset 0** (follows
  the temperature). If a mode is different it prints a warning and sets it. Add
  `--no-set-modes` to `ExecStart` to never change any mode.
- Every 2 s: reads the CPU package temperature (Intel `coretemp` "Package id 0", AMD
  `k10temp`/`zenpower` "Tctl") and sends it.
- Safety:
  - CPU sensor unreadable → sends 90 °C; after 3 failed readings also fan mode 4 (full
    speed), back to mode 1 when the sensor works again.
  - Liquid ≥ 45 °C for **5 plausible readings in a row** (~5 s) → fan mode 4 until it is
    below 40 °C (critical message in the journal). A liquid reading is ignored (and its raw
    bytes logged) if it is above 100 °C or more than 4 °C away from the last accepted one:
    the cooler sends wrong values in pairs, some of them between 45 and 100 (47, 64). At
    start the first reading is accepted only after 3 close readings in a row.
  - No plausible liquid reading for 30 s → "liquid sensor fault" (critical) and fan mode 4
    as a precaution, until 3 close readings arrive again.
  - Fan or pump at 0 rpm → critical message in the journal.
  - Cooler unplugged / not answering → keeps retrying.
  - On stop → sends 90 °C; only a clean stop during system shutdown/reboot sends real + 5 °C
    (see above).
  - With `--no-set-modes` it never changes modes; only the 90 °C fallbacks remain.

### Lighting (RGB)

The lighting protocol was worked out from USB captures of Gigabyte Control Center
(`docs/rgb/RGB_PROTOCOL.md`). Only two commands are ever sent for lighting:

- `99 cd RR GG BB`: show this colour now. Brightness is applied on the computer, like GCC
  does it: `channel × brightness / 100`, rounded down. The default is **80 %**, GCC's
  default (so `FF0000` goes out as `cc 00 00`).
- `99 c9 …`: firmware mode. Only the two frames GCC was seen sending are used:
  `99 c9 08 64 09 cc cc` (rainbow wave, run by the cooler itself) and `99 c9 01 64 0a cc`
  (back to direct colour; sent once before the first colour after start, after a reconnect
  and after rainbow wave).

| effect | how |
|--------|-----|
| static | one `99 cd` frame |
| off | `99 cd 00 00 00` |
| flash | colour 0.315 s, then dark until 1.345 s (GCC timing) |
| double flash | colour 0.33 s, dark 0.31 s, colour 0.31 s, dark 1.23 s |
| pulse | 24 steps of 0.2415 s, 10 % … 100 % … 0 % (always up to full brightness, like GCC) |
| colour cycle | red → yellow → green → cyan → blue → magenta, 10 steps of 0.297 s each |
| rainbow wave | firmware mode `08` (speed and brightness cannot be set yet) |

Flash, double flash, pulse and colour cycle are streamed by the service, as GCC does, at GCC's
default speed. **How it fits with cooling:** every write to the cooler goes through one lock.
The cooling loop waits for it, with a time limit, and comes first. The lighting thread
waits at most 50 ms. If the cooling loop is waiting or busy, the lighting thread skips its
frame instead of queueing behind it. A status request and its reply are never split by a
lighting frame. Two lighting frames are always at least 50 ms apart. The fan/pump safety
logic is unchanged.

**Lighting support is experimental.** What has been checked on real hardware so far (one
WATERFORCE X 360, Linux, hidraw, with the service running):

- Verified: `99 cd RR GG BB` frames, resent every 0.3 s for 10 s, set the **three radiator
  fan rings** to red, green, blue and white. Every write was a full 6144-byte report and
  the fans, pump and liquid readings were not affected.
- Verified: the report layout. The device's HID report descriptor uses report ID `0x99`
  with 6144-byte output reports, which is what is sent.
- Not lighting: the round screen on the **pump head** is an LCD, which the lighting commands
  do not control. Only the fan rings are confirmed.
- Not settled: whether **one** `99 cd` frame is enough (a single frame showed no visible
  change once, but the previous colour was not known), and whether `99 c9 01 64 0a cc` is
  needed first.
- Only tested against the fake device: off, flash, double flash, pulse, colour cycle,
  rainbow wave, the brightness scaling, the control socket and the GUI's Lighting tab.

**Not known yet** (not offered): the meaning of the `99 c9` bytes after the mode number,
firmware modes other than `01` and `08`, firmware speed/brightness, GCC's speed setting for
the streamed effects. Lighting is never touched until you set it once; after that the
service restores the last setting at start.

```
waterforce.py rgb color FF0000 [--brightness 80] [--apply]
waterforce.py rgb effect flash|dflash|pulse|cycle|rainbow [--color RRGGBB] [--brightness N] [--apply]
waterforce.py rgb off [--apply]
waterforce.py rgb get
```

Without `--apply` this is a dry run: it prints the frames and sends nothing. With `--apply`
the request goes to the running service, if your user is in the `waterforce` group
(`sudo usermod -aG waterforce $USER`, then log out and back in). `--direct` writes to hidraw
from the command line itself, without the service; with `--direct` only `99 cd`/`99 c9`
frames are sent, with no status query (effects run until Ctrl+C or `--seconds`).
`--fake-device` (before the subcommand: `waterforce.py --fake-device rgb … --direct --apply`)
uses an in-memory cooler that only prints the frames.

The socket protocol is one JSON line per connection:
`{"v":1,"op":"get"}` or `{"v":1,"op":"set","lighting":{"effect":"static","color":"FF0000","brightness":80}}`.
Requests are checked strictly (unknown fields are refused), at most 1024 bytes, and must
arrive within 1 s. There is no request for fans, pump or temperature.

### GUI (optional)

A tray icon (green / orange / red, numbers in the tooltip) and a window. At the top, for
every tab: the state of the service. Below it, two tabs:

- **Fans & Pump:** CPU and liquid temperature, fan and pump speed, and a 5-minute chart.
- **Lighting:** a drawing of the cooler (pump head, tubes, radiator, three fans) whose rings show
  the lighting the service is running. Effects are animated in the drawing with GCC's timings.
  The drawing is made by the GUI itself, sends nothing, and only approximates the real LEDs.
  The lit ring drawn around the pump head is only an illustration: on the cooler the round
  screen on the pump head is an LCD, which the lighting commands do not control. Only the fan
  rings are confirmed.
  Next to it: effect buttons (static, pulse, flash, double flash, colour cycle, rainbow wave,
  off), 8 preset colours plus *Custom…*, brightness (disabled for pulse and rainbow wave, with
  the reason shown) and *Turn off*.

At the bottom: the service line and a **Copy diagnostic report** button. The GUI
reads the status file that the service rewrites every second (`/run/waterforce/status.json`,
mode 0644; for the user service `$XDG_RUNTIME_DIR/waterforce/status.json`). It never opens
`/dev/hidraw*` and never writes files of its own. The only thing it sends is a lighting
request to the service's socket, through `gui/lighting_client.py`, which cannot build any other
request. Without permission for the socket, the Lighting tab shows the `usermod` command
above. If the status file is missing or older than 5 seconds the window turns red:
*"Service stopped: the cooler keeps the last value it received, so cooling may not be safe
under load"*, with the commands to start it and to see why it stopped.

- **Dependency (GUI only):** PySide6 / Qt 6. Arch/CachyOS: `sudo pacman -S pyside6`;
  elsewhere `pip install --user PySide6`. The service and the command line do not need it.
- **Look:** follows the desktop's light/dark scheme and accent colour; Breeze style on KDE
  (Fusion elsewhere); system fonts only. The status colours are the only decoration.
- **Languages:** English, Arabic, Turkish, and — **needing review by a native speaker** —
  Russian, Spanish, French, German, Portuguese (Brazil), Chinese (Simplified), Japanese,
  Hindi, Persian. **English by default** (the system language is not used); choose another
  one in *Settings…* (kept for the next start), or for one run with `--lang ar`. Missing
  strings fall back to English. Arabic and Persian are fully right-to-left (the chart's time
  axis stays left-to-right). °C or °F. Logs, service messages, the command line and the
  diagnostic report stay in English. See `gui/i18n/README.md` to help translate.
- **Screenshots:** `docs/screenshots/` (`<lang>-<light|dark>-<state>.png`, e.g.
  `docs/screenshots/ar-dark-stopped.png`; Lighting tab: `<lang>-<light|dark>-lighting-<effect>.png`).

Preview the whole GUI without a cooler, from the project folder (two terminals). The fake
service only prints the frames it would send:

    mkdir -p /tmp/wf-preview
    python3 waterforce.py --fake-device daemon --apply --status-file /tmp/wf-preview/status.json \
        --lighting-file /tmp/wf-preview/lighting.json
    python3 gui/waterforce_gui.py --show --no-tray --status-file /tmp/wf-preview/status.json

Try it with a fake status (no service, no cooler needed):

    python3 tools/fake_status.py ok --path /tmp/wf-status.json --follow &
    python3 gui/waterforce_gui.py --show --status-file /tmp/wf-status.json

Install for everyone, with autostart of the tray icon for your user (run these yourself):

    sudo pacman -S pyside6
    sudo install -d /usr/local/share/waterforce/gui/i18n
    sudo install -m644 gui/waterforce_gui.py gui/lighting_client.py /usr/local/share/waterforce/gui/
    sudo install -m644 gui/i18n/*.qm /usr/local/share/waterforce/gui/i18n/
    install -Dm644 gui/waterforce-gui.desktop ~/.config/autostart/waterforce-gui.desktop

The service must be the new version (it writes the status file) and its unit needs
`RuntimeDirectoryMode=0755` (already in `systemd/waterforce.service`). Undo:
`rm ~/.config/autostart/waterforce-gui.desktop; sudo rm -r /usr/local/share/waterforce/gui`.

### Commands

Writes are a **dry run by default**: they print the packet and send nothing unless you add
`--apply`.

```
waterforce.py list | info | status | monitor | modes
waterforce.py curve fan|pump            # stored curve (0xD9)
waterforce.py set-mode fan 6 [--apply]  # fan modes 0 1 2 4 5 6
waterforce.py set-mode pump 0 [--apply] # pump presets 0 1 4 only
waterforce.py host-temp [--apply] [--once] [--quiet]
waterforce.py daemon [--apply] [--no-set-modes] [--verbose] [--control-socket PATH] [--lighting-file PATH]
waterforce.py safe-temp [--apply]       # send 90 C once
waterforce.py rgb color|effect|off|get  # ring lighting, see "Lighting (RGB)"
waterforce.py --fake-device …           # no hardware: frames are printed, replies are made up
```

### Fan modes (measured on a WATERFORCE X 360, liquid 20 °C)

| mode | behaviour |
|------|-----------|
| 1 | stored curve (see `curve fan`), follows the host temperature: 41 % at 27 °C, 84 % at 60 °C |
| 6 | 34 % (~880 rpm) at idle, quietest |
| 0 | 61 % (~1650 rpm) at idle |
| 5 | 80 % (~2150 rpm) at idle |
| 2 | 100 % (~2550 rpm) at idle |
| 4 | 100 % (~2550 rpm), full speed |

Modes 0, 2, 4, 5, 6 were measured at idle only; whether they follow the temperature is not
known. Mode 7 is not offered (meaning unknown). The rpm tables inside the vendor software
do not match the real behaviour.

Pump: preset 0 follows the temperature (65 % at 27 °C, 88 % at 60 °C). Presets 1 and 4
have **not been tested** from Linux. The tool only allows presets 0, 1, 4 and never sends a
custom pump curve: a slow or stopped pump overheats the CPU.

### Kernel driver

Linux has a read-only hwmon driver, `gigabyte_waterforce` (fan rpm, pump rpm, coolant
temperature in `sensors`). It controls nothing, and it works fine together with this tool.

### Files

- `waterforce.py` — the tool and daemon
- `systemd/waterforce.service` — systemd system service (recommended)
- `systemd/user/waterforce.service` — systemd user service (alternative)
- `sysusers/waterforce.conf` — the `waterforce` system user and group
- `udev/70-waterforce.rules` — device permissions (group `waterforce` + uaccess)
- `udev/70-waterforce-user-only.rules` — device permissions for the user service only
- `docs/PROTOCOL.md` — protocol notes
- `docs/MEASUREMENTS.md` — measurements and what is still **not** measured
- `tools/usbpcap_dump.py` — prints the cooler traffic from a USBPcap capture
- `tools/loadtest.py` — 6-minute load test of the running service (sends nothing to the cooler)
- `tools/framecompare.py` — compares the logged bad status frames with normal ones (listens only, sends nothing)
- `docs/rgb/RGB_PROTOCOL.md` — the RGB protocol, decoded from GCC captures, and its open points
- `docs/rgb/HANDOFF.md`, `docs/rgb/wf_rgb.py` — notes and a standalone reference sender from the
  capture work (not used by the tool)
- `tests/test_offline.py` — offline tests, no hardware: `python3 -m unittest discover -s tests -v`
- `tests/test_rgb.py` — lighting tests against the fake device (frames, effects, lock priority, socket)
- `gui/waterforce_gui.py` — optional GUI (PySide6): monitor + lighting
- `gui/lighting_client.py` — the GUI's only way to send anything: lighting requests to the service
- `gui/i18n/` — GUI translations (`.ts` sources, `.qm` built files, `update.sh`)
- `gui/waterforce-gui.desktop` — XDG autostart entry for the tray icon
- `tools/fake_status.py` — writes a fake status file to try the GUI without the service
- `tools/gui_screenshots.py` — headless screenshots + layout check → `docs/screenshots/`
- `tests/test_gui.py` — GUI tests (skipped when PySide6 is missing)

### Contributing

Contributions are welcome: bug reports, tests on other WATERFORCE X models, and above all
**reviews of the GUI translations** (Russian, Spanish, French, German, Portuguese (Brazil),
Chinese, Japanese, Hindi and Persian still need a native speaker; see `gui/i18n/README.md`).

- **Bug reports:** include the GUI's *Copy diagnostic report* text, or
  `python3 waterforce.py info`, `python3 waterforce.py status` and
  `journalctl -u waterforce -n 100`.
- **Code:** Python 3 standard library only for `waterforce.py` (PySide6 only in `gui/`).
  Run the tests before sending a change; they need no hardware:
  `python3 -m unittest discover -s tests -v`.
- **Safety rules:** do not add commands that were not observed from the vendor software,
  never add custom pump curves, keep writes as a dry run unless `--apply` is given, and do
  not weaken the fallbacks (90 °C on stop/sensor failure, the hard limits, the liquid alarm).
  Lighting sends only `99 cd` and the two known `99 c9` frames, always on the low-priority
  side of the I/O lock.
- **Protocol work:** write your own code. Do not submit vendor code, decompiled code, or
  USB captures that contain other devices' data.

### License

MIT, see `LICENSE`. "AORUS", "WATERFORCE" and "Gigabyte" are trademarks of their
owner, used here only to name the supported hardware.
