#!/usr/bin/env python3
"""Offline tests for waterforce.py: no cooler, no real sensor, nothing is sent to hardware.

    python3 -m unittest discover -s tests -v        (about 1 minute)

A fake cooler (in memory, or on a socketpair that behaves like a hidraw node), a fake
sysfs hwmon tree in a temporary directory, and a fake NOTIFY_SOCKET stand in for the real
things. The daemon runs in the test's main thread and is stopped with SIGTERM.
"""
import io
import contextlib
import math
import os
import random
import re
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import waterforce as wf  # noqa: E402

ORIG = {k: getattr(wf, k) for k in ("try_open", "find_nodes", "find_cpu_sensor", "read_cpu_temp", "os",
                                     "HWMON_GLOB", "DAEMON_TICK_S", "STATUS_EVERY_S", "FALL_HOLD_S",
                                     "SENSOR_SEARCH_S", "LIQUID_FAULT_S", "system_stopping")}


def write(path, text):
    """Write a small file and close it (fake sysfs entries)."""
    with open(path, "w") as f:
        f.write(text)


def limits_ok(sent, real):
    r = math.ceil(real)
    return sent >= r - 8 and (r < 60 or sent >= r) and (r < 75 or sent >= r + 5)


class FakeCooler:
    """In-memory cooler: records e0 values and mode writes; liquid values from a list."""

    def __init__(self, liquids=None, fan=1, pump=0, pump_zero=None):
        self.path = "fake"
        self.fan, self.pump = fan, pump
        self.liquids = list(liquids or [])
        self.pump_zero = list(pump_zero or [])      # per status reply: True -> pump 0 rpm
        self.sends, self.modes = [], []
        self.t0 = time.monotonic()

    def send(self, *b):
        if b[0] == wf.CMD_SET_MODE:
            if b[1] == wf.TYPE_FAN:
                self.fan = b[2]
            else:
                self.pump = b[2]
            self.modes.append((b[1], b[2]))
        elif b[0] == wf.CMD_HOST_DATA:
            self.sends.append((time.monotonic() - self.t0, b[2], bytes(b[3:11])))

    def query(self, cmd, *a, timeout=1.5):
        r = bytearray(256)
        r[0], r[1] = 0x99, cmd
        if cmd == wf.CMD_MODES:
            r[2], r[3] = self.fan, self.pump
        if cmd == wf.CMD_STATUS:
            r[2], r[3], r[5], r[6], r[8], r[9] = 0x40, 4, 0x40, 8, 42, 65
            r[13] = self.liquids.pop(0) if self.liquids else 22
            if self.pump_zero and self.pump_zero.pop(0):
                r[5] = r[6] = r[7] = 0
        return bytes(r)

    def close(self):
        pass


class NotifyCollector:
    def __init__(self):
        self.dir = tempfile.mkdtemp()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(self.dir + "/notify")
        os.environ["NOTIFY_SOCKET"] = self.dir + "/notify"
        self.msgs = []
        self.t0 = time.monotonic()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                m = self.sock.recv(64).decode()
            except OSError:
                return
            self.msgs.append((time.monotonic() - self.t0, m))

    def watchdog_gaps(self):
        ts = [t for t, m in self.msgs if m == "WATCHDOG=1"]
        return [b - a for a, b in zip(ts, ts[1:])]

    def close(self):
        os.environ.pop("NOTIFY_SOCKET", None)
        self.sock.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def run_daemon(seconds, events=(), set_modes=True, status_file=""):
    """Run cmd_daemon for `seconds`, firing (time, fn) events; return its log text.
    status_file "" = no status file (never touch the real /run/waterforce in tests)."""
    timers = [threading.Timer(t, fn) for t, fn in events]
    timers.append(threading.Timer(seconds, lambda: os.kill(os.getpid(), signal.SIGTERM)))
    for t in timers:
        t.start()
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            wf.cmd_daemon(types.SimpleNamespace(apply=True, set_modes=set_modes, verbose=False, device=None,
                                                status_file=status_file))
    finally:
        for t in timers:
            t.cancel()
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.default_int_handler)
    return buf.getvalue()


