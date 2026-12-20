# waterforce — Linux control for AORUS WATERFORCE X AIO coolers

An unofficial Linux tool for the Gigabyte **AORUS WATERFORCE X 240 / 280 / 360** AIO liquid
coolers (USB `1044:7a4d`). It replaces the parts of Gigabyte Control Center (Windows only)
that matter for cooling: reading the status, choosing the fan mode, and — most important —
**feeding the CPU temperature to the cooler**.

Single Python 3 file, standard library only, talks to `/dev/hidraw*`. The service and the
command line have **no third-party dependencies**. The optional monitor GUI needs PySide6
(see [GUI](#gui-optional-monitor-only)).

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
- Optional tray icon and monitor window (PySide6), read-only, in 12 languages.
- No third-party dependencies for the service and the command line.

### Screenshots

| | |
|---|---|
| ![Normal operation](docs/screenshots/en-light-ok.png) | ![Service stopped](docs/screenshots/en-dark-stopped.png) |
| ![Liquid alarm, Arabic, right-to-left](docs/screenshots/ar-light-liquid.png) | ![Sensor fault, German](docs/screenshots/de-dark-sensor.png) |

All states, light and dark, in several languages: [`docs/screenshots/`](docs/screenshots/).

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
git clone https://github.com/aynmen/waterforce-linux.git
cd waterforce-linux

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
```

The service runs as the unprivileged user `waterforce` in a sandbox (no capabilities,
read-only system, only hidraw devices allowed, no network). `Type=notify` with
`WatchdogSec=10`, `Restart=always`, `RestartSec=1`. It writes its state every second to
`/run/waterforce/status.json` (readable by everyone) for the GUI. After updating `waterforce.py`, repeat
`sudo install -Dm755 waterforce.py /usr/local/bin/waterforce.py` and
`sudo systemctl restart waterforce`.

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

### GUI (optional, monitor only)

A tray icon (green / orange / red, numbers in the tooltip) and a window with the state, CPU
and liquid temperature, fan and pump speed, a 5-minute chart, the service line and a
**Copy diagnostic report** button. It **only reads** the status file that the service
rewrites every second (`/run/waterforce/status.json`, mode 0644; for the user service
`$XDG_RUNTIME_DIR/waterforce/status.json`). It never opens `/dev/hidraw*` and never sends
anything to the cooler. If the file is missing or older than 5 seconds the window turns red:
*"Service stopped: the cooler keeps the last value it received, so cooling may not be safe
under load"*, with the commands to start it and to see why it stopped.

- **Dependency (GUI only):** PySide6 / Qt 6. Arch/CachyOS: `sudo pacman -S pyside6`;
  elsewhere `pip install --user PySide6`. The service and the command line do not need it.
- **Look:** follows the desktop's light/dark scheme and accent colour; Breeze style on KDE
  (Fusion elsewhere); system fonts only. The status colours are the only decoration.
- **Languages:** English, Arabic, Turkish, and — **needing review by a native speaker** —
  Russian, Spanish, French, German, Portuguese (Brazil), Chinese (Simplified), Japanese,
  Hindi, Persian. Picked from the system language, or by hand in *Settings…*; missing
  strings fall back to English. Arabic and Persian are fully right-to-left (the chart's time
  axis stays left-to-right). °C or °F. Logs, service messages, the command line and the
  diagnostic report stay in English. See `gui/i18n/README.md` to help translate.
- **Screenshots:** `docs/screenshots/` (`<lang>-<light|dark>-<state>.png`, e.g.
  `docs/screenshots/ar-dark-stopped.png`).

Try it with a fake status (no service, no cooler needed):

    python3 tools/fake_status.py ok --path /tmp/wf-status.json --follow &
    python3 gui/waterforce_gui.py --show --status-file /tmp/wf-status.json

Install for everyone, with autostart of the tray icon for your user (run these yourself):

    sudo pacman -S pyside6
    sudo install -d /usr/local/share/waterforce/gui/i18n
    sudo install -m644 gui/waterforce_gui.py /usr/local/share/waterforce/gui/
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
waterforce.py daemon [--apply] [--no-set-modes] [--verbose]
waterforce.py safe-temp [--apply]       # send 90 C once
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
- `tests/test_offline.py` — offline tests, no hardware: `python3 -m unittest discover -s tests -v`
- `gui/waterforce_gui.py` — optional monitor GUI (PySide6), reads the status file only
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
- **Protocol work:** write your own code. Do not submit vendor code, decompiled code, or
  USB captures that contain other devices' data.

### License

MIT, see `LICENSE`. "AORUS", "WATERFORCE" and "Gigabyte" are trademarks of their
owner, used here only to name the supported hardware.
