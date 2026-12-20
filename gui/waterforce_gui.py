#!/usr/bin/env python3
"""waterforce GUI, phase 1: MONITOR ONLY.

Shows what the waterforce service is doing, from the status file it rewrites every second
(/run/waterforce/status.json, or $XDG_RUNTIME_DIR/waterforce/status.json for the user
service). It never opens /dev/hidraw* and never sends anything to the cooler.

Optional dependency: PySide6 (Qt 6). The service and the command line do not need it.

    python3 gui/waterforce_gui.py            tray icon (click it to open the window)
    python3 gui/waterforce_gui.py --show     also open the window at start
"""
import argparse
import collections
import json
import math
import os
import platform
import re
import sys
import time

try:
    from PySide6 import __version__ as PYSIDE_VERSION
    from PySide6.QtCore import (QCoreApplication, QLibraryInfo, QLocale, QObject, QPointF, QRectF,
                                QSettings, Qt, QTimer, QTranslator, qVersion)
    from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QIcon, QPainter, QPalette, QPen, QPixmap
    from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QDialog,
                                   QDialogButtonBox, QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel,
                                   QMenu, QPushButton, QRadioButton, QSizePolicy, QStyleFactory,
                                   QSystemTrayIcon, QVBoxLayout, QWidget)
except ImportError:
    sys.exit("waterforce GUI: PySide6 (Qt 6) is required for the GUI only.\n"
             "  Arch/CachyOS: sudo pacman -S pyside6      other: pip install --user PySide6\n"
             "The service and the command line (waterforce.py) do not need it.")

GUI_VERSION = "0.5.0"
STALE_S = 5.0            # status older than this (or missing): the service is considered stopped
HISTORY_S = 300          # chart: last 5 minutes
REFRESH_MS = 1000
HERE = os.path.dirname(os.path.abspath(__file__))
I18N_DIR = os.path.join(HERE, "i18n")
SERVICE = "waterforce"

# (code, name in that language). English is the source language.
LANGUAGES = [("en", "English"), ("ar", "العربية"), ("ru", "Русский"), ("tr", "Türkçe"),
             ("es", "Español"), ("fr", "Français"), ("de", "Deutsch"), ("pt_BR", "Português (Brasil)"),
             ("zh_CN", "简体中文"), ("ja", "日本語"), ("hi", "हिन्दी"), ("fa", "فارسی")]
NEEDS_REVIEW = {"ru", "es", "fr", "de", "pt_BR", "zh_CN", "ja", "hi", "fa"}

# Breeze's own semantic colours (KColorScheme positive / neutral / negative), same in light
# and dark. They are the only decoration in the window.
LEVEL_COLOR = {"ok": "#27ae60", "warn": "#f67400", "bad": "#da4453"}
STATE_LEVEL = {"ok": "ok", "sensor-fault": "warn", "shutting-down": "warn",
               "liquid-alarm": "bad", "cooler-missing": "bad", "stopped": "bad"}


def arg(text, *values):
    """Qt-style %1..%9 substitution in one pass (inserted values are never re-scanned)."""
    def sub(m):
        i = int(m.group(1))
        return str(values[i - 1]) if 1 <= i <= len(values) else m.group(0)
    return re.sub(r"%(\d)", sub, text)


def default_status_paths():
    paths = ["/run/waterforce/status.json"]
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        paths.append(os.path.join(xdg, "waterforce", "status.json"))
    return paths


def read_status(paths):
    """Freshest readable status among `paths`: (data or None, path or None, age_s or None)."""
    best = (None, None, None)
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            t = float(data.get("time") or os.stat(p).st_mtime)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        age = time.time() - t
        if best[2] is None or age < best[2]:
            best = (data, p, age)
    return best


def system_language():
    codes = {c for c, _ in LANGUAGES}
    for name in QLocale.system().uiLanguages():
        n = name.replace("-", "_")
        if n.startswith("zh"):
            if "Hant" in n or n.endswith(("_TW", "_HK", "_MO")):
                continue        # Traditional Chinese: not available, try the next language
            return "zh_CN"
        if n.startswith("pt"):
            return "pt_BR"
        if n.split("_")[0] in codes:
            return n.split("_")[0]
    return "en"