class Base(unittest.TestCase):
    def tearDown(self):
        for k, v in ORIG.items():
            setattr(wf, k, v)


class TestFilter(Base):
    def test_hard_limits_random(self):
        random.seed(7)
        bad = 0
        for _ in range(300):
            f, t, r = wf.TempFilter(), 0.0, 30.0
            for _ in range(500):
                t += 0.5
                m = random.random()
                if m < 0.02:
                    real = None
                else:
                    r = random.uniform(20, 100) if m < 0.06 else min(100, max(15, r + random.gauss(0, 1.5)))
                    real = r
                s = f.update(real, t)
                if real is None:
                    self.assertEqual(s, wf.FALLBACK_TEMP_C)
                else:
                    bad += not limits_ok(s, real)
        self.assertEqual(bad, 0)

    def test_cases(self):
        f = wf.TempFilter()
        self.assertEqual(f.update(30, 0), 30)       # first value: the real temperature
        self.assertEqual(f.update(36, 0.5), 30)     # small rise below 60: hold
        self.assertEqual(f.update(54, 1.0), 48)     # spike: real - 6 (limit real - 8)
        self.assertEqual(f.update(60, 1.5), 62)     # from 60: real + 2
        self.assertEqual(f.update(75, 2.0), 82)     # from 75: real + 5 + 2
        got = [f.update(35, 2.5 + k * 0.5) for k in range(25)]
        self.assertEqual(got[0], 82)
        self.assertEqual(got[-1], 29)               # dropped after the 10 s hold
        g = wf.TempFilter()
        g.update(40, 0)
        self.assertEqual(g.update(None, 0.5), 90)   # sensor gone: 90 at once
        self.assertEqual(g.update(80, 1.0), 90)     # back at 80: stays >= 85 (here 90)


def feed(g, values, t0=0.0, step=1.0):
    """Feed liquid readings 1 s apart; return the list of event lists and the next time."""
    out = []
    for i, v in enumerate(values):
        out.append(g.update(v, t0 + i * step))
    return out, t0 + len(values) * step


