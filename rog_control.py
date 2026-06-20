#!/usr/bin/env python3
"""
ROG Control — Linux GUI for ASUS laptops
Requires: asusctl 6.x, supergfxctl 5.x, python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1
"""

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, GLib, Gio, Gdk
import cairo

import subprocess
import threading
import sys
import math
import os
from dataclasses import dataclass, field
from typing import Optional


# ── helpers ───────────────────────────────────────────────────────────────────

def run(cmd: list[str], sudo: bool = False) -> tuple[int, str, str]:
    if sudo:
        cmd = ["pkexec"] + cmd
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 1, "", f"Command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 1, "", "Command timed out"

def asusctl(*args) -> tuple[int, str, str]:
    return run(["asusctl"] + list(args))

def supergfxctl(*args, sudo: bool = False) -> tuple[int, str, str]:
    return run(["supergfxctl"] + list(args), sudo=sudo)

def read_hwmon(path: str) -> Optional[str]:
    try:
        with open(path) as f:
            return f.read().strip()
    except:
        return None

def get_cpu_temp() -> Optional[int]:
    import glob
    for p in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            t = int(open(p).read().strip()) // 1000
            if 20 < t < 120:
                return t
        except:
            pass
    return None

def get_gpu_temp() -> Optional[int]:
    rc, out, _ = run(["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"])
    if rc == 0 and out.strip().isdigit():
        return int(out.strip())
    import glob
    for p in glob.glob("/sys/class/drm/card*/device/hwmon/hwmon*/temp1_input"):
        try:
            t = int(open(p).read().strip()) // 1000
            if 20 < t < 120:
                return t
        except:
            pass
    for p in glob.glob("/sys/class/hwmon/hwmon*/temp1_input"):
        try:
            name = open(p.replace("temp1_input", "name")).read().strip()
            if "amdgpu" in name or "nvidia" in name:
                return int(open(p).read().strip()) // 1000
        except:
            pass
    return None

def get_gpu_usage() -> Optional[int]:
    rc, out, _ = run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"])
    if rc == 0 and out.strip().isdigit():
        return int(out.strip())
    return None

def get_cpu_power() -> Optional[float]:
    """CPU package power draw in Watts.

    Tries, in order:
      1. amd_energy hwmon driver (energyN_input, µJ delta) — no root needed.
      2. Intel RAPL energy_uj delta — readable directly if perms allow.
      3. Intel RAPL energy_uj delta via a single pkexec bash call (two reads
         in one privileged shell, to avoid double auth prompts).
    Returns None if no method works (e.g. RAPL root-only and amd_energy not loaded).
    """
    import glob, time

    def _delta_watts(e1: int, e2: int, dt: float, max_range: Optional[int] = None) -> Optional[float]:
        if dt <= 0:
            return None
        de = e2 - e1
        if de < 0:
            if max_range:
                de += max_range
            else:
                return None
        watts = (de / 1_000_000) / dt
        if 0 <= watts < 300:
            return round(watts, 1)
        return None

    # 1) AMD energy driver (hwmon), reports energyN_input in µJ, user-readable
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            name = open(os.path.join(d, "name")).read().strip()
        except OSError:
            continue
        if name != "amd_energy":
            continue
        for energy_p in sorted(glob.glob(os.path.join(d, "energy*_input"))):
            try:
                e1 = int(open(energy_p).read().strip())
                t1 = time.monotonic()
                time.sleep(0.05)
                e2 = int(open(energy_p).read().strip())
                dt = time.monotonic() - t1
                w = _delta_watts(e1, e2, dt)
                if w is not None:
                    return w
            except (OSError, ValueError):
                pass

    # 2) Intel RAPL package zone, direct read
    rapl_dirs = [d for d in sorted(glob.glob("/sys/class/powercap/intel-rapl:*"))
                  if d.count(":") == 1]
    pkg_dir = None
    for d in rapl_dirs:
        try:
            name = open(os.path.join(d, "name")).read().strip()
        except OSError:
            continue
        if "package" in name.lower():
            pkg_dir = d
            break
    if pkg_dir is None and rapl_dirs:
        pkg_dir = rapl_dirs[0]

    if pkg_dir:
        energy_p = os.path.join(pkg_dir, "energy_uj")
        max_p = os.path.join(pkg_dir, "max_energy_range_uj")
        try:
            e1 = int(open(energy_p).read().strip())
            t1 = time.monotonic()
            time.sleep(0.05)
            e2 = int(open(energy_p).read().strip())
            dt = time.monotonic() - t1
            max_range = None
            try:
                max_range = int(open(max_p).read().strip())
            except OSError:
                pass
            w = _delta_watts(e1, e2, dt, max_range)
            if w is not None:
                return w
        except (OSError, ValueError, PermissionError):
            # energy_uj is root-only on this system. Fix with a udev rule:
            #   /etc/udev/rules.d/99-rapl.rules
            #     SUBSYSTEM=="powercap", ACTION=="add", RUN+="/bin/chmod -R a+r /sys/class/powercap/intel-rapl"
            # then: sudo udevadm control --reload && sudo udevadm trigger
            pass

    return None

def get_gpu_power() -> Optional[float]:
    """GPU power draw in Watts, via amdgpu/nvidia hwmon power1_input, else nvidia-smi."""
    import glob
    for p in glob.glob("/sys/class/hwmon/hwmon*/power1_input"):
        try:
            name = open(p.replace("power1_input", "name")).read().strip()
            if "amdgpu" in name or "nvidia" in name:
                uw = int(open(p).read().strip())
                return round(uw / 1_000_000, 1)
        except (OSError, ValueError):
            pass
    rc, out, _ = run(["nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader,nounits"])
    if rc == 0 and out.strip():
        try:
            return round(float(out.strip()), 1)
        except ValueError:
            pass
    return None

def get_ram_usage() -> Optional[tuple[float, float]]:
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, val = line.split(":", 1)
                info[key.strip()] = int(val.strip().split()[0])
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        used = total - avail
        return used / 1024 / 1024, total / 1024 / 1024
    except:
        return None

def get_fan_rpm(fan_idx: int = 0) -> Optional[int]:
    import glob
    fans = sorted(glob.glob("/sys/class/hwmon/hwmon*/fan*_input"))
    if fan_idx < len(fans):
        try:
            return int(open(fans[fan_idx]).read().strip())
        except:
            pass
    return None

def get_cpu_usage() -> Optional[int]:
    """Read overall CPU usage % from /proc/stat (two-sample delta)."""
    try:
        def _read():
            with open("/proc/stat") as f:
                line = f.readline()
            vals = list(map(int, line.split()[1:]))
            idle = vals[3]
            total = sum(vals)
            return idle, total
        idle1, total1 = _read()
        import time; time.sleep(0.1)
        idle2, total2 = _read()
        delta_idle = idle2 - idle1
        delta_total = total2 - total1
        if delta_total == 0:
            return None
        return max(0, min(100, round((1 - delta_idle / delta_total) * 100)))
    except:
        return None

SPARKLINE_MAXPTS = 60  # 2 s × 60 = 2 min of history

def _get_charge_limit_sysfs() -> Optional[int]:
    """Read charge limit directly from sysfs (works without asusctl)."""
    import glob
    for p in glob.glob("/sys/class/power_supply/BAT*/charge_control_end_threshold"):
        try:
            return int(open(p).read().strip())
        except:
            pass
    return None

def _set_charge_limit_sysfs(limit: int) -> bool:
    """Write charge limit to sysfs via pkexec bash."""
    import glob
    paths = glob.glob("/sys/class/power_supply/BAT*/charge_control_end_threshold")
    if not paths:
        return False
    for p in paths:
        try:
            r = subprocess.run(
                ["pkexec", "bash", "-c", f"echo {limit} > {p}"],
                capture_output=True, text=True, timeout=15
            )
            if r.returncode != 0:
                return False
        except Exception:
            return False
    return True

def get_battery_info() -> Optional[dict]:
    """Return dict with keys: percent, charging, charge_limit."""
    import glob, re
    for ps in glob.glob("/sys/class/power_supply/BAT*"):
        try:
            cap_file = os.path.join(ps, "capacity")
            status_file = os.path.join(ps, "status")
            if not os.path.exists(cap_file):
                continue
            percent = int(open(cap_file).read().strip())
            status = open(status_file).read().strip() if os.path.exists(status_file) else "Unknown"
            charging = status in ("Charging", "Full")

            # Try multiple asusctl variants, then sysfs
            limit = None
            for cmd_args in [
                ["bios", "--chg-limit"],          # asusctl 6.x
                ["charge-control", "--get"],       # older builds
                ["battery", "--get-charge-limit"], # some variants
            ]:
                rc, out, _ = asusctl(*cmd_args)
                if rc == 0 and out.strip():
                    m = re.search(r"(\d{2,3})", out)
                    if m:
                        limit = int(m.group(1))
                        break
            if limit is None:
                limit = _get_charge_limit_sysfs()

            return {"percent": percent, "charging": charging, "charge_limit": limit}
        except:
            pass
    return None

def set_charge_limit(limit: int) -> tuple[int, str, str]:
    """Try asusctl 6.x, then older asusctl, then sysfs."""
    rc, out, err = asusctl("bios", "--chg-limit", str(limit))
    if rc == 0:
        return rc, out, err
    rc2, out2, err2 = asusctl("charge-control", "--limit", str(limit))
    if rc2 == 0:
        return rc2, out2, err2
    if _set_charge_limit_sysfs(limit):
        return 0, "", ""
    return rc, out, err

def parse_fan_curves(output: str) -> dict[str, list[tuple[int, int]]]:
    import re
    result = {}
    for block in re.findall(r"fan:\s*(\w+),\s*pwm:\s*\(([^)]*)\),\s*temp:\s*\(([^)]*)\)", output):
        fan_name, pwm_str, temp_str = block
        pwms = [int(x.strip()) for x in pwm_str.split(",") if x.strip()]
        temps = [int(x.strip()) for x in temp_str.split(",") if x.strip()]
        points = [(t, round(p / 255 * 100)) for t, p in zip(temps, pwms)]
        if points:
            result[fan_name.upper()] = points
    return result


_AUTOSTART_DIR = os.path.expanduser("~/.config/autostart")
_AUTOSTART_FILE = os.path.join(_AUTOSTART_DIR, "rogcontrol.desktop")
_AUTOSTART_DESKTOP = """\
[Desktop Entry]
Type=Application
Name=ROG Control
Comment=ROG laptop control panel
Exec=rogctl-gui --background
Icon=io.github.rogcontrol
Categories=System;
X-GNOME-Autostart-enabled=true
"""

_PREFS_FILE = os.path.expanduser("~/.config/rogcontrol/prefs")