class Tx(QObject):
    """Every user-visible string of the GUI (translation context "Tx").
    Logs, the diagnostic report and the command line stay in English on purpose."""

    def state_title(self, state):
        return {
            "ok": self.tr("Cooling is working"),
            "liquid-alarm": self.tr("Liquid temperature alarm"),
            "sensor-fault": self.tr("Sensor problem"),
            "cooler-missing": self.tr("Cooler not found"),
            "shutting-down": self.tr("Service is stopping"),
            "stopped": self.tr("Service stopped"),
        }.get(state, self.tr("Unknown state"))

    def ok_detail(self):
        return self.tr("The service sends the CPU temperature to the cooler, and the fans and pump follow it.")

    def liquid_alarm_detail(self, alarm, clear):
        return arg(self.tr("The liquid is at %1 or higher. The fans run at full speed until it drops below %2."),
                   alarm, clear)

    def cpu_sensor_detail(self, fallback):
        return arg(self.tr("The CPU temperature cannot be read. The service sends %1 to the cooler, so the fans and pump run fast."), fallback)

    def liquid_sensor_detail(self):
        return self.tr("The liquid temperature readings are not plausible. The fans run at full speed as a precaution.")

    def cooler_missing_detail(self):
        return self.tr("The service is running but cannot reach the cooler. Check the USB cable. Until it is back, the cooler keeps the last temperature it received.")

    def shutting_down_detail(self):
        return self.tr("The service is stopping and leaves a safe temperature in the cooler.")

    def stopped_detail(self):
        return self.tr("The cooler keeps the last value it received, so cooling may not be safe under load.")

    def stopped_since(self, seconds):
        return self.tr("No update from the service for %Ln second(s).", "", seconds)

    def stopped_no_file(self):
        return self.tr("No status from the service was found.")

    def start_it(self):
        return self.tr("Start the service:")

    def see_why(self):
        return self.tr("See why it stopped:")

    def card_cpu(self):
        return self.tr("CPU temperature")

    def card_liquid(self):
        return self.tr("Liquid temperature")

    def card_fan(self):
        return self.tr("Fan speed")

    def card_pump(self):
        return self.tr("Pump speed")

    def sent_to_cooler(self, value):
        return arg(self.tr("Sent to the cooler: %1"), value)

    def alarm_at(self, value):
        return arg(self.tr("Alarm at %1"), value)

    def fan_sub(self, duty, mode):
        return arg(self.tr("Duty %1%, mode %2"), duty, mode)

    def pump_sub(self, mode):
        return arg(self.tr("Preset %1"), mode)

    def temp_c(self, value):
        return arg(self.tr("%1 °C"), value)

    def temp_f(self, value):
        return arg(self.tr("%1 °F"), value)

    def rpm(self, value):
        return arg(self.tr("%1 rpm"), value)

    def unit_rpm(self):
        return self.tr("rpm")

    def chart_title(self):
        return self.tr("Last 5 minutes")

    def series_cpu(self):
        return self.tr("CPU")

    def series_liquid(self):
        return self.tr("Liquid")

    def series_fan(self):
        return self.tr("Fan")

    def series_pump(self):
        return self.tr("Pump")

    def now(self):
        return self.tr("now")

    def minutes_ago(self, n):
        return arg(self.tr("−%1 min"), n)

    def service_running(self, version, seconds):
        return arg(self.tr("Service running · version %1 · updated %Ln second(s) ago", "", seconds), version)

    def service_not_running(self):
        return self.tr("Service not running")

    def copy_report(self):
        return self.tr("Copy diagnostic report")

    def copied(self):
        return self.tr("Diagnostic report copied to the clipboard.")

    def settings(self):
        return self.tr("Settings…")

    def settings_title(self):
        return self.tr("Settings")

    def open_window(self):
        return self.tr("Open")

    def quit(self):
        return self.tr("Quit")

    def window_title(self):
        return self.tr("waterforce — cooler monitor")

    def language(self):
        return self.tr("Language")

    def system_default(self, name):
        return arg(self.tr("System default (%1)"), name)

    def temp_unit(self):
        return self.tr("Temperature unit")

    def celsius(self):
        return self.tr("Celsius (°C)")

    def fahrenheit(self):
        return self.tr("Fahrenheit (°F)")

    def needs_review(self):
        return self.tr("This translation still needs review by a native speaker.")

    def tooltip(self, title, cpu, liquid, fan, pump):
        return arg(self.tr("%1\nCPU %2 · liquid %3\nFan %4 · pump %5"), title, cpu, liquid, fan, pump)

    def tooltip_stopped(self):
        return self.tr("Service stopped: cooling may not be safe under load")