class TestLiquidGuard(Base):
    def test_false_pairs_do_not_alarm(self):
        """The 21:28:39 (47, 47) and 21:37:46 (64, 64) pairs, at idle 21 C."""
        g = wf.LiquidGuard()
        ev, t = feed(g, [21, 21, 21])
        self.assertEqual(ev[-1], ["start"])
        for pair in (47, 64, 99, 191, 240):
            ev, t = feed(g, [21, 21, pair, pair, 21, 21], t)
            self.assertEqual(ev[2:4], [["ignored"], ["ignored"]], pair)
            self.assertFalse(g.hot or g.fault, pair)
            self.assertEqual(g.accepted, 21)
        g = wf.LiquidGuard()                       # the pair arrives right at service start
        ev, t = feed(g, [47, 47, 21, 21, 21])
        self.assertEqual(ev[:4], [[], [], [], []])
        self.assertEqual(ev[4], ["start"])
        self.assertEqual(g.accepted, 21)
        g = wf.LiquidGuard()                       # three close readings needed at start
        ev, t = feed(g, [21, 64, 64, 21, 21, 21])
        self.assertEqual(sum(e.count("start") for e in ev), 1)
        self.assertEqual(ev[5], ["start"])
        self.assertFalse(g.hot)
        g = wf.LiquidGuard()                       # step of exactly 4 is real, 5 is not
        feed(g, [30, 30, 30])
        self.assertEqual(g.update(34, 10), [])
        self.assertEqual(g.update(39, 11), ["ignored"])
        self.assertIn("differs from the last accepted 34 C", g.why)

    def test_slow_real_rise_alarms_on_5th_reading(self):
        g = wf.LiquidGuard()
        rise = list(range(30, 45)) + [46] * 8    # +1 C per second, then holds at 46
        first_high = alarm_t = None
        for i, v in enumerate(rise):
            ev = g.update(v, float(i))
            if v >= 45 and first_high is None:
                first_high = i
            if "alarm" in ev:
                alarm_t = i
            self.assertNotIn("ignored", ev)
        self.assertIsNotNone(alarm_t)
        self.assertEqual(alarm_t - first_high, 4)                  # the 5th reading >= 45
        self.assertLessEqual(alarm_t - first_high, 5)              # i.e. within 5 s
        self.assertTrue(g.hot)
        ev, t = feed(g, [44, 41, 39], 100.0)                       # clears below 40
        self.assertEqual(ev[-1], ["clear"])
        g = wf.LiquidGuard()                                       # 4 high + 1 low: no alarm
        ev, t = feed(g, [44, 44, 44, 46, 46, 46, 46, 44, 46, 46])
        self.assertFalse(g.hot)
        g = wf.LiquidGuard()                                       # starting already hot
        ev, t = feed(g, [46, 46, 46, 46, 46])
        self.assertEqual(ev[2], ["start", "high", "high", "high"])
        self.assertEqual(ev[4], ["alarm"])

    def test_sensor_fault_after_30_s(self):
        g = wf.LiquidGuard()
        ev, t = feed(g, [22, 22, 22])
        junk = [223, 64, 150, 47] * 10                             # nothing plausible, 1 s apart
        ev, t2 = feed(g, junk, t)
        self.assertIn("bad5", ev[4])
        fault_i = next(i for i, e in enumerate(ev) if "fault" in e)
        self.assertEqual(fault_i, 30)                              # exactly 30 s after the first
        self.assertTrue(all(not g_e or "fault" not in g_e for g_e in ev[:30]))
        self.assertTrue(g.fault)
        self.assertEqual(sum(e.count("fault") for e in ev), 1)     # reported once
        ev, t3 = feed(g, [23, 23, 23], t2)
        self.assertEqual(ev[-1], ["recovered"])
        self.assertFalse(g.fault)
        self.assertEqual(g.accepted, 23)
        g = wf.LiquidGuard()                                       # real liquid moved while the
        feed(g, [22, 22, 22])                                      # reference was stale: fault, then
        ev, t = feed(g, [31] * 34, 10.0)                           # re-acquire, never stuck
        self.assertIn("fault", ev[30])
        self.assertEqual(ev[33], ["recovered"])                     # 3 new close readings after the fault
        self.assertEqual(g.accepted, 31)
        g = wf.LiquidGuard()                                       # never close at start
        ev, t = feed(g, [20, 30, 40, 50, 60, 70] * 6)
        self.assertIn("fault", ev[30])
        self.assertTrue(g.fault)


class TestSafeTemp(Base):
    def test_reason_is_printed(self):
        class Deny:
            def __getattr__(self, k):
                return getattr(ORIG["os"], k)

            def open(self, path, flags, *a):
                raise PermissionError(13, "Permission denied", path)
        wf.os = Deny()
        wf.find_nodes = lambda: ["/dev/hidrawX"]
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf), contextlib.redirect_stdout(buf):
            ok = wf.send_safe_temp(None)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        self.assertFalse(ok)
        self.assertIn("permission denied", buf.getvalue())
        self.assertIn("uaccess", buf.getvalue())


