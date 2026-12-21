#!/usr/bin/env python3
"""
waterforce.py - Linux tool for Gigabyte AORUS WATERFORCE X AIO coolers
(USB 1044:7a4d), talking to the cooler through /dev/hidraw*.

Written from the observed USB HID protocol (own implementation, no vendor code).
No third-party dependencies (Python 3 standard library only).

SAFETY MODEL
  * read-only commands (info, status, modes, curve, monitor) are always safe.
  * write commands (set-mode, save) only PRINT the packet unless you pass --apply.
  * pump modes are restricted to the three known presets (0, 1, 4).
  * never lower the pump below its presets: a stalled/slow pump overheats the CPU.

SETUP
  Recommended: the systemd SYSTEM service (starts at boot, before login). Files:
  sysusers/waterforce.conf, udev/70-waterforce.rules, systemd/waterforce.service.
  The install and undo commands are in README.md. The udev rule gives the service's
  "waterforce" group access and (uaccess) the logged-in user, for this command-line tool.

USAGE
  waterforce.py list
  waterforce.py info
  waterforce.py status
  waterforce.py monitor
  waterforce.py modes
  waterforce.py curve fan|pump
  waterforce.py set-mode fan 6            # dry run: prints the packet only
  waterforce.py set-mode fan 6 --apply    # really sends it
  waterforce.py set-mode fan 6 --apply --save
  waterforce.py host-temp                 # dry run: shows the CPU temp and the packet
  waterforce.py host-temp --apply         # send the CPU temp to the cooler every 2 s
  waterforce.py rgb color FF0000          # dry run: prints the RGB frames only
  waterforce.py rgb color FF0000 --apply  # through the running service (group "waterforce")
  waterforce.py rgb effect pulse --color 00FF00 --apply
  waterforce.py --fake-device rgb effect cycle --direct --apply   # no hardware: frames printed

HOST TEMPERATURE
  The cooler's fan and pump curves follow a temperature that the host must send
  (report 0xE0). Without it they behave as if the CPU stayed at ~27-30 C, i.e. they do
  not react to load. Keep `host-temp --apply` running (or use the systemd service).
"""
import argparse
import collections
import contextlib
import json
import glob
import math
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

VID, PID = 0x1044, 0x7A4D
REPORT_ID = 0x99
OUT_LEN = 6144          # output report size seen on the wire
IN_LEN = 256            # input report size seen on the wire

# command bytes (second byte of every report)
CMD_MODEL = 0xDE
CMD_FANQTY = 0xC7
CMD_STATUS = 0xDA
CMD_MODES = 0xDD
CMD_CURVE = 0xD9
CMD_SET_MODE = 0xE5
CMD_SAVE = 0xB6
CMD_HOST_DATA = 0xE0
CMD_RGB_COLOR = 0xCD    # 99 cd RR GG BB: ring colour, already scaled by brightness (docs/rgb/RGB_PROTOCOL.md)
CMD_RGB_MODE = 0xC9     # 99 c9 MM ...: firmware lighting mode (only the two frames below are sent)

TYPE_FAN, TYPE_PUMP = 1, 2   # observed: e5 01 xx -> fan, e5 02 xx -> pump

# Host report 0xE0 (verified on hardware, see docs/MEASUREMENTS.md): byte 3 is the
# temperature the cooler feeds into its fan and pump curves. Without it the cooler acts
# as if the CPU stayed at ~27-30 C. Bytes 4..11 are unknown; they are kept as seen in an
# idle Windows capture.
HOST_DATA_SUB = 0x01
HOST_DATA_TAIL = (0x1C, 0x02, 0x03, 0x14, 0x1D, 0x00, 0x02, 0x08)
HOST_INTERVAL_S = 2.0
__version__ = "0.6.0"
STATUS_FILE = "/run/waterforce/status.json"   # daemon: state for the GUI (read-only for others)
STATUS_WRITE_S = 1.0     # daemon: rewrite the status file this often
STATUS_WARNINGS = 5      # daemon: last warnings/critical messages kept in the status file
RECENT_WARNINGS = collections.deque(maxlen=STATUS_WARNINGS)   # filled by log()
FALLBACK_TEMP_C = 90     # sent when the CPU sensor cannot be read: fans/pump go fast
SHUTDOWN_EXTRA_C = 5     # clean stop during system shutdown/reboot only: real + this instead of 90
STATE_QUERY_TIMEOUT_S = 2.0  # longest wait for `systemctl is-system-running` (then: 90 C)
SENSOR_FAIL_LOOPS = 3    # daemon: after this many unreadable CPU readings, force fan mode 4
LIQUID_ALARM_C = 45      # daemon: at/above this liquid temperature force fan mode 4 ...
LIQUID_CLEAR_C = 40      # ... until the liquid is back below this
LIQUID_ALARM_READS = 5   # ... but only after this many plausible readings in a row at/above it
LIQUID_PLAUSIBLE_C = 100 # liquid readings above this are ignored (119..240 C glitches seen)
LIQUID_JUMP_C = 4        # ... and so is a reading more than this from the last accepted one
LIQUID_START_READS = 3   # no accepted reading yet (start, or after a fault): need this many close ones
LIQUID_FAULT_READS = 5   # this many ignored readings in a row -> 'sensor fault?' message
LIQUID_FAULT_S = 30      # no accepted reading for this long -> sensor fault: fan mode 4 as a precaution
STATUS_LOG_S = 60        # daemon: log one status line every 60 s
DAEMON_TICK_S = 0.5      # daemon: read the CPU sensor this often; a rise is sent at once
STATUS_EVERY_S = 1.0     # daemon: ask the cooler for status this often
# Temperature filter (TempFilter). Rises are sent at once, drops only after a hold time, to
# stop the fan from hunting. HARD LIMITS (enforce_limits) are applied last, always:
#   sent >= real - 8; real >= 60: sent >= real; real >= 75: sent >= real + 5.
LIMIT_BELOW_C = 8        # hard: never more than this below the real temperature
LIMIT_EXACT_FROM_C = 60  # hard: from here on never below the real temperature
LIMIT_PLUS5_FROM_C = 75  # hard: from here on at least real + LIMIT_PLUS_C
LIMIT_PLUS_C = 5
RISE_MARGIN_C = 6        # below 60 C: rise only when real > sent + this, then to real - this (< 8)
RISE_HEADROOM_C = 2      # from 60 C: on a rise, send this much above what the limits require
FALL_MARGIN_C = 4        # follow a drop only when the new value is this much lower ...
FALL_HOLD_S = 10         # ... for this long without interruption

# Descriptions come from measurements on a WATERFORCE X 360 (docs/MEASUREMENTS.md), not
# from the vendor tables (those turned out to be wrong). "idle" = liquid 20 C, host
# temperature ~27 C. Only mode 1 (fan) and preset 0 (pump) were tested against the host
# temperature; for the other modes the response to temperature is NOT measured.
# Mode 7 is deliberately NOT offered: its meaning is unverified (factory table all zeros).
FAN_MODES = {
    0: "mode 0: 61% at idle (~1650 rpm)",
    1: "mode 1: stored curve (see `curve fan`), follows host temp: 41% at 27 C, 84% at 60 C",
    2: "mode 2: 100% at idle (~2550 rpm)",
    4: "mode 4: 100% (~2550 rpm), full speed",
    5: "mode 5: 80% at idle (~2150 rpm)",
    6: "mode 6: 34% at idle (~880 rpm), quietest",
}
PUMP_MODES = {
    0: "preset 0: follows host temp: 65% at 27 C, 88% at 60 C",
    1: "preset 1: NOT measured on Linux (vendor table: flat 2800 rpm)",
    4: "preset 4: NOT measured on Linux (vendor table: flat 3150 rpm, max)",
}
SERVICE_FAN_MODE, SERVICE_PUMP_MODE = 1, 0   # modes the daemon expects (curve-based)
MODEL_NAMES = {0: "WATERFORCE X 240", 1: "WATERFORCE X 280", 2: "WATERFORCE X 360"}


# ----------------------------------------------------------------- packets
def build_report(*cmd_bytes):
    """Command bytes padded with zeros to the full output report length."""
    body = bytes((REPORT_ID,) + tuple(cmd_bytes))
    return body + bytes(OUT_LEN - len(body))


def host_data_bytes(temp_c):
    """Command bytes of the 0xE0 host report for a CPU temperature in C (clamped 0..100)."""
    t = max(0, min(100, int(round(temp_c))))
    return (CMD_HOST_DATA, HOST_DATA_SUB, t) + HOST_DATA_TAIL


def parse_status(r):
    """Reply to CMD_STATUS (0xDA)."""
    return {
        "fan_rpm": r[2] | (r[3] << 8) | (r[4] << 16),
        "pump_rpm": r[5] | (r[6] << 8) | (r[7] << 16),
        "fan_duty": r[8],       # fan % (0..100 seen)
        "pump_duty": r[9],      # NOT a PWM duty: pump speed relative to ~3,230 rpm, goes up to 156
        "liquid_temp_c": r[13],
    }


def parse_modes(r):
    """Reply to CMD_MODES (0xDD). The vendor tool maps a raw 3 to 0."""
    fan, pump = r[2], r[3]
    return {"fan_mode": 0 if fan == 3 else fan, "pump_mode": 0 if pump == 3 else pump,
            "raw": (fan, pump)}


def parse_curve(r):
    """Reply to CMD_CURVE (0xD9): 4 points of (temp C, rpm)."""
    pts = []
    for i in range(4):
        pts.append((r[4 + i * 3], (r[5 + i * 3] << 8) | r[6 + i * 3]))
    return pts


# ----------------------------------------------------------------- device
def find_nodes():
    nodes = []
    for uevent in glob.glob("/sys/class/hidraw/hidraw*/device/uevent"):
        try:
            text = open(uevent).read().upper()
        except OSError:
            continue
        if f"HID_ID=0003:{VID:08X}:{PID:08X}" in text:
            nodes.append("/dev/" + uevent.split("/")[4])
    return sorted(nodes)


CPU_SENSORS = (("coretemp", "Package id 0"), ("k10temp", "Tctl"), ("zenpower", "Tctl"))
HWMON_GLOB = "/sys/class/hwmon/hwmon*"
SENSOR_SEARCH_S = 5.0    # daemon: while the CPU sensor is missing/unreadable, search again this often