def _read_prefs() -> dict:
    prefs = {"background_on_close": True}
    try:
        with open(_PREFS_FILE) as f:
            for line in f:
                line = line.strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    prefs[k.strip()] = v.strip() == "true"
    except FileNotFoundError:
        pass
    return prefs

def _write_prefs(prefs: dict) -> None:
    os.makedirs(os.path.dirname(_PREFS_FILE), exist_ok=True)
    with open(_PREFS_FILE, "w") as f:
        for k, v in prefs.items():
            f.write(f"{k}={'true' if v else 'false'}\n")

def is_background_on_close() -> bool:
    return _read_prefs().get("background_on_close", True)

def set_background_on_close(enabled: bool) -> None:
    prefs = _read_prefs()
    prefs["background_on_close"] = enabled
    _write_prefs(prefs)


# ── custom fan profiles ───────────────────────────────────────────────────────

import json as _json

_FAN_PROFILES_FILE = os.path.expanduser("~/.config/rogcontrol/fan_profiles.json")

def load_fan_profiles() -> dict:
    """Return {mode: {name: {cpu: [...], gpu: [...]}}}"""
    try:
        with open(_FAN_PROFILES_FILE) as f:
            return _json.load(f)
    except (FileNotFoundError, _json.JSONDecodeError):
        return {}

def save_fan_profiles(data: dict) -> None:
    os.makedirs(os.path.dirname(_FAN_PROFILES_FILE), exist_ok=True)
    with open(_FAN_PROFILES_FILE, "w") as f:
        _json.dump(data, f, indent=2)

def is_autostart_enabled() -> bool:
    return os.path.isfile(_AUTOSTART_FILE)

def set_autostart(enabled: bool) -> None:
    if enabled:
        os.makedirs(_AUTOSTART_DIR, exist_ok=True)
        with open(_AUTOSTART_FILE, "w") as f:
            f.write(_AUTOSTART_DESKTOP)
    else:
        try:
            os.remove(_AUTOSTART_FILE)
        except FileNotFoundError:
            pass


# ── data ──────────────────────────────────────────────────────────────────────

PROFILES = ["Quiet", "Balanced", "Performance"]
PROFILE_ICONS = {"Quiet": "🔇", "Balanced": "⚖️", "Performance": "🚀"}
PROFILE_COLORS = {"Quiet": "#4a9eff", "Balanced": "#44cc88", "Performance": "#ff4444"}
PROFILE_DESCRIPTIONS = {
    "Quiet":       "Silent fans · battery saver · low heat",
    "Balanced":    "Smart fan control · everyday use",
    "Performance": "Maximum fans · full CPU/GPU power",
}

# Per-profile default fan curves: (temp_c, speed_pct)
PROFILE_FAN_DEFAULTS: dict[str, dict[str, list[tuple[int, int]]]] = {
    "Quiet": {
        "CPU": [(30,0),(40,2),(50,5),(60,10),(70,20),(80,35),(90,55),(100,80)],
        "GPU": [(30,0),(40,2),(50,5),(60,10),(70,20),(80,35),(90,55),(100,80)],
    },
    "Balanced": {
        "CPU": [(30,1),(40,2),(50,5),(60,20),(70,40),(80,60),(90,80),(100,100)],
        "GPU": [(30,1),(40,2),(50,5),(60,20),(70,40),(80,60),(90,80),(100,100)],
    },
    "Performance": {
        "CPU": [(30,5),(40,15),(50,30),(60,50),(70,65),(80,80),(90,95),(100,100)],
        "GPU": [(30,5),(40,15),(50,30),(60,50),(70,65),(80,80),(90,95),(100,100)],
    },
}

GPU_MODES = ["Integrated", "Hybrid", "AsusMuxDgpu"]
GPU_LABELS = {"Integrated": "Eco", "Hybrid": "Standard", "AsusMuxDgpu": "Ultimate"}
GPU_ICONS = {"Integrated": "🔋", "Hybrid": "⚡", "AsusMuxDgpu": "🎮"}
GPU_DESCRIPTIONS = {
    "Integrated": "Uses integrated GPU only. Best battery life.",
    "Hybrid":     "dGPU on demand (PRIME offload). Balanced.",
    "AsusMuxDgpu": "dGPU direct via MUX switch. Best performance.",
}

# All aura modes with metadata
AURA_MODES_ALL = [
    ("static",        "Static",        "💡", "Solid constant colour"),
    ("breathe",       "Breathe",       "🌬️", "Slow fade in and out"),
    ("pulse",         "Pulse",         "💓", "Heartbeat pulse effect"),
    ("comet",         "Comet",         "☄️",  "Sweeping comet trail"),
    ("flash",         "Flash",         "⚡", "Strobe flash effect"),
    ("highlight",     "Highlight",     "🌟", "Key highlight on press"),
    ("laser",         "Laser",         "🔴", "Laser scan line"),
    ("ripple",        "Ripple",        "💧", "Ripple from keypress"),
    ("stars",         "Stars",         "✨", "Twinkling star field"),
    ("rain",          "Rain",          "🌧️", "Falling rain drops"),
    ("rainbow-cycle", "Rainbow Cycle", "🌈", "Full rainbow cycle"),
    ("rainbow-wave",  "Rainbow Wave",  "🌊", "Wave across keyboard"),
]
SUPPORTED_AURA_MODES = ["static"]

AURA_RULES = {
    "static":        ["colour"],
    "breathe":       ["colour", "colour2", "speed"],
    "pulse":         ["colour"],
    "comet":         ["colour"],
    "flash":         ["colour"],
    "highlight":     ["colour", "speed"],
    "laser":         ["colour", "speed"],
    "ripple":        ["colour", "speed"],
    "stars":         ["colour2", "speed"],
    "rain":          ["speed"],
    "rainbow-cycle": ["speed"],
    "rainbow-wave":  ["speed", "direction"],
}

SPEED_OPTIONS = ["low", "med", "high"]
DIRECTION_OPTIONS = ["up", "down", "left", "right"]


# ── sparkline widget ──────────────────────────────────────────────────────────

class SparklineWidget(Gtk.DrawingArea):
    """Small real-time history graph for a single metric (0–100 range)."""

    def __init__(self, color: str = "#4a9eff", label: str = "", unit: str = "%",
                 y_max: int = 100, warn_at: int = 80, crit_at: int = 95):
        super().__init__()
        self.color = color
        self.label = label
        self.unit = unit
        self.y_max = y_max
        self.warn_at = warn_at
        self.crit_at = crit_at
        self._history: list[Optional[float]] = []
        self._timestamps: list[float] = []
        self._current: Optional[float] = None

        self.set_size_request(260, 140)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def push(self, value: Optional[float]):
        import time
        self._current = value
        self._history.append(value)
        self._timestamps.append(time.monotonic())
        if len(self._history) > SPARKLINE_MAXPTS:
            self._history = self._history[-SPARKLINE_MAXPTS:]
            self._timestamps = self._timestamps[-SPARKLINE_MAXPTS:]
        self.queue_draw()

    def _span_label(self) -> str:
        if len(self._timestamps) < 2:
            return "--"
        span_s = self._timestamps[-1] - self._timestamps[0]
        if span_s < 60:
            return f"{int(round(span_s))} s"
        return f"{span_s / 60:.1f} min"

    def _draw(self, area, cr, w, h):
        # Background
        cr.set_source_rgba(0.09, 0.09, 0.12, 1.0)
        cr.paint()

        def hex_rgb(hx):
            hx = hx.lstrip("#")
            return tuple(int(hx[i:i+2], 16)/255 for i in (0, 2, 4))

        cur = self._current
        if cur is not None and cur >= self.crit_at:
            r, g, b = hex_rgb("#ff3333")
        elif cur is not None and cur >= self.warn_at:
            r, g, b = hex_rgb("#ffaa22")
        else:
            r, g, b = hex_rgb(self.color)

        # Padding: left for Y labels, top, right, bottom for X label
        pad_l, pad_t, pad_r, pad_b = 30, 8, 6, 20

        cw = w - pad_l - pad_r
        ch = h - pad_t - pad_b

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)

        # Y-axis grid lines + labels (5 divisions)
        y_ticks = 5
        for i in range(y_ticks + 1):
            val = self.y_max * i / y_ticks
            y = pad_t + ch - (val / self.y_max) * ch
            # Grid line
            cr.set_line_width(0.5)
            cr.set_source_rgba(1, 1, 1, 0.07)
            cr.move_to(pad_l, y); cr.line_to(w - pad_r, y); cr.stroke()
            # Y label
            cr.set_font_size(8)
            cr.set_source_rgba(1, 1, 1, 0.35)
            lbl = f"{int(val)}"
            te = cr.text_extents(lbl)
            cr.move_to(pad_l - te.width - 3, y + te.height / 2)
            cr.show_text(lbl)

        # X-axis label (time span actually covered by current history)
        cr.set_font_size(8)
        cr.set_source_rgba(1, 1, 1, 0.25)
        cr.move_to(pad_l, h - 3)
        cr.show_text(self._span_label())
        cr.move_to(w - pad_r - 22, h - 3)
        cr.show_text("now")

        # Clip to plot area
        cr.rectangle(pad_l, pad_t, cw, ch)
        cr.clip()

        pts = [(v / self.y_max) for v in self._history if v is not None]
        if len(pts) >= 2:
            step = cw / (SPARKLINE_MAXPTS - 1)
            x_off = pad_l + (SPARKLINE_MAXPTS - len(pts)) * step

            xs = [x_off + i * step for i in range(len(pts))]
            ys = [pad_t + ch * (1 - v) for v in pts]

            # Fill under curve
            cr.move_to(xs[0], pad_t + ch)
            for x, y in zip(xs, ys):
                cr.line_to(x, y)
            cr.line_to(xs[-1], pad_t + ch)
            cr.close_path()
            cr.set_source_rgba(r, g, b, 0.18)
            cr.fill()

            # Curve line
            cr.move_to(xs[0], ys[0])
            for x, y in zip(xs[1:], ys[1:]):
                cr.line_to(x, y)
            cr.set_source_rgba(r, g, b, 0.9)
            cr.set_line_width(1.8)
            cr.stroke()

        cr.reset_clip()

        # Title top-left
        cr.set_font_size(9)
        cr.set_source_rgba(1, 1, 1, 0.4)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.move_to(pad_l + 3, pad_t + 10)
        cr.show_text(self.label)

        # Current value top-right (bold, coloured)
        if cur is not None:
            text = f"{cur:.0f}{self.unit}"
            cr.set_font_size(12)
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_source_rgba(r, g, b, 1.0)
            te = cr.text_extents(text)
            cr.move_to(w - pad_r - te.width - 2, pad_t + te.height + 2)
            cr.show_text(text)