class TestDaemon(Base):
    def setUp(self):
        wf.DAEMON_TICK_S, wf.STATUS_EVERY_S, wf.FALL_HOLD_S = 0.05, 0.05, 0.5
        self.notify = NotifyCollector()

    def tearDown(self):
        self.notify.close()
        super().tearDown()

    def test_glitch_alarm_modes_and_stop(self):
        # start (3 close), 223 glitch, a false 47/47 pair, a slow real rise to 46 held for 5
        # readings (alarm), then down to 22
        liquids = ([22, 22, 22, 223, 47, 47, 22, 26, 30, 34, 38, 42, 44] + [46] * 5
                   + [42, 38, 34, 30, 26, 22])
        cooler = FakeCooler(liquids=liquids, fan=6, pump=4)
        wf.try_open = lambda d=None, dl=None, errors=None: cooler
        wf.read_cpu_temp = lambda p: 33.0
        log = run_daemon(3.0)
        self.assertIn("liquid reading accepted: 22 C (3 close readings)", log)
        self.assertIn("ignored implausible liquid reading 223 C, first 16 bytes", log)
        self.assertEqual(log.count("ignored implausible liquid reading 47 C, first 16 bytes"), 2)
        self.assertIn("(differs from the last accepted 22 C by more than 4 C)", log)
        for k in range(1, 5):
            self.assertEqual(log.count(f"(reading {k} of 5)"), 1)          # 4 warnings, then alarm
        self.assertEqual(log.count("5 plausible readings in a row"), 1)
        self.assertEqual(log.count("forcing fan mode 4"), 1)
        self.assertEqual(cooler.modes[:2], [(1, 1), (2, 0)])               # startup: fan 1, pump 0
        fan = [m for typ, m in cooler.modes if typ == wf.TYPE_FAN]
        self.assertEqual(fan, [1, 4, 1])                                   # 4 on alarm, back to 1
        self.assertIn("liquid back to 38 C", log)
        self.assertNotIn("sensor fault", log)
        self.assertEqual(cooler.sends[-1][1], 90)                          # 90 on stop
        self.assertTrue(all(tail == bytes(wf.HOST_DATA_TAIL) for _, _, tail in cooler.sends))
        self.assertIn("READY=1", [m for _, m in self.notify.msgs])

    def test_sensor_fault_forces_mode_4_without_blocking(self):
        """Implausible liquid for LIQUID_FAULT_S (0.6 s here) -> CRITICAL + fan mode 4,
        watchdog pings keep coming; 3 close readings -> back to fan mode 1."""
        wf.LIQUID_FAULT_S = 0.6
        cooler = FakeCooler(liquids=[22, 22, 22] + [223, 64, 150, 47] * 8 + [25] * 4, fan=1, pump=0)
        wf.try_open = lambda d=None, dl=None, errors=None: cooler
        wf.read_cpu_temp = lambda p: 33.0
        log = run_daemon(3.0)
        self.assertEqual(log.count("liquid sensor fault: no plausible liquid reading for 0.6 s"), 1)
        self.assertIn("liquid sensor plausible again: 25 C", log)
        fan = [m for typ, m in cooler.modes if typ == wf.TYPE_FAN]
        self.assertEqual(fan, [4, 1])                                      # fault -> 4 -> back to 1
        pings = [t for t, m in self.notify.msgs if m == "WATCHDOG=1"]
        self.assertGreater(len(pings), 20)
        self.assertLess(max(b - a for a, b in zip(pings, pings[1:])), 0.5)  # never blocked
        self.assertEqual(cooler.sends[-1][1], 90)

    def test_no_set_modes(self):
        cooler = FakeCooler(liquids=[46, 46, 30], fan=6, pump=4)
        wf.try_open = lambda d=None, dl=None, errors=None: cooler
        wf.read_cpu_temp = lambda p: 33.0
        log = run_daemon(1.0, set_modes=False)
        self.assertEqual(cooler.modes, [])
        self.assertIn("left unchanged (--no-set-modes)", log)
        self.assertEqual(cooler.sends[-1][1], 90)