def find_cpu_sensor():
    """Path of the hwmon temp*_input for the CPU package (Intel coretemp or AMD), or None."""
    for hw in sorted(glob.glob(HWMON_GLOB)):
        try:
            name = open(hw + "/name").read().strip()
        except OSError:
            continue
        for drv, label in CPU_SENSORS:
            if name != drv:
                continue
            for lab in sorted(glob.glob(hw + "/temp*_label")):
                try:
                    if open(lab).read().strip() == label:
                        return lab[:-len("_label")] + "_input"
                except OSError:
                    pass
    return None


def read_cpu_temp(path):
    """CPU temperature in C, or None if it cannot be read or looks wrong."""
    if not path:
        return None
    try:
        t = int(open(path).read().strip()) / 1000.0
    except (OSError, ValueError):
        return None
    return t if 1 <= t <= 125 else None


IO_TIMEOUT_S = 2.0       # longest wait for one open/write on hidraw before giving up
LOOP_IO_BUDGET_S = 6.0   # daemon: all cooler I/O of one loop must finish within this (< WatchdogSec 10)
STUCK_IO_LIMIT = 5       # this many I/O threads stuck in the kernel = the process is hung
_stuck_io = []           # threads still blocked inside a timed-out open/write


class IOTimeout(OSError):
    """An open/write on hidraw did not return in time (device gone, USB resume failed).
    It is an OSError, so every caller treats it like a lost device: close, re-discover."""


def stuck_io_threads():
    _stuck_io[:] = [t for t in _stuck_io if t.is_alive()]
    return len(_stuck_io)


