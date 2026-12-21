#!/usr/bin/env python3
"""waterforce GUI: monitor, plus the ring lighting.

Shows what the waterforce service is doing, from the status file it rewrites every second
(/run/waterforce/status.json, or $XDG_RUNTIME_DIR/waterforce/status.json for the user
service). It never opens /dev/hidraw* and never sends anything to the cooler itself.
The one exception to "read only": lighting changes go to the service's lighting socket
through gui/lighting_client.py, which can only build lighting requests (no fan/pump).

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
                                QSettings, QSize, Qt, QTimer, QTranslator, qVersion)
    from PySide6.QtGui import (QColor, QConicalGradient, QFont, QFontDatabase, QGuiApplication, QIcon,
                               QLinearGradient, QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF)
    from PySide6.QtWidgets import (QApplication, QButtonGroup, QColorDialog, QComboBox, QDialog,
                                   QDialogButtonBox, QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel,
                                   QMenu, QPushButton, QRadioButton, QSizePolicy, QSlider, QStyleFactory,
                                   QSystemTrayIcon, QTabWidget, QToolButton, QVBoxLayout, QWidget)
except ImportError:
    sys.exit("waterforce GUI: PySide6 (Qt 6) is required for the GUI only.\n"
             "  Arch/CachyOS: sudo pacman -S pyside6      other: pip install --user PySide6\n"
             "The service and the command line (waterforce.py) do not need it.")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lighting_client  # noqa: E402  (next to this file; the GUI's only way to send anything)

GUI_VERSION = "0.6.0"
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


DEFAULT_LANGUAGE = "en"


def ui_language(setting):
    """The language to show: the one chosen (Settings or --lang) if it is a known code,
    otherwise English. The system locale is deliberately NOT consulted."""
    return setting if setting in dict(LANGUAGES) else DEFAULT_LANGUAGE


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

    # lighting -----------------------------------------------------------------------------
    def lighting(self):
        return self.tr("Lighting")

    def effect(self):
        return self.tr("Effect")

    def effect_name(self, effect):
        return {
            "static": self.tr("Static"),
            "flash": self.tr("Flash"),
            "dflash": self.tr("Double flash"),
            "pulse": self.tr("Pulse"),
            "cycle": self.tr("Color cycle"),
            "rainbow": self.tr("Rainbow wave"),
            "off": self.tr("Off"),
        }[effect]

    def color(self):
        return self.tr("Color")

    def choose_color(self):
        return self.tr("Choose the lighting color")

    def brightness(self):
        return self.tr("Brightness")

    def percent(self, value):
        return arg(self.tr("%1%"), value)

    def turn_off(self):
        return self.tr("Turn off")

    def light_needs_service(self):
        return self.tr("Start the service to change the lighting.")

    def light_unsupported(self):
        return self.tr("This version of the service has no lighting control.")

    def light_never_set(self):
        return self.tr("The lighting has not been set here yet. The cooler keeps its own setting until you choose one.")

    def light_rainbow_hint(self):
        return self.tr("Rainbow wave runs in the cooler itself. Its speed and brightness cannot be set yet.")

    def light_pulse_hint(self):
        return self.tr("Pulse always fades up to full brightness.")

    def light_permission(self):
        return self.tr("Your user may not change the lighting. Add it to the group “waterforce”, then log out and back in:")

    def light_no_socket(self):
        return self.tr("The lighting control of the service is not available.")

    def light_no_answer(self):
        return self.tr("The service did not answer. Try again.")

    def light_rejected(self, why):
        return arg(self.tr("The service refused the setting: %1"), why)

    def light_device_error(self):
        return self.tr("The last lighting frame could not be sent to the cooler.")

    def tab_cooling(self):
        return self.tr("Fans & Pump")

    def custom_color(self):
        return self.tr("Custom…")

    def preset_name(self, key):
        return {
            "red": self.tr("Red"),
            "yellow": self.tr("Yellow"),
            "green": self.tr("Green"),
            "cyan": self.tr("Cyan"),
            "blue": self.tr("Blue"),
            "purple": self.tr("Purple"),
            "orange": self.tr("Orange"),
            "white": self.tr("White"),
        }[key]

    def light_preview_note(self):
        return self.tr("Live preview of the setting the service is running. It is drawn here and only approximates the real LEDs.")

    def light_own_colors(self):
        return self.tr("This effect chooses its own colors.")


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


# ---- lighting page ---------------------------------------------------------------------------
# GCC's swatch colours (docs/rgb/RGB_PROTOCOL.md section 6). The preview redraws the effect
# here from the service's reported setting, with GCC's timings; the real frames come from
# the service. Nothing in this section sends anything.
PRESET_COLORS = [("red", "FF0000"), ("yellow", "FFF700"), ("green", "00FF00"), ("cyan", "00D1FF"),
                 ("blue", "0000FF"), ("purple", "CC00FF"), ("orange", "FF5A00"), ("white", "FFFFFF")]
EFFECT_ORDER = ("static", "pulse", "flash", "dflash", "cycle", "rainbow", "off")
USES_COLOR = {"static", "flash", "dflash", "pulse"}
USES_BRIGHTNESS = {"static", "flash", "dflash", "cycle"}
ANIMATED = {"flash", "dflash", "pulse", "cycle", "rainbow"}
PREVIEW_MS = 40             # 25 frames per second, only while the Lighting tab is visible
RAINBOW_PREVIEW_S = 4.0     # one turn of the preview (the firmware's real speed is not known)
PULSE_LEVELS = list(range(1, 10)) + [10, 10, 10] + list(range(9, 0, -1)) + [0, 0, 0]
CYCLE_WHEEL = [(1, 0, 0), (1, 1, 0), (0, 1, 0), (0, 1, 1), (0, 0, 1), (1, 0, 1), (1, 0, 0)]


def hex_rgb(s):
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def _scaled(rgb, pct):
    return tuple(v * pct // 100 for v in rgb)


def preview_frame(state, t):
    """What the drawing shows `t` seconds into a setting: ("solid", (r, g, b)),
    ("rainbow", phase 0..1) or ("none", None). Same timings and brightness scaling as the
    service. Pure function: no I/O, no socket."""
    if not state:
        return ("none", None)
    eff = state.get("effect")
    rgb = hex_rgb(state.get("color") or "FFFFFF")
    b = int(state.get("brightness", 80))
    if eff == "off":
        return ("solid", (0, 0, 0))
    if eff == "static":
        return ("solid", _scaled(rgb, b))
    if eff == "flash":              # colour 0.315 s, dark to the end of 1.345 s
        return ("solid", _scaled(rgb, b) if t % 1.345 < 0.315 else (0, 0, 0))
    if eff == "dflash":             # colour .33, dark .31, colour .31, dark 1.23
        x = t % 2.18
        return ("solid", _scaled(rgb, b) if x < 0.33 or 0.64 <= x < 0.95 else (0, 0, 0))
    if eff == "pulse":              # 24 steps of 0.2415 s, up to 100 %
        return ("solid", _scaled(rgb, 10 * PULSE_LEVELS[int(t / 0.2415) % 24]))
    if eff == "cycle":              # hue wheel, 10 steps of 0.297 s per segment
        peak, i = 255 * b // 100, int(t / 0.297) % 60
        a, z, k = CYCLE_WHEEL[i // 10], CYCLE_WHEEL[i // 10 + 1], i % 10
        return ("solid", tuple(peak * (10 * x + (y - x) * k) // 10 for x, y in zip(a, z)))
    if eff == "rainbow":
        return ("rainbow", (t / RAINBOW_PREVIEW_S) % 1.0)
    return ("none", None)


def effect_icon(effect, pal, size=24):
    """Small monochrome (or hue) symbol for an effect button, drawn here."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    fg = pal.color(QPalette.ColorRole.ButtonText)
    c, r = QPointF(size / 2, size / 2), size * 0.38
    if effect == "static":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        p.drawEllipse(c, r * 0.8, r * 0.8)
    elif effect == "pulse":
        p.setBrush(Qt.BrushStyle.NoBrush)
        for k, alpha in ((1.0, 90), (0.68, 170)):
            col = QColor(fg)
            col.setAlpha(alpha)
            p.setPen(QPen(col, 1.6))
            p.drawEllipse(c, r * k, r * k)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        p.drawEllipse(c, r * 0.34, r * 0.34)
    elif effect == "flash":         # a lightning bolt
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        pts = [(0.58, 0.06), (0.22, 0.56), (0.47, 0.56), (0.38, 0.94), (0.78, 0.40), (0.53, 0.40)]
        p.drawPolygon(QPolygonF([QPointF(x * size, y * size) for x, y in pts]))
    elif effect == "dflash":        # two bolts
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        pts = [(0.36, 0.10), (0.12, 0.56), (0.28, 0.56), (0.22, 0.90), (0.48, 0.42), (0.33, 0.42)]
        for dx in (0.0, 0.42):
            p.drawPolygon(QPolygonF([QPointF((x + dx) * size, y * size) for x, y in pts]))
    elif effect in ("cycle", "rainbow"):
        g = QConicalGradient(c, 90)
        n = 6 if effect == "cycle" else 12
        for i in range(n + 1):
            g.setColorAt(i / n, QColor.fromHsvF((i % n) / n, 0.9, 0.95))
        p.setPen(QPen(g, size * 0.16 if effect == "cycle" else size * 0.24))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(c, r * 0.85, r * 0.85)
    elif effect == "off":
        col = QColor(fg)
        col.setAlpha(170)
        p.setPen(QPen(col, 1.8))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(c, r * 0.85, r * 0.85)
        p.drawLine(QPointF(size * 0.2, size * 0.8), QPointF(size * 0.8, size * 0.2))
    p.end()
    return QIcon(pm)