class TestSensorSearch(Base):
    """Sensor missing at start, appears late, vanishes, returns at a NEW hwmon path."""

    def test_late_vanish_new_path(self):
        wf.DAEMON_TICK_S, wf.STATUS_EVERY_S, wf.FALL_HOLD_S, wf.SENSOR_SEARCH_S = 0.1, 0.1, 1.0, 1.0
        notify = NotifyCollector()
        root = tempfile.mkdtemp()
        wf.HWMON_GLOB = root + "/hwmon*"
        os.makedirs(root + "/hwmon0")
        write(root + "/hwmon0/name", "acpitz\n")
        real_find = ORIG["find_cpu_sensor"]

        def slow_find():            # searching made slow on purpose: must not stall the loop
            time.sleep(0.3)
            return real_find()
        wf.find_cpu_sensor = slow_find

        def make(n, temp):
            d = f"{root}/hwmon{n}"
            os.makedirs(d, exist_ok=True)
            write(d + "/name", "coretemp\n")
            write(d + "/temp1_label", "Package id 0\n")
            write(d + "/temp1_input", f"{temp * 1000}\n")
        cooler = FakeCooler()
        wf.try_open = lambda d=None, dl=None, errors=None: cooler
        try:
            log = run_daemon(12.0, events=[
                (1.0, lambda: make(3, 30)),
                (4.0, lambda: shutil.rmtree(root + "/hwmon3")),
                (6.0, lambda: make(7, 80)),
                (8.5, lambda: write(root + "/hwmon7/temp1_input", "40000\n")),
            ])
        finally:
            notify.close()
            shutil.rmtree(root, ignore_errors=True)
        self.assertEqual(log.count("no CPU temperature sensor found"), 1)
        self.assertEqual(log.count("CPU temperature unreadable"), 1)          # one message on loss
        self.assertEqual(log.count("CPU sensor found"), 2)                    # one message per return
        self.assertIn("hwmon7/temp1_input, 80 C (path changed, was", log)
        fan = [m for typ, m in cooler.modes if typ == wf.TYPE_FAN]
        self.assertEqual(fan, [4, 1, 4, 1])                                   # mode 4 <-> 1, automatic
        for m in re.finditer(r"send (\d+) C \(real (\d+) C\)", log):
            self.assertTrue(limits_ok(int(m.group(1)), int(m.group(2))), m.group(0))
        after80 = [v for t, v, _ in cooler.sends if 6.0 < t < 8.5]
        self.assertTrue(after80 and min(after80) >= 85, after80)              # 80 C -> never below 85
        self.assertEqual([v for t, v, _ in cooler.sends if t < 11.9][-1], 34)  # back to real (40-6)
        self.assertEqual(cooler.sends[-1][1], 90)                             # 90 on stop
        self.assertLess(max(notify.watchdog_gaps()), 2.0)


class TestDeviceLoss(Base):
    """Writes/opens hang (failed USB resume), the node disappears, then comes back."""

    def test_watchdog_keeps_pinging(self):
        hang = {"on": False, "node": True}
        fds = {}

        def responder(sock):
            while True:
                try:
                    d = sock.recv(8192)
                except OSError:
                    return
                if not d:
                    return
                if hang["on"] or d[1] not in (wf.CMD_STATUS, wf.CMD_MODES):
                    continue
                r = bytearray(256)
                r[0], r[1] = 0x99, d[1]
                if d[1] == wf.CMD_STATUS:
                    r[2], r[3], r[5], r[6], r[13] = 0x40, 4, 0x40, 8, 22
                else:
                    r[2], r[3] = 1, 0
                try:
                    sock.send(bytes(r))
                except OSError:
                    return

        real_os = ORIG["os"]

        class OsProxy:
            def __getattr__(self, k):
                return getattr(real_os, k)

            def open(self, path, flags, *a):
                if path != "fake0":
                    return real_os.open(path, flags, *a)
                if hang["on"]:
                    time.sleep(12)
                    raise OSError(19, "No such device")
                a_, b_ = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                threading.Thread(target=responder, args=(b_,), daemon=True).start()
                fd = a_.detach()
                real_os.set_blocking(fd, False)
                fds[fd] = b_
                return fd

            def write(self, fd, data):
                if fd in fds and hang["on"]:        # like a hidraw write during a failed resume
                    time.sleep(12)
                    raise OSError(108, "Cannot send after transport endpoint shutdown")
                return real_os.write(fd, data)
        wf.os = OsProxy()
        wf.find_nodes = lambda: ["fake0"] if hang["node"] else []
        wf.read_cpu_temp = lambda p: 33.0
        wf.try_open = ORIG["try_open"]
        notify = NotifyCollector()
        try:
            log = run_daemon(18.0, events=[
                (2.0, lambda: hang.update(on=True)),
                (6.0, lambda: hang.update(node=False)),
                (12.0, lambda: hang.update(node=True, on=False)),
            ])
        finally:
            notify.close()
        self.assertLess(max(notify.watchdog_gaps()), 10.0 / 2)
        self.assertEqual(log.count("cooler on fake0"), 2)                   # found again
        self.assertIn("stopping: sent safe 90 C", log)


