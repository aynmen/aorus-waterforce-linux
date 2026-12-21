#!/usr/bin/env python3
"""Headless screenshots of the GUI for every state, light/dark, in several languages, plus a
layout check (no clipped labels or buttons). Uses tools/fake_status.py for the status file
and a synthetic 5-minute history for the chart. Never touches the cooler or /run/waterforce.

usage: QT_QPA_PLATFORM=offscreen python3 tools/gui_screenshots.py [--out docs/screenshots]
       [--langs en,ar,ru,tr,de,zh_CN] [--size 1000x760] [--tabs fans,lighting]
Exit status 1 if any text is clipped.
"""
import argparse
import math
import os
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "gui"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import fake_status  # noqa: E402
import waterforce_gui as gui  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QRadioButton, QComboBox, QToolButton  # noqa: E402

LIGHTING = [("static", "FF5A00", 80, 0.0), ("pulse", "00D1FF", 80, 10 * 0.2415),
            ("cycle", "FFFFFF", 80, 25 * 0.297), ("rainbow", "FFFFFF", 80, 0.0), ("off", "FF5A00", 80, 0.0)]

STATES = ["ok", "liquid", "sensor", "missing", "stopped"]


def demo_history(state, now):
    """Synthetic last 5 minutes that ends where the fake status file is."""
    pts = []
    end = now - 60 if state == "stopped" else now
    for i in range(300):
        t = now - 300 + i
        if t > end:
            break
        x = i / 299
        burst = math.exp(-((i - 150) / 35) ** 2)               # a load burst in the middle
        cpu = 38 + 24 * burst + 2 * math.sin(i / 7)
        liq = 26 + 2.5 * burst
        fan = 1120 + 900 * burst + 25 * math.sin(i / 5)
        pump = 2120 + 1500 * burst
        if state == "liquid":
            cpu = 50 + 38 * x + 2 * math.sin(i / 7)
            liq = 30 + 16 * x
            fan = 1300 + 400 * x + 740 * min(1, max(0, (x - 0.95) * 20))   # ends at the 2440 rpm of the fake file
            pump = 2300 + 2600 * x
        if state == "sensor" and i > 260:
            liq, fan = None, 2430
        if state == "missing" and i > 280:
            fan = pump = None
        pts.append((t, round(cpu, 1), None if liq is None else round(liq), None if fan is None else int(fan),
                    None if pump is None else int(pump)))
    return pts


def clipped(root):
    """Visible labels/buttons whose text does not fit."""
    probs = []
    for lb in root.findChildren(QLabel):
        if not lb.isVisible() or not lb.text():
            continue
        r = lb.contentsRect()
        if lb.wordWrap():
            need = lb.heightForWidth(r.width())
            if need > r.height() + 1:
                probs.append(f"label wraps to {need}px but has {r.height()}px: {lb.text()[:60]!r}")
        else:
            fm = lb.fontMetrics()
            w = max(fm.horizontalAdvance(line) for line in lb.text().split("\n"))
            if w > r.width() + 1:
                probs.append(f"label needs {w}px but has {r.width()}px: {lb.text()[:60]!r}")
    for b in (root.findChildren(QPushButton) + root.findChildren(QRadioButton) + root.findChildren(QComboBox)
              + root.findChildren(QToolButton)):
        if b.isVisible() and b.sizeHint().width() > b.width() + 1:
            probs.append(f"{type(b).__name__} needs {b.sizeHint().width()}px but has {b.width()}px")
    return probs