class History:
    def __init__(self):
        self.points = collections.deque()      # (wall time, cpu C, liquid C, fan rpm, pump rpm)
        self.last_t = None

    def add(self, d):
        t = d.get("time")
        if t is None or (self.last_t is not None and t <= self.last_t):
            return
        self.last_t = t
        self.points.append((t, d.get("cpu_temp_c"), d.get("liquid_temp_c"), d.get("fan_rpm"), d.get("pump_rpm")))
        self.trim()

    def trim(self, now=None):
        now = time.time() if now is None else now
        while self.points and self.points[0][0] < now - HISTORY_S - 5:
            self.points.popleft()


def status_icon(color, size=64):
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    c = QColor(color)
    p.setPen(QPen(c.darker(140), size / 16))
    p.setBrush(c)
    m = size / 8
    p.drawEllipse(QRectF(m, m, size - 2 * m, size - 2 * m))
    p.end()
    return QIcon(pm)


class Stripe(QWidget):
    """Thin bar in the status colour on the leading side of the status card."""

    def __init__(self):
        super().__init__()
        self.color = QColor(LEVEL_COLOR["ok"])
        self.setFixedWidth(8)

    def set_color(self, c):
        self.color = QColor(c)
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self.color)
        p.drawRoundedRect(QRectF(self.rect()), 4, 4)


def scaled_font(factor, bold=False):
    f = QFont(QApplication.font())
    f.setPointSizeF(f.pointSizeF() * factor)
    if bold:
        f.setWeight(QFont.Weight.DemiBold)
    return f


def wrap_label(text="", factor=1.0, bold=False, selectable=False):
    lb = QLabel(text)
    lb.setWordWrap(True)
    lb.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    if factor != 1.0 or bold:
        lb.setFont(scaled_font(factor, bold))
    if selectable:
        lb.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return lb


class NumberCard(QFrame):
    def __init__(self):
        super().__init__()
        self.setFrameShape(QFrame.Shape.StyledPanel)
        lay = QVBoxLayout(self)
        self.title = wrap_label()
        self.value = QLabel("—")
        self.value.setFont(scaled_font(2.3, bold=True))
        self.sub = wrap_label()
        # a palette role, not a copied colour: it follows light/dark changes by itself
        self.sub.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        for w in (self.title, self.value, self.sub):
            # Qt guesses each label's direction from its text ("41 °C" looks left-to-right);
            # align explicitly by the UI direction so numbers sit under their titles.
            w.setAlignment(Qt.AlignmentFlag.AlignAbsolute | Qt.AlignmentFlag.AlignVCenter |
                           (Qt.AlignmentFlag.AlignRight if QApplication.layoutDirection() == Qt.LayoutDirection.RightToLeft
                            else Qt.AlignmentFlag.AlignLeft))
            lay.addWidget(w)
        lay.addStretch(1)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

    def set(self, title, value, sub):
        self.title.setText(title)
        self.value.setText(value)
        self.sub.setText(sub)
        self.sub.setVisible(bool(sub))