def swatch_icon(rgb_hex, pal, size=20, selected=False):
    """A colour square; the selected one gets a ring in the desktop's highlight colour."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    inset = 0.5
    if selected:
        p.setPen(QPen(pal.color(QPalette.ColorRole.Highlight), 2.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(1.25, 1.25, size - 2.5, size - 2.5), 5, 5)
        inset = 4.5
    p.setPen(QPen(pal.color(QPalette.ColorRole.Mid), 1))
    p.setBrush(QColor("#" + rgb_hex))
    p.drawRoundedRect(QRectF(inset, inset, size - 2 * inset, size - 2 * inset), 3, 3)
    p.end()
    return QIcon(pm)


class CoolerArt(QWidget):
    """Our own simple drawing of a 360 mm AIO: a pump head with an LED ring, two tubes and a
    radiator with three fans, each with an LED ring. The rings show the current lighting
    (preview_frame). A picture, not text: always left to right. Hardware parts use fixed
    dark greys (like the real hardware) so the lit rings read the same in light and dark."""

    W, H = 1000.0, 620.0
    FANS = (233.0, 500.0, 767.0)

    def __init__(self):
        super().__init__()
        self.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self.setMinimumSize(300, 186)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.frame = ("none", None)

    def sizeHint(self):
        return QSize(560, 347)

    def set_frame(self, frame):
        if frame != self.frame:
            self.frame = frame
            self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = min(self.width() / self.W, self.height() / self.H)
        p.translate((self.width() - self.W * s) / 2, (self.height() - self.H * s) / 2)
        p.scale(s, s)
        edge = self.palette().color(QPalette.ColorRole.Mid)
        self._tubes(p, edge)
        self._radiator(p, edge)
        for i, x in enumerate(self.FANS):
            self._fan(p, QPointF(x, 180), edge, i / 3.0)
        self._pump(p, QPointF(560, 500), edge)
        p.end()

    def _tubes(self, p, edge):
        for (x0, y1, x2, ye) in ((70, 470, 260, 472), (96, 540, 270, 522)):
            path = QPainterPath(QPointF(x0, 322))
            path.cubicTo(QPointF(x0, y1), QPointF(x2, y1 + 10), QPointF(462, ye))
            p.setPen(QPen(edge, 28, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))    # outline: visible on dark
            p.drawPath(path)
            p.setPen(QPen(QColor("#202226"), 24, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawPath(path)
            p.setPen(QPen(QColor(255, 255, 255, 34), 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawPath(path.translated(-3, -4))

    def _radiator(self, p, edge):
        body = QRectF(40, 40, 920, 284)
        g = QLinearGradient(body.topLeft(), body.bottomLeft())
        g.setColorAt(0, QColor("#45494f"))
        g.setColorAt(1, QColor("#2c2f34"))
        p.setPen(QPen(edge, 2))
        p.setBrush(g)
        p.drawRoundedRect(body, 16, 16)
        p.setPen(QPen(QColor(255, 255, 255, 18), 2))
        for y in range(56, 312, 10):              # fins
            p.drawLine(QPointF(108, y), QPointF(892, y))
        p.setPen(QPen(edge, 2))
        p.setBrush(QColor("#34373c"))
        for x in (40, 900):                       # end tanks
            p.drawRoundedRect(QRectF(x, 40, 60, 284), 14, 14)
        p.setBrush(QColor("#202226"))
        for x in (58, 84):                        # fittings
            p.drawRoundedRect(QRectF(x, 316, 24, 18), 4, 4)

    def _fan(self, p, c, edge, offset):
        p.setPen(QPen(edge, 2))
        p.setBrush(QColor("#25282c"))
        p.drawRoundedRect(QRectF(c.x() - 126, c.y() - 126, 252, 252), 24, 24)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#17191c"))
        p.drawEllipse(c, 112, 112)
        p.setBrush(QColor("#30343a"))
        for k in range(7):                        # blades
            p.save()
            p.translate(c)
            p.rotate(k * 360 / 7 + 12)
            blade = QPainterPath(QPointF(26, -10))
            blade.cubicTo(QPointF(58, -36), QPointF(92, -26), QPointF(100, 4))
            blade.cubicTo(QPointF(80, 10), QPointF(52, 14), QPointF(26, 10))
            blade.closeSubpath()
            p.drawPath(blade)
            p.restore()
        p.setBrush(QColor("#2b2e33"))
        p.drawEllipse(c, 30, 30)
        p.setBrush(QColor("#1f2125"))
        p.drawEllipse(c, 14, 14)
        self._ring(p, c, 114, 12, offset)

    def _pump(self, p, c, edge):
        g = QLinearGradient(QPointF(c.x(), c.y() - 108), QPointF(c.x(), c.y() + 108))
        g.setColorAt(0, QColor("#4a4e55"))
        g.setColorAt(1, QColor("#2a2d32"))
        p.setPen(QPen(edge, 2))
        p.setBrush(g)
        p.drawEllipse(c, 108, 108)
        self._ring(p, c, 88, 14, 0.5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#1d1f23"))
        p.drawEllipse(c, 72, 72)
        g2 = QLinearGradient(QPointF(c.x(), c.y() - 50), QPointF(c.x(), c.y() + 50))
        g2.setColorAt(0, QColor("#3a3e44"))
        g2.setColorAt(1, QColor("#26292d"))
        p.setBrush(g2)
        p.drawEllipse(c, 50, 50)
        p.setBrush(QColor("#1d1f23"))
        p.drawEllipse(c, 10, 10)

    def _ring(self, p, c, r, w, offset):
        kind, val = self.frame
        rect = QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)
        p.setBrush(Qt.BrushStyle.NoBrush)
        if kind == "rainbow":
            n = 48
            for i in range(n):
                col = QColor.fromHsvF((val + offset + i / n) % 1.0, 1.0, 0.9)
                glow = QColor(col)
                glow.setAlpha(70)
                for pen in (QPen(glow, w * 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap),
                            QPen(col, w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)):
                    p.setPen(pen)
                    p.drawArc(rect, int(i * 5760 / n), int(5760 / n) + 6)
            return
        if kind != "solid" or max(val) == 0:      # unlit (off, a dark step, or no setting)
            p.setPen(QPen(QColor("#3c3f45"), w))
            p.drawEllipse(rect)
            return
        col = QColor(*val)
        glow = QColor(col)
        glow.setAlpha(int(40 + 60 * max(val) / 255))
        p.setPen(QPen(glow, w * 2.6))
        p.drawEllipse(rect)
        p.setPen(QPen(col, w))
        p.drawEllipse(rect)
        p.setPen(QPen(QColor(255, 255, 255, int(70 * max(val) / 255)), max(1.0, w * 0.25)))
        p.drawEllipse(rect.adjusted(w * 0.2, w * 0.2, -w * 0.2, -w * 0.2))


def section_card(title):
    """A card in the style of the number cards, with a bold title. Returns (frame, layout)."""
    card = QFrame()
    card.setFrameShape(QFrame.Shape.StyledPanel)
    lay = QVBoxLayout(card)
    lay.addWidget(wrap_label(title, bold=True))
    return card, lay


class LightingPage(QWidget):
    """The Lighting tab: the drawing (live preview of what the service runs) and the
    controls. Every change goes to the service at once (Controller.set_lighting); otherwise
    the controls follow the service's reported setting."""

    def __init__(self, ctrl):
        super().__init__()
        self.ctrl = ctrl
        tx, pal = ctrl.tx, self.palette()
        self.effect_value, self.color, self.state, self.t0 = "static", "FFFFFF", None, time.monotonic()
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)
        # drawing + note
        art_card = QFrame()
        art_card.setFrameShape(QFrame.Shape.StyledPanel)
        al = QVBoxLayout(art_card)
        self.art = CoolerArt()
        al.addWidget(self.art, 1)
        self.note = wrap_label(tx.light_preview_note())
        self.note.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        al.addWidget(self.note)
        # messages (service stopped, no permission, ...) under the drawing: the controls column
        # is the tall one, this keeps the window's minimum height down
        self.msg = wrap_label()
        al.addWidget(self.msg)
        self.cmd = QLabel("sudo usermod -aG waterforce $USER")
        self.cmd.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.cmd.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.cmd.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        al.addWidget(self.cmd)
        outer.addWidget(art_card, 3)
        # controls
        col = QVBoxLayout()
        col.setSpacing(12)
        card, lay = section_card(tx.effect())
        grid = QGridLayout()
        self.effect_btns = {}
        for i, e in enumerate(EFFECT_ORDER):
            b = QToolButton()
            b.setText(tx.effect_name(e))
            b.setIcon(effect_icon(e, pal))
            b.setIconSize(QSize(22, 22))
            b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            b.setCheckable(True)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            b.clicked.connect(lambda _checked=False, e=e: self.choose_effect(e))
            self.effect_btns[e] = b
            grid.addWidget(b, i // 2, i % 2)
        lay.addLayout(grid)
        col.addWidget(card)
        card, lay = section_card(tx.color())
        sw = QGridLayout()
        sw.setSpacing(6)
        self.swatches = {}
        for i, (key, hexc) in enumerate(PRESET_COLORS):
            b = QToolButton()
            b.setIcon(swatch_icon(hexc, pal))
            b.setIconSize(QSize(20, 20))
            b.setCheckable(True)
            b.setToolTip(tx.preset_name(key))
            b.setAccessibleName(tx.preset_name(key))
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            b.clicked.connect(lambda _checked=False, h=hexc: self.choose_color(h))
            self.swatches[hexc] = b
            sw.addWidget(b, 0, i)                  # one row of 8: keeps the column short
        lay.addLayout(sw)
        self.custom_btn = QPushButton(tx.custom_color())
        self.custom_btn.setToolTip(tx.choose_color())
        self.custom_btn.clicked.connect(self.pick_color)
        lay.addWidget(self.custom_btn)
        self.color_hint = wrap_label(tx.light_own_colors())
        self.color_hint.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        lay.addWidget(self.color_hint)
        col.addWidget(card)
        card, lay = section_card(tx.brightness())
        row = QHBoxLayout()
        self.bright = QSlider(Qt.Orientation.Horizontal)
        self.bright.setRange(0, 100)
        self.bright.setValue(80)
        self.bright_val = QLabel()
        self.bright_val.setMinimumWidth(self.bright_val.fontMetrics().horizontalAdvance("100 %") + 6)
        row.addWidget(self.bright, 1)
        row.addWidget(self.bright_val)
        lay.addLayout(row)
        self.bright_hint = wrap_label()
        self.bright_hint.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        lay.addWidget(self.bright_hint)
        col.addWidget(card)
        self.off_btn = QPushButton(tx.turn_off())
        self.off_btn.setIcon(effect_icon("off", pal))
        self.off_btn.clicked.connect(self.turn_off)
        col.addWidget(self.off_btn)
        col.addStretch(1)
        outer.addLayout(col, 2)
        self.bright.valueChanged.connect(self._bright_moved)
        self.bright.sliderReleased.connect(self.apply)
        self._bright_moved(self.bright.value(), send=False)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self._sync_buttons()

    # user actions ---------------------------------------------------------------------------
    def current(self):
        return self.effect_value, self.color, self.bright.value()

    def apply(self):
        self.ctrl.set_lighting(*self.current())

    def choose_effect(self, effect):
        self.effect_value = effect
        self._sync_buttons()
        self.apply()

    def choose_color(self, hexc):
        self.color = hexc
        self._sync_buttons()
        self.apply()

    def pick_color(self):
        c = QColorDialog.getColor(QColor("#" + self.color), self, self.ctrl.tx.choose_color())
        if c.isValid():
            self.choose_color(c.name()[1:].upper())

    def turn_off(self):
        self.choose_effect("off")

    def _bright_moved(self, v, send=True):
        self.bright_val.setText(Controller.isolate(self.ctrl.tx.percent(self.ctrl.locale.toString(v))))
        if send and not self.bright.isSliderDown():     # keyboard / wheel; a drag sends on release
            self.apply()

    # display --------------------------------------------------------------------------------
    def _sync_buttons(self):
        pal = self.palette()
        for e, b in self.effect_btns.items():
            b.setChecked(e == self.effect_value)
            f = b.font()                            # the checked look alone is faint in some themes
            f.setWeight(QFont.Weight.DemiBold if e == self.effect_value else QFont.Weight.Normal)
            b.setFont(f)
        for h, b in self.swatches.items():
            b.setChecked(h == self.color)
            b.setIcon(swatch_icon(h, pal, selected=h == self.color))
        custom = self.color not in self.swatches
        self.custom_btn.setIcon(swatch_icon(self.color, pal, selected=True) if custom else QIcon())

    def _update_enabled(self, enabled):
        eff, tx = self.effect_value, self.ctrl.tx
        for b in list(self.effect_btns.values()) + [self.off_btn]:
            b.setEnabled(enabled)
        for b in list(self.swatches.values()) + [self.custom_btn]:
            b.setEnabled(enabled and eff in USES_COLOR)
        for w in (self.bright, self.bright_val):
            w.setEnabled(enabled and eff in USES_BRIGHTNESS)
        self.color_hint.setVisible(enabled and eff == "cycle")      # rainbow: its own hint says it all
        hint = tx.light_pulse_hint() if eff == "pulse" else tx.light_rainbow_hint() if eff == "rainbow" else ""
        self.bright_hint.setText(hint)
        self.bright_hint.setVisible(enabled and bool(hint))

    def show_lighting(self, lv):
        """lv: Controller.lighting_view()."""
        st = lv.get("state")
        if st and not self.bright.isSliderDown():
            self.effect_value, self.color = st["effect"], st["color"]
            self.bright.blockSignals(True)
            self.bright.setValue(int(st["brightness"]))
            self.bright.blockSignals(False)
            self._bright_moved(self.bright.value(), send=False)
            self._sync_buttons()
        self._update_enabled(lv["enabled"])
        self.msg.setText(lv["message"])
        self.msg.setVisible(bool(lv["message"]))
        self.cmd.setVisible(lv.get("show_cmd", False))
        shown = None if not st else {k: st.get(k) for k in ("effect", "color", "brightness")}
        if shown != self.state:
            self.state, self.t0 = shown, time.monotonic()
        self._tick()
        self._update_timer()

    def _tick(self):
        self.art.set_frame(preview_frame(self.state, time.monotonic() - self.t0))

    def _update_timer(self):
        run = self.isVisible() and bool(self.state) and self.state["effect"] in ANIMATED
        if run and not self.timer.isActive():
            self.timer.start(PREVIEW_MS)
        elif not run and self.timer.isActive():
            self.timer.stop()

    def showEvent(self, ev):
        super().showEvent(ev)
        self._update_timer()

    def hideEvent(self, ev):
        super().hideEvent(ev)
        self._update_timer()


class Chart(QWidget):
    """Live chart of the last 5 minutes: temperatures on top, fan/pump rpm below. The time
    axis always runs left to right, also in right-to-left languages."""

    def __init__(self, ctrl):
        super().__init__()
        self.ctrl = ctrl
        self.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self.setMinimumHeight(240)   # leaves room for the tab bar (was 280 without tabs)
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
        for code, name in LANGUAGES:
            self.lang.addItem(name, code)
        self.lang.setCurrentIndex(max(0, self.lang.findData(ui_language(ctrl.lang_setting))))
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
        self.review.setVisible(ui_language(self.lang.currentData()) in NEEDS_REVIEW)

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
        # tabs: cooling (cards + chart, as before) and lighting; the status card above is global
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        cooling = QWidget()
        cv = QVBoxLayout(cooling)
        cv.setContentsMargins(0, 12, 0, 0)
        cv.setSpacing(12)
        row = QHBoxLayout()
        self.cards = [NumberCard() for _ in range(4)]
        for c in self.cards:
            row.addWidget(c, 1)
        cv.addLayout(row)
        self.chart = Chart(ctrl)
        cv.addWidget(self.chart, 1)
        light = QWidget()
        lv = QVBoxLayout(light)
        lv.setContentsMargins(0, 12, 0, 0)
        self.lighting = LightingPage(ctrl)
        lv.addWidget(self.lighting)
        # "&" would be a mnemonic marker in a tab title
        self.tabs.addTab(cooling, tx.tab_cooling().replace("&", "&&"))
        self.tabs.addTab(light, tx.lighting().replace("&", "&&"))
        outer.addWidget(self.tabs, 1)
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
        self.lighting.show_lighting(view["lighting"])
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
        self.light_error = None         # (kind, detail, time.monotonic()) of the last failed request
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
        code = ui_language(self.lang_setting)      # English unless a language was chosen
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
        tab = self.window.tabs.currentIndex() if self.window is not None else 0
        if self.window is not None:
            self.window.lighting.timer.stop()
            self.window.ctrl = None
            self.window.deleteLater()
            self.window = None
        if self.tray is not None:
            self.build_tray_menu()
        if visible:
            self.ensure_window().tabs.setCurrentIndex(tab)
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
                "tooltip": tip, "lighting": self.lighting_view(d, live)}

    # lighting ---------------------------------------------------------------------------
    LIGHT_ERROR_S = 8.0     # a failed request stays visible this long (unless the next one works)

    def control_socket(self):
        if self.args.control_socket:
            return self.args.control_socket
        path = self.last[1] or self.paths[0]
        return lighting_client.socket_path_for(path)

    def lighting_view(self, d, live):
        """What the Lighting section shows: enabled?, the service's setting, a message."""
        tx = self.tx
        st = d.get("lighting") if live else None
        out = {"enabled": False, "state": st, "message": "", "show_cmd": False}
        if not live:
            out["message"] = tx.light_needs_service()
            return out
        if "lighting" not in d:
            out["message"] = tx.light_unsupported()
            return out
        out["enabled"] = True
        err = self.light_error
        if err is not None and time.monotonic() - err[2] < self.LIGHT_ERROR_S:
            kind, detail = err[0], err[1]
            out["show_cmd"] = kind == "permission"
            out["message"] = {"permission": tx.light_permission(), "missing": tx.light_no_socket(),
                              "timeout": tx.light_no_answer(), "failed": tx.light_no_answer(),
                              }.get(kind) or tx.light_rejected(detail)
        elif st is None:
            out["message"] = tx.light_never_set()
        elif st.get("error"):
            out["message"] = tx.light_device_error()
        return out

    def set_lighting(self, effect, color, brightness):
        """Send one lighting setting to the service (lighting_client: lighting requests only)."""
        try:
            new = lighting_client.exchange(self.control_socket(),
                                           lighting_client.build_set(effect, color, brightness))
        except lighting_client.LightingError as e:
            self.light_error = (e.kind, e.detail, time.monotonic())
        except ValueError as e:
            self.light_error = ("rejected", str(e), time.monotonic())
        else:
            self.light_error = None
            d, path, age = self.last
            if d is not None and new is not None:      # show it now, not at the next status write
                self.last = (dict(d, lighting=dict(new, error=None)), path, age)
        if self.window is not None:
            self.window.show_state(self.view())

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
    ap = argparse.ArgumentParser(description="waterforce GUI (monitor + lighting; never opens the cooler)")
    ap.add_argument("--show", action="store_true", help="open the window at start")
    ap.add_argument("--status-file", metavar="PATH", help="read this status file instead of the default ones")
    ap.add_argument("--control-socket", metavar="PATH",
                    help="the service's lighting socket (default: control.sock next to the status file)")
    ap.add_argument("--lang", help="language code for this run only, overrides Settings (en, ar, ru, tr, es, fr, "
                                   "de, pt_BR, zh_CN, ja, hi, fa). Default: the language chosen in Settings, else English")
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