class TestZeroRpmLog(Base):
    """Logging only: every 0 rpm reading, raw bytes, run length and duration."""

    @staticmethod
    def reply(fan=1088, pump=2112, liquid=22):
        r = bytearray(256)
        r[0], r[1] = 0x99, wf.CMD_STATUS
        r[2:5] = fan.to_bytes(3, "little")
        r[5:8] = pump.to_bytes(3, "little")
        r[8], r[9], r[13] = 42, 65, liquid
        return bytes(r)

    def test_run_counting_and_glitch_link(self):
        z = wf.ZeroRpmLog()
        out = []
        seq = [(0.0, self.reply(liquid=191)), (5.0, self.reply()),            # glitch, no zero
               (10.0, self.reply(pump=0)), (11.0, self.reply(pump=0, liquid=207)),
               (12.0, self.reply(pump=0, fan=0)), (13.0, self.reply())]
        for t, raw in seq:
            out += z.update(wf.parse_status(raw), raw, t)
        crit = [m for lvl, m in out if lvl == "crit"]
        info = [m for lvl, m in out if lvl == "info"]
        self.assertEqual(len(crit), 3)                                        # every zero reading
        self.assertIn("pump reports 0 rpm: reading #1 of this run, 0.0 s after the first", crit[0])
        self.assertIn("last implausible liquid reading 10.0 s ago", crit[0])
        self.assertIn("reading #2", crit[1])
        self.assertIn("liquid 207 C IMPLAUSIBLE in the same reply", crit[1])
        self.assertIn("fan and pump reports 0 rpm: reading #3", crit[2])
        self.assertIn("first 16 bytes 99da4004000000002a41", crit[0])         # raw: pump bytes 5-7 = 0
        self.assertEqual(len(info), 1)
        self.assertIn("rpm back to normal after 3 zero reading(s) over 3.0 s", info[0])
        self.assertEqual(z.update(wf.parse_status(self.reply()), self.reply(), 14.0), [])   # quiet again

    def test_daemon_logs_every_zero_and_behaviour_unchanged(self):
        wf.DAEMON_TICK_S, wf.STATUS_EVERY_S = 0.05, 0.05
        notify = NotifyCollector()
        cooler = FakeCooler(liquids=[22, 22, 22, 22, 223], pump_zero=[False, False, True, True, True])
        wf.try_open = lambda d=None, dl=None, errors=None: cooler
        wf.read_cpu_temp = lambda p: 33.0
        try:
            log = run_daemon(1.0)
        finally:
            notify.close()
        self.assertEqual(log.count("pump reports 0 rpm: reading #"), 3)
        self.assertIn("reading #3 of this run", log)
        self.assertIn("IMPLAUSIBLE in the same reply", log)                    # 3rd zero had liquid 223
        self.assertIn("rpm back to normal after 3 zero reading(s)", log)
        self.assertEqual(cooler.modes, [])                                     # no behaviour change
        self.assertNotIn("forcing fan mode 4", log)
        self.assertEqual(cooler.sends[-1][1], 90)