def chart_legend_fits(win):
    ch = win.chart
    fm = ch.fontMetrics()
    tx = win.ctrl.tx
    need = 8 + sum(fm.horizontalAdvance(s) + 46 for s in (tx.series_cpu(), tx.series_liquid())) + 60
    return need <= ch.width() - 80


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "docs", "screenshots"))
    ap.add_argument("--langs", default="en,ar,ru,tr,de,zh_CN")
    ap.add_argument("--size", default="1000x760")
    ap.add_argument("--tabs", default="fans,lighting",
                    help="fans: <lang>-<scheme>-<state>.png; lighting: <lang>-<scheme>-lighting-<effect>.png")
    a = ap.parse_args()
    W, H = (int(v) for v in a.size.split("x"))
    os.makedirs(a.out, exist_ok=True)
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "status.json")
    fake_status.write(path, fake_status.fake("ok"))
    app = gui.make_app(sys.argv[:1], "light")
    ctrl = gui.Controller(app, gui.parse_args(["--no-tray", "--status-file", path, "--lang", "en"]))
    ctrl.timer.stop()                       # refresh by hand, deterministic
    problems, files = [], []
    for lang in a.langs.split(","):
        ctrl.lang_setting = lang
        ctrl.apply_language()
        ctrl.rebuild()
        tag = lang.split("_")[0] if lang in ("zh_CN",) else lang
        if lang != "en" and ctrl.tx.stopped_detail() == \
                "The cooler keeps the last value it received, so cooling may not be safe under load.":
            problems.append(f"{lang}: the 'service stopped' message is not translated")
        tabs = a.tabs.split(",")
        for scheme in ("light", "dark"):
            app.setPalette(gui.forced_palette(scheme))
            ctrl.rebuild()                      # icons are drawn with the palette of their scheme
            ctrl.ensure_window().tabs.setCurrentIndex(0)
            for state in (STATES if "fans" in tabs else []):
                now = time.time()
                fake_status.write(path, fake_status.fake(state, t=now))
                ctrl.history.points.clear()
                ctrl.history.points.extend(demo_history(state, now))
                ctrl.history.last_t = ctrl.history.points[-1][0] if ctrl.history.points else None
                win = ctrl.ensure_window()
                win.resize(W, H)
                win.show()
                ctrl.refresh()
                for _ in range(3):
                    app.processEvents()
                win.resize(W, H)                # did the layout force the window to grow?
                app.processEvents()
                if win.height() > H or win.width() > W:
                    problems.append(f"{lang}/{scheme}: window grows to {win.width()}x{win.height()} (tab {win.tabs.currentIndex()})")
                for p in clipped(win):
                    problems.append(f"{lang}/{scheme}/{state}: {p}")
                if not chart_legend_fits(win):
                    problems.append(f"{lang}/{scheme}/{state}: chart legend too wide")
                hint = win.minimumSizeHint()
                if hint.width() > W or hint.height() > H:
                    problems.append(f"{lang}: window needs at least {hint.width()}x{hint.height()}")
                f = os.path.join(a.out, f"{tag}-{scheme}-{state}.png")
                win.grab().save(f)
                files.append(f)
            for eff, color, bright, at in (LIGHTING if "lighting" in tabs else []):
                d = fake_status.fake("ok")
                d["lighting"] = {"effect": eff, "color": color, "brightness": bright, "error": None}
                fake_status.write(path, d)
                win = ctrl.ensure_window()
                win.resize(W, H)
                win.show()
                win.tabs.setCurrentIndex(1)
                ctrl.refresh()
                page = win.lighting
                page.t0 = time.monotonic() - at     # a fixed moment of the animation
                page._tick()
                page.timer.stop()
                for _ in range(3):
                    app.processEvents()
                win.resize(W, H)                # did the layout force the window to grow?
                app.processEvents()
                if win.height() > H or win.width() > W:
                    problems.append(f"{lang}/{scheme}: window grows to {win.width()}x{win.height()} (tab {win.tabs.currentIndex()})")
                for p in clipped(win):
                    problems.append(f"{lang}/{scheme}/lighting-{eff}: {p}")
                hint = win.minimumSizeHint()
                if hint.width() > W or hint.height() > H:
                    problems.append(f"{lang}: window needs at least {hint.width()}x{hint.height()}")
                f = os.path.join(a.out, f"{tag}-{scheme}-lighting-{eff}.png")
                win.grab().save(f)
                files.append(f)
            ctrl.ensure_window().tabs.setCurrentIndex(0)
        app.setPalette(gui.forced_palette("light"))
        dlg = gui.SettingsDialog(ctrl, ctrl.window)
        dlg.adjustSize()
        dlg.show()
        app.processEvents()
        for p in clipped(dlg):
            problems.append(f"{lang}/settings: {p}")
        f = os.path.join(a.out, f"{tag}-settings.png")
        dlg.grab().save(f)
        files.append(f)
        dlg.close()
    print(f"{len(files)} screenshots in {os.path.relpath(a.out)}")
    if problems:
        print("LAYOUT PROBLEMS:")
        for p in problems:
            print("  " + p)
        sys.exit(1)
    print("layout check: no clipped text")


if __name__ == "__main__":
    main()