# ── dual-line sparkline (two series sharing one axis) ──────────────────────────

class DualLineSparkline(Gtk.DrawingArea):
    """Real-time history graph showing two series (e.g. CPU/GPU fan RPM)."""

    def __init__(self, series: list[tuple[str, str]], unit: str = "",
                 y_min: int = 0, title: str = ""):
        """series: list of (label, color_hex) for each line."""
        super().__init__()
        self.series = series
        self.unit = unit
        self.y_min = y_min
        self.title = title
        self._histories: list[list[Optional[float]]] = [[] for _ in series]
        self._currents: list[Optional[float]] = [None] * len(series)
        self._timestamps: list[float] = []

        self.set_size_request(260, 140)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def push(self, *values: Optional[float]):
        import time
        for i, v in enumerate(values):
            self._currents[i] = v
            self._histories[i].append(v)
            if len(self._histories[i]) > SPARKLINE_MAXPTS:
                self._histories[i] = self._histories[i][-SPARKLINE_MAXPTS:]
        self._timestamps.append(time.monotonic())
        if len(self._timestamps) > SPARKLINE_MAXPTS:
            self._timestamps = self._timestamps[-SPARKLINE_MAXPTS:]
        self.queue_draw()

    def _span_label(self) -> str:
        if len(self._timestamps) < 2:
            return "--"
        span_s = self._timestamps[-1] - self._timestamps[0]
        if span_s < 60:
            return f"{int(round(span_s))} s"
        return f"{span_s / 60:.1f} min"

    def _draw(self, area, cr, w, h):
        # Background
        cr.set_source_rgba(0.09, 0.09, 0.12, 1.0)
        cr.paint()

        def hex_rgb(hx):
            hx = hx.lstrip("#")
            return tuple(int(hx[i:i+2], 16) / 255 for i in (0, 2, 4))

        # Dynamic y_max: highest value across both series, rounded up, with floor
        all_vals = [v for hist in self._histories for v in hist if v is not None]
        y_max = max(all_vals) if all_vals else 1000
        y_max = max(500, int(math.ceil(y_max / 500.0) * 500))

        pad_l, pad_t, pad_r, pad_b = 38, 8, 6, 20
        cw = w - pad_l - pad_r
        ch = h - pad_t - pad_b

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)

        # Y-axis grid lines + labels
        y_ticks = 5
        for i in range(y_ticks + 1):
            val = self.y_min + (y_max - self.y_min) * i / y_ticks
            y = pad_t + ch - (val - self.y_min) / (y_max - self.y_min) * ch
            cr.set_line_width(0.5)
            cr.set_source_rgba(1, 1, 1, 0.07)
            cr.move_to(pad_l, y); cr.line_to(w - pad_r, y); cr.stroke()
            cr.set_font_size(8)
            cr.set_source_rgba(1, 1, 1, 0.35)
            lbl = f"{int(val)}"
            te = cr.text_extents(lbl)
            cr.move_to(pad_l - te.width - 3, y + te.height / 2)
            cr.show_text(lbl)

        # X-axis labels
        cr.set_font_size(8)
        cr.set_source_rgba(1, 1, 1, 0.25)
        cr.move_to(pad_l, h - 3)
        cr.show_text(self._span_label())
        cr.move_to(w - pad_r - 22, h - 3)
        cr.show_text("now")

        # Clip to plot area
        cr.rectangle(pad_l, pad_t, cw, ch)
        cr.clip()

        for (label, color), history in zip(self.series, self._histories):
            r, g, b = hex_rgb(color)
            pts = [v for v in history if v is not None]
            if len(pts) < 2:
                continue
            step = cw / (SPARKLINE_MAXPTS - 1)
            x_off = pad_l + (SPARKLINE_MAXPTS - len(pts)) * step
            xs = [x_off + i * step for i in range(len(pts))]
            ys = [pad_t + ch - (v - self.y_min) / (y_max - self.y_min) * ch for v in pts]

            cr.move_to(xs[0], ys[0])
            for x, y in zip(xs[1:], ys[1:]):
                cr.line_to(x, y)
            cr.set_source_rgba(r, g, b, 0.9)
            cr.set_line_width(1.8)
            cr.stroke()

        cr.reset_clip()

        # Title top-left
        cr.set_font_size(9)
        cr.set_source_rgba(1, 1, 1, 0.4)
        cr.move_to(pad_l + 3, pad_t + 10)
        cr.show_text(self.title)

        # Current values + legend, top-right (stacked)
        for i, (label, color) in enumerate(self.series):
            r, g, b = hex_rgb(color)
            cur = self._currents[i]
            text = f"{label}: {cur:.0f}{self.unit}" if cur is not None else f"{label}: --{self.unit}"
            cr.set_font_size(10)
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_source_rgba(r, g, b, 1.0)
            te = cr.text_extents(text)
            cr.move_to(w - pad_r - te.width - 2, pad_t + 10 + i * 13)
            cr.show_text(text)


# ── fan curve widget ──────────────────────────────────────────────────────────