class TestStatusFile(Base):
    """/run/waterforce/status.json for the GUI: atomic, 0644, every second, never blocking."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = self.dir + "/status.json"
        self.notify = NotifyCollector()
        wf.DAEMON_TICK_S, wf.STATUS_EVERY_S = 0.05, 0.05
        wf.read_cpu_temp = lambda p: 33.0
        self.orig_write_s, self.orig_writer = wf.STATUS_WRITE_S, wf.StatusWriter._write
        wf.STATUS_WRITE_S = 0.1

    def tearDown(self):
        wf.STATUS_WRITE_S, wf.StatusWriter._write = self.orig_write_s, self.orig_writer
        self.notify.close()
        shutil.rmtree(self.dir, ignore_errors=True)
        super().tearDown()

    def test_content_mode_atomic_and_states(self):
        import json
        cooler = FakeCooler()
        present = {"on": True}
        wf.try_open = lambda d=None, dl=None, errors=None: cooler if present["on"] else None
        real_query = cooler.query

        def query(*a, **k):                                 # unplugged: reads fail
            if not present["on"]:
                raise OSError(19, "No such device")
            return real_query(*a, **k)
        cooler.query = query
        seen = []

        def sample():
            while not stop.is_set():
                try:
                    with open(self.path) as f:
                        seen.append(json.load(f))           # never a half-written file
                except FileNotFoundError:
                    pass
                time.sleep(0.01)
        stop = threading.Event()
        th = threading.Thread(target=sample, daemon=True)
        th.start()
        old_umask = os.umask(0o027)                         # like the unit's UMask=0027
        try:
            run_daemon(2.0, events=[(0.8, lambda: present.update(on=False))], status_file=self.path)
        finally:
            os.umask(old_umask)
            stop.set()
            th.join()
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o644)
        self.assertEqual(os.listdir(self.dir), ["status.json"])          # no temp files left
        states = [s["state"] for s in seen]
        self.assertIn("ok", states)
        self.assertIn("cooler-missing", states)
        with open(self.path) as f:
            self.assertEqual(json.load(f)["state"], "shutting-down")  # last write on stop
        ok = [s for s in seen if s["state"] == "ok"][-1]      # the first ones: liquid not confirmed yet
        for k in ("time", "version", "cpu_temp_c", "sent_temp_c", "liquid_temp_c", "fan_rpm", "fan_duty",
                  "pump_rpm", "pump_duty", "fan_mode", "pump_mode", "warnings"):
            self.assertIn(k, ok)
        self.assertEqual((ok["cpu_temp_c"], ok["liquid_temp_c"], ok["fan_rpm"], ok["fan_mode"], ok["pump_mode"]),
                         (33.0, 22, 0x0440, 1, 0))
        self.assertEqual(ok["version"], wf.__version__)
        missing = next(s for s in seen if s["state"] == "cooler-missing")
        self.assertIsNone(missing["fan_rpm"])
        self.assertTrue(any("cooler error" in w["message"] for w in missing["warnings"]))
        self.assertLessEqual(len(seen[-1]["warnings"]), 5)

    def test_write_errors_and_hangs_never_block(self):
        cooler = FakeCooler()
        wf.try_open = lambda d=None, dl=None, errors=None: cooler
        log = run_daemon(1.0, status_file=self.dir + "/no/such/dir/status.json")  # error: ignored
        self.assertNotIn("Traceback", log)
        self.assertEqual(cooler.sends[-1][1], 90)
        wf.StatusWriter._write = lambda self, data: time.sleep(30)            # a write that hangs
        t = time.monotonic()
        cooler = FakeCooler()
        log = run_daemon(1.5, status_file=self.path)
        self.assertLess(time.monotonic() - t, 2.5)                            # stop not held up
        self.assertLess(max(self.notify.watchdog_gaps()), 0.5)                # pings never stopped
        self.assertEqual(cooler.sends[-1][1], 90)                             # safe value still sent


class TestShutdownException(Base):
    """Stop value: 90 C always, except a clean stop during system shutdown/reboot: real + 5."""

    def fake_systemctl(self, body):
        """Put a fake `systemctl` first in PATH; returns a restore function."""
        d = tempfile.mkdtemp()
        write(d + "/systemctl", "#!/bin/sh\n" + body + "\n")
        os.chmod(d + "/systemctl", 0o755)
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = d + ":" + old

        def restore():
            os.environ["PATH"] = old
            shutil.rmtree(d, ignore_errors=True)
        return restore

    def test_system_state_query(self):
        cases = [("echo stopping; exit 1", True), ("echo running", False), ("echo degraded; exit 1", False),
                 ("echo starting; exit 1", False), ("exit 1", False), ("echo garbage", False)]
        for body, want in cases:
            restore = self.fake_systemctl(body)
            try:
                self.assertEqual(wf.system_stopping(), want, body)
            finally:
                restore()
        restore = self.fake_systemctl("sleep 30; echo stopping")      # hangs: must not block the stop
        try:
            t = time.monotonic()
            self.assertFalse(wf.system_stopping())
            self.assertLess(time.monotonic() - t, wf.STATE_QUERY_TIMEOUT_S + 1.0)
        finally:
            restore()
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = tempfile.mkdtemp()                         # no systemctl at all
        try:
            self.assertFalse(wf.system_stopping())
        finally:
            os.environ["PATH"] = old

    def test_stop_value_rules(self):
        orig = wf.system_stopping
        try:
            wf.system_stopping = lambda: True
            self.assertEqual(wf.stop_value(40.0, True)[0], 45)          # the exception
            self.assertEqual(wf.stop_value(40.0, False)[0], 90)         # kill/crash/watchdog
            self.assertEqual(wf.stop_value(None, True)[0], 90)          # sensor failure
            for r in range(0, 101):                                     # never below real
                v = wf.stop_value(float(r), True)[0]
                self.assertGreaterEqual(wf.host_data_bytes(v)[2], r)
                self.assertTrue(limits_ok(v, r))
            wf.system_stopping = lambda: False
            self.assertEqual(wf.stop_value(40.0, True)[0], 90)          # systemctl stop/restart
        finally:
            wf.system_stopping = orig

    def run_daemon_stop(self, stopping):
        wf.DAEMON_TICK_S, wf.STATUS_EVERY_S = 0.05, 0.05
        notify = NotifyCollector()
        cooler = FakeCooler()
        wf.try_open = lambda d=None, dl=None, errors=None: cooler
        wf.read_cpu_temp = lambda p: 40.0
        orig = wf.system_stopping
        wf.system_stopping = lambda: stopping
        try:
            run_daemon(0.8)
        finally:
            wf.system_stopping = orig
            notify.close()
        return cooler.sends[-1][1]

    def run_exec_stop_post(self, service_result, stopping, real=40.0):
        cooler = FakeCooler()
        wf.try_open = lambda d=None, dl=None, errors=None: cooler
        wf.find_cpu_sensor = lambda: "/fake/temp1_input"
        wf.read_cpu_temp = lambda p: real
        orig = wf.system_stopping
        wf.system_stopping = lambda: stopping
        old = os.environ.pop("SERVICE_RESULT", None)
        if service_result is not None:
            os.environ["SERVICE_RESULT"] = service_result
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                wf.cmd_safe_temp(types.SimpleNamespace(apply=True, device=None))
        finally:
            wf.system_stopping = orig
            os.environ.pop("SERVICE_RESULT", None)
            if old is not None:
                os.environ["SERVICE_RESULT"] = old
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            signal.signal(signal.SIGINT, signal.default_int_handler)
        return cooler.sends[-1][1]

    def test_exec_stop_post_rules(self):
        self.assertEqual(self.run_exec_stop_post("success", True), 45)        # shutdown, clean
        for result in ("signal", "watchdog", "exit-code", "core-dump", "timeout", None):
            self.assertEqual(self.run_exec_stop_post(result, True), 90, result)  # kill/crash/by hand
        self.assertEqual(self.run_exec_stop_post("success", False), 90)       # systemctl stop/restart
        self.assertEqual(self.run_exec_stop_post("success", True, real=None), 90)  # sensor failure

    def test_daemon_and_exec_stop_post_agree(self):
        """The last write (ExecStopPost) and the daemon's own write must be the same."""
        for stopping in (True, False):
            main = self.run_daemon_stop(stopping)
            post = self.run_exec_stop_post("success", stopping)
            self.assertEqual(main, post, f"stopping={stopping}")
            self.assertEqual(main, 45 if stopping else 90)


if __name__ == "__main__":
    unittest.main(verbosity=2)