class Chart(QWidget):
    """Live chart of the last 5 minutes: temperatures on top, fan/pump rpm below. The time
    axis always runs left to right, also in right-to-left languages."""

    def __init__(self, ctrl):
        super().__init__()
        self.ctrl = ctrl
        self.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self.setMinimumHeight(280)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def colors(self):
        pal = self.palette()
        accent = pal.color(QPalette.ColorRole.Accent) if hasattr(QPalette.ColorRole, "Accent") \
            else pal.color(QPalette.ColorRole.Highlight)
        text = pal.color(QPalette.ColorRole.WindowText)
        grid = QColor(text)
        grid.setAlpha(45)
        second = QColor(text)
        second.setAlpha(190)
        return accent, second, text, grid

    def paintEvent(self, _):
        tx, loc = self.ctrl.tx, self.ctrl.locale
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setLayoutDirection(Qt.LayoutDirection.LeftToRight)   # the time axis runs left to right
        accent, second, text, grid = self.colors()
        fm = p.fontMetrics()
        lh = fm.height()
        left = fm.horizontalAdvance(loc.toString(8888)) + 12
        right = 12
        bottom = lh + 8
        top = 0
        title_font = scaled_font(1.1, bold=True)
        p.setFont(title_font)
        p.setPen(text)
        title_h = p.fontMetrics().height()
        p.drawText(QRectF(0, 0, self.width(), title_h), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   tx.chart_title())
        p.setFont(QApplication.font())
        top = title_h + 6
        w = self.width() - left - right
        h = self.height() - top - bottom
        gap = lh + 10
        h1 = (h - gap) * 0.55
        h2 = h - gap - h1
        now = time.time()
        pts = [q for q in self.ctrl.history.points if q[0] >= now - HISTORY_S]
        unit = self.ctrl.unit

        def conv(c):
            return None if c is None else (c * 9 / 5 + 32 if unit == "F" else c)

        def xpos(t):
            return left + (t - (now - HISTORY_S)) / HISTORY_S * w

        temps = [conv(v) for q in pts for v in (q[1], q[2]) if v is not None]
        lo_def, hi_def = (conv(20), conv(60))
        lo = math.floor(min(temps + [lo_def]) / 10) * 10
        hi = math.ceil(max(temps + [hi_def]) / 10) * 10
        rpms = [v for q in pts for v in (q[3], q[4]) if v is not None]
        rhi = max(1000, math.ceil(max(rpms + [0]) * 1.1 / 500) * 500)
        unit_label = "°F" if unit == "F" else "°C"
        self.pane(p, QRectF(left, top, w, h1), lo, hi, 10 if hi - lo <= 60 else 20, pts, (1, 2), conv,
                  [(tx.series_cpu(), accent, False), (tx.series_liquid(), second, True)], unit_label, xpos, grid, text)
        self.pane(p, QRectF(left, top + h1 + gap, w, h2), 0, rhi, 500 if rhi <= 3000 else 1000, pts, (3, 4),
                  lambda v: v, [(tx.series_fan(), accent, False), (tx.series_pump(), second, True)],
                  tx.unit_rpm(), xpos, grid, text)
        # time axis: -5 .. now, left to right
        p.setPen(text)
        y = top + h + 4
        for m in range(5, -1, -1):
            x = xpos(now - m * 60)
            label = tx.now() if m == 0 else tx.minutes_ago(loc.toString(m))
            tw = fm.horizontalAdvance(label)
            xl = min(max(x - tw / 2, 0), self.width() - tw)
            p.drawText(QRectF(xl, y, tw + 2, lh), Qt.AlignmentFlag.AlignLeft, label)
        p.end()

    def pane(self, p, r, lo, hi, step, pts, idx, conv, series, unit_label, xpos, grid, text):
        loc = self.ctrl.locale
        fm = p.fontMetrics()
        p.setPen(QPen(grid, 1))
        v = lo
        while v <= hi + 1e-6:
            y = r.bottom() - (v - lo) / (hi - lo) * r.height()
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            p.save()
            p.setPen(text)
            p.drawText(QRectF(0, y - fm.height() / 2, r.left() - 6, fm.height()),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, loc.toString(int(v)))
            p.restore()
            v += step
        for k, (name, color, dashed) in zip(idx, series):
            pen = QPen(color, 2)
            if dashed:
                pen.setStyle(Qt.PenStyle.DashLine)
            p.setPen(pen)
            prev = None
            for q in pts:
                val = conv(q[k]) if q[k] is not None else None
                if val is None:
                    prev = None
                    continue
                pt = QPointF(xpos(q[0]), r.bottom() - (min(max(val, lo), hi) - lo) / (hi - lo) * r.height())
                if prev is not None and q[0] - prev[0] <= 5:
                    p.drawLine(prev[1], pt)
                prev = (q[0], pt)
        # legend inside the pane, top left: unit, then a line sample + name per series
        x = r.left() + 8
        y = r.top() + 4
        p.setPen(text)
        p.drawText(QRectF(x, y, fm.horizontalAdvance(unit_label) + 4, fm.height()), Qt.AlignmentFlag.AlignLeft, unit_label)
        x += fm.horizontalAdvance(unit_label) + 14
        for name, color, dashed in series:
            pen = QPen(color, 2)
            if dashed:
                pen.setStyle(Qt.PenStyle.DashLine)
            p.setPen(pen)
            p.drawLine(QPointF(x, y + fm.height() / 2), QPointF(x + 22, y + fm.height() / 2))
            p.setPen(text)
            p.drawText(QRectF(x + 28, y, fm.horizontalAdvance(name) + 4, fm.height()), Qt.AlignmentFlag.AlignLeft, name)
            x += 28 + fm.horizontalAdvance(name) + 18


