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


class TestGuiNeverTalksToTheCooler(unittest.TestCase):
    """Static check, no Qt needed: the GUI only reads the status file."""

    def test_source(self):
        with open(GUI_SRC, encoding="utf-8") as f:
            src = f.read()
        tree = ast.parse(src)
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
            elif isinstance(node, ast.Attribute) and node.attr in ("write", "ioctl"):
                self.fail(f"GUI calls .{node.attr}() (line {node.lineno})")
        self.assertNotIn("waterforce", names)          # does not import the cooler code
        for bad in ("socket", "fcntl", "subprocess", "select"):
            self.assertNotIn(bad, names)
        doc = ast.get_docstring(tree)
        body = src.replace(doc, "")
        self.assertNotIn("/dev/hidraw", body)          # only mentioned in the docstring
        self.assertNotIn("os.open", body)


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

    def test_diagnostic_report_is_english(self):
        self.view("liquid", lang="ar")
        r = self.ctrl.report()
        self.assertIn("waterforce diagnostic report", r)
        self.assertIn("service version:", r)
        self.assertIn("5 plausible readings in a row", r)                    # last warnings
        self.assertIn("gui language: ar", r)


if __name__ == "__main__":
    unittest.main(verbosity=2)