def timed_io(fn, timeout=IO_TIMEOUT_S, what="hidraw I/O"):
    """Run fn() with a deadline. A hidraw write (and an open during USB resume) can block in
    the kernel for seconds even with O_NONBLOCK, so it runs in a short-lived daemon thread.
    If the deadline passes, the thread is left behind (it ends when the kernel gives up)
    and IOTimeout is raised."""
    box = {}

    def run():
        try:
            box["v"] = fn()
        except BaseException as e:      # noqa: BLE001 - handed to the caller
            box["e"] = e
    th = threading.Thread(target=run, name=what, daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        _stuck_io.append(th)
        raise IOTimeout(f"{what} did not return within {timeout:g} s")
    if "e" in box:
        raise box["e"]
    return box.get("v")


RGB_LOCK_WAIT_S = 0.05   # lighting thread: longest wait for the I/O lock, then the frame is skipped
RGB_IO_TIMEOUT_S = 0.3   # lighting thread: longest wait for one hidraw write


class IOLock:
    """The one lock for all cooler I/O of this process: fan/pump/temperature writes, status
    polls (held from the write until the reply arrives, so nothing lands in between) and
    RGB frames.

    Two kinds of users: main() is the daemon loop and the command line; it waits for the lock
    (bounded) and has priority. low() is the lighting thread: it never queues behind main().
    If main() is waiting, or the lock cannot be had within the timeout, low() gives up and
    the caller skips its frame. So fan/pump safety never waits on lighting, except for at
    most one RGB write already in progress (RGB_IO_TIMEOUT_S at worst)."""

    def __init__(self):
        self._lock = threading.RLock()
        self._count = threading.Lock()
        self._main_waiting = 0

    @contextlib.contextmanager
    def main(self, timeout, what="cooler I/O"):
        with self._count:
            self._main_waiting += 1
        try:
            got = self._lock.acquire(timeout=max(0.0, timeout))
        finally:
            with self._count:
                self._main_waiting -= 1
        if not got:
            raise IOTimeout(f"{what}: I/O lock still busy after {timeout:g} s")
        try:
            yield
        finally:
            self._lock.release()

    def main_waiting(self):
        return self._main_waiting > 0

    @contextlib.contextmanager
    def low(self, timeout=RGB_LOCK_WAIT_S):
        """Yields True with the lock held, or False (lock busy / main waiting): skip the frame."""
        got = False
        if not self.main_waiting():
            got = self._lock.acquire(timeout=timeout)
            if got and self.main_waiting():     # main started waiting meanwhile: it goes first
                self._lock.release()
                got = False
        try:
            yield got
        finally:
            if got:
                self._lock.release()


IO_LOCK = IOLock()


class Cooler:
    def __init__(self, path, deadline=None):
        self.path = path
        self.deadline = deadline  # optional time.monotonic() limit for all I/O (daemon loop budget)
        self.fd = timed_io(lambda: os.open(path, os.O_RDWR | os.O_NONBLOCK),
                           timeout=self._left(IO_TIMEOUT_S), what=f"open {path}")

    def _left(self, want):
        """Time allowed for the next wait: `want`, cut to what is left of the deadline."""
        if self.deadline is None:
            return want
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise IOTimeout(f"{self.path}: loop I/O budget used up")
        return min(want, left)

    def close(self):
        """Close under the I/O lock, so the lighting thread never writes to a closed (and
        perhaps reused) file descriptor. If the lock cannot be had in time, close anyway."""
        try:
            with IO_LOCK.main(IO_TIMEOUT_S, f"close {self.path}"):
                self._close_fd()
        except IOTimeout:
            self._close_fd()

    def _close_fd(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _drain(self):
        while select.select([self.fd], [], [], 0)[0]:
            try:
                os.read(self.fd, 4096)
            except BlockingIOError:
                break

    def _write(self, report, timeout):
        """One complete output report. Called with IO_LOCK held."""
        fd = self.fd
        if fd is None:
            raise OSError(f"{self.path}: closed")
        n = timed_io(lambda: os.write(fd, report), timeout=timeout, what=f"write {self.path}")
        if n != len(report):
            raise OSError(f"short write on {self.path}: {n} of {len(report)} bytes")

    def _read_reply(self, cmd, timeout):
        end = time.time() + timeout
        while time.time() < end:
            if select.select([self.fd], [], [], 0.1)[0]:
                try:
                    data = os.read(self.fd, 4096)
                except BlockingIOError:
                    continue
                if not data:
                    raise OSError(f"{self.path}: end of file (device removed)")
                if len(data) >= 2 and data[0] == REPORT_ID and data[1] == cmd:
                    return bytes(data)
        raise TimeoutError(f"no reply to command 0x{cmd:02X} from {self.path}")

    def send(self, *cmd_bytes):
        report = build_report(*cmd_bytes)
        with IO_LOCK.main(self._left(IO_TIMEOUT_S), f"write {self.path}"):
            self._write(report, self._left(IO_TIMEOUT_S))

    def query(self, cmd, *args, timeout=1.5):
        """Send a command and wait for the reply that echoes the same command byte.
        Reads never block (select + O_NONBLOCK); the write is timed (timed_io). The I/O lock
        is held from the write to the reply, so no other frame can come in between."""
        with IO_LOCK.main(self._left(IO_TIMEOUT_S), f"query {self.path}"):
            if self.fd is None:
                raise OSError(f"{self.path}: closed")
            self._drain()
            self._write(build_report(cmd, *args), self._left(IO_TIMEOUT_S))
            return self._read_reply(cmd, self._left(timeout))

    def send_rgb(self, cmd_bytes):
        """Lighting thread only: one RGB frame (99 cd / 99 c9), low priority. Returns False
        without writing when the I/O lock is busy (the frame is skipped). Raises OSError
        on a write error. Refuses any other command byte."""
        check_rgb_bytes(cmd_bytes)
        with IO_LOCK.low() as got:
            if not got:
                return False
            self._write(build_report(*cmd_bytes), RGB_IO_TIMEOUT_S)
            return True


class FakeDevice(Cooler):
    """--fake-device: a cooler that only exists in memory, for dry runs and tests. Nothing
    is sent anywhere: every output report is logged (hex, trailing zero padding left out)
    and kept in self.frames. Status/mode replies are made up. It goes through the same
    IO_LOCK as the real device, so the locking is exercised too."""

    def __init__(self, path="fake", deadline=None, log=None, write_delay=0.0):
        self.path, self.deadline, self.fd = path, deadline, -1
        self.frames = []            # (time.monotonic(), "tx"|"rx", bytes trimmed)
        self.log = log if log is not None else (lambda line: print(line, file=sys.stderr, flush=True))
        self.write_delay = write_delay   # seconds per write (tests: a slow device)
        self.fan_mode, self.pump_mode = SERVICE_FAN_MODE, SERVICE_PUMP_MODE

    @staticmethod
    def trim(report):
        n = len(report.rstrip(b"\0"))
        if len(report) > 1 and report[1] == CMD_RGB_COLOR:
            n = max(n, 5)           # 99 cd 00 00 00 (off) keeps its three colour bytes
        return bytes(report[:max(n, 2)])

    def _close_fd(self):
        self.fd = None

    def _drain(self):
        pass

    def _write(self, report, timeout):
        if self.fd is None:
            raise OSError(f"{self.path}: closed")
        if len(report) != OUT_LEN or report[0] != REPORT_ID:
            raise OSError(f"{self.path}: malformed report")
        if self.write_delay:
            time.sleep(self.write_delay)
        t = self.trim(report)
        self.frames.append((time.monotonic(), "tx", t))
        if report[1] == CMD_SET_MODE:
            if report[2] == TYPE_FAN:
                self.fan_mode = report[3]
            elif report[2] == TYPE_PUMP:
                self.pump_mode = report[3]
        self.log(f"FAKE TX {t.hex(' ')}")

    def _read_reply(self, cmd, timeout):
        r = bytearray(IN_LEN)
        r[0], r[1] = REPORT_ID, cmd
        if cmd == CMD_STATUS:
            r[2:5] = (1100).to_bytes(3, "little")
            r[5:8] = (2100).to_bytes(3, "little")
            r[8], r[9], r[13] = 42, 65, 25
        elif cmd == CMD_MODES:
            r[2], r[3] = self.fan_mode, self.pump_mode
        elif cmd == CMD_MODEL:
            r[2] = 2
        elif cmd == CMD_FANQTY:
            r[2] = 3
        self.frames.append((time.monotonic(), "rx", bytes(r[:2])))
        return bytes(r)


FAKE_DEVICE = None      # set by --fake-device: every open returns this instead of a hidraw node


def open_cooler(explicit=None):
    if FAKE_DEVICE is not None:
        return FAKE_DEVICE
    candidates = [explicit] if explicit else find_nodes()
    if not candidates:
        sys.exit("no hidraw node for 1044:7a4d found. Is the cooler's USB cable connected?")
    last = None
    for node in candidates:
        try:
            c = Cooler(node)
        except PermissionError:
            sys.exit(f"permission denied on {node}. Run with sudo or install the udev rule.")
        except OSError as e:
            last = e
            continue
        try:
            c.query(CMD_STATUS)
            return c
        except (TimeoutError, OSError) as e:
            last = e
            c.close()
    sys.exit(f"cooler did not answer on {candidates}: {last}")


# ----------------------------------------------------------------- commands
def fmt_status(s):
    return (f"fan {s['fan_rpm']:5d} rpm ({s['fan_duty']:3d}%)   "
            f"pump {s['pump_rpm']:5d} rpm ({s['pump_duty']:3d}%)   "
            f"liquid {s['liquid_temp_c']} C")


def cmd_list(_a):
    for n in find_nodes():
        print(n)
    if not find_nodes():
        print("none found")


def cmd_info(a):
    c = open_cooler(a.device)
    m = c.query(CMD_MODEL)
    q = c.query(CMD_FANQTY)
    print("device node :", c.path)
    print("model       :", MODEL_NAMES.get(m[2], f"unknown id {m[2]}"))
    print("fans        :", q[2])


def cmd_status(a):
    print(fmt_status(parse_status(open_cooler(a.device).query(CMD_STATUS))))


def cmd_monitor(a):
    c = open_cooler(a.device)
    try:
        while True:
            print(time.strftime("%H:%M:%S"), fmt_status(parse_status(c.query(CMD_STATUS))), flush=True)
            time.sleep(2)
    except KeyboardInterrupt:
        pass


def cmd_modes(a):
    c = open_cooler(a.device)
    m = parse_modes(c.query(CMD_MODES))
    print("fan mode  :", m["fan_mode"], FAN_MODES.get(m["fan_mode"], "(not a known preset)"))
    print("pump mode :", m["pump_mode"], PUMP_MODES.get(m["pump_mode"], "(not a known preset)"))
    print("raw bytes :", m["raw"])


def cmd_curve(a):
    c = open_cooler(a.device)
    t = TYPE_FAN if a.kind == "fan" else TYPE_PUMP
    for temp, rpm in parse_curve(c.query(CMD_CURVE, t)):
        print(f"{temp:3d} C -> {rpm} rpm")


def cmd_set_mode(a):
    table = FAN_MODES if a.kind == "fan" else PUMP_MODES
    if a.mode not in table:
        sys.exit(f"{a.kind} mode must be one of {sorted(table)}")
    t = TYPE_FAN if a.kind == "fan" else TYPE_PUMP
    pkt = build_report(CMD_SET_MODE, t, a.mode, 0)
    print(f"set {a.kind} mode -> {a.mode}: {table[a.mode]}")
    print("packet (first 8 bytes):", pkt[:8].hex(), f"+ zero padding to {OUT_LEN} bytes")
    if a.save:
        print("then save: ", build_report(CMD_SAVE)[:4].hex())
    if not a.apply:
        print("DRY RUN - nothing sent. Add --apply to send it.")
        return
    c = open_cooler(a.device)
    print("before:", fmt_status(parse_status(c.query(CMD_STATUS))))
    c.send(CMD_SET_MODE, t, a.mode, 0)
    if a.save:
        time.sleep(0.2)
        c.send(CMD_SAVE)
    time.sleep(3)
    print("modes :", parse_modes(c.query(CMD_MODES)))
    print("after :", fmt_status(parse_status(c.query(CMD_STATUS))))
    print("If the cooler did not react, retry with --save.")


def try_open(explicit=None, deadline=None, errors=None):
    """Like open_cooler, but returns None instead of exiting (for long-running loops).
    `deadline` (time.monotonic()) limits all of its I/O. If `errors` is a list, the reason
    for every failure is appended to it as text."""
    if FAKE_DEVICE is not None:
        FAKE_DEVICE.deadline = deadline
        if FAKE_DEVICE.fd is None:
            FAKE_DEVICE.fd = -1         # "re-opened" after a close
        return FAKE_DEVICE
    nodes = [explicit] if explicit else find_nodes()
    if not nodes and errors is not None:
        errors.append(f"no hidraw node for {VID:04x}:{PID:04x} (cooler unplugged or not re-detected yet)")
    for node in nodes:
        try:
            c = Cooler(node, deadline)
        except OSError as e:
            if errors is not None:
                errors.append(describe_open_error(node, e))
            continue
        try:
            c.query(CMD_STATUS)
            return c
        except (TimeoutError, OSError) as e:
            if errors is not None:
                errors.append(f"{node}: {type(e).__name__}: {e}")
            c.close()
    return None


def describe_open_error(node, e):
    """One line explaining why opening a hidraw node failed."""
    if isinstance(e, PermissionError):
        return (f"{node}: permission denied (uid {os.getuid()}). For a user service this happens when "
                "the login session ends and logind removes the uaccess permission; the system service "
                "gets access through the 'waterforce' group instead")
    return f"{node}: {type(e).__name__}: {e}"


def cmd_host_temp(a):
    sensor = find_cpu_sensor()
    print("cpu sensor:", sensor or f"NOT FOUND (would send fallback {FALLBACK_TEMP_C} C)")
    temp = read_cpu_temp(sensor)
    shown = temp if temp is not None else FALLBACK_TEMP_C
    print(f"cpu temp  : {temp if temp is not None else 'unreadable'} -> sending {round(shown)} C")
    print("packet (first 12 bytes):", build_report(*host_data_bytes(shown))[:12].hex(),
          f"+ zero padding to {OUT_LEN} bytes, every {HOST_INTERVAL_S:g} s")
    if not a.apply:
        print("DRY RUN - nothing sent. Add --apply to send it.")
        return
    signal.signal(signal.SIGTERM, _on_sigterm)   # systemd stop -> same clean exit as Ctrl+C
    c = open_cooler(a.device)
    try:
        while True:
            temp = read_cpu_temp(sensor)
            sent = temp if temp is not None else FALLBACK_TEMP_C
            try:
                if c is None:
                    c = try_open(a.device)
                    if c is None:
                        raise OSError("cooler not found")
                c.send(*host_data_bytes(sent))
                line = f"sent {round(sent):3d} C" + ("" if temp is not None else " (FALLBACK: sensor unreadable)")
                if not a.quiet:
                    time.sleep(0.3)
                    line += "   " + fmt_status(parse_status(c.query(CMD_STATUS)))
                if not a.quiet or temp is None:
                    print(time.strftime("%H:%M:%S"), line, flush=True)
            except (OSError, TimeoutError) as e:
                print(time.strftime("%H:%M:%S"), f"cooler error: {e}; retrying", file=sys.stderr, flush=True)
                if c is not None:
                    c.close()
                    c = None
            if a.once:
                break
            time.sleep(HOST_INTERVAL_S)
    except KeyboardInterrupt:
        pass
    finally:
        if not a.once:
            send_safe_temp(c, a.device)


def _on_sigterm(_sig, _frame):
    raise KeyboardInterrupt


def system_stopping():
    """True only if `systemctl is-system-running` says "stopping" (shutdown/reboot/poweroff
    in progress). Any error, timeout or other answer -> False, so the caller keeps 90 C.
    Works inside the service sandbox (tested with systemd-run and the unit's options)."""
    try:
        r = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True,
                           timeout=STATE_QUERY_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.stdout.strip() == "stopping"


def stop_value(real, clean_stop):
    """Temperature to leave in the cooler when the service stops, and why.

    Rule: 90 C, except ONE narrow case: a clean stop (SIGTERM to the daemon, or
    SERVICE_RESULT=success in ExecStopPost) while the whole system is shutting down or
    rebooting, with a readable CPU sensor: real + 5 C (never below real; >100 is clamped to
    100 when sent). Reason: after a reboot nothing updates the cooler until the service
    starts again (~30 s), and a held 90 C runs the fans at full speed through the boot.
    Kill, crash, watchdog, `systemctl stop/restart`, sensor failure, or an unknown system
    state: 90 C. The daemon (on SIGTERM) and ExecStopPost both call this, so they agree."""
    if not clean_stop:
        return FALLBACK_TEMP_C, "not a clean stop"
    if real is None:
        return FALLBACK_TEMP_C, "CPU sensor unreadable"
    if not system_stopping():
        return FALLBACK_TEMP_C, "the system is not shutting down"
    return math.ceil(real) + SHUTDOWN_EXTRA_C, f"system shutdown/reboot: real {math.ceil(real)} C + {SHUTDOWN_EXTRA_C}"


def leave_cooler(c, device, clean_stop, real):
    """Final write when the daemon or ExecStopPost ends (see stop_value)."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)   # do not get interrupted while doing this
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    temp, why = stop_value(real, clean_stop)
    return send_safe_temp(c, device, temp, why)


def send_safe_temp(c, device=None, temp=FALLBACK_TEMP_C, why=None):
    """On stop: the cooler keeps the last temperature it got, so leave it a safe one
    (FALLBACK_TEMP_C unless stop_value() chose the shutdown exception)."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)   # do not get interrupted while doing this
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    reasons = []
    for _ in range(3):
        try:
            if c is None:
                c = try_open(device, errors=reasons)
            if c is not None:
                c.send(*host_data_bytes(temp))
                if temp == FALLBACK_TEMP_C:
                    print(time.strftime("%H:%M:%S"), f"stopping: sent safe {FALLBACK_TEMP_C} C "
                          "(the cooler keeps the last value, so fans/pump stay fast)"
                          + (f" [{why}]" if why else ""), flush=True)
                else:
                    print(time.strftime("%H:%M:%S"), f"stopping: sent {temp} C [{why}]", flush=True)
                return True
        except OSError as e:
            reasons.append(f"{c.path if c is not None else 'cooler'}: {type(e).__name__}: {e}")
            if c is not None:
                c.close()
            c = None
        time.sleep(0.5)
    failed = "; ".join(dict.fromkeys(reasons)) or "unknown reason"
    print(f"stopping: could NOT send {temp} C to the cooler: {failed}", file=sys.stderr, flush=True)
    return False


# ----------------------------------------------------------------- RGB lighting
# Decoded from GCC USB captures (docs/rgb/RGB_PROTOCOL.md). Only two commands are ever sent
# for lighting: 99 cd (colour now) and 99 c9 with exactly the two frames GCC was seen sending.
# Everything that runs an effect (flash, pulse, ...) streams 99 cd frames from the host, like
# GCC does. Firmware brightness/speed and the other c9 mode IDs are unknown: not offered.
RGB_MODE_FRAMES = {
    "direct": (CMD_RGB_MODE, 0x01, 0x64, 0x0A, 0xCC),         # seen when GCC left Rainbow Wave
    "rainbow": (CMD_RGB_MODE, 0x08, 0x64, 0x09, 0xCC, 0xCC),  # GCC "Rainbow Wave" (runs in the cooler)
}
RGB_EFFECTS = ("static", "flash", "dflash", "pulse", "cycle", "rainbow", "off")
RGB_DEFAULT = {"effect": "static", "color": "FFFFFF", "brightness": 80}   # 80 % = GCC's default
RGB_RETRY_S = 0.1        # a one-time frame (static colour, off, mode) that was skipped: retry after this
RGB_ERROR_BACKOFF_S = 1.0
RGB_MIN_GAP_S = 0.05     # at least this between two RGB frames: the cooling loop always finds the device
                         # free between them (GCC's fastest step is 0.2415 s, so no effect is changed)
LIGHTING_SOCKET = "control.sock"     # in the runtime directory, next to status.json
LIGHTING_REQ_MAX = 1024              # bytes per request line (more: rejected)
LIGHTING_READ_TIMEOUT_S = 1.0        # per connection: the whole request must arrive within this
_HEX6 = re.compile(r"[0-9A-Fa-f]{6}")


def check_rgb_bytes(cmd_bytes):
    """Only the lighting frames this module builds may go out on the lighting path."""
    cmd_bytes = tuple(cmd_bytes)
    if cmd_bytes in RGB_MODE_FRAMES.values():
        return
    if len(cmd_bytes) == 4 and cmd_bytes[0] == CMD_RGB_COLOR and all(
            isinstance(v, int) and 0 <= v <= 255 for v in cmd_bytes[1:]):
        return
    raise ValueError(f"not an allowed lighting frame: {cmd_bytes!r}")


def rgb_scale(rgb, brightness):
    """GCC scales on the host: floor(channel * brightness / 100). 80 %: FF -> CC."""
    return tuple(int(c) * int(brightness) // 100 for c in rgb)


def rgb_color_bytes(rgb):
    r, g, b = (int(v) for v in rgb)
    cmd = (CMD_RGB_COLOR, r, g, b)
    check_rgb_bytes(cmd)
    return cmd


def parse_color(s):
    """'FF0000' / '#ff0000' -> (255, 0, 0); ValueError otherwise."""
    if not isinstance(s, str):
        raise ValueError("color must be a string RRGGBB")
    s = s.strip().lstrip("#")
    if not _HEX6.fullmatch(s):
        raise ValueError("color must be RRGGBB (6 hex digits)")
    return tuple(bytes.fromhex(s))


def effect_steps(effect, rgb, brightness):
    """The host-streamed effects as a list of ((r, g, b), hold seconds), looped forever.
    Timings are GCC's at its default speed (RGB_PROTOCOL.md section 3)."""
    black = (0, 0, 0)
    if effect == "flash":       # colour 0.315 s, black to the end of a ~1.345 s period
        on = rgb_scale(rgb, brightness)
        return [(on, 0.315), (black, 1.03)]
    if effect == "dflash":      # colour .33, black .31, colour .31, black 1.23 (period ~2.18 s)
        on = rgb_scale(rgb, brightness)
        return [(on, 0.33), (black, 0.31), (on, 0.31), (black, 1.23)]
    if effect == "pulse":       # 24 frames of 0.2415 s, levels k/10, peak 100 % (brightness ignored)
        levels = list(range(1, 10)) + [10, 10, 10] + list(range(9, 0, -1)) + [0, 0, 0]
        return [(rgb_scale(rgb, 10 * k), 0.2415) for k in levels]
    if effect == "cycle":       # hue wheel R-Y-G-C-B-M-R, 10 steps per segment, 0.297 s per step
        peak = 255 * int(brightness) // 100
        wheel = [(1, 0, 0), (1, 1, 0), (0, 1, 0), (0, 1, 1), (0, 0, 1), (1, 0, 1), (1, 0, 0)]
        out = []
        for a, b in zip(wheel, wheel[1:]):
            for k in range(10):
                out.append((tuple(peak * (10 * x + (y - x) * k) // 10 for x, y in zip(a, b)), 0.297))
        return out
    raise ValueError(f"not a streamed effect: {effect}")


def validate_lighting(obj, base=None):
    """Strict check of a lighting setting (from the socket or the state file). `obj` may set
    any of effect/color/brightness; the rest comes from `base` (or RGB_DEFAULT). Returns the
    full, normalised setting; raises ValueError for anything else."""
    if not isinstance(obj, dict):
        raise ValueError("lighting must be an object")
    extra = set(obj) - {"effect", "color", "brightness"}
    if extra:
        raise ValueError(f"unknown lighting field(s): {', '.join(sorted(map(str, extra)))}")
    out = dict(base or RGB_DEFAULT)
    if "effect" in obj:
        if obj["effect"] not in RGB_EFFECTS:
            raise ValueError(f"effect must be one of {', '.join(RGB_EFFECTS)}")
        out["effect"] = obj["effect"]
    if "color" in obj:
        out["color"] = bytes(parse_color(obj["color"])).hex().upper()
    if "brightness" in obj:
        b = obj["brightness"]
        if isinstance(b, bool) or not isinstance(b, int) or not 0 <= b <= 100:
            raise ValueError("brightness must be an integer 0..100")
        out["brightness"] = b
    return out


def lighting_plan(state, firmware):
    """What to send for a setting: (one-time frames, looped steps or None, firmware mode
    after the one-time frames). `firmware` is the c9 mode last sent ("direct", "rainbow")
    or None if unknown (start, reconnect): then 99 c9 01 goes first, as GCC does when it
    leaves the firmware effect."""
    eff = state["effect"]
    if eff == "rainbow":
        return [RGB_MODE_FRAMES["rainbow"]], None, "rainbow"
    once = [] if firmware == "direct" else [RGB_MODE_FRAMES["direct"]]
    rgb, b = parse_color(state["color"]), state["brightness"]
    if eff == "off":
        once.append(rgb_color_bytes((0, 0, 0)))
        return once, None, "direct"
    if eff == "static":
        once.append(rgb_color_bytes(rgb_scale(rgb, b)))
        return once, None, "direct"
    return once, [(rgb_color_bytes(c), hold) for c, hold in effect_steps(eff, rgb, b)], "direct"


class LightingEngine:
    """Runs the ring lighting in one background thread, so effects keep going whatever
    the caller does (the daemon loop, the GUI closing).

    Every frame goes through Cooler.send_rgb(), i.e. the low-priority side of IO_LOCK: a
    frame that cannot get the lock at once is skipped (looped effects simply go on with
    the next step; one-time frames are retried after RGB_RETRY_S). The engine never opens,
    closes or re-discovers the cooler: the owner hands it the current one with
    set_cooler() (None while it is missing). Until set_state() is called it sends nothing,
    so a cooler whose lighting was never configured here is left alone."""

    def __init__(self, logger=None):
        self._cv = threading.Condition()
        self._state = None
        self._cooler = None
        self._gen = 0
        self._quit = False
        self._thread = None
        self._firmware = None
        self._log = logger or (lambda level, msg: None)
        self.idle = threading.Event()    # set when all one-time frames of the setting are out
        self.idle.set()
        self.sent = self.skipped = self.errors = 0
        self.last_error = None

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="lighting", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout=1.0):
        with self._cv:
            self._quit = True
            self._cv.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)

    def set_state(self, state):
        with self._cv:
            self._state = dict(state)
            self._gen += 1
            self.idle.clear()
            self._cv.notify_all()

    def set_cooler(self, cooler):
        with self._cv:
            if cooler is self._cooler:
                return
            self._cooler = cooler
            self._firmware = None        # unknown after a (re)connect
            self._gen += 1
            if self._state is not None:
                self.idle.clear()
            self._cv.notify_all()

    def state(self):
        with self._cv:
            return None if self._state is None else dict(self._state)

    def status(self):
        """For the status file: the current setting (None: never set) and the last error."""
        with self._cv:
            if self._state is None:
                return None
            return dict(self._state, error=self.last_error)

    def _wait(self, gen, timeout):
        """Sleep up to `timeout`; True if the setting or cooler changed (or quit) meanwhile."""
        with self._cv:
            if self._quit or self._gen != gen:
                return True
            self._cv.wait(timeout)
            return self._quit or self._gen != gen

    def _send(self, cooler, cmd, gen):
        try:
            ok = cooler.send_rgb(cmd)
        except (OSError, TimeoutError) as e:
            self.errors += 1
            msg = f"{type(e).__name__}: {e}"
            if msg != self.last_error:
                self._log("warn", f"lighting frame not sent: {msg}")
            self.last_error = msg
            return "error"
        if not ok:
            self.skipped += 1
            return "busy"
        self.sent += 1
        if cmd in RGB_MODE_FRAMES.values():
            with self._cv:
                if self._gen == gen:     # not if the cooler was replaced meanwhile (mode unknown there)
                    self._firmware = "rainbow" if cmd == RGB_MODE_FRAMES["rainbow"] else "direct"
        self.last_error = None
        return "sent"

    def _run(self):
        while True:
            with self._cv:
                while not self._quit and (self._state is None or self._cooler is None):
                    self._cv.wait()
                if self._quit:
                    return
                gen, cooler, state, fw = self._gen, self._cooler, dict(self._state), self._firmware
            once, steps, _ = lighting_plan(state, fw)
            # one-time frames, in order, each retried until it is out (or the setting changes)
            changed = False
            while once and not changed:
                r = self._send(cooler, once[0], gen)
                if r == "sent":
                    once.pop(0)
                    if once:
                        changed = self._wait(gen, RGB_MIN_GAP_S)
                else:
                    changed = self._wait(gen, RGB_RETRY_S if r == "busy" else RGB_ERROR_BACKOFF_S)
            if changed:
                continue
            with self._cv:
                if self._gen == gen:
                    self.idle.set()
            if not steps:
                with self._cv:
                    while not self._quit and self._gen == gen:
                        self._cv.wait()
                continue
            i, nxt = 0, time.monotonic()
            while True:
                cmd, hold = steps[i]
                self._send(cooler, cmd, gen)     # busy or error: skip this step, keep the rhythm
                i = (i + 1) % len(steps)
                nxt += hold
                now = time.monotonic()
                if nxt < now - 1.0:              # fell far behind (stall): restart the timing
                    nxt = now
                if self._wait(gen, max(RGB_MIN_GAP_S, nxt - now)):
                    break


def lighting_file_path(arg):
    """--lighting-file, else $STATE_DIRECTORY/lighting.json (systemd StateDirectory=), else none."""
    if arg is not None:
        return arg or None
    sd = os.environ.get("STATE_DIRECTORY", "").split(":")[0]
    return os.path.join(sd, "lighting.json") if sd else None


def load_lighting(path):
    """The saved setting, or None (no file, or invalid: a warning is logged)."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read(LIGHTING_REQ_MAX + 1)
        if len(raw) > LIGHTING_REQ_MAX:
            raise ValueError("file too large")
        return validate_lighting(json.loads(raw), RGB_DEFAULT)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log("warn", f"ignoring saved lighting {path}: {type(e).__name__}: {e}")
        return None


def save_lighting(path, state):
    """Atomic write (temp file + rename). Errors are logged, never raised."""
    if not path:
        return
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (json.dumps(state, sort_keys=True) + "\n").encode())
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError as e:
        log("warn", f"could not save lighting to {path}: {e}")
        try:
            os.unlink(tmp)
        except OSError:
            pass


def control_socket_path(arg, status_path):
    """--control-socket, else control.sock next to the status file; '' = off."""
    if arg is not None:
        return arg or None
    return os.path.join(os.path.dirname(status_path), LIGHTING_SOCKET) if status_path else None


def handle_lighting_request(line, engine):
    """One request line (bytes) -> reply dict. Protocol, one JSON object per line:
         {"v": 1, "op": "get"}
         {"v": 1, "op": "set", "lighting": {"effect": ..., "color": "RRGGBB", "brightness": 0..100}}
    Lighting only: there is no request that reaches the fans, the pump or the temperature."""
    try:
        req = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {"ok": False, "error": "request is not valid JSON"}, None
    if not isinstance(req, dict) or req.get("v") != 1 or req.get("op") not in ("get", "set"):
        return {"ok": False, "error": "unsupported request (lighting only: op get|set, v 1)"}, None
    allowed = {"v", "op"} | ({"lighting"} if req["op"] == "set" else set())
    if set(req) - allowed:
        return {"ok": False, "error": f"unknown field(s): {', '.join(sorted(map(str, set(req) - allowed)))}"}, None
    if req["op"] == "get":
        return {"ok": True, "lighting": engine.state()}, None
    if "lighting" not in req:
        return {"ok": False, "error": "missing 'lighting'"}, None
    try:
        new = validate_lighting(req["lighting"], engine.state() or RGB_DEFAULT)
    except ValueError as e:
        return {"ok": False, "error": str(e)}, None
    engine.set_state(new)
    return {"ok": True, "lighting": new}, new


class ControlServer:
    """The daemon's lighting socket (AF_UNIX stream, mode 0660: the service user and the
    members of its group). One request per connection, at most LIGHTING_REQ_MAX bytes, read
    within LIGHTING_READ_TIMEOUT_S. Runs in its own thread; any error here is logged and
    never reaches the cooling loop."""

    def __init__(self, path, engine, on_change):
        self.path, self.engine, self.on_change = path, engine, on_change
        self.sock = None

    def start(self):
        try:
            st = os.lstat(self.path)
            if not (st.st_mode & 0o170000 == 0o140000):     # S_IFSOCK
                raise OSError(f"{self.path} exists and is not a socket")
            os.unlink(self.path)                             # stale socket from a previous run
        except FileNotFoundError:
            pass
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        try:
            s.bind(self.path)            # created with the unit's UMask (0027): no group write yet
            os.chmod(self.path, 0o660)
            s.listen(4)
        except OSError:
            s.close()
            raise
        self.sock = s
        threading.Thread(target=self._serve, name="lighting-control", daemon=True).start()
        return self

    def close(self):
        s, self.sock = self.sock, None
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()
            try:
                os.unlink(self.path)
            except OSError:
                pass

    def _serve(self):
        while self.sock is not None:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                if self.sock is None:
                    return
                time.sleep(0.1)
                continue
            try:
                self._handle(conn)
            except Exception as e:      # noqa: BLE001 - never let a client disturb the daemon
                log("warn", f"lighting control: {type(e).__name__}: {e}")
            finally:
                conn.close()

    @staticmethod
    def _peer_uid(conn):
        try:
            _pid, uid, _gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                                  struct.calcsize("3i")))
            return uid
        except (OSError, AttributeError, struct.error):
            return None

    def _handle(self, conn):
        end = time.monotonic() + LIGHTING_READ_TIMEOUT_S
        buf = b""
        while b"\n" not in buf:
            left = end - time.monotonic()
            if left <= 0:
                return self._reply(conn, {"ok": False, "error": "timeout reading the request"})
            conn.settimeout(left)
            try:
                chunk = conn.recv(LIGHTING_REQ_MAX + 1 - len(buf))
            except socket.timeout:
                return self._reply(conn, {"ok": False, "error": "timeout reading the request"})
            if not chunk:
                break
            buf += chunk
            if len(buf) > LIGHTING_REQ_MAX:
                return self._reply(conn, {"ok": False, "error": f"request longer than {LIGHTING_REQ_MAX} bytes"})
        line = buf.split(b"\n", 1)[0]
        reply, new = handle_lighting_request(line, self.engine)
        if new is not None:
            self.on_change(new, self._peer_uid(conn))
        self._reply(conn, reply)

    @staticmethod
    def _reply(conn, data):
        conn.settimeout(LIGHTING_READ_TIMEOUT_S)
        try:
            conn.sendall((json.dumps(data, separators=(",", ":")) + "\n").encode())
        except OSError:
            pass


def start_lighting(a, status_path):
    """Daemon: lighting engine (restores the saved setting) + control socket. Never raises:
    lighting problems are logged and cooling goes on without them."""
    engine = LightingEngine(log).start()
    state_file = lighting_file_path(getattr(a, "lighting_file", None))
    saved = load_lighting(state_file)
    if saved is not None:
        log("info", f"lighting restored: {describe_lighting(saved)}")
        engine.set_state(saved)

    def on_change(new, uid):
        log("info", f"lighting set by uid {uid if uid is not None else '?'}: {describe_lighting(new)}")
        save_lighting(state_file, new)

    control = None
    path = control_socket_path(getattr(a, "control_socket", None), status_path)
    if path:
        try:
            control = ControlServer(path, engine, on_change).start()
            log("info", f"lighting control socket {path}")
        except OSError as e:
            log("warn", f"no lighting control socket ({path}): {e}")
    return engine, control


def stop_lighting(engine, control):
    if control is not None:
        control.close()
    engine.stop(timeout=RGB_IO_TIMEOUT_S + 0.2)


def describe_lighting(s):
    if s["effect"] == "rainbow":
        return "rainbow (firmware)"
    if s["effect"] == "off":
        return "off"
    if s["effect"] == "pulse":
        return f"pulse #{s['color']}"
    if s["effect"] == "cycle":
        return f"cycle at {s['brightness']}%"
    return f"{s['effect']} #{s['color']} at {s['brightness']}%"


# ----------------------------------------------------------------- daemon (systemd)
def log(level, msg):
    """Print one line; under systemd add a syslog priority prefix (<2> crit, <4> warning)."""
    prefix = {"crit": "<2>", "warn": "<4>", "info": "<6>"}[level] if os.environ.get("JOURNAL_STREAM") else ""
    tag = {"crit": "CRITICAL: ", "warn": "WARNING: ", "info": ""}[level]
    if level != "info":
        RECENT_WARNINGS.append({"time": round(time.time(), 1), "level": level, "message": msg})
    print(f"{prefix}{tag}{msg}", file=sys.stderr if level != "info" else sys.stdout, flush=True)


def sd_notify(msg):
    """Minimal sd_notify(3): READY=1, WATCHDOG=1, STOPPING=1. No-op outside systemd."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr[0] == "@":
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as sk:
            sk.connect(addr)
            sk.sendall(msg.encode())
    except OSError:
        pass


def ensure_modes(c, want_fan, set_modes):
    """Check fan/pump modes; change only what differs (unless --no-set-modes). Never sends
    anything to the pump except preset SERVICE_PUMP_MODE. Returns the (fan, pump) modes as
    they are now (read, or just set), for the status file."""
    m = parse_modes(c.query(CMD_MODES))
    now_modes = {}
    for kind, typ, cur, want in (("fan", TYPE_FAN, m["fan_mode"], want_fan),
                                 ("pump", TYPE_PUMP, m["pump_mode"], SERVICE_PUMP_MODE)):
        now_modes[kind] = cur
        if cur == want:
            continue
        if not set_modes:
            log("warn", f"{kind} mode is {cur}, expected {want}; left unchanged (--no-set-modes)")
            continue
        log("warn", f"{kind} mode is {cur}, expected {want}; setting {kind} mode {want}")
        c.send(CMD_SET_MODE, typ, want, 0)
        now_modes[kind] = want
        time.sleep(0.3)
    return now_modes["fan"], now_modes["pump"]


class StatusWriter:
    """Writes the daemon's state as JSON for the GUI, from a background thread.

    The loop only hands over a dict (submit() never waits, never raises). The thread writes
    a temporary file in the same directory, sets mode 0644, and renames it over the target,
    so readers never see a half-written file. Every error is ignored silently: the status
    file is informational and must never affect cooling or the watchdog."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._pending = None
        self._wake = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        if path:
            threading.Thread(target=self._run, name="status-writer", daemon=True).start()

    def submit(self, data):
        if not self.path:
            return
        with self._lock:
            self._pending = data
            self._idle.clear()
        self._wake.set()

    def flush(self, timeout):
        """Wait at most `timeout` s for the last submitted state to be written."""
        return self._idle.wait(timeout)

    def _run(self):
        while True:
            self._wake.wait()
            self._wake.clear()
            with self._lock:
                data, self._pending = self._pending, None
            if data is not None:
                try:
                    self._write(data)
                except Exception:       # never let the status file disturb the daemon
                    pass
            with self._lock:
                if self._pending is None:
                    self._idle.set()

    def _write(self, data):
        d = os.path.dirname(self.path) or "."
        tmp = os.path.join(d, f".{os.path.basename(self.path)}.{os.getpid()}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            try:
                os.fchmod(fd, 0o644)            # the unit's UMask=0027 would make it 0640
                os.write(fd, (json.dumps(data, separators=(",", ":")) + "\n").encode())
            finally:
                os.close(fd)
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def status_file_path(arg):
    """--status-file, else $RUNTIME_DIRECTORY/status.json (set by systemd), else STATUS_FILE."""
    if arg is not None:
        return arg or None          # --status-file "" disables it
    rd = os.environ.get("RUNTIME_DIRECTORY", "").split(":")[0]
    return os.path.join(rd, "status.json") if rd else STATUS_FILE


def build_status(state, temp, sent, guard, st, modes, device, forced, lighting=None):
    """The status file content (schema 1). Temperatures in C; None when unknown."""
    return {
        "schema": 1,
        "version": __version__,
        "time": round(time.time(), 2),
        "state": state,     # ok | liquid-alarm | sensor-fault | cooler-missing | shutting-down
        "cpu_temp_c": None if temp is None else round(temp, 1),
        "sent_temp_c": sent,
        "liquid_temp_c": guard.accepted,
        "fan_rpm": st["fan_rpm"] if st else None,
        "fan_duty": st["fan_duty"] if st else None,
        "pump_rpm": st["pump_rpm"] if st else None,
        "pump_duty": st["pump_duty"] if st else None,   # relative speed, not a duty (PROTOCOL.md)
        "fan_mode": modes[0] if modes else None,
        "pump_mode": modes[1] if modes else None,
        "cpu_sensor_ok": temp is not None,
        "liquid_sensor_fault": guard.fault,
        "liquid_alarm": guard.hot,
        "fan_forced_mode4": forced,
        "device": device,
        "limits": {"liquid_alarm_c": LIQUID_ALARM_C, "liquid_clear_c": LIQUID_CLEAR_C,
                   "fallback_temp_c": FALLBACK_TEMP_C},
        "warnings": list(RECENT_WARNINGS),
        # present (even None = never set) when the daemon has lighting control: the GUI
        # shows its Lighting section only then. effect/color/brightness/error.
        "lighting": lighting,
    }


def overall_state(cooler_ok, temp, guard, stopping=False):
    if stopping:
        return "shutting-down"
    if not cooler_ok:
        return "cooler-missing"
    if guard.hot:
        return "liquid-alarm"
    if temp is None or guard.fault:
        return "sensor-fault"
    return "ok"


class LiquidGuard:
    """Liquid-temperature alarm with glitch rejection.

    The cooler sometimes reports wrong liquid values, usually in pairs 1 s apart: some
    impossible (119..240 C), some not (47 and 64 C while the liquid was 21-29 C). So:
    - A reading is IGNORED if it is > LIQUID_PLAUSIBLE_C, or differs from the last accepted
      reading by more than LIQUID_JUMP_C (real liquid changes far slower than 4 C per second).
    - With no accepted reading yet (service start, or after a sensor fault) a reading is
      accepted only when LIQUID_START_READS readings in a row are within LIQUID_JUMP_C of
      each other (all of them then count as accepted, in order).
    - Alarm: LIQUID_ALARM_READS accepted readings in a row >= LIQUID_ALARM_C; it clears at an
      accepted reading < LIQUID_CLEAR_C.
    - Sensor fault: no accepted reading for LIQUID_FAULT_S seconds -> self.fault (the daemon
      forces fan mode 4); the guard then looks for LIQUID_START_READS close readings again,
      and clears the fault when it finds them. All of this is pure state: it never waits."""

    def __init__(self):
        self.hot = False
        self.fault = False
        self.accepted = None    # last accepted reading (None: start, or after a fault)
        self.window = []        # unconfirmed readings while self.accepted is None
        self.streak = 0         # accepted readings in a row >= LIQUID_ALARM_C
        self.bad = 0            # ignored readings in a row
        self.bad_since = None   # time of the first reading since the last accepted one
        self.why = ""           # reason for the last 'ignored'

    def _accept(self, liq, events):
        self.accepted = liq
        if liq >= LIQUID_ALARM_C:
            self.streak += 1
            if not self.hot and self.streak >= LIQUID_ALARM_READS:
                self.hot = True
                events.append("alarm")
            elif not self.hot:
                events.append("high")
        else:
            self.streak = 0
            if self.hot and liq < LIQUID_CLEAR_C:
                self.hot = False
                events.append("clear")

    def update(self, liq, now):
        """Returns a list of events, in order: 'ignored', 'bad5' (LIQUID_FAULT_READS ignored in
        a row), 'fault', 'start' (first accepted reading), 'recovered' (accepted again after a
        fault), 'high' (accepted reading >= alarm, alarm not yet on), 'alarm', 'clear'."""
        events = []
        if self.accepted is not None and liq <= LIQUID_PLAUSIBLE_C and abs(liq - self.accepted) <= LIQUID_JUMP_C:
            self.bad, self.bad_since = 0, None
            self._accept(liq, events)
            return events
        if self.bad_since is None:
            self.bad_since = now
        if liq > LIQUID_PLAUSIBLE_C or self.accepted is not None:
            self.why = (f"> {LIQUID_PLAUSIBLE_C} C" if liq > LIQUID_PLAUSIBLE_C else
                        f"differs from the last accepted {self.accepted} C by more than {LIQUID_JUMP_C} C")
            self.bad += 1
            self.window = []
            events.append("ignored")
            if self.bad == LIQUID_FAULT_READS:
                events.append("bad5")
        else:                                       # no accepted reading yet: confirm first
            self.window = (self.window + [liq])[-LIQUID_START_READS:]
            if len(self.window) == LIQUID_START_READS and max(self.window) - min(self.window) <= LIQUID_JUMP_C:
                events.append("recovered" if self.fault else "start")
                self.fault = False
                self.bad, self.bad_since = 0, None
                for v in self.window:
                    self._accept(v, events)
                self.window = []
                return events
        if not self.fault and now - self.bad_since >= LIQUID_FAULT_S:
            self.fault = True
            self.accepted, self.window = None, []   # look for close readings again
            events.append("fault")
        return events


def enforce_limits(sent, real):
    """The hard limits, applied last to every value the daemon sends (real in C, int)."""
    lo = real - LIMIT_BELOW_C
    if real >= LIMIT_EXACT_FROM_C:
        lo = max(lo, real)
    if real >= LIMIT_PLUS5_FROM_C:
        lo = max(lo, real + LIMIT_PLUS_C)
    return max(sent, lo)


class TempFilter:
    """Turns CPU readings into the temperature sent to the cooler.

    - rise: below 60 C only when real > sent + RISE_MARGIN_C, then to real - RISE_MARGIN_C;
      from 60 C whenever the sent value is below what the hard limits require, then at
      once to the required value + RISE_HEADROOM_C.
    - drop: only after the wanted value has been at least FALL_MARGIN_C lower for
      FALL_HOLD_S without interruption; then go to the highest wanted value of that time.
    - sensor unreadable (None): FALLBACK_TEMP_C at once; after it recovers it comes down
      through the normal hold.
    - enforce_limits() is applied last, so the hard limits hold whatever the logic above.
    Values can exceed 100 only in the limits; host_data_bytes() clamps to 0..100."""

    def __init__(self):
        self.sent = None
        self.below_since = None
        self.below_max = None

    @staticmethod
    def wanted(real):
        """Below 60 C: real - RISE_MARGIN_C (2 C inside the 'real - 8' limit, keeps short
        spikes quiet). From 60 C: what the hard limits require + RISE_HEADROOM_C."""
        if real < LIMIT_EXACT_FROM_C:
            return real - RISE_MARGIN_C
        req = real + LIMIT_PLUS_C if real >= LIMIT_PLUS5_FROM_C else real
        return req + RISE_HEADROOM_C

    def update(self, real, now):
        if real is None:
            self.sent = FALLBACK_TEMP_C
            self.below_since = self.below_max = None
            return self.sent
        r = math.ceil(real)
        s = self.sent
        w = self.wanted(r)
        if s is None:       # first value after start: the real temperature (or more, from 60 C)
            s = r if r < LIMIT_EXACT_FROM_C else w
        elif (r >= LIMIT_EXACT_FROM_C and s < enforce_limits(0, r)) or \
                (r < LIMIT_EXACT_FROM_C and r > s + RISE_MARGIN_C):
            s = w
            self.below_since = self.below_max = None
        elif w <= s - FALL_MARGIN_C:
            if self.below_since is None:
                self.below_since, self.below_max = now, w
            else:
                self.below_max = max(self.below_max, w)
            if now - self.below_since >= FALL_HOLD_S:
                s = self.below_max
                self.below_since = self.below_max = None
        else:
            self.below_since = self.below_max = None
        self.sent = enforce_limits(s, r)
        return self.sent


class ZeroRpmLog:
    """LOGGING ONLY (changes no behaviour): runs of status replies with fan or pump = 0 rpm.

    Every zero reading is logged (not once a minute) with its number in the run, the time
    since the first zero reading, the first 16 raw bytes, and whether the liquid value in
    the same reply is implausible (or how long ago the last implausible one was). When a
    normal reading follows, one line gives the count and the duration of the run. Status
    is read every STATUS_EVERY_S, so durations are only as precise as that interval."""

    def __init__(self):
        self.count = 0
        self.first = None
        self.last_liquid_glitch = None

    def update(self, st, raw, now, liquid_bad=None):
        """Returns a list of (level, message) to log for this status reply. liquid_bad: the
        LiquidGuard verdict for this reply (None: only > LIQUID_PLAUSIBLE_C counts)."""
        out = []
        glitch = st["liquid_temp_c"] > LIQUID_PLAUSIBLE_C if liquid_bad is None else liquid_bad
        if glitch:
            self.last_liquid_glitch = now
        zero = [n for n, k in (("fan", "fan_rpm"), ("pump", "pump_rpm")) if st[k] == 0]
        if zero:
            if self.count == 0:
                self.first = now
            self.count += 1
            if glitch:
                liq = f"liquid {st['liquid_temp_c']} C IMPLAUSIBLE in the same reply"
            elif self.last_liquid_glitch is not None:
                liq = (f"liquid {st['liquid_temp_c']} C normal; last implausible liquid reading "
                       f"{now - self.last_liquid_glitch:.1f} s ago")
            else:
                liq = f"liquid {st['liquid_temp_c']} C normal; no implausible liquid reading so far"
            out.append(("crit", f"{' and '.join(zero)} reports 0 rpm: reading #{self.count} of this run, "
                                f"{now - self.first:.1f} s after the first; {fmt_status(st)}; {liq}; "
                                f"first 16 bytes {raw[:16].hex()}"))
        elif self.count:
            out.append(("info", f"rpm back to normal after {self.count} zero reading(s) over "
                                f"{now - self.first:.1f} s (first zero to first normal reading; status is read "
                                f"every {STATUS_EVERY_S:g} s): {fmt_status(st)}; first 16 bytes {raw[:16].hex()}"))
            self.count, self.first = 0, None
        return out


def cmd_daemon(a):
    sensor = find_cpu_sensor()
    if not a.apply:
        print(f"daemon: reads the CPU every {DAEMON_TICK_S:g} s, sends 0xE0 on change and every {HOST_INTERVAL_S:g} s")
        print(f"filter       : rise at once; drop after {FALL_HOLD_S} s; hard limits: >= real-{LIMIT_BELOW_C}, "
              f">= real from {LIMIT_EXACT_FROM_C} C, >= real+{LIMIT_PLUS_C} from {LIMIT_PLUS5_FROM_C} C")
        print("cpu sensor   :", sensor or f"NOT FOUND (would send {FALLBACK_TEMP_C} C)")
        print("startup modes:", "not touched (--no-set-modes)" if not a.set_modes else
              f"fan {SERVICE_FAN_MODE}, pump {SERVICE_PUMP_MODE} (only changed if different)")
        print(f"safety       : sensor unreadable -> send {FALLBACK_TEMP_C} C"
              + (f", after {SENSOR_FAIL_LOOPS} readings also fan mode 4" if a.set_modes else ""))
        if a.set_modes:
            print(f"               liquid >= {LIQUID_ALARM_C} C ({LIQUID_ALARM_READS} plausible readings) -> "
                  f"fan mode 4 until < {LIQUID_CLEAR_C} C")
            print(f"               no plausible liquid reading for {LIQUID_FAULT_S} s -> fan mode 4")
        print(f"               on stop -> send {FALLBACK_TEMP_C} C")
        print("DRY RUN - nothing sent. Add --apply to run it.")
        return
    signal.signal(signal.SIGTERM, _on_sigterm)
    if FAKE_DEVICE is not None and getattr(a, "status_file", None) is None:
        a.status_file = ""            # never the real service's /run/waterforce: only explicit paths
    sensor_lost = not sensor          # one message when lost, one when found again
    moved_from = None
    last_search = time.monotonic()
    if sensor_lost:
        log("crit", f"no CPU temperature sensor found; sending {FALLBACK_TEMP_C} C and searching "
                    f"for it by name every {SENSOR_SEARCH_S:g} s")
    log("info", f"starting: sensor {sensor}, set modes: {a.set_modes}")
    c = None
    modes_checked = False
    sensor_fails = 0
    liquid_hot = False
    guard = LiquidGuard()
    zero_log = ZeroRpmLog()
    filt = TempFilter()
    forced = False          # fan mode 4 forced by a safety condition
    clean_stop = False      # True only when the loop ends by SIGTERM/Ctrl+C (see stop_value)
    last_sent = None        # value of the last 0xE0 report actually written
    last_send_t = last_status_t = last_log_t = -1e9
    last_err, last_err_t, last_stuck = None, -1e9, 0
    writer = StatusWriter(status_file_path(getattr(a, "status_file", None)))
    last_st, modes, last_write_t = None, None, -1e9     # for the status file only
    engine, control = start_lighting(a, writer.path)    # RGB: own thread, low-priority I/O
    sd_notify("READY=1")    # the loop below keeps running (and pinging) even without the cooler
    try:
        while True:
            now = time.monotonic()
            temp = read_cpu_temp(sensor)
            if temp is None and now - last_search >= SENSOR_SEARCH_S:
                # search by driver name + label again (the hwmon number can change); this is a
                # few small sysfs reads, it does not block the loop or the watchdog ping
                last_search = now
                found = find_cpu_sensor()
                if found:
                    t2 = read_cpu_temp(found)
                    if t2 is not None:
                        if found != sensor:
                            moved_from = sensor or "none"
                        sensor, temp = found, t2
            if temp is None and not sensor_lost:
                sensor_lost = True
                last_search = now - SENSOR_SEARCH_S      # first new search right away (next tick)
                log("warn", f"CPU temperature unreadable ({sensor}); sending {FALLBACK_TEMP_C} C and "
                            f"searching for the sensor by name every {SENSOR_SEARCH_S:g} s")
            elif temp is not None and sensor_lost:
                sensor_lost = False
                log("info", f"CPU sensor found: {sensor}, {temp:g} C"
                    + (f" (path changed, was {moved_from})" if moved_from else ""))
            moved_from = None
            sensor_fails = 0 if temp is not None else sensor_fails + 1
            sent = filt.update(temp, now)
            budget_end = time.monotonic() + LOOP_IO_BUDGET_S   # all cooler I/O of this loop
            try:
                if stuck_io_threads() >= STUCK_IO_LIMIT:
                    # do not pile up more threads; the watchdog (below) restarts the service
                    raise IOTimeout("too many hidraw I/O threads stuck in the kernel")
                if c is None:
                    c = try_open(a.device, budget_end)
                    if c is None:
                        raise OSError("cooler not found")
                    log("info", f"cooler on {c.path}")
                    engine.set_cooler(c)
                    last_sent = None
                    last_err = None
                c.deadline = budget_end
                # send at once when the value changes, otherwise keep it fresh every 2 s
                if sent != last_sent or now - last_send_t >= HOST_INTERVAL_S:
                    c.send(*host_data_bytes(sent))
                    if sent != last_sent:
                        real = "unreadable" if temp is None else f"{math.ceil(temp)} C"
                        log("info", f"send {sent} C (real {real})")
                    last_sent, last_send_t = sent, now
                if now - last_status_t >= STATUS_EVERY_S:
                    last_status_t = now
                    raw = c.query(CMD_STATUS)
                    st = parse_status(raw)
                    last_st = st
                    liq = st["liquid_temp_c"]
                    evs = guard.update(liq, now)
                    for ev in evs:
                        if ev == "ignored":
                            log("warn", f"ignored implausible liquid reading {liq} C, first 16 bytes "
                                        f"{raw[:16].hex()} ({guard.why})")
                        elif ev == "bad5":
                            log("crit", f"liquid sensor fault? {LIQUID_FAULT_READS} implausible readings in a "
                                        f"row; fan mode 4 if this lasts {LIQUID_FAULT_S} s")
                        elif ev == "fault":
                            log("crit", f"liquid sensor fault: no plausible liquid reading for {LIQUID_FAULT_S} s;"
                                        f" fan mode 4 as a precaution until {LIQUID_START_READS} close readings")
                        elif ev == "start":
                            log("info", f"liquid reading accepted: {liq} C ({LIQUID_START_READS} close readings)")
                        elif ev == "recovered":
                            log("info", f"liquid sensor plausible again: {liq} C "
                                        f"({LIQUID_START_READS} close readings)")
                        elif ev == "high":
                            log("warn", f"liquid {guard.accepted} C >= {LIQUID_ALARM_C} C "
                                        f"(reading {guard.streak} of {LIQUID_ALARM_READS})")
                        elif ev == "alarm":
                            log("crit", f"liquid {guard.accepted} C >= {LIQUID_ALARM_C} C "
                                        f"({LIQUID_ALARM_READS} plausible readings in a row)")
                        elif ev == "clear":
                            log("info", f"liquid back to {guard.accepted} C")
                    liquid_hot = guard.hot or guard.fault
                    for level, msg in zero_log.update(st, raw, now, "ignored" in evs):   # logging only
                        log(level, msg)
                    if a.verbose or now - last_log_t >= STATUS_LOG_S:
                        last_log_t = now
                        log("info", f"sending {sent} C   " + fmt_status(st))
                want_forced = a.set_modes and (liquid_hot or sensor_fails >= SENSOR_FAIL_LOOPS)
                if want_forced != forced:
                    forced = want_forced
                    log("warn" if forced else "info",
                        "forcing fan mode 4 (safety)" if forced else f"safety cleared, fan mode {SERVICE_FAN_MODE}")
                    modes_checked = False
                if not modes_checked:
                    modes = ensure_modes(c, 4 if forced else SERVICE_FAN_MODE, a.set_modes)
                    modes_checked = True
            except (OSError, TimeoutError) as e:
                msg = f"{type(e).__name__}: {e}"
                if msg != last_err or now - last_err_t >= 10:   # at most every 10 s per message
                    log("warn", f"cooler error: {msg}; closing and re-discovering")
                    last_err, last_err_t = msg, now
                engine.set_cooler(None)
                if c is not None:
                    c.close()
                c = None
                modes_checked = False   # re-check after a reconnect
                last_st, modes = None, None
            # Keep pinging while retrying. Stop only if I/O threads pile up stuck in the
            # kernel: then the process really is hung and systemd should restart it.
            stuck = stuck_io_threads()
            if stuck < STUCK_IO_LIMIT:
                sd_notify("WATCHDOG=1")
            elif stuck != last_stuck:
                log("crit", f"{stuck} hidraw I/O threads stuck in the kernel; no watchdog ping, "
                            "systemd will restart the service")
            last_stuck = stuck
            if now - last_write_t >= STATUS_WRITE_S:    # hand-off only: never waits, never raises
                last_write_t = now
                writer.submit(build_status(overall_state(c is not None, temp, guard), temp, sent, guard,
                                           last_st, modes, c.path if c is not None else None, forced,
                                           engine.status()))
            time.sleep(max(0.0, DAEMON_TICK_S - (time.monotonic() - now)))
    except KeyboardInterrupt:       # SIGTERM (systemd stop) or Ctrl+C: a clean stop
        clean_stop = True
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        sd_notify("STOPPING=1")
        stop_lighting(engine, control)     # no RGB frame may compete with the safe temperature
        temp = read_cpu_temp(sensor)
        writer.submit(build_status("shutting-down", temp, last_sent, guard, last_st, modes,
                                   c.path if c is not None else None, forced, engine.status()))
        writer.flush(0.3)       # short: the safe temperature below matters more
        leave_cooler(c, a.device, clean_stop, temp)


def cmd_safe_temp(a):
    """Used as ExecStopPost (runs after every stop). Same decision as the daemon's own stop:
    clean stop = SERVICE_RESULT=success (set by systemd); run by hand it is always 90 C."""
    result = os.environ.get("SERVICE_RESULT")
    clean = result == "success"
    real = read_cpu_temp(find_cpu_sensor())
    temp, why = stop_value(real, clean)
    print(f"SERVICE_RESULT={result or '(not set)'}, system state stopping: {system_stopping()}, "
          f"cpu {real if real is not None else 'unreadable'} -> send {temp} C once [{why}]:",
          build_report(*host_data_bytes(temp))[:12].hex())
    if not a.apply:
        print("DRY RUN - nothing sent. Add --apply to send it.")
        return
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if not send_safe_temp(None, a.device, temp, why):
        sys.exit(1)


def default_control_sockets():
    paths = [os.path.join(os.path.dirname(STATUS_FILE), LIGHTING_SOCKET)]
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        paths.append(os.path.join(xdg, "waterforce", LIGHTING_SOCKET))
    return paths


def lighting_exchange(path, req, timeout=2.0):
    """Send one request to the daemon's lighting socket; returns the reply dict."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC) as s:
        s.settimeout(timeout)
        s.connect(path)
        s.sendall((json.dumps(req, separators=(",", ":")) + "\n").encode())
        buf = b""
        while b"\n" not in buf and len(buf) < 65536:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.split(b"\n", 1)[0].decode())


def open_rgb_direct(explicit=None):
    """--direct: open the hidraw node WITHOUT any probe (no status query), so only RGB frames
    go out. More than one node needs --device."""
    if FAKE_DEVICE is not None:
        return FAKE_DEVICE
    nodes = [explicit] if explicit else find_nodes()
    if not nodes:
        sys.exit("no hidraw node for 1044:7a4d found. Is the cooler's USB cable connected?")
    if len(nodes) > 1:
        sys.exit(f"several hidraw nodes {nodes}: choose one with --device")
    try:
        return Cooler(nodes[0])
    except PermissionError:
        sys.exit(f"permission denied on {nodes[0]}. Install the udev rule (see README.md).")


def cmd_rgb(a):
    if a.action == "get":
        req = {"v": 1, "op": "get"}
    else:
        want = {"effect": "off" if a.action == "off" else ("static" if a.action == "color" else a.effect)}
        if getattr(a, "color", None) is not None:
            want["color"] = a.color
        if getattr(a, "brightness", None) is not None:
            want["brightness"] = a.brightness
        try:
            state = validate_lighting(want, RGB_DEFAULT)
        except ValueError as e:
            sys.exit(f"rgb: {e}")
        req = {"v": 1, "op": "set", "lighting": want}
        once, steps, _ = lighting_plan(state, None)
        print(f"lighting -> {describe_lighting(state)}")
        print("frames (first bytes, zero padded to 6144):",
              ", ".join(build_report(*f)[:len(f) + 1].hex(" ") for f in once) or "-")
        if steps:
            print(f"then looped: {len(steps)} steps of 99 cd, period {sum(h for _, h in steps):.3f} s")
        if a.direct and steps and a.seconds is None and a.apply:
            print("runs in the foreground until Ctrl+C (or --seconds)")
    if a.action != "get" and not a.apply:
        print("DRY RUN - nothing sent. Add --apply to send it "
              "(through the service; --direct writes to hidraw itself).")
        return
    if a.direct:
        if a.action == "get":
            sys.exit("rgb get needs the service (the cooler cannot report its lighting)")
        c = open_rgb_direct(a.device)
        engine = LightingEngine(lambda level, msg: print(f"{level}: {msg}", file=sys.stderr, flush=True))
        engine.set_state(state)
        engine.set_cooler(c)
        engine.start()
        signal.signal(signal.SIGTERM, _on_sigterm)
        try:
            if steps:
                if a.seconds is None:
                    while True:
                        time.sleep(1)
                time.sleep(a.seconds)
            elif not engine.idle.wait(5):
                sys.exit(f"rgb: frames not sent within 5 s ({engine.last_error or 'device busy'})")
        except KeyboardInterrupt:
            pass
        finally:
            engine.stop()
            print(f"sent {engine.sent} frame(s), skipped {engine.skipped}, errors {engine.errors}")
        return
    paths = [a.socket] if a.socket else default_control_sockets()
    errors = []
    for path in paths:
        if not os.path.exists(path):
            errors.append(f"{path}: not found")
            continue
        try:
            reply = lighting_exchange(path, req)
        except PermissionError:
            sys.exit(f"permission denied on {path}: add your user to the group 'waterforce' "
                     "(sudo usermod -aG waterforce $USER) and log in again")
        except (OSError, ValueError) as e:
            errors.append(f"{path}: {type(e).__name__}: {e}")
            continue
        if not reply.get("ok"):
            sys.exit(f"rgb: the service rejected it: {reply.get('error')}")
        cur = reply.get("lighting")
        print("lighting now:", describe_lighting(cur) if cur else "never set (left as the cooler has it)")
        return
    sys.exit("rgb: no lighting control socket reachable (is the service running?): " + "; ".join(errors))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--device", help="explicit /dev/hidrawN node")
    p.add_argument("--fake-device", action="store_true",
                   help="no hardware: frames are logged (stderr) instead of sent; replies are made up")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    sub.add_parser("info").set_defaults(fn=cmd_info)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("monitor").set_defaults(fn=cmd_monitor)
    sub.add_parser("modes").set_defaults(fn=cmd_modes)
    sp = sub.add_parser("curve")
    sp.add_argument("kind", choices=["fan", "pump"])
    sp.set_defaults(fn=cmd_curve)
    sm = sub.add_parser("set-mode")
    sm.add_argument("kind", choices=["fan", "pump"])
    sm.add_argument("mode", type=int)
    sm.add_argument("--apply", action="store_true", help="actually send (default: dry run)")
    sm.add_argument("--save", action="store_true", help="also send the save command (0xB6)")
    sm.set_defaults(fn=cmd_set_mode)
    sh = sub.add_parser("host-temp", help="send the CPU temperature (report 0xE0) every 2 s")
    sh.add_argument("--apply", action="store_true", help="actually send (default: dry run)")
    sh.add_argument("--once", action="store_true", help="send one report and exit")
    sh.add_argument("--quiet", action="store_true", help="print only errors and fallbacks")
    sh.set_defaults(fn=cmd_host_temp)
    sd = sub.add_parser("daemon", help="service: host temperature + mode check + safety fallbacks")
    sd.add_argument("--apply", action="store_true", help="actually run (default: dry run)")
    sd.add_argument("--no-set-modes", dest="set_modes", action="store_false",
                    help="never change fan/pump modes (no startup check, no fan-4 fallback)")
    sd.add_argument("--verbose", action="store_true", help="log every loop, not once a minute")
    sd.add_argument("--status-file", metavar="PATH", default=None,
                    help="JSON state for the GUI, rewritten every second (default: "
                         "$RUNTIME_DIRECTORY/status.json, else /run/waterforce/status.json; '' = off)")
    sd.add_argument("--control-socket", metavar="PATH", default=None,
                    help="lighting control socket, mode 0660 (default: control.sock next to the status "
                         "file; '' = off)")
    sd.add_argument("--lighting-file", metavar="PATH", default=None,
                    help="saved lighting setting (default: $STATE_DIRECTORY/lighting.json; '' = off)")
    sd.set_defaults(fn=cmd_daemon)
    sr = sub.add_parser("rgb", help="ring lighting: through the service, or --direct (dry run by default)")
    rsub = sr.add_subparsers(dest="action", required=True)
    for name in ("color", "off", "effect", "get"):
        rp = rsub.add_parser(name)
        if name == "color":
            rp.add_argument("color", help="RRGGBB")
        if name == "effect":
            rp.add_argument("effect", choices=[e for e in RGB_EFFECTS if e != "off"])
            rp.add_argument("--color", help="RRGGBB (static, flash, dflash, pulse)")
        if name in ("color", "effect"):
            rp.add_argument("--brightness", type=int, help="0-100 (default 80, like GCC)")
        if name != "get":
            rp.add_argument("--apply", action="store_true", help="actually send (default: dry run)")
            rp.add_argument("--direct", action="store_true",
                            help="write to hidraw from this process (no service; only 99 cd / 99 c9 frames)")
            rp.add_argument("--seconds", type=float, help="--direct effects: run time (default: until Ctrl+C)")
        else:
            rp.set_defaults(apply=True, direct=False)
        rp.add_argument("--socket", help="lighting control socket of the service")
        rp.set_defaults(fn=cmd_rgb)
    ss = sub.add_parser("safe-temp", help=f"send {FALLBACK_TEMP_C} C once (used by the service on stop)")
    ss.add_argument("--apply", action="store_true", help="actually send (default: dry run)")
    ss.set_defaults(fn=cmd_safe_temp)
    a = p.parse_args()
    if a.fake_device:
        global FAKE_DEVICE
        FAKE_DEVICE = FakeDevice()
    a.fn(a)


if __name__ == "__main__":
    main()