class SettingsDialog(QDialog):
    def __init__(self, ctrl, parent=None):
        super().__init__(parent)
        tx = ctrl.tx
        self.setWindowTitle(tx.settings_title())
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.lang = QComboBox()
        names = dict(LANGUAGES)
        self.lang.addItem(tx.system_default(names[system_language()]), "")
        for code, name in LANGUAGES:
            self.lang.addItem(name, code)
        self.lang.setCurrentIndex(max(0, self.lang.findData(ctrl.lang_setting)))
        form.addRow(tx.language(), self.lang)
        self.review = wrap_label(tx.needs_review())
        form.addRow("", self.review)
        units = QVBoxLayout()
        self.c = QRadioButton(tx.celsius())
        self.f = QRadioButton(tx.fahrenheit())
        grp = QButtonGroup(self)
        for b in (self.c, self.f):
            grp.addButton(b)
            units.addWidget(b)
        (self.f if ctrl.unit == "F" else self.c).setChecked(True)
        form.addRow(tx.temp_unit(), units)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(bb)
        self.lang.currentIndexChanged.connect(self._review)
        self._review()

    def _review(self):
        code = self.lang.currentData() or system_language()
        self.review.setVisible(code in NEEDS_REVIEW)

    def result_values(self):
        return self.lang.currentData(), ("F" if self.f.isChecked() else "C")


class MainWindow(QWidget):
    def __init__(self, ctrl):
        super().__init__()
        self.ctrl = ctrl
        tx = ctrl.tx
        self.setWindowTitle(tx.window_title())
        self.setWindowIcon(status_icon(LEVEL_COLOR["ok"]))
        outer = QVBoxLayout(self)
        outer.setSpacing(12)
        # status card
        card = QFrame()
        card.setFrameShape(QFrame.Shape.StyledPanel)
        cl = QHBoxLayout(card)
        self.stripe = Stripe()
        cl.addWidget(self.stripe)
        col = QVBoxLayout()
        self.title = wrap_label(factor=1.6, bold=True)
        self.detail = wrap_label(selectable=True)
        self.detail2 = wrap_label()
        col.addWidget(self.title)
        col.addWidget(self.detail)
        col.addWidget(self.detail2)
        self.howto = QWidget()
        hl = QGridLayout(self.howto)
        hl.setContentsMargins(0, 4, 0, 0)
        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self.start_lbl, self.why_lbl = wrap_label(bold=True), wrap_label(bold=True)
        self.start_cmd = QLabel(f"systemctl start {SERVICE}")
        self.why_cmd = QLabel(f"systemctl status {SERVICE}")
        for i, (lbl, cmd) in enumerate(((self.start_lbl, self.start_cmd), (self.why_lbl, self.why_cmd))):
            cmd.setFont(mono)
            cmd.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            cmd.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
            hl.addWidget(lbl, i, 0)
            hl.addWidget(cmd, i, 1)
        hl.setColumnStretch(2, 1)           # keep each command next to its label
        col.addWidget(self.howto)
        cl.addLayout(col, 1)
        outer.addWidget(card)
        # four number cards
        row = QHBoxLayout()
        self.cards = [NumberCard() for _ in range(4)]
        for c in self.cards:
            row.addWidget(c, 1)
        outer.addLayout(row)
        # chart
        self.chart = Chart(ctrl)
        outer.addWidget(self.chart, 1)
        # service line + buttons
        bottom = QHBoxLayout()
        self.service = wrap_label()
        bottom.addWidget(self.service, 1)
        self.settings_btn = QPushButton(tx.settings())
        self.copy_btn = QPushButton(tx.copy_report())
        self.settings_btn.clicked.connect(ctrl.open_settings)
        self.copy_btn.clicked.connect(ctrl.copy_report)
        bottom.addWidget(self.settings_btn)
        bottom.addWidget(self.copy_btn)
        outer.addLayout(bottom)
        self.resize(1000, 760)

    def closeEvent(self, ev):
        if self.ctrl.tray is not None:
            ev.ignore()
            self.hide()
        else:
            ev.accept()
            QApplication.quit()

    def show_state(self, view):
        tx = self.ctrl.tx
        self.stripe.set_color(LEVEL_COLOR[STATE_LEVEL.get(view["state"], "bad")])
        self.setWindowIcon(self.ctrl.icon_for(view["state"]))
        self.title.setText(tx.state_title(view["state"]))
        self.detail.setText(view["detail"])
        self.detail2.setText(view.get("detail2", ""))
        self.detail2.setVisible(bool(view.get("detail2")))
        stopped = view["state"] == "stopped"
        self.howto.setVisible(stopped)
        self.start_lbl.setText(tx.start_it())
        self.why_lbl.setText(tx.see_why())
        for card, (title, value, sub) in zip(self.cards, view["cards"]):
            card.set(title, value, sub)
        self.service.setText(view["service"])
        self.chart.update()