class FanCurveWidget(Gtk.DrawingArea):
    """Interactive fan curve editor with drag-and-drop points."""

    def __init__(self, color: str = "#4a9eff", label: str = "CPU"):
        super().__init__()
        self.color = color
        self.label = label
        self.points = list(PROFILE_FAN_DEFAULTS["Balanced"]["CPU"])
        self._drag_idx: Optional[int] = None
        self._live_temp: Optional[int] = None
        self._live_rpm: Optional[int] = None
        self._on_changed = None  # callback(idx, temp, pct)

        self.set_size_request(340, 220)
        self.set_draw_func(self._draw)
        self.set_hexpand(True)

        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.add_controller(drag)

    def set_change_callback(self, cb):
        self._on_changed = cb

    def set_live(self, temp: Optional[int], rpm: Optional[int]):
        self._live_temp = temp
        self._live_rpm = rpm
        self.queue_draw()

    def get_curve_string(self) -> str:
        return ",".join(f"{t}c:{p}%" for t, p in self.points)

    def set_curve(self, points: list[tuple[int, int]]):
        self.points = list(points)
        self.queue_draw()

    def update_point(self, idx: int, temp: int, pct: int):
        """Update a single point by index (called from spin buttons)."""
        if 0 <= idx < len(self.points):
            self.points[idx] = (temp, pct)
            self.queue_draw()

    def _pad(self):
        return 42, 14, 26, 32  # left, top, right, bottom

    def _to_canvas(self, w, h, temp, pct):
        pl, pt, pr, pb = self._pad()
        cw, ch = w - pl - pr, h - pt - pb
        x = pl + (temp - 10) / 90 * cw
        y = pt + ch - (pct / 100) * ch
        return x, y

    def _from_canvas(self, w, h, cx, cy):
        pl, pt, pr, pb = self._pad()
        cw, ch = w - pl - pr, h - pt - pb
        temp = int((cx - pl) / cw * 90 + 10)
        pct = int((1 - (cy - pt) / ch) * 100)
        return max(10, min(100, temp)), max(0, min(100, pct))

    def _nearest_point(self, w, h, cx, cy) -> Optional[int]:
        best, best_d = None, 20
        for i, (t, p) in enumerate(self.points):
            px, py = self._to_canvas(w, h, t, p)
            d = math.hypot(cx - px, cy - py)
            if d < best_d:
                best, best_d = i, d
        return best

    def _on_drag_begin(self, gesture, x, y):
        w, h = self.get_width(), self.get_height()
        self._drag_idx = self._nearest_point(w, h, x, y)
        self._drag_start_x = x
        self._drag_start_y = y

    def _on_drag_update(self, gesture, dx, dy):
        if self._drag_idx is None:
            return
        w, h = self.get_width(), self.get_height()
        t, p = self._from_canvas(w, h, self._drag_start_x + dx, self._drag_start_y + dy)
        i = self._drag_idx
        lo = self.points[i - 1][0] + 1 if i > 0 else 10
        hi = self.points[i + 1][0] - 1 if i < len(self.points) - 1 else 100
        t = max(lo, min(hi, t))
        lo_p = self.points[i - 1][1] + 1 if i > 0 else 0
        hi_p = self.points[i + 1][1] - 1 if i < len(self.points) - 1 else 100
        p = max(lo_p, min(hi_p, p))
        self.points[i] = (t, p)
        self.queue_draw()
        if self._on_changed:
            self._on_changed(i, t, p)

    def _on_drag_end(self, gesture, dx, dy):
        self._drag_idx = None

    def _draw(self, area, cr, w, h):
        pl, pt, pr, pb = self._pad()

        # Background
        cr.set_source_rgb(0.09, 0.09, 0.12)
        cr.paint()

        def hex_to_rgb(h):
            h = h.lstrip("#")
            return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))

        r, g, b = hex_to_rgb(self.color)

        # Subtle zone bands (cold/warm/hot)
        for zone_temp, zone_color in [(70, (0.2, 0.6, 1.0)), (85, (1.0, 0.6, 0.1)), (100, (1.0, 0.2, 0.2))]:
            x0, _ = self._to_canvas(w, h, zone_temp - 15, 0)
            x1, _ = self._to_canvas(w, h, zone_temp, 0)
            cr.rectangle(x0, pt, x1 - x0, h - pt - pb)
            cr.set_source_rgba(*zone_color, 0.04)
            cr.fill()

        # Grid lines
        cr.set_line_width(0.5)
        cr.set_source_rgba(1, 1, 1, 0.07)
        for i in range(11):
            x, _ = self._to_canvas(w, h, 10 + i * 9, 0)
            cr.move_to(x, pt); cr.line_to(x, h - pb); cr.stroke()
        for i in range(6):
            _, y = self._to_canvas(w, h, 10, i * 20)
            cr.move_to(pl, y); cr.line_to(w - pr, y); cr.stroke()

        # Axis labels
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(9)
        cr.set_source_rgba(1, 1, 1, 0.35)
        for temp in [30, 50, 70, 90]:
            x, _ = self._to_canvas(w, h, temp, 0)
            cr.move_to(x - 6, h - pb + 13)
            cr.show_text(f"{temp}°")
        for pct in [0, 25, 50, 75, 100]:
            _, y = self._to_canvas(w, h, 10, pct)
            cr.move_to(2, y + 4)
            cr.show_text(f"{pct}%")

        # Axis titles
        cr.set_font_size(8)
        cr.set_source_rgba(1, 1, 1, 0.25)
        cr.move_to(w // 2 - 12, h - 2)
        cr.show_text("Temperature (°C)")

        # Fan label
        cr.set_source_rgba(r, g, b, 0.9)
        cr.set_font_size(11)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.move_to(pl + 4, pt + 14)
        cr.show_text(f"{self.label} Fan")
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)

        # Fill under curve
        pts = [self._to_canvas(w, h, t, p) for t, p in self.points]
        cr.move_to(pts[0][0], h - pb)
        for px, py in pts:
            cr.line_to(px, py)
        cr.line_to(pts[-1][0], h - pb)
        cr.close_path()
        cr.set_source_rgba(r, g, b, 0.12)
        cr.fill()

        # Curve line
        cr.set_line_width(2.5)
        cr.set_source_rgba(r, g, b, 0.9)
        cr.move_to(*pts[0])
        for px, py in pts[1:]:
            cr.line_to(px, py)
        cr.stroke()

        # Live temp vertical line
        if self._live_temp is not None:
            lx, _ = self._to_canvas(w, h, self._live_temp, 0)
            cr.set_line_width(1.5)
            cr.set_dash([5, 4])
            cr.set_source_rgba(1, 0.85, 0.2, 0.85)
            cr.move_to(lx, pt); cr.line_to(lx, h - pb); cr.stroke()
            cr.set_dash([])

        # Draggable control points
        for i, (px, py) in enumerate(pts):
            is_drag = (i == self._drag_idx)
            outer_r = 7 if is_drag else 5.5
            cr.set_source_rgba(r, g, b, 1.0)
            cr.arc(px, py, outer_r, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgb(0.09, 0.09, 0.12)
            cr.arc(px, py, outer_r - 2.5, 0, 2 * math.pi)
            cr.fill()
            if is_drag:
                # Show value tooltip
                t_val, p_val = self.points[i]
                cr.set_source_rgba(1, 1, 1, 0.9)
                cr.set_font_size(10)
                cr.move_to(px + 8, py - 6)
                cr.show_text(f"{t_val}°/{p_val}%")

        # Live stats overlay (top-right)
        if self._live_temp is not None or self._live_rpm is not None:
            parts = []
            if self._live_temp is not None:
                parts.append(f"{self._live_temp}°C")
            if self._live_rpm is not None:
                parts.append(f"{self._live_rpm} RPM")
            text = "  ".join(parts)
            cr.set_source_rgba(1, 0.85, 0.2, 0.95)
            cr.set_font_size(10)
            te = cr.text_extents(text)
            cr.move_to(w - pr - te.width - 4, pt + 14)
            cr.show_text(text)


# ── fan point editor row ──────────────────────────────────────────────────────

class FanPointEditorRow(Gtk.Box):
    """A row of spin buttons letting users edit all 8 curve points numerically."""

    def __init__(self, label: str, curve_widget: FanCurveWidget):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._curve = curve_widget
        self._temp_spins: list[Gtk.SpinButton] = []
        self._pct_spins:  list[Gtk.SpinButton] = []
        self._updating = False

        # Header
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        lbl = Gtk.Label(label=f"{label} curve points")
        lbl.add_css_class("caption")
        lbl.add_css_class("dim-label")
        lbl.set_xalign(0)
        hdr.append(lbl)
        self.append(hdr)

        # Grid: temp row + pct row
        grid = Gtk.Grid(column_spacing=4, row_spacing=2)
        grid.set_margin_top(2)

        pt_lbl = Gtk.Label(label="°C")
        pt_lbl.add_css_class("caption")
        pt_lbl.add_css_class("dim-label")
        pt_lbl.set_xalign(0)
        pt_lbl.set_size_request(28, -1)
        grid.attach(pt_lbl, 0, 0, 1, 1)

        pp_lbl = Gtk.Label(label="%")
        pp_lbl.add_css_class("caption")
        pp_lbl.add_css_class("dim-label")
        pp_lbl.set_xalign(0)
        pp_lbl.set_size_request(28, -1)
        grid.attach(pp_lbl, 0, 1, 1, 1)

        for col, (t, p) in enumerate(curve_widget.points):
            t_adj = Gtk.Adjustment(value=t, lower=10, upper=100, step_increment=1, page_increment=5, page_size=0)
            t_spin = Gtk.SpinButton(adjustment=t_adj, climb_rate=1, digits=0)
            t_spin.set_size_request(52, -1)
            t_spin.connect("value-changed", self._on_temp_changed, col)
            grid.attach(t_spin, col + 1, 0, 1, 1)
            self._temp_spins.append(t_spin)

            p_adj = Gtk.Adjustment(value=p, lower=0, upper=100, step_increment=1, page_increment=5, page_size=0)
            p_spin = Gtk.SpinButton(adjustment=p_adj, climb_rate=1, digits=0)
            p_spin.set_size_request(52, -1)
            p_spin.connect("value-changed", self._on_pct_changed, col)
            grid.attach(p_spin, col + 1, 1, 1, 1)
            self._pct_spins.append(p_spin)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        scroll.set_child(grid)
        scroll.set_min_content_height(80)
        self.append(scroll)

    def sync_from_curve(self):
        """Refresh spin buttons from the current curve points."""
        self._updating = True
        for i, (t, p) in enumerate(self._curve.points):
            if i < len(self._temp_spins):
                self._temp_spins[i].set_value(t)
                self._pct_spins[i].set_value(p)
        self._updating = False

    def _on_temp_changed(self, spin, col):
        if self._updating:
            return
        t = int(spin.get_value())
        p = int(self._pct_spins[col].get_value())
        # Clamp neighbours
        points = list(self._curve.points)
        lo = points[col - 1][0] + 1 if col > 0 else 10
        hi = points[col + 1][0] - 1 if col < len(points) - 1 else 100
        t = max(lo, min(hi, t))
        self._updating = True
        spin.set_value(t)
        self._updating = False
        self._curve.update_point(col, t, p)

    def _on_pct_changed(self, spin, col):
        if self._updating:
            return
        t = int(self._temp_spins[col].get_value())
        p = int(spin.get_value())
        points = list(self._curve.points)
        lo_p = points[col - 1][1] + 1 if col > 0 else 0
        hi_p = points[col + 1][1] - 1 if col < len(points) - 1 else 100
        p = max(lo_p, min(hi_p, p))
        self._updating = True
        spin.set_value(p)
        self._updating = False
        self._curve.update_point(col, t, p)


# ── main window ───────────────────────────────────────────────────────────────

class RogControlWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="ROG Control")
        self.set_default_size(760, 960)
        self._profile = "Balanced"
        self._gpu_mode = "Hybrid"
        self._aura_mode = "static"
        self._aura_speed = "med"
        self._aura_direction = "right"
        self._aura_available_modes = list(SUPPORTED_AURA_MODES)
        # Battery
        self._charge_limit = 80
        self._charge_limit_user_set = False
        self._updating_charge_spin = False
        self._custom_profile_names: list[str] = []
        # Sparkline history pushed on every sensor tick
        self._hist_cpu_t:   list[Optional[float]] = []
        self._hist_gpu_t:   list[Optional[float]] = []
        self._hist_cpu_pct: list[Optional[float]] = []
        self._hist_gpu_pct: list[Optional[float]] = []
        self._build_ui()
        GLib.idle_add(self._initial_load)
        GLib.timeout_add_seconds(2, self._update_sensors)

    # ── UI building ───────────────────────────────────────────────────────────

    def _build_ui(self):
        css = Gtk.CssProvider()
        css.load_from_data(b"""
        .profile-bar {
            background-color: alpha(@window_bg_color, 0.6);
            border-bottom: 1px solid alpha(@borders, 0.4);
            padding: 8px 20px;
        }
        .profile-btn {
            border-radius: 8px;
            padding: 6px 16px;
            font-weight: 600;
            font-size: 0.9em;
            min-width: 100px;
        }
        .aura-mode-btn {
            border-radius: 10px;
            padding: 8px 10px;
            font-size: 0.85em;
        }
        .aura-mode-btn-active {
            background-color: alpha(@accent_color, 0.25);
            border: 1px solid @accent_color;
            color: @accent_color;
            font-weight: 700;
        }
        .aura-mode-btn-unsupported {
            opacity: 0.4;
        }
        .stat-chip {
            background-color: alpha(@view_bg_color, 0.7);
            border-radius: 6px;
            padding: 2px 8px;
            font-size: 0.78em;
        }
        .section-title {
            font-size: 1.05em;
            font-weight: 700;
        }
        .profile-card {
            border-radius: 12px;
            padding: 2px;
        }
        .sparkline-frame {
            border-radius: 8px;
            background-color: alpha(@view_bg_color, 0.5);
        }
        .battery-bar trough {
            min-height: 8px;
            border-radius: 4px;
        }
        .battery-bar progress {
            border-radius: 4px;
        }
        .batt-warn progress { background-color: #ffaa22; }
        .batt-crit progress { background-color: #ff3333; }
        .batt-ok   progress { background-color: #44cc88; }
        """)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self._toast_overlay = Adw.ToastOverlay()
        self._toast_overlay.set_child(self._make_root())
        self.set_content(self._toast_overlay)

    def _make_root(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        # Header bar
        header = Adw.HeaderBar()
        header.add_css_class("flat")

        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        title_box.set_valign(Gtk.Align.CENTER)

        logo = Gtk.Label(label="ROG Control")
        logo.add_css_class("heading")
        title_box.append(logo)

        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        sep.set_margin_top(6); sep.set_margin_bottom(6)
        title_box.append(sep)

        self._mode_chip = Gtk.Label(label=f"{PROFILE_ICONS[self._profile]}  {self._profile}")
        self._mode_chip.add_css_class("stat-chip")
        self._mode_chip.add_css_class("heading")
        title_box.append(self._mode_chip)

        sep2 = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        sep2.set_margin_top(6); sep2.set_margin_bottom(6)
        title_box.append(sep2)

        stat_box = Gtk.Box(spacing=6)
        self._cpu_stat = Gtk.Label(label="CPU --°C")
        self._cpu_stat.add_css_class("stat-chip")
        self._gpu_stat = Gtk.Label(label="GPU --°C  --%")
        self._gpu_stat.add_css_class("stat-chip")
        self._ram_stat = Gtk.Label(label="RAM --/-- GB")
        self._ram_stat.add_css_class("stat-chip")
        self._ram_stat.set_visible(False)
        stat_box.append(self._cpu_stat)
        stat_box.append(self._gpu_stat)
        stat_box.append(self._ram_stat)
        title_box.append(stat_box)

        header.set_title_widget(title_box)

        self._status_dot = Gtk.Label(label="●")
        self._status_dot.add_css_class("dim-label")
        header.pack_end(self._status_dot)

        box.append(header)

        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                          margin_top=16, margin_bottom=24,
                          margin_start=20, margin_end=20)
        scroll.set_child(content)
        box.append(scroll)

        content.append(self._make_monitor_card())
        content.append(self._make_gpu_card())
        content.append(self._make_battery_card())
        content.append(self._make_fan_card())
        content.append(self._make_aura_card())
        content.append(self._make_brightness_card())
        content.append(self._make_status_card())

        return box

    def _make_profile_bar(self):
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.add_css_class("profile-bar")

        label = Gtk.Label(label="Performance Mode")
        label.add_css_class("dim-label")
        label.add_css_class("caption")
        bar.append(label)

        spacer = Gtk.Box(hexpand=True)
        bar.append(spacer)

        btn_group = Gtk.Box(spacing=4)
        self._profile_btns = {}
        for p in PROFILES:
            btn = Gtk.Button(label=f"{PROFILE_ICONS[p]}  {p}")
            btn.add_css_class("flat")
            btn.add_css_class("profile-btn")
            btn.set_tooltip_text(PROFILE_DESCRIPTIONS[p])
            btn.connect("clicked", self._on_profile_clicked, p)
            self._profile_btns[p] = btn
            btn_group.append(btn)
        bar.append(btn_group)

        spacer2 = Gtk.Box(hexpand=True)
        bar.append(spacer2)

        return bar

    def _make_monitor_card(self):
        group = Adw.PreferencesGroup(title="Live Monitor")
        group.set_description("Real-time metrics — rolling history window.")

        grid = Gtk.Grid(column_spacing=8, row_spacing=10,
                        margin_top=8, margin_bottom=8,
                        margin_start=4, margin_end=4)
        grid.set_column_homogeneous(True)

        self._spark_cpu_t   = SparklineWidget("#4a9eff", "CPU Temp",  "°C", y_max=110, warn_at=80, crit_at=95)
        self._spark_gpu_t   = SparklineWidget("#ff4444", "GPU Temp",  "°C", y_max=110, warn_at=80, crit_at=95)
        self._spark_cpu_pct = SparklineWidget("#44cc88", "CPU Load",  "%",  y_max=100, warn_at=80, crit_at=95)
        self._spark_gpu_pct = SparklineWidget("#ff9900", "GPU Load",  "%",  y_max=100, warn_at=80, crit_at=95)
        self._spark_fan_rpm = DualLineSparkline(
            [("CPU", "#4a9eff"), ("GPU", "#ff4444")], unit=" RPM", y_min=0, title="Fan Speed")
        self._spark_gpu_w   = SparklineWidget("#ff66cc", "GPU Power", "W",  y_max=200, warn_at=140, crit_at=180)

        spark_info = [
            (self._spark_cpu_t,   "#4a9eff", "CPU Temp"),
            (self._spark_gpu_t,   "#ff4444", "GPU Temp"),
            (self._spark_cpu_pct, "#44cc88", "CPU Load"),
            (self._spark_gpu_pct, "#ff9900", "GPU Load"),
            (self._spark_fan_rpm, "#4a9eff", "Fan Speed"),
            (self._spark_gpu_w,   "#ff66cc", "GPU Power"),
        ]

        self._mon_cpu_t_lbl   = Gtk.Label()
        self._mon_gpu_t_lbl   = Gtk.Label()
        self._mon_cpu_pct_lbl = Gtk.Label()
        self._mon_gpu_pct_lbl = Gtk.Label()
        self._mon_fan_lbl     = Gtk.Label()
        self._mon_gpu_w_lbl   = Gtk.Label()
        stat_labels = [self._mon_cpu_t_lbl, self._mon_gpu_t_lbl,
                       self._mon_cpu_pct_lbl, self._mon_gpu_pct_lbl,
                       self._mon_fan_lbl, self._mon_gpu_w_lbl]

        for idx, ((spark, color, title), stat_lbl) in enumerate(zip(spark_info, stat_labels)):
            col, row = idx % 3, (idx // 3) * 2
            frame = Gtk.Frame()
            frame.add_css_class("card")
            frame.add_css_class("sparkline-frame")
            frame.set_child(spark)
            grid.attach(frame, col, row, 1, 1)

            if spark is self._spark_fan_rpm:
                stat_lbl.set_markup(
                    '<span foreground="#4a9eff" font_weight="bold">CPU --</span>'
                    '  <span foreground="#ff4444" font_weight="bold">GPU --</span>')
            else:
                stat_lbl.set_markup(f'<span foreground="{color}" font_weight="bold" font_size="large">--</span>')
            stat_lbl.set_halign(Gtk.Align.CENTER)
            stat_lbl.set_margin_top(2)
            stat_lbl.set_margin_bottom(8)
            grid.attach(stat_lbl, col, row + 1, 1, 1)

        wrap = Adw.ActionRow()
        wrap.set_child(grid)
        group.add(wrap)
        return group

    def _make_battery_card(self):
        group = Adw.PreferencesGroup(title="Battery")
        group.set_description("Limit charge to extend long-term battery lifespan.")

        # Status row
        self._batt_status_row = Adw.ActionRow(title="Status", subtitle="Reading…")
        self._batt_status_row.set_icon_name("battery-symbolic")

        self._batt_bar = Gtk.LevelBar()
        self._batt_bar.set_min_value(0)
        self._batt_bar.set_max_value(100)
        self._batt_bar.set_value(50)
        self._batt_bar.set_mode(Gtk.LevelBarMode.CONTINUOUS)
        self._batt_bar.add_css_class("battery-bar")
        self._batt_bar.set_size_request(120, -1)
        self._batt_bar.set_valign(Gtk.Align.CENTER)
        self._batt_status_row.add_suffix(self._batt_bar)
        group.add(self._batt_status_row)

        # Charge limit row
        limit_row = Adw.ActionRow(title="Charge Limit",
                                  subtitle="Stop charging when this % is reached (60–100)")
        limit_row.set_icon_name("battery-good-charging-symbolic")

        self._charge_adj = Gtk.Adjustment(value=80, lower=60, upper=100,
                                          step_increment=5, page_increment=10, page_size=0)
        self._charge_spin = Gtk.SpinButton(adjustment=self._charge_adj, digits=0,
                                           valign=Gtk.Align.CENTER)
        self._charge_spin.set_size_request(70, -1)
        self._charge_spin.connect("value-changed", self._on_charge_spin_changed)

        apply_btn = Gtk.Button(label="Apply", valign=Gtk.Align.CENTER)
        apply_btn.add_css_class("suggested-action")
        apply_btn.add_css_class("pill")
        apply_btn.connect("clicked", self._on_charge_limit_apply)

        limit_row.add_suffix(self._charge_spin)
        limit_row.add_suffix(apply_btn)
        group.add(limit_row)

        return group

    def _make_gpu_card(self):
        group = Adw.PreferencesGroup(title="GPU Mode")
        group.set_description("Switch between GPU power profiles. A reboot is required after changing modes.")

        self._gpu_row = Adw.ActionRow(title="Current Mode", subtitle="Loading…")
        self._gpu_row.set_icon_name("video-display-symbolic")

        btn_box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        self._gpu_btns = {}
        for m in GPU_MODES:
            btn = Gtk.Button(label=f"{GPU_ICONS[m]} {GPU_LABELS[m]}")
            btn.add_css_class("pill")
            btn.set_tooltip_text(GPU_DESCRIPTIONS[m])
            btn.connect("clicked", self._on_gpu_clicked, m)
            self._gpu_btns[m] = btn
            btn_box.append(btn)

        self._gpu_row.add_suffix(btn_box)
        group.add(self._gpu_row)

        self._gpu_note = Adw.ActionRow(title="⚠️  Reboot required for GPU mode change to take effect")
        self._gpu_note.set_visible(False)
        group.add(self._gpu_note)
        return group

    def _make_fan_card(self):
        self._fan_cpu = FanCurveWidget(color="#4a9eff", label="CPU")
        self._fan_gpu = FanCurveWidget(color="#ff4444", label="GPU")



        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)

        # ── Row 1: Performance Mode buttons + fan preset buttons ──────────────
        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_lbl = Gtk.Label(label="Performance Mode", xalign=0)
        title_lbl.add_css_class("section-title")
        title_row.append(title_lbl)

        self._profile_btns = {}
        for p in PROFILES:
            btn = Gtk.Button(label=f"{PROFILE_ICONS[p]}  {p}")
            btn.add_css_class("flat")
            btn.add_css_class("profile-btn")
            btn.set_tooltip_text(PROFILE_DESCRIPTIONS[p])
            btn.connect("clicked", self._on_profile_clicked, p)
            self._profile_btns[p] = btn
            title_row.append(btn)

        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        sep.set_margin_top(4); sep.set_margin_bottom(4)
        title_row.append(sep)

        preset_lbl = Gtk.Label(label="Fan preset:")
        preset_lbl.add_css_class("caption")
        preset_lbl.add_css_class("dim-label")
        title_row.append(preset_lbl)

        preset_model = Gtk.StringList()
        for p in PROFILES:
            preset_model.append(f"{PROFILE_ICONS[p]}  {p}")
        self._preset_dropdown = Gtk.DropDown(model=preset_model, selected=1,
                                             valign=Gtk.Align.CENTER)
        self._preset_dropdown.set_size_request(140, -1)
        title_row.append(self._preset_dropdown)

        load_preset_btn = Gtk.Button(label="Load", valign=Gtk.Align.CENTER)
        load_preset_btn.add_css_class("pill")
        load_preset_btn.connect("clicked", self._on_preset_dropdown_load)
        title_row.append(load_preset_btn)

        outer.append(title_row)

        desc_lbl = Gtk.Label(
            label="Drag points on the graph  ·  or edit values below each curve  ·  Yellow line = current temp",
            xalign=0
        )
        desc_lbl.add_css_class("caption")
        desc_lbl.add_css_class("dim-label")
        desc_lbl.set_wrap(True)
        outer.append(desc_lbl)

        # CPU block
        cpu_group = Adw.PreferencesGroup()
        cpu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                          margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        cpu_frame = Gtk.Frame()
        cpu_frame.add_css_class("card")
        cpu_frame.set_child(self._fan_cpu)
        cpu_box.append(cpu_frame)

        cpu_wrap = Adw.ActionRow()
        cpu_wrap.set_child(cpu_box)
        cpu_group.add(cpu_wrap)
        outer.append(cpu_group)

        # GPU block
        gpu_group = Adw.PreferencesGroup()
        gpu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                          margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        gpu_frame = Gtk.Frame()
        gpu_frame.add_css_class("card")
        gpu_frame.set_child(self._fan_gpu)
        gpu_box.append(gpu_frame)

        gpu_wrap = Adw.ActionRow()
        gpu_wrap.set_child(gpu_box)
        gpu_group.add(gpu_wrap)
        outer.append(gpu_group)

        # Custom profile save/load/delete row
        custom_group = Adw.PreferencesGroup()
        custom_row = Adw.ActionRow(title="Custom fan profiles",
                                   subtitle="Save or load named curve sets for this performance mode")
        custom_row.set_icon_name("document-save-symbolic")

        self._custom_profile_name_entry = Gtk.Entry(placeholder_text="Profile name", valign=Gtk.Align.CENTER)
        self._custom_profile_name_entry.set_size_request(120, -1)

        save_btn = Gtk.Button(label="Save", valign=Gtk.Align.CENTER)
        save_btn.add_css_class("pill")
        save_btn.connect("clicked", self._on_custom_profile_save)

        self._custom_profile_combo = Gtk.DropDown(model=Gtk.StringList(), valign=Gtk.Align.CENTER)
        self._custom_profile_combo.set_size_request(140, -1)

        load_btn = Gtk.Button(label="Load", valign=Gtk.Align.CENTER)
        load_btn.add_css_class("pill")
        load_btn.connect("clicked", self._on_custom_profile_load)

        delete_btn = Gtk.Button(label="Delete", valign=Gtk.Align.CENTER)
        delete_btn.add_css_class("pill")
        delete_btn.add_css_class("destructive-action")
        delete_btn.connect("clicked", self._on_custom_profile_delete)

        custom_row.add_suffix(self._custom_profile_name_entry)
        custom_row.add_suffix(save_btn)
        custom_row.add_suffix(self._custom_profile_combo)
        custom_row.add_suffix(load_btn)
        custom_row.add_suffix(delete_btn)
        custom_group.add(custom_row)
        outer.append(custom_group)

        # Apply / Reset row
        action_group = Adw.PreferencesGroup()
        action_row = Adw.ActionRow(title="Apply curves to active profile")
        action_row.set_icon_name("media-playback-start-symbolic")

        apply_btn = Gtk.Button(label="Apply", valign=Gtk.Align.CENTER)
        apply_btn.add_css_class("suggested-action")
        apply_btn.add_css_class("pill")
        apply_btn.connect("clicked", self._on_fan_apply)

        reset_btn = Gtk.Button(label="Reset to Default", valign=Gtk.Align.CENTER)
        reset_btn.add_css_class("pill")
        reset_btn.connect("clicked", self._on_fan_reset)

        action_row.add_suffix(reset_btn)
        action_row.add_suffix(apply_btn)
        action_group.add(action_row)
        outer.append(action_group)

        return outer

    def _make_aura_card(self):
        group = Adw.PreferencesGroup(title="Keyboard Aura")
        group.set_description(
            "Choose a lighting effect. Greyed-out effects are not supported by this keyboard's hardware."
        )

        # Mode dropdown
        self._aura_mode_row = Adw.ComboRow(title="Lighting Effect")
        self._aura_mode_row.set_icon_name("preferences-desktop-display-symbolic")
        am = Gtk.StringList()
        self._aura_mode_ids: list[str] = []
        for mode_id, mode_label, mode_icon, mode_desc in AURA_MODES_ALL:
            supported = mode_id in self._aura_available_modes
            suffix = "" if supported else "  (unsupported)"
            am.append(f"{mode_icon}  {mode_label}{suffix}")
            self._aura_mode_ids.append(mode_id)
        self._aura_mode_row.set_model(am)
        try:
            self._aura_mode_row.set_selected(self._aura_mode_ids.index(self._aura_mode))
        except ValueError:
            self._aura_mode_row.set_selected(0)
        self._aura_mode_row.connect("notify::selected", self._on_aura_mode_changed)
        self._aura_mode_row.set_subtitle(
            next((d for mid, _, _, d in AURA_MODES_ALL if mid == self._aura_mode), "")
        )
        group.add(self._aura_mode_row)

        # Speed row
        self._aura_speed_row = Adw.ComboRow(title="Speed")
        self._aura_speed_row.set_icon_name("media-seek-forward-symbolic")
        sm = Gtk.StringList()
        for s in SPEED_OPTIONS:
            sm.append(s.capitalize())
        self._aura_speed_row.set_model(sm)
        self._aura_speed_row.set_selected(1)
        self._aura_speed_row.connect("notify::selected", self._on_speed_changed)
        group.add(self._aura_speed_row)

        # Direction row
        self._aura_dir_row = Adw.ComboRow(title="Direction")
        self._aura_dir_row.set_icon_name("go-next-symbolic")
        dm = Gtk.StringList()
        for d in DIRECTION_OPTIONS:
            dm.append(d.capitalize())
        self._aura_dir_row.set_model(dm)
        self._aura_dir_row.set_selected(3)
        self._aura_dir_row.connect("notify::selected", self._on_dir_changed)
        group.add(self._aura_dir_row)

        # Apply row
        apply_row = Adw.ActionRow(title="Apply Aura Effect")
        apply_row.set_icon_name("preferences-desktop-screensaver-symbolic")
        btn = Gtk.Button(label="Apply", valign=Gtk.Align.CENTER)
        btn.add_css_class("suggested-action")
        btn.add_css_class("pill")
        btn.connect("clicked", self._on_aura_apply)
        apply_row.add_suffix(btn)
        group.add(apply_row)

        self._update_aura_visibility()
        return group

    def _make_brightness_card(self):
        group = Adw.PreferencesGroup(title="Keyboard Backlight")
        group.set_description("Adjusts keyboard LED backlight level.")

        row = Adw.ActionRow(title="Brightness")
        row.set_icon_name("display-brightness-symbolic")

        adj = Gtk.Adjustment(value=2, lower=0, upper=2, step_increment=1, page_increment=1, page_size=0)
        self._brightness_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
        self._brightness_scale.set_hexpand(True)
        self._brightness_scale.set_draw_value(False)
        self._brightness_scale.set_valign(Gtk.Align.CENTER)
        self._brightness_scale.set_size_request(200, -1)
        for i, lbl in enumerate(["Off", "Low", "High"]):
            self._brightness_scale.add_mark(i, Gtk.PositionType.BOTTOM, lbl)
        self._brightness_scale.connect("value-changed", self._on_brightness_changed)
        row.add_suffix(self._brightness_scale)
        group.add(row)
        return group

    def _make_status_card(self):
        group = Adw.PreferencesGroup(title="System")

        self._asusctl_row = Adw.ActionRow(title="asusctl", subtitle="Checking…")
        self._asusctl_row.set_icon_name("dialog-information-symbolic")
        group.add(self._asusctl_row)

        self._supergfx_row = Adw.ActionRow(title="supergfxctl", subtitle="Checking…")
        self._supergfx_row.set_icon_name("dialog-information-symbolic")
        group.add(self._supergfx_row)

        self._autostart_row = Adw.SwitchRow(
            title="Launch on startup",
            subtitle="Adds an XDG autostart entry (~/.config/autostart/)"
        )
        self._autostart_row.set_icon_name("system-run-symbolic")
        self._autostart_row.set_active(is_autostart_enabled())
        self._autostart_row.connect("notify::active", self._on_autostart_toggled)
        group.add(self._autostart_row)

        self._background_row = Adw.SwitchRow(
            title="Run in background on close",
            subtitle="Keep ROG Control running when the window is closed"
        )
        self._background_row.set_icon_name("window-close-symbolic")
        self._background_row.set_active(is_background_on_close())
        self._background_row.connect("notify::active", self._on_background_toggled)
        group.add(self._background_row)

        refresh_row = Adw.ActionRow(title="Refresh status")
        refresh_row.set_icon_name("view-refresh-symbolic")
        btn = Gtk.Button(label="Refresh", valign=Gtk.Align.CENTER)
        btn.add_css_class("pill")
        btn.connect("clicked", lambda _: self._initial_load())
        refresh_row.add_suffix(btn)
        group.add(refresh_row)
        return group

    # ── loading ───────────────────────────────────────────────────────────────

    def _initial_load(self):
        threading.Thread(target=self._load_state, daemon=True).start()
        return False

    def _load_state(self):
        rc, out, _ = asusctl("info")
        asusctl_ok = rc == 0
        ver_line = next((l for l in out.splitlines() if "version" in l.lower()), out[:40] if out else "")
        asusctl_ver = ver_line.strip() if asusctl_ok else "not found"

        rc2, out2, _ = supergfxctl("--version")
        supergfx_ok = rc2 == 0
        supergfx_ver = out2 if supergfx_ok else "not found"

        profile = "Balanced"
        if asusctl_ok:
            rc, out, _ = asusctl("profile", "get")
            if rc == 0:
                for p in PROFILES:
                    if p.lower() in out.lower():
                        profile = p
                        break

        gpu_mode = "Hybrid"
        if supergfx_ok:
            rc, out, _ = supergfxctl("--get")
            if rc == 0:
                for m in GPU_MODES:
                    if m.lower() in out.lower():
                        gpu_mode = m
                        break

        fan_curves = {}
        if asusctl_ok:
            rc, out, _ = asusctl("fan-curve", "--mod-profile", profile)
            if rc == 0:
                fan_curves = parse_fan_curves(out)

        brightness_val = 2
        if asusctl_ok:
            rc, bout, _ = asusctl("leds", "get")
            if rc == 0:
                btext = bout.lower()
                if "off" in btext:
                    brightness_val = 0
                elif "low" in btext:
                    brightness_val = 1
                else:
                    brightness_val = 2

        batt = get_battery_info()

        GLib.idle_add(self._apply_state,
                      profile, gpu_mode,
                      asusctl_ok, asusctl_ver,
                      supergfx_ok, supergfx_ver,
                      fan_curves, brightness_val, batt)

    def _apply_state(self, profile, gpu_mode, asusctl_ok, asusctl_ver,
                     supergfx_ok, supergfx_ver, fan_curves=None, brightness_val=None, batt=None):
        self._profile = profile
        self._gpu_mode = gpu_mode

        if fan_curves:
            if "CPU" in fan_curves:
                self._fan_cpu.set_curve(fan_curves["CPU"])
            if "GPU" in fan_curves:
                self._fan_gpu.set_curve(fan_curves["GPU"])
        else:
            # Apply profile defaults
            defs = PROFILE_FAN_DEFAULTS.get(profile, PROFILE_FAN_DEFAULTS["Balanced"])
            self._fan_cpu.set_curve(defs["CPU"])
            self._fan_gpu.set_curve(defs["GPU"])

        if brightness_val is not None:
            self._brightness_scale.handler_block_by_func(self._on_brightness_changed)
            self._brightness_scale.set_value(brightness_val)
            self._brightness_scale.handler_unblock_by_func(self._on_brightness_changed)

        self._gpu_row.set_subtitle(GPU_LABELS.get(gpu_mode, gpu_mode))
        self._asusctl_row.set_subtitle(asusctl_ver)
        self._asusctl_row.set_icon_name("emblem-ok-symbolic" if asusctl_ok else "dialog-error-symbolic")
        self._supergfx_row.set_subtitle(supergfx_ver)
        self._supergfx_row.set_icon_name("emblem-ok-symbolic" if supergfx_ok else "dialog-error-symbolic")

        ok = asusctl_ok and supergfx_ok
        self._status_dot.remove_css_class("dim-label")
        self._status_dot.remove_css_class("success")
        self._status_dot.remove_css_class("warning")
        self._status_dot.add_css_class("success" if ok else "warning")

        for p, btn in self._profile_btns.items():
            btn.remove_css_class("suggested-action")
            if p == profile:
                btn.add_css_class("suggested-action")

        self._update_mode_chip()

        for m, btn in self._gpu_btns.items():
            btn.remove_css_class("suggested-action")
            if m == gpu_mode:
                btn.add_css_class("suggested-action")

        if batt is not None:
            self._apply_battery_ui(batt)

        self._refresh_custom_profile_combo()
        return False

    # ── sensors ───────────────────────────────────────────────────────────────

    def _update_sensors(self):
        threading.Thread(target=self._read_sensors, daemon=True).start()
        return True

    def _read_sensors(self):
        cpu_t = get_cpu_temp()
        gpu_t = get_gpu_temp()
        cpu_load = get_cpu_usage()
        gpu_load = get_gpu_usage()
        gpu_w = get_gpu_power()
        ram = get_ram_usage()
        cpu_rpm = get_fan_rpm(0)
        gpu_rpm = get_fan_rpm(1)
        batt = get_battery_info()
        GLib.idle_add(self._apply_sensors, cpu_t, gpu_t, cpu_rpm, gpu_rpm,
                      cpu_load, gpu_load, ram, batt, gpu_w)

    def _apply_sensors(self, cpu_t, gpu_t, cpu_rpm, gpu_rpm,
                       cpu_load=None, gpu_load=None, ram=None, batt=None,
                       gpu_w=None):
        fan_part = f"  {cpu_rpm} RPM" if cpu_rpm else ""
        load_part = f"  {cpu_load}%" if cpu_load is not None else ""
        self._cpu_stat.set_label(f"CPU  {cpu_t}°C{load_part}{fan_part}" if cpu_t else "CPU  --°C")
        gpu_fan = f"  {gpu_rpm} RPM" if gpu_rpm else ""
        gpu_load_s = f"  {gpu_load}%" if gpu_load is not None else ""
        self._gpu_stat.set_label(f"GPU  {gpu_t}°C{gpu_fan}{gpu_load_s}" if gpu_t else "GPU  --°C")

        if ram is not None:
            used, total = ram
            self._ram_stat.set_label(f"RAM  {used:.1f}/{total:.0f} GB")
            self._ram_stat.set_visible(True)
        else:
            self._ram_stat.set_visible(False)

        self._fan_cpu.set_live(cpu_t, cpu_rpm)
        self._fan_gpu.set_live(gpu_t, gpu_rpm)

        # Push sparklines
        self._spark_cpu_t.push(cpu_t)
        self._spark_gpu_t.push(gpu_t)
        self._spark_cpu_pct.push(cpu_load)
        self._spark_gpu_pct.push(gpu_load)
        self._spark_fan_rpm.push(cpu_rpm, gpu_rpm)
        self._spark_gpu_w.push(gpu_w)

        # Update monitor stat labels
        self._mon_cpu_t_lbl.set_markup(
            f'<span foreground="#4a9eff" font_weight="bold" font_size="large">{cpu_t}°C</span>'
            if cpu_t is not None else '<span foreground="#4a9eff" font_weight="bold" font_size="large">--°C</span>')
        self._mon_gpu_t_lbl.set_markup(
            f'<span foreground="#ff4444" font_weight="bold" font_size="large">{gpu_t}°C</span>'
            if gpu_t is not None else '<span foreground="#ff4444" font_weight="bold" font_size="large">--°C</span>')
        self._mon_cpu_pct_lbl.set_markup(
            f'<span foreground="#44cc88" font_weight="bold" font_size="large">{cpu_load}%</span>'
            if cpu_load is not None else '<span foreground="#44cc88" font_weight="bold" font_size="large">--%</span>')
        self._mon_gpu_pct_lbl.set_markup(
            f'<span foreground="#ff9900" font_weight="bold" font_size="large">{gpu_load}%</span>'
            if gpu_load is not None else '<span foreground="#ff9900" font_weight="bold" font_size="large">--%</span>')
        self._mon_fan_lbl.set_markup(
            '<span foreground="#4a9eff" font_weight="bold">CPU {}</span>'
            '  <span foreground="#ff4444" font_weight="bold">GPU {}</span>'.format(
                f"{cpu_rpm} RPM" if cpu_rpm is not None else "--",
                f"{gpu_rpm} RPM" if gpu_rpm is not None else "--"))
        self._mon_gpu_w_lbl.set_markup(
            f'<span foreground="#ff66cc" font_weight="bold" font_size="large">{gpu_w:.0f} W</span>'
            if gpu_w is not None else '<span foreground="#ff66cc" font_weight="bold" font_size="large">-- W</span>')

        if batt is not None:
            self._apply_battery_ui(batt)

        return False

    def _apply_battery_ui(self, batt: dict):
        pct = batt.get("percent", 0)
        charging = batt.get("charging", False)
        limit = batt.get("charge_limit")

        icon = "battery-full-charging-symbolic" if charging else (
               "battery-full-symbolic" if pct >= 80 else
               "battery-good-symbolic" if pct >= 50 else
               "battery-low-symbolic"  if pct >= 20 else
               "battery-empty-symbolic")
        self._batt_status_row.set_icon_name(icon)

        status_text = f"{pct}%  {'Charging' if charging else 'Discharging'}"
        if limit:
            status_text += f"  ·  Limit: {limit}%"
        self._batt_status_row.set_subtitle(status_text)

        self._batt_bar.set_value(pct)
        self._batt_bar.remove_css_class("batt-ok")
        self._batt_bar.remove_css_class("batt-warn")
        self._batt_bar.remove_css_class("batt-crit")
        self._batt_bar.add_css_class(
            "batt-crit" if pct <= 15 else "batt-warn" if pct <= 30 else "batt-ok")

        if limit is not None and not self._charge_limit_user_set:
            self._updating_charge_spin = True
            self._charge_spin.set_value(limit)
            self._updating_charge_spin = False
            self._charge_limit = limit

    # ── handlers ──────────────────────────────────────────────────────────────

    def _on_profile_clicked(self, _btn, profile):
        def _do():
            rc, _, err = asusctl("profile", "set", profile)
            fan_curves = {}
            if rc == 0:
                rc2, out, _ = asusctl("fan-curve", "--mod-profile", profile)
                if rc2 == 0:
                    fan_curves = parse_fan_curves(out)
            GLib.idle_add(self._on_profile_result, profile, rc, err, fan_curves)
        threading.Thread(target=_do, daemon=True).start()

    def _on_profile_result(self, profile, rc, err, fan_curves=None):
        if rc == 0:
            self._profile = profile
            for p, btn in self._profile_btns.items():
                btn.remove_css_class("suggested-action")
            self._profile_btns[profile].add_css_class("suggested-action")
            # Load profile-specific fan defaults if no hardware curves returned
            if fan_curves:
                if "CPU" in fan_curves:
                    self._fan_cpu.set_curve(fan_curves["CPU"])
                if "GPU" in fan_curves:
                    self._fan_gpu.set_curve(fan_curves["GPU"])
            else:
                defs = PROFILE_FAN_DEFAULTS.get(profile, PROFILE_FAN_DEFAULTS["Balanced"])
                self._fan_cpu.set_curve(defs["CPU"])
                self._fan_gpu.set_curve(defs["GPU"])
            self._refresh_custom_profile_combo()
            self._update_mode_chip()
            self._show_toast(f"Switched to {profile} mode")
        else:
            self._show_error("Profile switch failed", err)
        return False

    def _update_mode_chip(self):
        self._mode_chip.set_label(f"{PROFILE_ICONS[self._profile]}  {self._profile}")

    def _on_preset_clicked(self, _btn, profile):
        defs = PROFILE_FAN_DEFAULTS[profile]
        self._fan_cpu.set_curve(defs["CPU"])
        self._fan_gpu.set_curve(defs["GPU"])
        self._show_toast(f"Loaded {profile} fan preset — click Apply to save")

    def _on_preset_dropdown_load(self, _btn):
        idx = self._preset_dropdown.get_selected()
        if 0 <= idx < len(PROFILES):
            profile = PROFILES[idx]
            defs = PROFILE_FAN_DEFAULTS[profile]
            self._fan_cpu.set_curve(defs["CPU"])
            self._fan_gpu.set_curve(defs["GPU"])
            self._show_toast(f"Loaded {profile} fan preset — click Apply to save")

    def _on_gpu_clicked(self, _btn, mode):
        def _do():
            rc, _, err = supergfxctl("--mode", mode, sudo=True)
            GLib.idle_add(self._on_gpu_result, mode, rc, err)
        threading.Thread(target=_do, daemon=True).start()

    def _on_gpu_result(self, mode, rc, err):
        if rc == 0:
            self._gpu_mode = mode
            self._gpu_row.set_subtitle(GPU_LABELS.get(mode, mode))
            for m, btn in self._gpu_btns.items():
                btn.remove_css_class("suggested-action")
            self._gpu_btns[mode].add_css_class("suggested-action")
            self._gpu_note.set_visible(True)
        else:
            self._show_error("GPU mode switch failed", err)
        return False

    def _on_charge_spin_changed(self, _spin):
        if not self._updating_charge_spin:
            self._charge_limit_user_set = True

    def _on_charge_limit_apply(self, _btn):
        limit = int(self._charge_spin.get_value())
        def _do():
            rc, _, err = set_charge_limit(limit)
            if rc != 0 or "Error:" in (err or ""):
                GLib.idle_add(self._show_error, "Charge limit failed", err or "asusctl returned an error.")
            else:
                self._charge_limit_user_set = False  # allow hardware value to sync again
                GLib.idle_add(self._show_toast, f"Charge limit set to {limit}%")
        threading.Thread(target=_do, daemon=True).start()

    def _on_aura_mode_changed(self, row, _):
        idx = row.get_selected()
        if 0 <= idx < len(self._aura_mode_ids):
            mode_id = self._aura_mode_ids[idx]
            if mode_id not in self._aura_available_modes:
                self._show_error(
                    "Effect not supported",
                    f"'{mode_id}' is not supported by this keyboard's lighting hardware.")
            self._aura_mode = mode_id
            row.set_subtitle(
                next((d for mid, _, _, d in AURA_MODES_ALL if mid == mode_id), "")
            )
            self._update_aura_visibility()

    def _update_aura_visibility(self):
        rules = AURA_RULES.get(self._aura_mode, [])
        self._aura_speed_row.set_visible("speed" in rules)
        self._aura_dir_row.set_visible("direction" in rules)

    def _on_speed_changed(self, row, _):
        idx = row.get_selected()
        if 0 <= idx < len(SPEED_OPTIONS):
            self._aura_speed = SPEED_OPTIONS[idx]

    def _on_dir_changed(self, row, _):
        idx = row.get_selected()
        if 0 <= idx < len(DIRECTION_OPTIONS):
            self._aura_direction = DIRECTION_OPTIONS[idx]

    def _on_aura_apply(self, _btn):
        mode = self._aura_mode
        if mode not in self._aura_available_modes:
            self._show_error(
                "Effect not supported",
                f"'{mode}' is not supported by this keyboard's lighting hardware.")
            return

        rules = AURA_RULES.get(mode, [])

        def _do():
            cmd = ["aura", "effect", mode]
            if "speed" in rules:
                cmd += ["--speed", self._aura_speed]
            if "direction" in rules:
                cmd += ["--direction", self._aura_direction]
            rc, _, err = asusctl(*cmd)
            failed = rc != 0 or "Error:" in (err or "")
            if failed:
                title = "Aura effect failed"
                detail = err
                if "notsupported" in (err or "").lower() or "not supported" in (err or "").lower():
                    title = "Effect unsupported on this laptop"
                    detail = f"'{mode}' is not supported by this keyboard's lighting hardware."
                GLib.idle_add(self._show_error, title, detail)
            else:
                GLib.idle_add(self._show_toast, f"Aura effect set to {mode}")
        threading.Thread(target=_do, daemon=True).start()

    def _on_brightness_changed(self, scale):
        val = int(scale.get_value())
        level = ["off", "low", "high"][max(0, min(2, val))]
        def _do():
            rc, _, err = asusctl("leds", "set", level)
            if rc != 0 or "Error:" in (err or ""):
                GLib.idle_add(self._show_error, "Brightness change failed", err)
        threading.Thread(target=_do, daemon=True).start()

    def _refresh_custom_profile_combo(self):
        profiles = load_fan_profiles()
        mode_profiles = profiles.get(self._profile, {})
        names = list(mode_profiles.keys())
        model = Gtk.StringList()
        if names:
            for n in names:
                model.append(n)
        else:
            model.append("(no saved profiles)")
        self._custom_profile_combo.set_model(model)
        self._custom_profile_combo.set_selected(0)
        self._custom_profile_names = names  # track for index lookup

    def _on_custom_profile_save(self, _btn):
        name = self._custom_profile_name_entry.get_text().strip()
        if not name:
            self._show_error("Save failed", "Enter a profile name first.")
            return
        profiles = load_fan_profiles()
        mode_profiles = profiles.setdefault(self._profile, {})
        mode_profiles[name] = {
            "cpu": list(self._fan_cpu.points),
            "gpu": list(self._fan_gpu.points),
        }
        save_fan_profiles(profiles)
        self._custom_profile_name_entry.set_text("")
        self._refresh_custom_profile_combo()
        self._show_toast(f"Saved '{name}' for {self._profile}")

    def _on_custom_profile_load(self, _btn):
        idx = self._custom_profile_combo.get_selected()
        names = getattr(self, "_custom_profile_names", [])
        if not names or idx >= len(names):
            return
        name = names[idx]
        profiles = load_fan_profiles()
        entry = profiles.get(self._profile, {}).get(name)
        if not entry:
            self._show_error("Load failed", f"Profile '{name}' not found for {self._profile}.")
            return
        cpu_pts = [tuple(p) for p in entry.get("cpu", [])]
        gpu_pts = [tuple(p) for p in entry.get("gpu", [])]
        if cpu_pts:
            self._fan_cpu.set_curve(cpu_pts)
        if gpu_pts:
            self._fan_gpu.set_curve(gpu_pts)
        self._show_toast(f"Loaded '{name}' — click Apply to save to hardware")

    def _on_custom_profile_delete(self, _btn):
        idx = self._custom_profile_combo.get_selected()
        names = getattr(self, "_custom_profile_names", [])
        if not names or idx >= len(names):
            return
        name = names[idx]
        profiles = load_fan_profiles()
        profiles.get(self._profile, {}).pop(name, None)
        save_fan_profiles(profiles)
        self._refresh_custom_profile_combo()
        self._show_toast(f"Deleted '{name}' from {self._profile}")

    def _on_fan_apply(self, _btn):
        cpu_str = self._fan_cpu.get_curve_string()
        gpu_str = self._fan_gpu.get_curve_string()
        profile = self._profile

        def _do():
            rc, _, err = asusctl("fan-curve", "--mod-profile", profile, "--fan", "cpu", "--data", cpu_str)
            if rc != 0 or "Error:" in (err or ""):
                GLib.idle_add(self._show_error, "CPU fan curve failed", err)
                return
            rc, _, err = asusctl("fan-curve", "--mod-profile", profile, "--fan", "gpu", "--data", gpu_str)
            if rc != 0 or "Error:" in (err or ""):
                GLib.idle_add(self._show_error, "GPU fan curve failed", err)
                return
            rc, _, err = asusctl("fan-curve", "--mod-profile", profile, "--enable-fan-curves", "true")
            if rc != 0 or "Error:" in (err or ""):
                GLib.idle_add(self._show_error, "Could not enable fan curves", err)
                return
            GLib.idle_add(self._show_toast, f"Fan curves applied to {profile}")
        threading.Thread(target=_do, daemon=True).start()

    def _on_fan_reset(self, _btn):
        profile = self._profile

        def _do():
            rc, _, err = asusctl("fan-curve", "--mod-profile", profile, "--default")
            if rc != 0 or "Error:" in (err or ""):
                GLib.idle_add(self._show_error, "Fan curve reset failed", err)
                return
            rc2, out, _ = asusctl("fan-curve", "--mod-profile", profile)
            fan_curves = parse_fan_curves(out) if rc2 == 0 else {}
            GLib.idle_add(self._apply_reset_curves, fan_curves)
        threading.Thread(target=_do, daemon=True).start()

    def _apply_reset_curves(self, fan_curves):
        if "CPU" in fan_curves:
            self._fan_cpu.set_curve(fan_curves["CPU"])
        if "GPU" in fan_curves:
            self._fan_gpu.set_curve(fan_curves["GPU"])
        self._show_toast("Fan curves reset to default")
        return False

    def _on_autostart_toggled(self, row, _param):
        enabled = row.get_active()
        try:
            set_autostart(enabled)
            self._show_toast("Autostart enabled" if enabled else "Autostart disabled")
        except OSError as e:
            self._show_error("Autostart error", str(e))
            row.handler_block_by_func(self._on_autostart_toggled)
            row.set_active(not enabled)
            row.handler_unblock_by_func(self._on_autostart_toggled)

    def _on_background_toggled(self, row, _param):
        enabled = row.get_active()
        try:
            set_background_on_close(enabled)
            # Notify the app so it can update the close-request behaviour live
            app = self.get_application()
            if app:
                app.set_background_on_close(enabled)
            msg = "Window will hide to keep ROG Control running" if enabled else "Window close will quit ROG Control"
            self._show_toast(msg)
        except OSError as e:
            self._show_error("Preferences error", str(e))
            row.handler_block_by_func(self._on_background_toggled)
            row.set_active(not enabled)
            row.handler_unblock_by_func(self._on_background_toggled)

    def _show_toast(self, text):
        toast = Adw.Toast(title=text, timeout=3)
        self._toast_overlay.add_toast(toast)
        return False

    def _show_error(self, title, detail):
        dialog = Adw.MessageDialog(transient_for=self, heading=title, body=detail or "Unknown error.")
        dialog.add_response("ok", "OK")
        dialog.present()
        return False


