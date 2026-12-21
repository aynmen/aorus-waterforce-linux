#!/usr/bin/env python3
"""Offline tests for the GUI (gui/waterforce_gui.py). Skipped when PySide6 is not installed.
Runs headless (QT_QPA_PLATFORM=offscreen); uses fake status files in a temporary folder.

    python3 -m unittest discover -s tests -v
"""
import ast
import os
import shutil
import sys
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
GUI_SRC = os.path.join(ROOT, "gui", "waterforce_gui.py")
sys.path.insert(0, os.path.join(ROOT, "gui"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

try:
    import PySide6  # noqa: F401
    HAVE_QT = True
except ImportError:
    HAVE_QT = False

STOPPED_EN = "The cooler keeps the last value it received, so cooling may not be safe under load."


CLIENT_SRC = os.path.join(ROOT, "gui", "lighting_client.py")


def parse(path):
    with open(path, encoding="utf-8") as f:
        src = f.read()
    return src, ast.parse(src)


def imported(tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    return names


def docstrings(tree):
    """ids of the string constants that are docstrings (module, classes, functions)."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                    and isinstance(first.value.value, str):
                out.add(id(first.value))
    return out


class TestGuiNeverTalksToTheCooler(unittest.TestCase):
    """Static checks, no Qt needed. The GUI only reads the status file. The ONE exception:
    lighting changes go through gui/lighting_client.py, which can only build lighting
    requests for the service's socket. The GUI itself still opens no socket, writes no file
    and does not import the cooler code."""

    def test_gui_source(self):
        src, tree = parse(GUI_SRC)
        names = imported(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in ("write", "ioctl", "writelines"):
                self.fail(f"GUI calls .{node.attr}() (line {node.lineno})")
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os" \
                    and node.attr in ("open", "replace", "rename", "remove", "unlink", "makedirs", "mkdir",
                                      "chmod", "write", "fdopen"):
                self.fail(f"GUI calls os.{node.attr} (line {node.lineno})")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
                mode = node.args[1].value if len(node.args) > 1 else \
                    next((k.value.value for k in node.keywords if k.arg == "mode"), "r")
                self.assertIn(mode, ("r", "rb"), f"GUI opens a file for writing (line {node.lineno})")
        self.assertNotIn("waterforce", names)          # does not import the cooler code
        for bad in ("socket", "fcntl", "subprocess", "select", "shutil", "tempfile"):
            self.assertNotIn(bad, names)
        self.assertIn("lighting_client", names)        # the only way out
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name) and node.value.id == "lighting_client"}
        self.assertLessEqual(used, {"EFFECTS", "socket_path_for", "build_set", "exchange", "LightingError"})
        doc = ast.get_docstring(tree)
        body = src.replace(doc, "")
        self.assertNotIn("/dev/hidraw", body)          # only mentioned in the docstring

    def test_lighting_client_source(self):
        src, tree = parse(CLIENT_SRC)
        self.assertEqual(imported(tree), {"json", "os", "re", "socket"})
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in ("write", "ioctl", "writelines", "fdopen"):
                self.fail(f"lighting_client calls .{node.attr}() (line {node.lineno})")
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os":
                self.assertIn(node.attr, ("path",), f"lighting_client uses os.{node.attr} (line {node.lineno})")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, ("open", "exec", "eval", "__import__"))
        skip = docstrings(tree)
        consts = [n.value for n in ast.walk(tree)
                  if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip]
        for c in consts:
            self.assertNotRegex(c.lower(), r"\b(fan|pump|temp|curve|mode|hidraw|e0|e5|b6|set_mode)\b",
                                f"lighting_client contains {c!r}")
        self.assertNotIn("/dev/", src.replace(ast.get_docstring(tree), ""))

    def test_lighting_client_cannot_build_other_requests(self):
        import lighting_client as lc
        self.assertEqual(lc.build_get(), {"v": 1, "op": "get"})
        self.assertEqual(lc.build_set("static", "ff0000", 80),
                         {"v": 1, "op": "set", "lighting": {"effect": "static", "color": "FF0000", "brightness": 80}})
        for args in (("fan", "FF0000", 80), ("pump", "FF0000", 80), ("static", "FF000", 80),
                     ("static", "FF0000", 101), ("static", "FF0000", True), ("static", "FF0000", "80")):
            with self.assertRaises(ValueError, msg=args):
                lc.build_set(*args)
        missing = os.path.join(tempfile.mkdtemp(), "none.sock")
        for req in ({"v": 1, "op": "set_mode", "kind": "fan", "mode": 4},
                    {"v": 1, "op": "set", "lighting": {"effect": "static", "color": "FF0000", "brightness": 80},
                     "fan": 4},
                    {"v": 1, "op": "set", "lighting": {"effect": "static", "color": "FF0000", "brightness": 80,
                                                       "pump": 0}},
                    {"v": 1, "op": "get", "x": 1}, {"v": 2, "op": "get"}, ["get"], "get"):
            with self.assertRaises(ValueError, msg=req):     # refused before any connection
                lc.exchange(missing, req)
        with self.assertRaises(lc.LightingError) as cm:      # a valid request reaches the socket step
            lc.exchange(missing, lc.build_get())
        self.assertEqual(cm.exception.kind, "missing")


@unittest.skipUnless(HAVE_QT, "PySide6 not installed")
class TestGui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import fake_status
        import waterforce_gui as gui
        cls.gui, cls.fake = gui, fake_status
        cls.dir = tempfile.mkdtemp()
        cls.path = os.path.join(cls.dir, "status.json")
        fake_status.write(cls.path, fake_status.fake("ok"))
        cls.app = gui.make_app(["test"], "light")
        cls.ctrl = gui.Controller(cls.app, gui.parse_args(["--no-tray", "--status-file", cls.path, "--lang", "en"]))
        cls.ctrl.timer.stop()

    @classmethod
    def tearDownClass(cls):
        cls.ctrl.window.close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def view(self, state, lang="en", age=0.0):
        self.ctrl.lang_setting = lang
        self.ctrl.apply_language()
        if state == "absent":
            if os.path.exists(self.path):
                os.unlink(self.path)
        else:
            self.fake.write(self.path, self.fake.fake(state, t=time.time() - age))
        self.ctrl.refresh()
        return self.ctrl.view()

    def test_states_and_staleness(self):
        self.assertEqual(self.view("ok")["state"], "ok")
        self.assertEqual(self.view("liquid")["state"], "liquid-alarm")
        self.assertEqual(self.view("sensor")["state"], "sensor-fault")
        self.assertEqual(self.view("missing")["state"], "cooler-missing")
        self.assertEqual(self.view("stopping")["state"], "shutting-down")
        self.assertEqual(self.view("ok", age=4.0)["state"], "ok")           # 4 s: still fresh
        v = self.view("ok", age=6.5)            # > 5 s: stopped (6.5: the fake file rounds its time)
        self.assertEqual(v["state"], "stopped")
        self.assertEqual(v["detail"], STOPPED_EN)
        self.assertIn("No update from the service for 6 seconds.", v["detail2"])
        self.assertTrue(all(c[1] == "—" for c in v["cards"]))                # no stale numbers
        v = self.view("absent")
        self.assertEqual(v["state"], "stopped")
        self.assertEqual(v["detail2"], "No status from the service was found.")
        self.assertIn("cooling may not be safe", v["tooltip"])

    def test_english_plurals(self):
        tx = self.ctrl.tx
        self.view("ok")
        self.assertEqual(tx.stopped_since(1), "No update from the service for 1 second.")
        self.assertEqual(tx.stopped_since(7), "No update from the service for 7 seconds.")

    def test_every_language_translates_the_stopped_warning(self):
        langs = [c for c, _ in self.gui.LANGUAGES if c != "en"]
        for lang in langs:
            v = self.view("ok", lang=lang, age=60)
            self.assertEqual(v["state"], "stopped", lang)
            self.assertNotEqual(v["detail"], STOPPED_EN, f"{lang}: stopped warning not translated")
            self.assertNotEqual(self.ctrl.tx.start_it(), "Start the service:", lang)
            self.assertNotIn("%", v["detail2"], lang)                         # no raw placeholder

    def test_plural_forms_russian_arabic(self):
        self.view("ok", lang="ru")
        tx = self.ctrl.tx
        self.assertIn("секунду", tx.stopped_since(1))
        self.assertIn("секунды", tx.stopped_since(3))
        self.assertIn("секунд.", tx.stopped_since(7))
        self.view("ok", lang="ar")
        self.assertIn("ثانيتين", tx.stopped_since(2))
        self.assertIn("ثوانٍ", tx.stopped_since(7))

    def test_rtl_and_fahrenheit(self):
        from PySide6.QtCore import Qt
        self.view("ok", lang="ar")
        self.assertEqual(self.app.layoutDirection(), Qt.LayoutDirection.RightToLeft)
        self.ctrl.rebuild()
        self.assertEqual(self.ctrl.window.chart.layoutDirection(), Qt.LayoutDirection.LeftToRight)
        self.view("ok", lang="fa")
        self.assertEqual(self.app.layoutDirection(), Qt.LayoutDirection.RightToLeft)
        self.view("ok", lang="de")
        self.assertEqual(self.app.layoutDirection(), Qt.LayoutDirection.LeftToRight)
        self.view("ok", lang="en")
        self.ctrl.unit = "F"
        try:
            self.assertIn("°F", self.ctrl.fmt_temp(45))
            self.assertIn("113", self.ctrl.fmt_temp(45))
        finally:
            self.ctrl.unit = "C"

    def write_lighting(self, **lt):
        d = self.fake.fake("ok")
        d["lighting"] = dict({"effect": "static", "color": "FF5A00", "brightness": 80, "error": None}, **lt)
        self.fake.write(self.path, d)
        self.ctrl.refresh()

    def test_tabs(self):
        self.view("ok")
        self.ctrl.rebuild()                     # window texts in English (other tests change the language)
        w = self.ctrl.window
        self.assertEqual(w.tabs.count(), 2)
        self.assertEqual(w.tabs.tabText(0), "Fans && Pump")                 # shown as "Fans & Pump"
        self.assertEqual(w.tabs.tabText(1), "Lighting")
        self.assertIs(w.tabs.widget(0).findChild(type(w.chart)), w.chart)    # cards + chart in tab 1
        for c in w.cards:
            self.assertTrue(w.tabs.widget(0).isAncestorOf(c))
        self.assertTrue(w.tabs.widget(1).isAncestorOf(w.lighting))
        self.assertFalse(w.tabs.isAncestorOf(w.title))                       # status banner is global
        w.tabs.setCurrentIndex(1)
        self.view("ok", lang="ar")                                            # language change keeps the tab
        self.ctrl.rebuild()
        self.assertEqual(self.ctrl.window.tabs.currentIndex(), 1)
        self.ctrl.window.tabs.setCurrentIndex(0)
        self.view("ok", lang="en")

    def test_lighting_view_states(self):
        tx = self.ctrl.tx
        lv = self.view("ok")["lighting"]
        self.assertTrue(lv["enabled"])
        self.assertEqual(lv["state"]["color"], "FF5A00")
        page = self.ctrl.window.lighting
        self.assertEqual(page.current(), ("static", "FF5A00", 80))
        self.assertTrue(page.effect_btns["static"].isChecked())
        self.assertTrue(page.swatches["FF5A00"].isChecked())                 # orange preset selected
        self.assertTrue(page.bright.isEnabled())
        lv = self.view("ok", age=60)["lighting"]                             # service stopped
        self.assertFalse(lv["enabled"])
        self.assertEqual(lv["message"], tx.light_needs_service())
        self.assertFalse(page.effect_btns["static"].isEnabled())
        d = self.fake.fake("ok")
        del d["lighting"]                                                    # an older service
        self.fake.write(self.path, d)
        self.ctrl.refresh()
        lv = self.ctrl.view()["lighting"]
        self.assertFalse(lv["enabled"])
        self.assertEqual(lv["message"], tx.light_unsupported())
        self.write_lighting(effect="pulse", color="00FF00")
        self.assertFalse(page.bright.isEnabled())                            # Pulse: brightness unused
        self.assertEqual(page.bright_hint.text(), tx.light_pulse_hint())
        self.assertTrue(page.swatches["00FF00"].isEnabled())
        self.write_lighting(effect="rainbow")
        self.assertFalse(page.bright.isEnabled())
        self.assertFalse(page.custom_btn.isEnabled())
        self.assertEqual(page.bright_hint.text(), tx.light_rainbow_hint())
        self.write_lighting(effect="cycle")
        self.assertTrue(page.bright.isEnabled())
        self.assertFalse(page.swatches["FF0000"].isEnabled())
        self.write_lighting(color="123456")                                  # custom colour: no preset checked
        self.assertFalse(any(b.isChecked() for b in page.swatches.values()))
        self.assertFalse(page.custom_btn.icon().isNull())

    def test_preview_is_local_and_follows_gcc_timing(self):
        pf = self.gui.preview_frame
        st = {"effect": "flash", "color": "FF0000", "brightness": 80}
        self.assertEqual(pf(st, 0.1), ("solid", (204, 0, 0)))
        self.assertEqual(pf(st, 0.5), ("solid", (0, 0, 0)))
        self.assertEqual(pf(st, 1.345 + 0.1), ("solid", (204, 0, 0)))
        st = {"effect": "dflash", "color": "FF0000", "brightness": 100}
        self.assertEqual([pf(st, t)[1][0] for t in (0.1, 0.5, 0.8, 1.5)], [255, 0, 255, 0])
        st = {"effect": "pulse", "color": "FF5A00", "brightness": 30}
        self.assertEqual(pf(st, 8 * 0.2415 + 0.01), ("solid", (229, 81, 0)))    # 9/10: e5 51 00
        self.assertEqual(pf({"effect": "cycle", "color": "FFFFFF", "brightness": 80}, 0.0), ("solid", (204, 0, 0)))
        self.assertEqual(pf({"effect": "static", "color": "FFF700", "brightness": 80}, 9), ("solid", (204, 197, 0)))
        self.assertEqual(pf({"effect": "rainbow", "color": "FFFFFF", "brightness": 80}, 1.0)[0], "rainbow")
        self.assertEqual(pf({"effect": "off", "color": "FFFFFF", "brightness": 80}, 1.0), ("solid", (0, 0, 0)))
        self.assertEqual(pf(None, 1.0), ("none", None))
        # the animation runs with no service socket at all, and only while the tab is visible
        self.write_lighting(effect="flash", color="00FF00", brightness=100)
        w, page = self.ctrl.window, self.ctrl.window.lighting
        w.show()
        w.tabs.setCurrentIndex(1)
        self.app.processEvents()
        self.assertTrue(page.timer.isActive())
        page.t0 = time.monotonic() - 0.1
        page._tick()
        self.assertEqual(page.art.frame, ("solid", (0, 255, 0)))
        page.t0 = time.monotonic() - 0.6
        page._tick()
        self.assertEqual(page.art.frame, ("solid", (0, 0, 0)))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "control.sock")))
        img = page.art.grab()                                                # it paints without errors
        self.assertFalse(img.isNull())
        w.tabs.setCurrentIndex(0)
        self.app.processEvents()
        self.assertFalse(page.timer.isActive())                              # hidden tab: no timer
        self.write_lighting(effect="static")

    def test_language_default_is_english_not_the_system_locale(self):
        from PySide6.QtCore import QCoreApplication, QLocale, QSettings, Qt
        self.view("ok", lang="en")              # the shared controller's translators: English only

        def drop(c):                            # one app, several controllers: undo this one's language
            c.window.close()
            for t in c.translators:
                QCoreApplication.removeTranslator(t)

        cfg = tempfile.mkdtemp()
        QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, cfg)
        old_default = QLocale()
        QLocale.setDefault(QLocale("ar_EG"))                                 # an Arabic environment
        try:
            first = self.gui.Controller(self.app, self.gui.parse_args(["--no-tray", "--status-file", self.path]))
            first.timer.stop()
            self.assertEqual(first.lang, "en")
            self.assertEqual(self.app.layoutDirection(), Qt.LayoutDirection.LeftToRight)
            self.assertEqual(first.tx.lighting(), "Lighting")
            first.settings.setValue("language", "ar")                       # what Settings… stores
            first.settings.sync()
            drop(first)
            again = self.gui.Controller(self.app, self.gui.parse_args(["--no-tray", "--status-file", self.path]))
            again.timer.stop()
            self.assertEqual(again.lang, "ar")                               # persists across runs
            self.assertEqual(self.app.layoutDirection(), Qt.LayoutDirection.RightToLeft)
            drop(again)
            forced = self.gui.Controller(self.app, self.gui.parse_args(["--no-tray", "--status-file", self.path,
                                                                        "--lang", "en"]))
            forced.timer.stop()
            self.assertEqual(forced.lang, "en")                              # --lang overrides it
            self.assertEqual(self.app.layoutDirection(), Qt.LayoutDirection.LeftToRight)
            drop(forced)
            forced.settings.setValue("language", "xx")                      # unknown value -> English
            forced.settings.sync()
            bad = self.gui.Controller(self.app, self.gui.parse_args(["--no-tray", "--status-file", self.path]))
            bad.timer.stop()
            self.assertEqual(bad.lang, "en")
            drop(bad)
            self.assertEqual(self.gui.ui_language(""), "en")
            self.assertEqual(self.gui.ui_language(None), "en")
        finally:
            QLocale.setDefault(old_default)
            # keep pointing at a scratch folder: never the user's real ~/.config
            QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, tempfile.mkdtemp())
            shutil.rmtree(cfg, ignore_errors=True)
            self.ctrl.lang_setting = "en"
            self.ctrl.apply_language()

    def test_lighting_end_to_end_with_fake_device(self):
        """GUI -> lighting_client -> the daemon's ControlServer -> engine -> fake device."""
        sys.path.insert(0, ROOT)
        import waterforce as wf
        dev = wf.FakeDevice(log=lambda line: None)
        eng = wf.LightingEngine().start()
        eng.set_cooler(dev)
        sock = os.path.join(self.dir, "control.sock")
        server = wf.ControlServer(sock, eng, lambda new, uid: None).start()
        try:
            self.view("ok")
            self.ctrl.set_lighting("static", "FF0000", 80)
            self.assertIsNone(self.ctrl.light_error)
            self.assertTrue(eng.idle.wait(2))
            sent = [f for _, k, f in dev.frames if k == "tx"]
            self.assertEqual(sent, [bytes.fromhex("99c901640acc"), bytes.fromhex("99cdcc0000")])
            self.assertEqual(self.ctrl.view()["lighting"]["state"]["color"], "FF0000")   # shown at once
            page = self.ctrl.window.lighting
            self.ctrl.window.tabs.setCurrentIndex(1)
            page.effect_btns["rainbow"].click()                    # a real button click
            self.assertEqual(eng.state()["effect"], "rainbow")
            self.assertFalse(page.custom_btn.isEnabled())
            page.effect_btns["static"].click()
            page.swatches["0000FF"].click()                        # blue preset
            self.assertEqual(eng.state(), {"effect": "static", "color": "0000FF", "brightness": 80})
            self.assertTrue(eng.idle.wait(2))
            self.assertEqual([f for _, k, f in dev.frames if k == "tx"][-1], bytes.fromhex("99cd0000cc"))
            page.off_btn.click()
            self.assertEqual(eng.state()["effect"], "off")
            if os.geteuid() != 0:                                  # root ignores the file mode
                os.chmod(sock, 0)
                self.ctrl.set_lighting("static", "00FF00", 80)
                lv = self.ctrl.view()["lighting"]
                self.assertTrue(lv["show_cmd"])
                self.assertEqual(lv["message"], self.ctrl.tx.light_permission())
                self.assertTrue(page.cmd.isVisibleTo(self.ctrl.window))
                self.assertEqual(page.cmd.text(), "sudo usermod -aG waterforce $USER")
                self.assertEqual(eng.state()["effect"], "off")    # not changed
        finally:
            server.close()
            eng.stop()
            self.ctrl.light_error = None
            self.ctrl.window.tabs.setCurrentIndex(0)

    def test_every_language_translates_the_lighting_section(self):
        for lang in [c for c, _ in self.gui.LANGUAGES if c != "en"]:
            self.view("ok", lang=lang)
            tx = self.ctrl.tx
            self.assertNotEqual(tx.lighting(), "Lighting", lang)
            self.assertNotEqual(tx.light_permission(), "Your user may not change the lighting. Add it to "
                                "the group “waterforce”, then log out and back in:", lang)
            self.assertIn("waterforce", tx.light_permission(), lang)
            self.assertNotIn("%", tx.light_rejected("x"), lang)
            self.assertIn("80", tx.percent(80), lang)
            for e in ("static", "flash", "dflash", "pulse", "cycle", "rainbow", "off"):
                self.assertTrue(tx.effect_name(e), lang)
        self.view("ok", lang="en")

    def test_diagnostic_report_is_english(self):
        self.view("liquid", lang="ar")
        r = self.ctrl.report()
        self.assertIn("waterforce diagnostic report", r)
        self.assertIn("service version:", r)
        self.assertIn("5 plausible readings in a row", r)                    # last warnings
        self.assertIn("gui language: ar", r)


if __name__ == "__main__":
    unittest.main(verbosity=2)