class Controller(QObject):
    def __init__(self, app, args):
        super().__init__()
        self.app, self.args = app, args
        self.settings = QSettings("waterforce", "waterforce-gui")
        self.paths = [args.status_file] if args.status_file else default_status_paths()
        self.history = History()
        self.translators = []
        self.tx = Tx()
        self.window = None
        self.tray = None
        self.last = (None, None, None)
        self.unit = args.unit or self.settings.value("unit", "C")
        self.lang_setting = self.settings.value("language", "") if args.lang is None else args.lang
        self.apply_language()
        if not args.no_tray and QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(status_icon(LEVEL_COLOR["bad"]))
            self.tray.activated.connect(self.on_tray)
            self.build_tray_menu()
            self.tray.show()
            app.setQuitOnLastWindowClosed(False)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(REFRESH_MS)
        if self.tray is None or args.show:
            self.show_window()
        self.refresh()

    # language ---------------------------------------------------------------------------
    def apply_language(self):
        code = self.lang_setting or system_language()
        for t in self.translators:
            QCoreApplication.removeTranslator(t)
        self.translators = []
        self.lang = code
        self.locale = QLocale(code)
        QLocale.setDefault(self.locale)
        # English is the source language, but its .qm holds the English plural forms.
        # A string missing from a translation falls back to the English source text.
        for name, folder in ((f"waterforce_{code}", I18N_DIR),
                             (f"qtbase_{code}", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath))):
            t = QTranslator()
            if t.load(name, folder):
                QCoreApplication.installTranslator(t)
                self.translators.append(t)
        self.app.setLayoutDirection(Qt.LayoutDirection.RightToLeft
                                    if self.locale.textDirection() == Qt.LayoutDirection.RightToLeft
                                    else Qt.LayoutDirection.LeftToRight)

    def rebuild(self):
        """After a language change: new texts everywhere (window and tray menu)."""
        visible = self.window is not None and self.window.isVisible()
        geo = self.window.geometry() if self.window is not None else None
        if self.window is not None:
            self.window.ctrl = None
            self.window.deleteLater()
            self.window = None
        if self.tray is not None:
            self.build_tray_menu()
        if visible:
            self.show_window()
            if geo is not None:
                self.window.setGeometry(geo)
        self.refresh()

    # tray / window ----------------------------------------------------------------------
    def build_tray_menu(self):
        m = QMenu()
        m.addAction(self.tx.open_window(), self.show_window)
        m.addAction(self.tx.settings(), self.open_settings)
        m.addSeparator()
        m.addAction(self.tx.quit(), QApplication.quit)
        self.menu = m
        self.tray.setContextMenu(m)

    def on_tray(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if self.window is not None and self.window.isVisible():
                self.window.hide()
            else:
                self.show_window()

    def ensure_window(self):
        if self.window is None:
            self.window = MainWindow(self)
        return self.window

    def show_window(self):
        w = self.ensure_window()
        self.refresh()
        w.show()
        w.raise_()
        w.activateWindow()

    def icon_for(self, state):
        return status_icon(LEVEL_COLOR[STATE_LEVEL.get(state, "bad")])

    def open_settings(self):
        dlg = SettingsDialog(self, self.window)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            lang, unit = dlg.result_values()
            self.settings.setValue("language", lang)
            self.settings.setValue("unit", unit)
            changed = lang != self.lang_setting
            self.lang_setting, self.unit = lang, unit
            if changed:
                self.apply_language()
                self.rebuild()
            else:
                self.refresh()

    # data -------------------------------------------------------------------------------
    @staticmethod
    def isolate(s):
        """Unicode first-strong isolate: "45 °C" keeps its own order inside Arabic/Persian text."""
        return f"\u2068{s}\u2069"

    def fmt_temp(self, c):
        if c is None:
            return "—"
        if self.unit == "F":
            return self.isolate(self.tx.temp_f(self.locale.toString(round(c * 9 / 5 + 32))))
        return self.isolate(self.tx.temp_c(self.locale.toString(round(c))))

    def fmt_rpm(self, v):
        return "—" if v is None else self.isolate(self.tx.rpm(self.locale.toString(int(v))))

    def view(self):
        """Everything the window and the tray show, from the last status read."""
        tx, loc = self.tx, self.locale
        d, path, age = self.last
        stale = d is None or age is None or age > STALE_S or age < -STALE_S
        d = d or {}
        state = "stopped" if stale else d.get("state", "ok")
        lim = d.get("limits") or {}
        detail2 = ""
        if state == "ok":
            detail = tx.ok_detail()
        elif state == "liquid-alarm":
            detail = tx.liquid_alarm_detail(self.fmt_temp(lim.get("liquid_alarm_c", 45)),
                                            self.fmt_temp(lim.get("liquid_clear_c", 40)))
        elif state == "sensor-fault":
            parts = []
            if not d.get("cpu_sensor_ok", True):
                parts.append(tx.cpu_sensor_detail(self.fmt_temp(lim.get("fallback_temp_c", 90))))
            if d.get("liquid_sensor_fault"):
                parts.append(tx.liquid_sensor_detail())
            detail = parts[0] if parts else tx.liquid_sensor_detail()
            detail2 = parts[1] if len(parts) > 1 else ""
        elif state == "cooler-missing":
            detail = tx.cooler_missing_detail()
        elif state == "shutting-down":
            detail = tx.shutting_down_detail()
        else:
            detail = tx.stopped_detail()
            detail2 = tx.stopped_since(int(age)) if age is not None and path else tx.stopped_no_file()
        live = not stale
        cards = [
            (tx.card_cpu(), self.fmt_temp(d.get("cpu_temp_c")) if live else "—",
             tx.sent_to_cooler(self.fmt_temp(d.get("sent_temp_c"))) if live and d.get("sent_temp_c") is not None else ""),
            (tx.card_liquid(), self.fmt_temp(d.get("liquid_temp_c")) if live else "—",
             tx.alarm_at(self.fmt_temp(lim.get("liquid_alarm_c", 45)))),
            (tx.card_fan(), self.fmt_rpm(d.get("fan_rpm")) if live else "—",
             tx.fan_sub(loc.toString(d["fan_duty"]), loc.toString(d["fan_mode"]))
             if live and d.get("fan_duty") is not None and d.get("fan_mode") is not None else ""),
            (tx.card_pump(), self.fmt_rpm(d.get("pump_rpm")) if live else "—",
             tx.pump_sub(loc.toString(d["pump_mode"])) if live and d.get("pump_mode") is not None else ""),
        ]
        service = (tx.service_running(d.get("version", "?"), max(0, int(round(age)))) if live
                   else tx.service_not_running())
        if live:
            tip = tx.tooltip(tx.state_title(state), cards[0][1], cards[1][1], cards[2][1], cards[3][1])
        else:
            tip = tx.tooltip_stopped()
        return {"state": state, "detail": detail, "detail2": detail2, "cards": cards, "service": service,
                "tooltip": tip}

    def refresh(self):
        self.last = read_status(self.paths)
        d, _, age = self.last
        if d is not None and age is not None and age <= STALE_S:
            self.history.add(d)
        self.history.trim()
        v = self.view()
        if self.tray is not None:
            self.tray.setIcon(self.icon_for(v["state"]))
            self.tray.setToolTip(v["tooltip"])
        if self.window is not None:
            self.window.show_state(v)

    def report(self):
        """Diagnostic report: English on purpose (it goes into bug reports)."""
        d, path, age = self.last
        v = self.view()
        lines = ["waterforce diagnostic report",
                 f"generated: {time.strftime('%Y-%m-%d %H:%M:%S %z')}",
                 f"gui: {GUI_VERSION}, Qt {qVersion()}, PySide6 {PYSIDE_VERSION}, Python {platform.python_version()}, "
                 f"{platform.system()} {platform.release()}",
                 f"gui language: {self.lang}, unit: {self.unit}",
                 f"status file: {path or 'not found (looked in: ' + ', '.join(self.paths) + ')'}"
                 + (f", age {age:.1f} s" if age is not None else ""),
                 f"shown state: {v['state']}"]
        if d:
            lines += [f"service version: {d.get('version')}, state: {d.get('state')}",
                      f"cpu {d.get('cpu_temp_c')} C, sent {d.get('sent_temp_c')} C, liquid {d.get('liquid_temp_c')} C",
                      f"fan {d.get('fan_rpm')} rpm ({d.get('fan_duty')}%), mode {d.get('fan_mode')}; "
                      f"pump {d.get('pump_rpm')} rpm ({d.get('pump_duty')}%), mode {d.get('pump_mode')}",
                      f"device: {d.get('device')}", "last warnings:"]
            for w in d.get("warnings") or []:
                t = time.strftime("%H:%M:%S", time.localtime(w.get("time", 0)))
                lines.append(f"  {t} {w.get('level')}: {w.get('message')}")
            if not d.get("warnings"):
                lines.append("  (none)")
            lines += ["raw status:", json.dumps(d, indent=1, ensure_ascii=False)]
        return "\n".join(lines) + "\n"

    def copy_report(self):
        QGuiApplication.clipboard().setText(self.report())
        if self.window is not None:
            self.window.service.setText(self.tx.copied())
            QTimer.singleShot(2500, self.refresh)


# ---- appearance -----------------------------------------------------------------------------
def pick_style(app):
    keys = [k.lower() for k in QStyleFactory.keys()]
    if app.style().name().lower() == "breeze":
        return
    app.setStyle("Breeze" if "breeze" in keys else "Fusion")


def forced_palette(scheme):
    """Breeze light/dark colours, only for --scheme (screenshots, testing). Normally the
    palette and accent colour come from the desktop (KDE platform theme)."""
    if scheme == "dark":
        window, base, alt, button, text, hl = "#202326", "#141618", "#1d1f22", "#292c30", "#fcfcfc", "#3daee9"
    else:
        window, base, alt, button, text, hl = "#eff0f1", "#ffffff", "#f7f7f7", "#fcfcfc", "#232629", "#3daee9"
    pal = QPalette(QColor(button), QColor(window))
    for role, c in ((QPalette.ColorRole.Window, window), (QPalette.ColorRole.Base, base),
                    (QPalette.ColorRole.AlternateBase, alt), (QPalette.ColorRole.Button, button),
                    (QPalette.ColorRole.WindowText, text), (QPalette.ColorRole.Text, text),
                    (QPalette.ColorRole.ButtonText, text), (QPalette.ColorRole.Highlight, hl),
                    (QPalette.ColorRole.HighlightedText, "#fcfcfc"), (QPalette.ColorRole.ToolTipBase, window),
                    (QPalette.ColorRole.ToolTipText, text)):
        pal.setColor(role, QColor(c))
    if hasattr(QPalette.ColorRole, "Accent"):
        pal.setColor(QPalette.ColorRole.Accent, QColor(hl))
    dim = QColor(text)
    dim.setAlpha(150)
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, dim)
    pal.setColor(QPalette.ColorRole.PlaceholderText, dim)
    return pal