# ── app ───────────────────────────────────────────────────────────────────────

class RogControlApp(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id="io.github.rogcontrol",
            flags=Gio.ApplicationFlags.FLAGS_NONE,
        )
        self._window: Optional[RogControlWindow] = None
        self._background_on_close: bool = is_background_on_close()
        self._tray = None
        self.connect("activate", self._on_activate)

    def set_background_on_close(self, enabled: bool) -> None:
        self._background_on_close = enabled

    def _on_activate(self, app):
        if self._window is None:
            self._window = RogControlWindow(app)
            self._window.connect("close-request", self._on_close_request)
            self._setup_tray()
        if "--background" not in sys.argv:
            self._window.present()

    def _setup_tray(self):
        """Try to create a system tray / StatusNotifier icon."""
        # Try AppIndicator3 (most common on GNOME/KDE with extension)
        try:
            gi.require_version("AyatanaAppIndicator3", "0.1")
            from gi.repository import AyatanaAppIndicator3 as AppIndicator3
            self._tray = AppIndicator3.Indicator.new(
                "rogcontrol",
                "battery-good-symbolic",
                AppIndicator3.IndicatorCategory.HARDWARE,
            )
            self._tray.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            self._tray.set_menu(self._build_tray_menu())
            return
        except Exception:
            pass

        try:
            gi.require_version("AppIndicator3", "0.1")
            from gi.repository import AppIndicator3
            self._tray = AppIndicator3.Indicator.new(
                "rogcontrol",
                "battery-good-symbolic",
                AppIndicator3.IndicatorCategory.HARDWARE,
            )
            self._tray.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            self._tray.set_menu(self._build_tray_menu())
            return
        except Exception:
            pass

        # Fallback: no tray (GNOME without extension, Wayland without support)
        self._tray = None

    def _build_tray_menu(self):
        menu = Gtk.Menu()

        item_show = Gtk.MenuItem(label="Show ROG Control")
        item_show.connect("activate", lambda _: self._show_window())
        menu.append(item_show)

        menu.append(Gtk.SeparatorMenuItem())

        for profile in PROFILES:
            item = Gtk.MenuItem(label=f"{PROFILE_ICONS[profile]}  {profile}")
            item.connect("activate", lambda _, p=profile: self._tray_set_profile(p))
            menu.append(item)

        menu.append(Gtk.SeparatorMenuItem())

        item_quit = Gtk.MenuItem(label="Quit")
        item_quit.connect("activate", lambda _: self.quit())
        menu.append(item_quit)

        menu.show_all()
        return menu

    def _show_window(self):
        if self._window:
            self._window.present()

    def _tray_set_profile(self, profile):
        if self._window:
            self._window._on_profile_clicked(None, profile)

    def _on_close_request(self, window):
        if self._background_on_close:
            window.hide()
            return True
        else:
            self.quit()
            return False


def main():
    return RogControlApp().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
