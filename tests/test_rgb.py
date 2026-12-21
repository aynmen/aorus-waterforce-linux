#!/usr/bin/env python3
"""Offline tests for the RGB lighting (waterforce.py): frame builders, effects, the I/O
lock priority, the lighting engine, the control socket and the daemon with a fake device.
No hardware: everything runs against waterforce.FakeDevice, which only logs frames.

    python3 -m unittest discover -s tests -v
"""
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import waterforce as wf  # noqa: E402
from test_offline import ORIG, NotifyCollector, run_daemon  # noqa: E402


def hexb(s):
    return bytes.fromhex(s.replace(" ", ""))


def color_frame(rgb_hex, brightness):
    return wf.build_report(*wf.rgb_color_bytes(wf.rgb_scale(wf.parse_color(rgb_hex), brightness)))


def quiet_device(**kw):
    return wf.FakeDevice(log=lambda line: None, **kw)


def tx(dev, cmd=None):
    """Logged output frames (trimmed), optionally only one command byte."""
    return [f for _, kind, f in dev.frames if kind == "tx" and (cmd is None or f[1] == cmd)]


def wait_for(cond, timeout=3.0, step=0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


class TestFrames(unittest.TestCase):
    """Byte-identical to the frames in docs/rgb/RGB_PROTOCOL.md (GCC at its default 80 %)."""

    def test_documented_static_colours_at_80(self):
        for colour, wire in (("FF0000", "cc 00 00"), ("FFF700", "cc c5 00"), ("00FF00", "00 cc 00"),
                             ("00D1FF", "00 a7 cc"), ("0000FF", "00 00 cc"), ("CC00FF", "a3 00 cc"),
                             ("FF5A00", "cc 48 00"), ("FFFFFF", "cc cc cc")):
            f = color_frame(colour, 80)
            self.assertEqual(len(f), 6144)
            self.assertEqual(f[:5], hexb("99 cd " + wire), colour)
            self.assertEqual(f[5:], bytes(6144 - 5), colour)     # zero padded, no checksum

    def test_brightness_scaling(self):
        self.assertEqual(wf.rgb_scale((255, 255, 255), 100), (255, 255, 255))
        self.assertEqual(wf.rgb_scale((255, 90, 0), 90), (229, 81, 0))     # Pulse 9/10: e5 51 00
        self.assertEqual(wf.rgb_scale((255, 255, 255), 0), (0, 0, 0))
        self.assertEqual(wf.rgb_scale((1, 2, 3), 50), (0, 1, 1))            # floor, not round

    def test_mode_frames(self):
        self.assertEqual(wf.build_report(*wf.RGB_MODE_FRAMES["rainbow"])[:8], hexb("99 c9 08 64 09 cc cc 00"))
        self.assertEqual(wf.build_report(*wf.RGB_MODE_FRAMES["direct"])[:7], hexb("99 c9 01 64 0a cc 00"))
        off = wf.build_report(*wf.rgb_color_bytes((0, 0, 0)))
        self.assertEqual(off, hexb("99 cd") + bytes(6142))

    def test_only_cd_and_two_c9_frames_are_allowed(self):
        for bad in ((wf.CMD_SET_MODE, 1, 4, 0), (wf.CMD_HOST_DATA, 1, 30), (wf.CMD_SAVE,),
                    (wf.CMD_RGB_MODE, 0x02, 0x64, 0x09, 0xCC, 0xCC),      # unknown mode id
                    (wf.CMD_RGB_MODE, 0x08, 0x64, 0x05, 0xCC, 0xCC),      # unknown tail
                    (wf.CMD_RGB_COLOR, 256, 0, 0), (wf.CMD_RGB_COLOR, 1, 2), (wf.CMD_RGB_COLOR, 1, 2, 3, 4)):
            with self.assertRaises(ValueError, msg=bad):
                wf.check_rgb_bytes(bad)
        dev = quiet_device()
        with self.assertRaises(ValueError):
            dev.send_rgb((wf.CMD_SET_MODE, wf.TYPE_PUMP, 1, 0))          # never via the lighting path
        self.assertEqual(dev.frames, [])

    def test_parse_color(self):
        self.assertEqual(wf.parse_color("#ff5a00"), (255, 90, 0))
        for bad in ("FF00", "GG0000", "FF00000", 0xFF0000, None, ""):
            with self.assertRaises(ValueError):
                wf.parse_color(bad)


class TestEffects(unittest.TestCase):
    """GCC's host-side effects at default speed (RGB_PROTOCOL.md section 3)."""

    def test_flash_dflash(self):
        s = wf.effect_steps("flash", (255, 0, 0), 80)
        self.assertEqual(s, [((204, 0, 0), 0.315), ((0, 0, 0), 1.03)])
        self.assertAlmostEqual(sum(h for _, h in s), 1.345)
        s = wf.effect_steps("dflash", (255, 0, 0), 80)
        self.assertEqual([c for c, _ in s], [(204, 0, 0), (0, 0, 0), (204, 0, 0), (0, 0, 0)])
        self.assertAlmostEqual(sum(h for _, h in s), 2.18)

    def test_pulse(self):
        s = wf.effect_steps("pulse", (255, 90, 0), 30)          # brightness is ignored in Pulse
        self.assertEqual(len(s), 24)
        self.assertTrue(all(h == 0.2415 for _, h in s))
        self.assertAlmostEqual(sum(h for _, h in s), 5.796)
        self.assertEqual(s[8][0], (229, 81, 0))                  # 9/10: e5 51 00 (seen in the capture)
        self.assertEqual([c for c, _ in s[9:12]], [(255, 90, 0)] * 3)    # peak 100 %, three frames
        self.assertEqual([c for c, _ in s[21:]], [(0, 0, 0)] * 3)

    def test_cycle(self):
        s = wf.effect_steps("cycle", None, 80)
        self.assertEqual(len(s), 60)                             # 6 segments x 10 steps
        self.assertTrue(all(h == 0.297 for _, h in s))
        self.assertEqual(s[0][0], (204, 0, 0))
        self.assertEqual(s[10][0], (204, 204, 0))                # yellow
        self.assertEqual(s[20][0], (0, 204, 0))                  # green
        self.assertEqual(s[1][0][1] - s[0][0][1], 20)            # ramps by ~0x14
        for (a, _), (b, _) in zip(s, s[1:]):                     # one channel moves per step
            self.assertEqual(sum(x != y for x, y in zip(a, b)), 1)


class TestValidation(unittest.TestCase):
    def test_strict(self):
        ok = wf.validate_lighting({"effect": "pulse", "color": "#00ff00", "brightness": 55})
        self.assertEqual(ok, {"effect": "pulse", "color": "00FF00", "brightness": 55})
        self.assertEqual(wf.validate_lighting({}), wf.RGB_DEFAULT)
        self.assertEqual(wf.validate_lighting({"brightness": 10}, ok)["effect"], "pulse")   # merge
        for bad in ([], "static", {"effect": "strobe"}, {"brightness": True}, {"brightness": 80.0},
                    {"brightness": 101}, {"brightness": -1}, {"color": "red"}, {"fan": 4},
                    {"effect": "static", "pump": 0}, {"color": None}):
            with self.assertRaises(ValueError, msg=bad):
                wf.validate_lighting(bad)

    def test_requests(self):
        eng = wf.LightingEngine()                 # not started: set_state only records
        r, new = wf.handle_lighting_request(b'{"v":1,"op":"get"}', eng)
        self.assertEqual((r, new), ({"ok": True, "lighting": None}, None))
        r, new = wf.handle_lighting_request(b'{"v":1,"op":"set","lighting":{"effect":"flash","color":"FF0000"}}', eng)
        self.assertTrue(r["ok"])
        self.assertEqual(new, {"effect": "flash", "color": "FF0000", "brightness": 80})
        self.assertEqual(eng.state(), new)
        for bad in (b"not json", b"\xff\xfe", b"[]", b'{"v":2,"op":"get"}', b'{"v":1,"op":"set_mode","fan":4}',
                    b'{"v":1,"op":"set"}', b'{"v":1,"op":"get","x":1}',
                    b'{"v":1,"op":"set","lighting":{"effect":"static"},"fan":4}',
                    b'{"v":1,"op":"set","lighting":{"effect":"static","fan":4}}',
                    b'{"v":1,"op":"set","lighting":{"brightness":"80"}}'):
            r, new = wf.handle_lighting_request(bad, eng)
            self.assertFalse(r["ok"], bad)
            self.assertIsNone(new, bad)
        self.assertEqual(eng.state()["effect"], "flash")         # unchanged by the bad ones


class TestIOLockPriority(unittest.TestCase):
    """Fan/pump safety never waits on RGB: the lighting side skips instead of queueing."""

    def test_low_skips_while_main_holds_or_waits(self):
        dev = quiet_device()
        held, release = threading.Event(), threading.Event()

        def main_side():                    # like a status poll that waits for its reply
            with wf.IO_LOCK.main(5):
                held.set()
                release.wait(5)
        th = threading.Thread(target=main_side)
        th.start()
        held.wait(2)
        t = time.monotonic()
        self.assertFalse(dev.send_rgb(wf.rgb_color_bytes((1, 2, 3))))
        self.assertLess(time.monotonic() - t, wf.RGB_LOCK_WAIT_S + 0.1)   # gave up quickly
        release.set()
        th.join()
        self.assertTrue(dev.send_rgb(wf.rgb_color_bytes((1, 2, 3))))
        self.assertEqual(tx(dev), [hexb("99 cd 01 02 03")])

    def test_main_waiting_makes_low_yield(self):
        lock = wf.IOLock()
        got_main, release = threading.Event(), threading.Event()

        def main_side():
            with lock.main(5):
                got_main.set()
                release.wait(5)
        th = threading.Thread(target=main_side)
        with lock.low() as got:
            self.assertTrue(got)
            th.start()
            self.assertTrue(wait_for(lock.main_waiting, 2))
            with lock.low() as got2:                # main is waiting: low gives way at once
                self.assertFalse(got2)
        self.assertTrue(got_main.wait(2))           # main got it as soon as low released
        with lock.low() as got:                     # main holds it now
            self.assertFalse(got)
        release.set()
        th.join(2)

    def test_no_rgb_frame_between_a_query_and_its_reply(self):
        dev = quiet_device()
        slow_reply = dev._read_reply

        def reply(cmd, timeout):
            time.sleep(0.01)
            return slow_reply(cmd, timeout)
        dev._read_reply = reply
        orig = wf.effect_steps
        wf.effect_steps = lambda e, rgb, b: [((255, 0, 0), 0.001), ((0, 0, 0), 0.001)]
        eng = wf.LightingEngine().start()
        try:
            eng.set_state({"effect": "flash", "color": "FF0000", "brightness": 100})
            eng.set_cooler(dev)
            for _ in range(60):
                dev.query(wf.CMD_STATUS)
                time.sleep(0.005)               # back-to-back polls would starve lighting (by design)
        finally:
            eng.stop()
            wf.effect_steps = orig
        seq = [(k, f[1]) for _, k, f in dev.frames]
        self.assertGreater(sum(1 for k, c in seq if c == wf.CMD_RGB_COLOR), 8)    # both really ran
        for i, (k, c) in enumerate(seq):
            if k == "tx" and c == wf.CMD_STATUS:
                self.assertEqual(seq[i + 1], ("rx", wf.CMD_STATUS))


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.dev = quiet_device()
        self.eng = wf.LightingEngine().start()

    def tearDown(self):
        self.eng.stop()

    def test_nothing_sent_until_set(self):
        self.eng.set_cooler(self.dev)
        time.sleep(0.1)
        self.assertEqual(self.dev.frames, [])

    def test_static_rainbow_static_and_reconnect(self):
        self.eng.set_cooler(self.dev)
        self.eng.set_state({"effect": "static", "color": "FF0000", "brightness": 80})
        self.assertTrue(self.eng.idle.wait(2))
        self.assertEqual(tx(self.dev), [hexb("99 c9 01 64 0a cc"), hexb("99 cd cc 00 00")])
        self.dev.frames.clear()
        self.eng.set_state({"effect": "static", "color": "00FF00", "brightness": 50})   # no c9 again
        self.assertTrue(wait_for(lambda: len(tx(self.dev)) == 1))
        self.assertEqual(tx(self.dev), [hexb("99 cd 00 7f 00")])
        self.dev.frames.clear()
        self.eng.set_state({"effect": "rainbow", "color": "00FF00", "brightness": 50})
        self.assertTrue(wait_for(lambda: len(tx(self.dev)) == 1))
        self.assertEqual(tx(self.dev), [hexb("99 c9 08 64 09 cc cc")])
        self.dev.frames.clear()
        self.eng.set_state({"effect": "off", "color": "00FF00", "brightness": 50})      # leave rainbow
        self.assertTrue(wait_for(lambda: len(tx(self.dev)) == 2))
        self.assertEqual(tx(self.dev), [hexb("99 c9 01 64 0a cc"), hexb("99 cd 00 00 00")])
        self.dev.frames.clear()
        self.eng.set_cooler(None)                    # cooler gone: nothing is sent
        time.sleep(0.1)
        self.assertEqual(self.dev.frames, [])
        dev2 = quiet_device()
        self.eng.set_cooler(dev2)                    # back: setting re-applied, mode re-sent
        self.assertTrue(wait_for(lambda: len(tx(dev2)) == 2))
        self.assertEqual(tx(dev2), [hexb("99 c9 01 64 0a cc"), hexb("99 cd 00 00 00")])

    def test_effect_loop_timing_and_stop(self):
        self.eng.set_cooler(self.dev)
        self.eng.set_state({"effect": "flash", "color": "FFF700", "brightness": 80})
        time.sleep(1.5)
        cd = [(t, f) for t, k, f in self.dev.frames if k == "tx" and f[1] == wf.CMD_RGB_COLOR]
        self.assertEqual([f for _, f in cd[:3]], [hexb("99 cd cc c5 00"), hexb("99 cd 00 00 00"),
                                                   hexb("99 cd cc c5 00")])
        self.assertAlmostEqual(cd[1][0] - cd[0][0], 0.315, delta=0.05)
        self.assertAlmostEqual(cd[2][0] - cd[0][0], 1.345, delta=0.08)
        self.eng.set_state({"effect": "static", "color": "0000FF", "brightness": 100})   # stops the loop
        time.sleep(0.2)
        n = len(self.dev.frames)
        time.sleep(1.5)
        self.assertEqual(len(self.dev.frames), n)
        self.assertEqual(tx(self.dev)[-1], hexb("99 cd 00 00 ff"))

    def test_skipped_one_time_frame_is_retried(self):
        self.eng.set_cooler(self.dev)
        held, release = threading.Event(), threading.Event()

        def hold():
            with wf.IO_LOCK.main(5):
                held.set()
                release.wait(5)
        th = threading.Thread(target=hold)
        th.start()
        held.wait(2)
        self.eng.set_state({"effect": "static", "color": "FF0000", "brightness": 80})
        time.sleep(0.3)
        self.assertEqual(tx(self.dev), [])           # lock busy: nothing written, nothing queued up
        self.assertGreater(self.eng.skipped, 0)
        release.set()
        th.join()
        self.assertTrue(self.eng.idle.wait(2))
        self.assertEqual(tx(self.dev), [hexb("99 c9 01 64 0a cc"), hexb("99 cd cc 00 00")])

    def test_write_error_is_reported_not_raised(self):
        self.dev.fd = None                           # closed device: every write fails
        self.eng.set_cooler(self.dev)
        self.eng.set_state({"effect": "static", "color": "FF0000", "brightness": 80})
        self.assertTrue(wait_for(lambda: self.eng.errors > 0))
        self.assertIn("closed", self.eng.status()["error"])


class TestFakeDeviceCli(unittest.TestCase):
    """`waterforce.py --fake-device rgb ... --direct --apply`: frames logged, nothing sent."""

    def run_cli(self, *args, timeout=10):
        import subprocess
        return subprocess.run([sys.executable, wf.__file__, "--fake-device", *args], capture_output=True,
                              text=True, timeout=timeout)

    def test_color_and_dry_run(self):
        r = self.run_cli("rgb", "color", "FF0000", "--apply", "--direct")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([ln for ln in r.stderr.splitlines() if ln.startswith("FAKE TX")],
                         ["FAKE TX 99 c9 01 64 0a cc", "FAKE TX 99 cd cc 00 00"])
        r = self.run_cli("rgb", "color", "FF0000")
        self.assertIn("DRY RUN", r.stdout)
        self.assertNotIn("FAKE TX", r.stderr)
        r = self.run_cli("rgb", "color", "FF0000", "--brightness", "101", "--apply", "--direct")
        self.assertNotEqual(r.returncode, 0)

    def test_direct_never_polls_status(self):
        r = self.run_cli("rgb", "effect", "pulse", "--color", "FF5A00", "--apply", "--direct", "--seconds", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        sent = [ln.split()[3] for ln in r.stderr.splitlines() if ln.startswith("FAKE TX")]
        self.assertTrue(sent)
        self.assertEqual(set(sent), {"cd", "c9"})    # only RGB frames, no 99 da probe


class TestDaemonLighting(unittest.TestCase):
    """The daemon with a fake device: socket, persistence, status file, and priority."""

    def setUp(self):
        wf.DAEMON_TICK_S, wf.STATUS_EVERY_S = 0.05, 0.05
        wf.read_cpu_temp = lambda p: 33.0
        self.dir = tempfile.mkdtemp()
        self.status = os.path.join(self.dir, "status.json")
        self.sock = os.path.join(self.dir, "control.sock")
        os.environ["STATE_DIRECTORY"] = self.dir
        self.notify = NotifyCollector()
        self.orig_write_s = wf.STATUS_WRITE_S
        wf.STATUS_WRITE_S = 0.1

    def tearDown(self):
        wf.FAKE_DEVICE = None
        wf.STATUS_WRITE_S = self.orig_write_s
        os.environ.pop("STATE_DIRECTORY", None)
        self.notify.close()
        shutil.rmtree(self.dir, ignore_errors=True)
        for k, v in ORIG.items():
            setattr(wf, k, v)

    def client(self, payload, timeout=3.0):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(self.sock)
            s.sendall(payload)
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
        return json.loads(buf)

    def test_socket_persistence_status_and_stop(self):
        dev = wf.FAKE_DEVICE = quiet_device()
        results = {}

        def talk():
            st = os.stat(self.sock)
            results["mode"] = stat.S_IMODE(st.st_mode)
            results["get"] = self.client(b'{"v":1,"op":"get"}\n')
            results["set"] = wf.lighting_exchange(self.sock, {"v": 1, "op": "set",
                                                              "lighting": {"effect": "static", "color": "FF0000"}})
            results["fan"] = self.client(b'{"v":1,"op":"set_mode","kind":"fan","mode":4}\n')
            results["big"] = self.client(b'{"v":1,"op":"get","pad":"' + b"x" * 2000 + b'"}\n')
            t = time.monotonic()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:     # slow client: no newline
                s.settimeout(5)
                s.connect(self.sock)
                s.sendall(b'{"v":1,')
                results["slow"] = json.loads(s.recv(4096))
            results["slow_s"] = time.monotonic() - t
            results["after"] = self.client(b'{"v":1,"op":"get"}\n')          # still serving
        log = run_daemon(3.5, events=[(0.5, talk)], status_file=self.status)
        self.assertEqual(results["mode"], 0o660)
        self.assertEqual(results["get"], {"ok": True, "lighting": None})
        self.assertEqual(results["set"], {"ok": True, "lighting": {"effect": "static", "color": "FF0000",
                                                                    "brightness": 80}})
        self.assertFalse(results["fan"]["ok"])
        self.assertIn("longer than 1024", results["big"]["error"])
        self.assertIn("timeout", results["slow"]["error"])
        self.assertLess(results["slow_s"], wf.LIGHTING_READ_TIMEOUT_S + 0.5)
        self.assertEqual(results["after"]["lighting"]["color"], "FF0000")
        self.assertIn(hexb("99 cd cc 00 00"), tx(dev))
        self.assertFalse(any(f[1] == wf.CMD_SET_MODE and f[3] == 4 for f in tx(dev)))   # no fan 4 from it
        self.assertIn("lighting set by uid", log)
        with open(os.path.join(self.dir, "lighting.json")) as f:
            self.assertEqual(json.load(f), {"effect": "static", "color": "FF0000", "brightness": 80})
        with open(self.status) as f:
            self.assertEqual(json.load(f)["lighting"]["color"], "FF0000")
        self.assertFalse(os.path.exists(self.sock))                  # removed on stop
        self.assertEqual(tx(dev)[-1][:3], hexb("99 e0 01"))           # the safe temperature is the last frame
        self.assertEqual(tx(dev)[-1][3], 90)
        # restart: the saved setting is restored without any request
        dev2 = wf.FAKE_DEVICE = quiet_device()
        log = run_daemon(1.0, status_file=self.status)
        self.assertIn("lighting restored: static #FF0000 at 80%", log)
        self.assertIn(hexb("99 cd cc 00 00"), tx(dev2))

    def test_invalid_saved_file_is_ignored(self):
        with open(os.path.join(self.dir, "lighting.json"), "w") as f:
            f.write('{"effect":"static","fan":4}')
        dev = wf.FAKE_DEVICE = quiet_device()
        log = run_daemon(0.8, status_file=self.status)
        self.assertIn("ignoring saved lighting", log)
        self.assertEqual(tx(dev, wf.CMD_RGB_COLOR), [])

    def run_with_rgb(self, rgb_write_s, lighting, liquids=(), seconds=3.0):
        """Daemon on a fake device whose RGB writes take `rgb_write_s`, with `lighting`
        restored at start and every effect step shortened to 0 s (RGB as fast as the engine
        allows). Returns (device, log, timestamps of the cooling-loop writes/queries)."""
        class Dev(wf.FakeDevice):
            def _write(self, report, timeout):
                if report[1] in (wf.CMD_RGB_COLOR, wf.CMD_RGB_MODE):
                    time.sleep(rgb_write_s)
                super()._write(report, timeout)

            def _read_reply(self, cmd, timeout):
                r = bytearray(super()._read_reply(cmd, timeout))
                if cmd == wf.CMD_STATUS and self.liquids:
                    r[13] = self.liquids.pop(0)
                return bytes(r)
        dev = wf.FAKE_DEVICE = Dev(log=lambda line: None)
        dev.liquids = list(liquids)
        path = os.path.join(self.dir, "lighting.json")
        if lighting:
            with open(path, "w") as f:
                json.dump(lighting, f)
        elif os.path.exists(path):
            os.unlink(path)
        orig = wf.effect_steps
        wf.effect_steps = lambda e, rgb, b: [((255, 0, 0), 0.0), ((0, 255, 0), 0.0)]
        try:
            log = run_daemon(seconds, status_file=self.status)
        finally:
            wf.effect_steps = orig
        return dev, log

    def test_safety_never_waits_on_rgb(self):
        """Fan/pump safety never queues behind lighting. Worst case: RGB writes that take
        0.25 s each (near RGB_IO_TIMEOUT_S), streamed as fast as the engine allows. The
        cooling loop then waits at most for the one RGB write already in progress, so the
        watchdog keeps pinging on time and temperatures keep going out."""
        dev, log = self.run_with_rgb(0.25, {"effect": "cycle", "color": "FFFFFF", "brightness": 80})
        self.assertGreater(len(tx(dev, wf.CMD_RGB_COLOR)), 3)            # lighting really ran
        self.assertLess(max(self.notify.watchdog_gaps()), 0.5)           # same bound as without RGB
        e0 = [t for t, k, f in dev.frames if k == "tx" and f[1] == wf.CMD_HOST_DATA]
        self.assertLess(max(b - a for a, b in zip(e0, e0[1:])), wf.HOST_INTERVAL_S + 0.4)
        self.assertGreater(len(tx(dev, wf.CMD_STATUS)), 6)               # status polls keep going
        self.assertEqual(tx(dev)[-1][:4], hexb("99 e0 01 5a"))           # 90 C still the last frame
        self.assertNotIn("Traceback", log)

    def test_alarm_logic_unchanged_with_lighting(self):
        """Realistic RGB writes (5 ms) streamed nonstop: the liquid alarm forces fan mode 4
        after the same readings as without lighting."""
        liquids = [22, 22, 22, 26, 30, 34, 38, 42, 44] + [46] * 8      # a real (slow) rise
        results = {}
        for name, lighting in (("without", None),
                               ("with", {"effect": "cycle", "color": "FFFFFF", "brightness": 80})):
            dev, log = self.run_with_rgb(0.005, lighting, liquids, seconds=2.0)
            self.assertIn("forcing fan mode 4", log, name)
            self.assertIn(hexb("99 e5 01 04"), tx(dev), name)
            seq = [f for f in tx(dev) if f[1] in (wf.CMD_STATUS, wf.CMD_SET_MODE)]
            n_status = next(i for i, f in enumerate(seq) if f[:4] == hexb("99 e5 01 04"))
            results[name] = sum(1 for f in seq[:n_status] if f[1] == wf.CMD_STATUS)
            if lighting:
                self.assertGreater(len(tx(dev, wf.CMD_RGB_COLOR)), 10, name)
        self.assertEqual(results["with"], results["without"])            # same reading triggers it


if __name__ == "__main__":
    unittest.main(verbosity=2)
