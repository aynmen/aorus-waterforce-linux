#!/usr/bin/env python3
"""Write a FAKE waterforce status file, to try the GUI without the service or the cooler.
Touches nothing but the file it is given; never opens /dev/hidraw*.

usage: fake_status.py STATE --path FILE [--follow]
  STATE: ok | liquid | sensor | missing | stopping | stopped
         (stopped = a status file 60 s old, as left behind by a stopped service)
  --follow: rewrite it every second (with small changes) until Ctrl+C

then:  python3 gui/waterforce_gui.py --show --status-file FILE
The default path is never /run/waterforce (that belongs to the real service).
"""
import argparse
import json
import math
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import waterforce as wf  # noqa: E402  (constants only, nothing is sent)

STATES = ("ok", "liquid", "sensor", "missing", "stopping", "stopped")


def fake(state, t=None, phase=0.0):
    t = time.time() if t is None else t
    wob = math.sin(phase)
    d = {
        "schema": 1, "version": wf.__version__, "time": round(t, 2), "state": "ok",
        "cpu_temp_c": round(41 + 3 * wob, 1), "sent_temp_c": 35, "liquid_temp_c": 27,
        "fan_rpm": int(1180 + 40 * wob), "fan_duty": 43, "pump_rpm": 2150, "pump_duty": 65,
        "fan_mode": 1, "pump_mode": 0, "cpu_sensor_ok": True, "liquid_sensor_fault": False,
        "liquid_alarm": False, "fan_forced_mode4": False, "device": "/dev/hidraw7",
        "limits": {"liquid_alarm_c": wf.LIQUID_ALARM_C, "liquid_clear_c": wf.LIQUID_CLEAR_C,
                   "fallback_temp_c": wf.FALLBACK_TEMP_C},
        "warnings": [],
        "lighting": {"effect": "static", "color": "FF5A00", "brightness": 80, "error": None},
    }
    w = lambda ago, level, msg: {"time": round(t - ago, 1), "level": level, "message": msg}  # noqa: E731
    if state == "liquid":
        d.update(state="liquid-alarm", cpu_temp_c=88.0, sent_temp_c=93, liquid_temp_c=46, fan_rpm=2440,
                 fan_duty=100, pump_rpm=4980, pump_duty=154, fan_mode=4, liquid_alarm=True, fan_forced_mode4=True)
        d["warnings"] = [w(9, "warn", f"liquid 46 C >= 45 C (reading {k} of 5)") for k in range(1, 5)] + \
                        [w(5, "crit", "liquid 46 C >= 45 C (5 plausible readings in a row)")]
    elif state == "sensor":
        d.update(state="sensor-fault", liquid_temp_c=None, fan_rpm=2430, fan_duty=100, fan_mode=4,
                 liquid_sensor_fault=True, fan_forced_mode4=True)
        d["warnings"] = [w(40, "warn", "ignored implausible liquid reading 223 C, first 16 bytes "
                                       "99da5e04007b0800294125fa00df0000 (> 100 C)"),
                         w(31, "crit", "liquid sensor fault? 5 implausible readings in a row; fan mode 4 if this lasts 30 s"),
                         w(5, "crit", "liquid sensor fault: no plausible liquid reading for 30 s; "
                                      "fan mode 4 as a precaution until 3 close readings")]
    elif state == "missing":
        d.update(state="cooler-missing", liquid_temp_c=27, fan_rpm=None, fan_duty=None, pump_rpm=None,
                 pump_duty=None, fan_mode=None, pump_mode=None, device=None)
        d["warnings"] = [w(3, "warn", "cooler error: OSError: cooler not found; closing and re-discovering")]
    elif state == "stopping":
        d.update(state="shutting-down")
    elif state == "stopped":
        d.update(state="shutting-down", time=round(t - 60, 2))
    return d


def write(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("state", choices=STATES)
    ap.add_argument("--path", required=True, help="file to write (not the real /run/waterforce/status.json)")
    ap.add_argument("--follow", action="store_true", help="rewrite every second until Ctrl+C")
    a = ap.parse_args()
    if os.path.abspath(a.path).startswith("/run/waterforce/"):
        sys.exit("refusing to write into /run/waterforce: that file belongs to the real service")
    os.makedirs(os.path.dirname(os.path.abspath(a.path)), exist_ok=True)
    phase = 0.0
    while True:
        write(a.path, fake(a.state, phase=phase))
        if not a.follow:
            print(f"wrote fake '{a.state}' status to {a.path}")
            return
        phase += 0.3
        try:
            time.sleep(1)
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