def make_app(argv, scheme=None):
    app = QApplication.instance() or QApplication(argv)
    app.setApplicationName("waterforce-gui")
    app.setOrganizationName("waterforce")
    app.setDesktopFileName("waterforce-gui")
    pick_style(app)
    if scheme:
        app.setPalette(forced_palette(scheme))
    return app


def parse_args(argv):
    ap = argparse.ArgumentParser(description="waterforce GUI (monitor only; never talks to the cooler)")
    ap.add_argument("--show", action="store_true", help="open the window at start")
    ap.add_argument("--status-file", metavar="PATH", help="read this status file instead of the default ones")
    ap.add_argument("--lang", help="language code for this run (en, ar, ru, tr, es, fr, de, pt_BR, zh_CN, ja, hi, fa)")
    ap.add_argument("--unit", choices=("C", "F"), help="temperature unit for this run")
    ap.add_argument("--scheme", choices=("light", "dark"), help="force a light/dark palette (testing)")
    ap.add_argument("--no-tray", action="store_true", help="window only, no tray icon")
    return ap.parse_args(argv)


def main():
    args = parse_args(sys.argv[1:])
    app = make_app(sys.argv[:1], args.scheme)
    ctrl = Controller(app, args)  # noqa: F841 (kept alive by the event loop)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
