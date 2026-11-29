#!/usr/bin/env python3
"""
pilot-light core — the part that must never break.

  * Power control: front-panel power/reset buttons via optocouplers, PC-on sense via +5V rail.
  * Poller: fetches the PC agent's /stats, maps raw sensors to named metrics.
  * History: read from the PC agent (it logs to the PC's disk); RAM-only copy on the Pi.
    The SD card only gets config saves and a few event rows a day.
  * Alerts: threshold rules -> event log, phone notification (ntfy), optional clean shutdown.
  * Web UI + JSON API for your phone, and a localhost API for the display process.

Python stdlib only, plus gpiozero for real GPIO (falls back cleanly without it).

Usage:
  panel_core.py serve                 run the service (systemd does this)
  panel_core.py configure             interactive first-time settings
  panel_core.py set-password [--stdin]
  panel_core.py show-config

Environment:
  PILOTLIGHT_DATA      data dir (settings, ui config, history db, ssh key)   default /var/lib/pilot-light
  PILOTLIGHT_RUN       runtime dir shared with the display (tmpfs)          default /run/pilot-light
  PILOTLIGHT_FAKE_GPIO "on"/"off": simulate the PC's power state (testing without hardware)
  PILOTLIGHT_PORT      override listen port (testing)
"""

import argparse
import collections
import csv
import getpass
import hashlib
import hmac
import io
import json
import logging
import operator
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

VERSION = "0.1.0"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("PILOTLIGHT_DATA", "/var/lib/pilot-light")
RUN_DIR = os.environ.get("PILOTLIGHT_RUN", "/run/pilot-light")
DEFAULTS_DIR = os.environ.get("PILOTLIGHT_DEFAULTS", os.path.normpath(os.path.join(HERE, "..", "config")))
WEB_DIR = os.path.join(HERE, "web")
SESSION_COOKIE = "pilotlight_session"
SESSION_DAYS = 30

log = logging.getLogger("pilot-light")

# Never send LAN traffic through an HTTP proxy, whatever the environment says.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# =========================================================================== json / config

def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as e:
        log.error("invalid JSON in %s: %s (using defaults)", path, e)
        return default


def write_json_atomic(path, obj, mode=0o644):
    """Write-then-rename so a power cut leaves either the old file or the new one, never half."""
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    try:
        fd = os.open(d, os.O_RDONLY)
        os.fsync(fd)
        os.close(fd)
    except OSError:
        pass


def deep_merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    """
    settings.json — admin stuff (PC address, token, GPIO pins, password hash). Edited via CLI.
    ui.json       — metrics, alerts, scenes (named layouts) + scene settings. Edited from the phone.
    """

    def __init__(self):
        self.lock = threading.RLock()
        self.settings_path = os.path.join(DATA_DIR, "settings.json")
        self.ui_path = os.path.join(DATA_DIR, "ui.json")
        d_settings = read_json(os.path.join(DEFAULTS_DIR, "settings.default.json"), {})
        d_ui = read_json(os.path.join(DEFAULTS_DIR, "ui.default.json"), {})
        self.settings = deep_merge(d_settings, read_json(self.settings_path, {}))
        saved_ui = read_json(self.ui_path, None)
        # UI sections are replaced whole, not merged: deleting a widget must stay deleted.
        self.ui = dict(saved_ui) if isinstance(saved_ui, dict) else {}
        for key in ("metrics", "alerts"):
            if key not in self.ui:
                self.ui[key] = d_ui.get(key)
        # scenes: several named layouts. Older single-"layout" configs are migrated.
        if not isinstance(self.ui.get("scenes"), dict) or not self.ui["scenes"]:
            if isinstance(self.ui.get("layout"), dict):      # older config: one layout
                self.ui["scenes"] = {"default": self.ui["layout"]}
            elif isinstance(d_ui.get("scenes"), dict) and d_ui["scenes"]:
                self.ui["scenes"] = json.loads(json.dumps(d_ui["scenes"]))
            else:
                self.ui["scenes"] = {"default": d_ui.get("layout") or {"size": [1024, 600], "widgets": []}}
        self.ui.pop("layout", None)
        self.ui["scenes"] = {k: v for k, v in self.ui["scenes"].items() if isinstance(v, dict)} or \
            {"default": {"size": [1024, 600], "widgets": []}}
        sc = dict(DEFAULT_SCENE_CFG)
        sc.update(d_ui.get("scene_cfg") or {})
        sc.update(self.ui.get("scene_cfg") or {})
        if sc["active"] not in self.ui["scenes"]:
            sc["active"] = next(iter(self.ui["scenes"]))
        self.ui["scene_cfg"] = sc
        self.layout_rev = int(time.time())  # changes on every core start and scene save
        self.settings.setdefault("auth", {})
        if not self.settings["auth"].get("secret"):
            self.settings["auth"]["secret"] = secrets.token_hex(32)
            self.save_settings()
        if saved_ui is None:
            self.save_ui()

    def path(self, p):
        return p if os.path.isabs(p) else os.path.join(DATA_DIR, p)

    def save_settings(self):
        with self.lock:
            write_json_atomic(self.settings_path, self.settings, mode=0o600)

    def save_ui(self):
        with self.lock:
            write_json_atomic(self.ui_path, self.ui)

    def set_ui(self, key, value):
        with self.lock:
            self.ui[key] = value
            if key in ("scenes", "scene_cfg"):
                self.layout_rev += 1
            self.save_ui()


# =========================================================================== validation

METRIC_NAME = re.compile(r"^[a-z0-9_]{1,40}$")
OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge,
       "==": operator.eq, "!=": operator.ne}
ACTIONS = ("log", "notify", "shutdown")


def _num(v, name, allow_none=False):
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{name} must be a number")
    return v


def validate_metrics(m):
    if not isinstance(m, dict):
        raise ValueError("metrics must be an object of name -> definition")
    out = {}
    for name, d in m.items():
        if not METRIC_NAME.match(name):
            raise ValueError(f"metric name {name!r}: use lowercase a-z, 0-9 and _ (max 40)")
        if not isinstance(d, dict):
            raise ValueError(f"metric {name}: definition must be an object")
        d = dict(d)
        d["path"] = str(d.get("path", ""))
        d["label"] = str(d.get("label", name))
        d["unit"] = str(d.get("unit", ""))
        d["scale"] = _num(d.get("scale", 1), f"{name}.scale")
        d["offset"] = _num(d.get("offset", 0), f"{name}.offset")
        d["decimals"] = int(_num(d.get("decimals", 0), f"{name}.decimals"))
        d["log"] = bool(d.get("log", True))
        out[name] = d
    return out


def validate_alerts(a):
    if not isinstance(a, list):
        raise ValueError("alerts must be a list")
    out = []
    for i, r in enumerate(a):
        if not isinstance(r, dict):
            raise ValueError(f"alert #{i + 1} must be an object")
        r = dict(r)
        if r.get("op") not in OPS:
            raise ValueError(f"alert #{i + 1}: op must be one of {' '.join(OPS)}")
        if r.get("action", "notify") not in ACTIONS:
            raise ValueError(f"alert #{i + 1}: action must be one of {', '.join(ACTIONS)}")
        r["metric"] = str(r.get("metric", ""))
        r["value"] = _num(r.get("value"), f"alert #{i + 1} value")
        r["for_s"] = _num(r.get("for_s", 0), f"alert #{i + 1} for_s")
        r["action"] = r.get("action", "notify")
        r["enabled"] = bool(r.get("enabled", True))
        r["name"] = str(r.get("name") or f"{r['metric']} {r['op']} {r['value']}")
        out.append(r)
    return out


SCENE_NAME = re.compile(r"^[A-Za-z0-9 _-]{1,32}$")
DEFAULT_SCENE_CFG = {
    "active": "default", "rotate": [], "rotate_s": 60, "alert_scene": "",
    # power-on intro: plays when the PC turns on (or wakes), then hands over to the normal scene
    "intro_scene": "", "intro_s": 0, "intro_delay_s": 1.5,
    # screen care: a periodic saver scene and/or a slow few-pixel shift of the whole picture
    "saver_scene": "", "saver_every_min": 30, "saver_for_s": 20, "pixel_shift": False,
    # look: a preset from config/themes (or <data>/themes), plus your own tweaks on top
    "theme": "pilot", "theme_overrides": {},
}
BLANK_SCENE = "__blank__"  # shown during the intro delay while the panel powers up
MEDIA_EXT = (".gif", ".png", ".jpg", ".jpeg", ".webp", ".ttf", ".otf")
FONT_EXT = (".ttf", ".otf")


def load_themes():
    """Theme presets: shipped ones in config/themes, yours in <data>/themes (same file name wins)."""
    out = {}
    for d in (os.path.join(DEFAULTS_DIR, "themes"), os.path.join(DATA_DIR, "themes")):
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            if n.endswith(".json"):
                t = read_json(os.path.join(d, n), None)
                if isinstance(t, dict) and isinstance(t.get("theme"), dict):
                    out[n[:-5]] = t
    return out


def resolve_theme(scene_cfg, layout_theme=None):
    themes = load_themes()
    preset = themes.get(scene_cfg.get("theme") or "pilot") or themes.get("pilot") or {"theme": {}}
    merged = dict(preset["theme"])
    merged.update(scene_cfg.get("theme_overrides") or {})
    merged.update(layout_theme or {})  # a single scene can still override (raw JSON editor)
    return merged
MEDIA_MAX_BYTES = 25 * 1024 * 1024


def validate_scene_name(name):
    name = str(name or "").strip()
    if not SCENE_NAME.match(name):
        raise ValueError("scene name: 1-32 letters, digits, spaces, _ or -")
    return name


def validate_scene_cfg(c, scenes):
    if not isinstance(c, dict):
        raise ValueError("scene settings must be an object")
    out = dict(DEFAULT_SCENE_CFG)
    out["active"] = str(c.get("active", out["active"]))
    if out["active"] not in scenes:
        raise ValueError(f"no scene called {out['active']!r}")
    rot = c.get("rotate", [])
    if not isinstance(rot, list) or any(r not in scenes for r in rot):
        raise ValueError("rotate must be a list of existing scene names")
    out["rotate"] = rot
    out["rotate_s"] = max(5, int(_num(c.get("rotate_s", 60), "rotate_s")))
    for key in ("alert_scene", "intro_scene", "saver_scene"):
        v = str(c.get(key, "") or "")
        if v and v not in scenes:
            raise ValueError(f"{key}: no scene called {v!r}")
        out[key] = v
    out["intro_s"] = max(0.0, min(30.0, float(_num(c.get("intro_s", 0), "intro_s"))))
    out["intro_delay_s"] = max(0.0, min(10.0, float(_num(c.get("intro_delay_s", 1.5), "intro_delay_s"))))
    out["saver_every_min"] = max(0, int(_num(c.get("saver_every_min", 30), "saver_every_min")))
    out["saver_for_s"] = max(5, min(600, int(_num(c.get("saver_for_s", 20), "saver_for_s"))))
    out["pixel_shift"] = bool(c.get("pixel_shift", False))
    th = str(c.get("theme", "pilot") or "pilot")
    if th not in load_themes():
        raise ValueError(f"no theme called {th!r}")
    out["theme"] = th
    ov = c.get("theme_overrides", {}) or {}
    if not isinstance(ov, dict):
        raise ValueError("theme_overrides must be an object")
    out["theme_overrides"] = ov
    return out


_MEDIA_INFO = {}


def media_info(path):
    """{'frames', 'duration_s', 'size'} for an image/GIF (Pillow), cached by mtime. None if unreadable."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime, st.st_size)
    if key in _MEDIA_INFO:
        return _MEDIA_INFO[key]
    info = {"frames": 1, "duration_s": 0.0, "size": None}
    try:
        from PIL import Image
        with Image.open(path) as im:
            n = getattr(im, "n_frames", 1)
            total = 0
            for i in range(n):
                im.seek(i)
                total += im.info.get("duration") or 100  # same rule the display uses
            info = {"frames": n, "duration_s": round(total / 1000, 2) if n > 1 else 0.0, "size": list(im.size)}
    except Exception:
        pass
    _MEDIA_INFO[key] = info
    return info


def media_name(name):
    name = os.path.basename(str(name or "")).strip().replace(" ", "_")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name) or name.startswith(".") \
            or not name.lower().endswith(MEDIA_EXT):
        raise ValueError("file name: letters, digits, . _ - only, ending .gif .png .jpg .jpeg .webp .ttf or .otf")
    return name


def validate_layout(lay):
    if not isinstance(lay, dict) or not isinstance(lay.get("widgets"), list):
        raise ValueError("layout must be an object with a widgets list")
    lay = dict(lay)
    lay["fps"] = max(1, min(30, int(_num(lay.get("fps", 20), "fps"))))
    size = lay.get("size", [1024, 600])
    if (not isinstance(size, list) or len(size) != 2
            or not all(isinstance(v, int) and not isinstance(v, bool) and 100 <= v <= 4096 for v in size)):
        raise ValueError("size must be [width, height] in pixels, e.g. [1024, 600]")
    lay["size"] = size
    if not isinstance(lay.get("theme", {}), dict):
        raise ValueError("theme must be an object")
    widgets = []
    for i, w in enumerate(lay["widgets"]):
        if not isinstance(w, dict) or not isinstance(w.get("type"), str):
            raise ValueError(f"widget #{i + 1} needs a type")
        w = dict(w)
        for k in ("x", "y", "w", "h"):
            w[k] = int(_num(w.get(k, 0), f"widget #{i + 1} {k}"))
        if w["w"] <= 0 or w["h"] <= 0:
            raise ValueError(f"widget #{i + 1}: w and h must be > 0")
        if not isinstance(w.get("opts", {}), dict):
            raise ValueError(f"widget #{i + 1}: opts must be an object")
        w.setdefault("opts", {})
        widgets.append(w)
    lay["widgets"] = widgets
    return lay


# =========================================================================== snapshot helpers

def get_path(obj, path):
    """
    'hwmon/asusec/Water_In/value' -> number or None.
    '/' separates levels, but hwmon labels can contain '/' themselves ("Flow [dL/h]"), so at each
    level the longest key that matches wins.
    """
    if not path or obj is None:
        return None
    parts = path.split("/")

    def walk(cur, i):
        if i == len(parts):
            return cur
        if isinstance(cur, dict):
            for j in range(len(parts), i, -1):
                key = "/".join(parts[i:j])
                if key in cur:
                    found = walk(cur[key], j)
                    if found is not None:
                        return found
            return None
        if isinstance(cur, list):
            try:
                return walk(cur[int(parts[i])], i + 1)
            except (ValueError, IndexError):
                return None
        return None

    v = walk(obj, 0)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v


def flatten(obj, prefix=""):
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += flatten(v, f"{prefix}/{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += flatten(v, f"{prefix}/{i}" if prefix else str(i))
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        out.append((prefix, obj))
    return out


def compute_metrics(snap, defs):
    out = {}
    for name, d in defs.items():
        v = get_path(snap, d.get("path", ""))
        if v is not None:
            v = v * float(d.get("scale", 1)) + float(d.get("offset", 0))
        out[name] = v
    return out


def parse_range(text, default=3600):
    if not text:
        return default
    m = re.fullmatch(r"(\d+)([smhdwy]?)", text.strip())
    if not m:
        return default
    mult = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}[m.group(2)]
    return max(60, min(int(m.group(1)) * mult, 5 * 31536000))


# =========================================================================== auth

def hash_password(pw, iters=100_000):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iters)
    return f"pbkdf2_sha256${iters}${salt.hex()}${dk.hex()}"


def check_password(pw, stored):
    try:
        _algo, iters, salt, dk = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(iters))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(calc.hex(), dk)


def make_session(secret):
    exp = int(time.time() + SESSION_DAYS * 86400)
    sig = hmac.new(bytes.fromhex(secret), str(exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def check_session(secret, value):
    try:
        exp_s, sig = value.split(".", 1)
        exp = int(exp_s)
    except (ValueError, AttributeError):
        return False
    if exp < time.time():
        return False
    good = hmac.new(bytes.fromhex(secret), exp_s.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(good, sig)


# =========================================================================== power

class PowerBusy(Exception):
    pass


class Power:
    """
    Works with a ready-made ATX control board (BliKVM ATXA, PiKVM ATX board) or DIY optocouplers:
      power_pin -> drives the opto/relay across PWR_SW (parallel to the case button)
      reset_pin -> same across RESET_SW (optional)
      sense_pin <- PC-on signal: the board's power-LED opto (from the PLED header), or a DIY opto
                   on the 24-pin red +5V. sense_active_low (default true): pulled low while PC on.
    """

    def __init__(self, cfg):
        g = cfg.settings.get("gpio", {})
        self.press_s = float(g.get("press_s", 0.3))
        self.force_s = float(g.get("force_s", 6.0))
        self.lock = threading.Lock()
        self.kind = "none"
        self._btn = self._reset = self._sense = None
        fake = os.environ.get("PILOTLIGHT_FAKE_GPIO")
        if fake:
            self.kind = "fake"
            self._fake_on = fake.lower() in ("1", "on", "true", "yes")
            self._fake_sleep = False
            self._fake_reset = True
            log.warning("GPIO: FAKE mode (PC starts %s)", "on" if self._fake_on else "off")
        elif g.get("enabled", True):
            try:
                from gpiozero import DigitalInputDevice, DigitalOutputDevice
                self._btn = DigitalOutputDevice(g["power_pin"], active_high=True, initial_value=False)
                if g.get("reset_pin") is not None:
                    self._reset = DigitalOutputDevice(g["reset_pin"], active_high=True, initial_value=False)
                if g.get("sense_pin") is not None:
                    # active-low (default): opto/ATX board pulls the pin to GND while the PC is on
                    active_low = bool(g.get("sense_active_low", True))
                    self._sense = DigitalInputDevice(g["sense_pin"], pull_up=active_low)
                self.kind = "gpio"
                log.info("GPIO: power=%s reset=%s sense=%s", g["power_pin"], g.get("reset_pin"), g.get("sense_pin"))
            except Exception as e:  # missing gpiozero, not a Pi, pin busy...
                log.error("GPIO init failed, power control disabled: %s", e)

    @property
    def can_press(self):
        return self.kind in ("gpio", "fake")

    @property
    def can_reset(self):
        return (self.kind == "gpio" and self._reset is not None) or self.kind == "fake"

    @property
    def busy(self):
        return self.lock.locked()

    def sensed_on(self):
        """True/False from hardware, or None if we have no sense line."""
        if self.kind == "fake":
            ctl = os.path.join(RUN_DIR, "fake_gpio")  # tests: echo on|off|sleep > $RUN/fake_gpio
            if os.path.exists(ctl):
                try:
                    mode = open(ctl).read().strip()
                    os.remove(ctl)
                    self._fake_on, self._fake_sleep = mode == "on", mode == "sleep"
                except OSError:
                    pass
            if self._fake_sleep:
                return int(time.time() * 2) % 2 == 0  # ASUS-style 1 Hz blink
            return self._fake_on
        if self._sense is not None:
            return bool(self._sense.is_active)
        return None

    def _hold(self, dev, seconds):
        if self.kind == "fake":
            time.sleep(min(seconds, 0.3))
            return
        dev.on()
        try:
            time.sleep(seconds)
        finally:
            dev.off()

    def press(self, long=False):
        if not self.can_press:
            raise RuntimeError("no power control configured")
        if not self.lock.acquire(blocking=False):
            raise PowerBusy("a button press is already in progress")
        try:
            self._hold(self._btn, self.force_s if long else self.press_s)
            if self.kind == "fake":
                self._fake_on = False if long else (True if self._fake_sleep else not self._fake_on)
                self._fake_sleep = False
        finally:
            self.lock.release()

    def reset(self):
        if not self.can_reset:
            raise RuntimeError("no reset pin configured")
        if not self.lock.acquire(blocking=False):
            raise PowerBusy("a button press is already in progress")
        try:
            self._hold(self._reset, self.press_s)
        finally:
            self.lock.release()


# =========================================================================== history

class History:
    """
    Metric history is NOT written to the SD card.

      * The PC agent keeps the real history on the PC's own disk (every sensor, 1-minute
        buckets, hourly rollups). It only records while the PC is on, by definition.
      * The Pi keeps a RAM copy of the named metrics (1-minute buckets, ram_hours deep), so you
        can still see what led up to a shutdown while the PC is off. It's gone if the Pi loses
        power (PSU switched off at the wall); the PC's copy isn't.
      * Polling stops while the power sense says the PC is off, so nothing is added then.

    Events (power on/off, alerts, config changes) are a handful of rows a day. They go to a
    small SQLite file on the SD, because they matter most exactly when the PC is off.
    """

    def __init__(self, cfg):
        lc = cfg.settings.get("log", {})
        self.ram_s = float(lc.get("ram_hours", 48)) * 3600
        self.event_days = float(lc.get("event_days", 365))
        self.path = cfg.path(lc.get("events_db", "events.db"))
        self.lock = threading.RLock()
        self.ring = {}       # metric -> deque of [bucket_ts, sum, min, max, n]
        self.recent_events = collections.deque(maxlen=200)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS events (ts REAL NOT NULL, kind TEXT NOT NULL, detail TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS events_ts ON events(ts)")
        self.db.execute("DELETE FROM events WHERE ts < ?", (time.time() - self.event_days * 86400,))
        for ts, kind, detail in self.db.execute(
                "SELECT ts, kind, detail FROM events ORDER BY ts DESC LIMIT 200").fetchall()[::-1]:
            self.recent_events.append({"ts": ts, "kind": kind, "detail": detail})

    # --- metrics (RAM only)
    def add(self, metrics, ts):
        bucket = int(ts // 60) * 60
        maxlen = int(self.ram_s // 60) + 1
        with self.lock:
            for name, v in metrics.items():
                if v is None:
                    continue
                d = self.ring.get(name)
                if d is None:
                    d = self.ring[name] = collections.deque(maxlen=maxlen)
                if d and d[-1][0] == bucket:
                    b = d[-1]
                    b[1] += v
                    b[2] = min(b[2], v)
                    b[3] = max(b[3], v)
                    b[4] += 1
                else:
                    d.append([bucket, v, v, v, 1])

    def ram_query(self, metric, seconds, max_points=500):
        since = time.time() - seconds
        b = 60 if max_points <= 0 else max(60, (int(seconds / max_points) // 60) * 60)
        groups = {}
        with self.lock:
            rows = [list(r) for r in self.ring.get(metric, ()) if r[0] >= since]
        for t0, s, mn, mx, n in rows:
            t = (t0 // b) * b
            g = groups.get(t)
            if g is None:
                groups[t] = [s / n, 1, mn, mx]
            else:
                g[0] += s / n
                g[1] += 1
                g[2] = min(g[2], mn)
                g[3] = max(g[3], mx)
        pts = [[t, round(g[0] / g[1], 3), round(g[2], 3), round(g[3], 3)] for t, g in sorted(groups.items())]
        return {"metric": metric, "bucket_s": b, "points": pts, "source": "pi"}

    # --- events (SD, rare)
    def event(self, kind, detail=""):
        ts = time.time()
        log.info("event %s %s", kind, detail)
        with self.lock:
            self.recent_events.append({"ts": ts, "kind": kind, "detail": detail})
            try:
                self.db.execute("INSERT INTO events VALUES (?,?,?)", (ts, kind, detail))
            except sqlite3.Error as e:
                log.error("event write failed: %s", e)

    def events(self, limit=100):
        with self.lock:
            return list(self.recent_events)[-limit:][::-1]


# =========================================================================== alerts

class Alerts:
    def __init__(self, app):
        self.app = app
        self.since = {}
        self.fired = set()
        self.active = {}

    def evaluate(self, metrics, ts):
        if not metrics:  # no data (PC off / agent down): reset, so a problem that's still there re-alerts on boot
            self.since.clear()
            self.fired.clear()
            self.active = {}
            return
        rules = self.app.cfg.ui.get("alerts") or []
        active = {}
        seen = set()
        for r in rules:
            if not r.get("enabled", True):
                continue
            name = r.get("name") or r.get("metric")
            seen.add(name)
            v = metrics.get(r.get("metric"))
            op = OPS.get(r.get("op"))
            if v is None or op is None:
                self.since.pop(name, None)  # sensor missing: neither firing nor clearing
                continue
            if op(v, float(r["value"])):
                start = self.since.setdefault(name, ts)
                if ts - start >= float(r.get("for_s", 0)):
                    active[name] = {"value": v, "rule": r}
                    if name not in self.fired:
                        self.fired.add(name)
                        self._fire(r, name, v)
            else:
                self.since.pop(name, None)
                if name in self.fired:
                    self.fired.discard(name)
                    self.app.history.event("alert_clear", f"{name} (now {v:.1f})")
        for name in list(self.fired - seen):  # rule deleted/disabled while firing
            self.fired.discard(name)
        self.active = active

    def _fire(self, r, name, v):
        unit = (self.app.cfg.ui.get("metrics") or {}).get(r["metric"], {}).get("unit", "")
        msg = f"{name}: {r['metric']} = {v:.1f}{unit} ({r['op']} {r['value']}{unit} for {r.get('for_s', 0)}s)"
        self.app.history.event("alert", msg)
        action = r.get("action", "notify")
        if action in ("notify", "shutdown"):
            self.app.notify(f"PC alert: {name}", msg, priority="high")
        if action == "shutdown":
            def go():
                ok, out = self.app.graceful_shutdown(f"alert: {name}")
                if not ok:
                    self.app.notify("PC alert: SHUTDOWN FAILED", out, priority="urgent")
            threading.Thread(target=go, daemon=True, name="alert-shutdown").start()


# =========================================================================== app

class App:
    def __init__(self):
        self.cfg = Config()
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.snapshot = None
        self.snapshot_ts = 0.0
        self.agent_error = "not polled yet"
        self.metrics = {}
        self.boot_id = None
        self.pc_state = None          # "on" | "off" | "sleep" (blinking LED) | None (no sense wire)
        self._samples = collections.deque()
        self.intro_start = 0.0
        self.intro_until = 0.0
        self.login_fails = {}
        self.history = History(self.cfg)
        self.power = Power(self.cfg)
        self.alerts = Alerts(self)
        self.started = time.time()

    # --- lifecycle
    def start(self):
        os.makedirs(RUN_DIR, exist_ok=True)
        threading.Thread(target=self._poll_loop, daemon=True, name="poller").start()
        threading.Thread(target=self._watch_loop, daemon=True, name="power-watch").start()
        self.history.event("panel_start", f"pilot-light {VERSION}, power control: {self.power.kind}")

    def stop(self):
        self.stopping.set()
        self.wake.set()

    # --- state
    def agent_fresh(self):
        if self.pc_state in ("off", "sleep"):  # hardware says off: any data we hold is stale
            return False
        poll_s = float(self.cfg.settings["pc"].get("poll_s", 2))
        return self.snapshot is not None and time.time() - self.snapshot_ts < max(10.0, 3 * poll_s)

    def pc_on(self):
        if self.pc_state is not None:
            return self.pc_state == "on"
        return True if self.agent_fresh() else None  # no sense wire: agent down != PC off

    def showing_scene(self):
        """
        Priority: alert scene > power-on intro (with a blank lead-in while the panel powers up)
        > periodic saver > rotation > the active scene.
        """
        scenes = self.cfg.ui["scenes"]
        sc = self.cfg.ui["scene_cfg"]
        now = time.time()
        if sc.get("alert_scene") in scenes and self.alerts.active:
            return sc["alert_scene"]
        if now < self.intro_until and sc.get("intro_scene") in scenes:
            return BLANK_SCENE if now < self.intro_start else sc["intro_scene"]
        every = int(sc.get("saver_every_min") or 0) * 60
        if every and sc.get("saver_scene") in scenes and now % every < int(sc.get("saver_for_s", 20)):
            return sc["saver_scene"]
        rot = [r for r in sc.get("rotate", []) if r in scenes]
        if len(rot) >= 2:
            return rot[int(now // max(5, sc.get("rotate_s", 60))) % len(rot)]
        return sc["active"] if sc["active"] in scenes else next(iter(scenes))

    def scene_play_length(self, name):
        """Longest one-shot animation in a scene: Surge duration or one loop of a GIF."""
        longest = 0.0
        for w in (self.cfg.ui["scenes"].get(name) or {}).get("widgets", []):
            o = w.get("opts") or {}
            if w.get("type") == "surge":
                longest = max(longest, float(o.get("duration_s") or 3.5))
            elif w.get("type") == "media" and o.get("file"):
                info = media_info(os.path.join(DATA_DIR, "media", os.path.basename(o["file"])))
                if info and info["duration_s"]:
                    longest = max(longest, info["duration_s"] / max(0.05, float(o.get("speed") or 1)))
        return longest

    def start_intro(self, why, edge_t=None):
        sc = self.cfg.ui["scene_cfg"]
        name = sc.get("intro_scene")
        if not name or name not in self.cfg.ui["scenes"]:
            return
        secs = float(sc.get("intro_s") or 0) or self.scene_play_length(name) or 4.0
        secs = min(max(secs, 1.0), 30.0)
        delay = float(sc.get("intro_delay_s", 1.5))
        now = time.time()
        # the delay counts from the moment the LED actually changed (detection lags by ~1 s,
        # ~4 s when waking from sleep), but never start in the past: the panel must see it all
        self.intro_start = max(now, (edge_t or now) + delay)
        self.intro_until = self.intro_start + secs
        self.history.event("intro", f"{why}: '{name}' for {secs:.1f}s after {delay:.1f}s")

    def layout_rev(self):
        # changes when a scene is saved OR when a different scene starts showing (no disk writes)
        return f"{self.cfg.layout_rev}:{self.showing_scene()}"

    def public_state(self):
        defs = self.cfg.ui.get("metrics") or {}
        with self.lock:
            snap = self.snapshot
            fresh = self.agent_fresh()
            metrics = {}
            for name, d in defs.items():
                metrics[name] = {
                    "value": self.metrics.get(name) if fresh else None,
                    "label": d.get("label", name),
                    "unit": d.get("unit", ""),
                    "decimals": d.get("decimals", 0),
                    "mapped": bool(d.get("path")),
                }
            extras = {}
            if snap and fresh:
                extras["cpu_per_core"] = (snap.get("cpu") or {}).get("per_core") or []
            return {
                "ts": time.time(),
                "pc_on": self.pc_on(),
                "power_control": self.power.kind,
                "can_reset": self.power.can_reset,
                "power_busy": self.power.busy,
                "agent_ok": fresh,
                "agent_error": None if fresh else self.agent_error,
                "agent_age_s": round(time.time() - self.snapshot_ts, 1) if self.snapshot_ts else None,
                "hostname": (snap or {}).get("hostname"),
                "pc_uptime_s": (snap or {}).get("uptime_s") if fresh else None,
                "metrics": metrics,
                "extras": extras,
                "alerts": [{"name": n, "value": a["value"], "metric": a["rule"]["metric"]}
                           for n, a in self.alerts.active.items()],
                "layout_rev": self.layout_rev(),
                "scene": self.showing_scene(),
                "pc_state": self.pc_state,
                "preload": [n for n in {self.cfg.ui["scene_cfg"].get("intro_scene"),
                                        self.cfg.ui["scene_cfg"].get("saver_scene")} if n],
                "pixel_shift": bool(self.cfg.ui["scene_cfg"].get("pixel_shift")),
                "panel_uptime_s": round(time.time() - self.started),
            }

    # --- loops
    def _watch_loop(self):
        """
        Debounced power sense, 10 Hz. A steady LED for 1 s = on/off. 2+ changes within 4 s = asleep
        (ASUS boards blink the power LED in S3), which must not replay the intro every blink.
        """
        while not self.stopping.is_set():
            raw = self.power.sensed_on()
            now = time.time()
            if raw is None:
                self.pc_state = None
            else:
                self._samples.append((now, raw))
                while self._samples and now - self._samples[0][0] > 4.0:
                    self._samples.popleft()
                vals = [v for _, v in self._samples]
                changes = sum(1 for a, b in zip(vals, vals[1:]) if a != b)
                recent = [v for t, v in self._samples if now - t <= 1.0]
                new = self.pc_state
                if changes >= 2:
                    new = "sleep"
                elif recent and all(v == raw for v in recent) and (now - self._samples[0][0] >= 1.0 or self.pc_state is None):
                    new = "on" if raw else "off"
                if new != self.pc_state:
                    prev, self.pc_state = self.pc_state, new
                    if prev is not None:
                        self.history.event(f"pc_{new}", f"power LED (was {prev})")
                        if new == "on":
                            edge = next((t for (t, v), (_, pv) in zip(reversed(self._samples),
                                                                      list(reversed(self._samples))[1:])
                                         if v != pv), now)
                            self.start_intro("power on" if prev == "off" else "wake from sleep", edge)
                    self.wake.set()
            self.stopping.wait(0.1)

    def _poll_loop(self):
        while not self.stopping.is_set():
            pc = self.cfg.settings["pc"]
            if self.pc_state in ("off", "sleep"):
                self._set_snapshot(None, "PC is asleep" if self.pc_state == "sleep" else "PC is off")
                interval = float(pc.get("poll_off_s", 15))
            else:
                self._poll_once(pc)
                interval = float(pc.get("poll_s", 2))
            self.wake.wait(interval)
            self.wake.clear()

    def _poll_once(self, pc):
        url = f"http://{pc['host']}:{pc.get('port', 9876)}/stats"
        headers = {"X-Token": pc["token"]} if pc.get("token") else {}
        try:
            req = urllib.request.Request(url, headers=headers)
            with OPENER.open(req, timeout=float(pc.get("timeout_s", 1.5))) as r:
                snap = json.load(r)
            if not snap.get("ok"):
                raise ValueError(snap.get("error") or snap.get("reason") or "agent not ready")
            self._set_snapshot(snap, None)
        except urllib.error.HTTPError as e:
            self._set_snapshot(None, f"agent HTTP {e.code}" + (" (wrong token?)" if e.code == 401 else ""))
        except Exception as e:
            self._set_snapshot(None, f"{type(e).__name__}: {e}")

    def _set_snapshot(self, snap, err):
        ts = time.time()
        if snap is None:
            with self.lock:
                self.agent_error = err
            self.alerts.evaluate({}, ts)
            return
        metrics = compute_metrics(snap, self.cfg.ui.get("metrics") or {})
        with self.lock:
            self.snapshot, self.snapshot_ts, self.agent_error, self.metrics = snap, ts, None, metrics
        bid = snap.get("boot_id")
        if bid and bid != self.boot_id:
            if self.boot_id is not None:
                self.history.event("pc_boot", f"{snap.get('hostname', '')} booted")
            self.boot_id = bid
        self.history.add(metrics, ts)
        self.alerts.evaluate(metrics, ts)

    # --- history: the PC's disk when it's up, the Pi's RAM copy when it isn't
    def _agent_get(self, path, params, timeout=5.0):
        pc = self.cfg.settings["pc"]
        url = f"http://{pc['host']}:{pc.get('port', 9876)}{path}?{urlencode(params)}"
        headers = {"X-Token": pc["token"]} if pc.get("token") else {}
        with OPENER.open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
            return json.load(r)

    def history_query(self, metric, seconds, max_points=500):
        d = (self.cfg.ui.get("metrics") or {}).get(metric)
        if d is None:
            raise ValueError(f"unknown metric {metric!r}")
        with self.lock:
            pc_has_history = self.agent_fresh() and bool((self.snapshot or {}).get("history"))
        if d.get("path") and pc_has_history:
            try:
                h = self._agent_get("/history", {"path": d["path"], "range": int(seconds), "points": max_points})
                s, o = float(d.get("scale", 1)), float(d.get("offset", 0))
                pts = []
                for t, a, mn, mx in h.get("points", []):
                    lo, hi = sorted((mn * s + o, mx * s + o))  # a negative scale flips min/max
                    pts.append([t, round(a * s + o, 4), round(lo, 4), round(hi, 4)])
                return {"metric": metric, "bucket_s": h.get("bucket_s", 60), "points": pts, "source": "pc"}
            except Exception as e:
                log.warning("PC history unavailable, using RAM copy: %s", e)
        return self.history.ram_query(metric, seconds, max_points)

    # --- actions
    def notify(self, title, message, priority="default"):
        url = (self.cfg.settings.get("notify") or {}).get("ntfy_url")
        if not url:
            return False, "no ntfy_url configured"
        safe_title = title.encode("ascii", "replace").decode()  # HTTP headers are latin-1
        req = urllib.request.Request(url, data=message.encode("utf-8"), method="POST",
                                     headers={"Title": safe_title, "Priority": priority, "Tags": "computer"})
        try:
            with OPENER.open(req, timeout=8) as r:
                return True, f"HTTP {r.status}"
        except Exception as e:
            log.error("notify failed: %s", e)
            return False, str(e)

    def graceful_shutdown(self, reason):
        pc = self.cfg.settings["pc"]
        if not pc.get("ssh_user"):
            return False, "remote shutdown not set up (no ssh_user in settings)"
        key = self.cfg.path(pc.get("ssh_key", "ssh/id_ed25519"))
        known = self.cfg.path("ssh/known_hosts")
        cmd = ["ssh", "-i", key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
               "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=accept-new",
               "-o", f"UserKnownHostsFile={known}", f"{pc['ssh_user']}@{pc['host']}", "poweroff"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        except Exception as e:
            self.history.event("shutdown_failed", f"{reason}: {e}")
            return False, str(e)
        # The forced command on the PC ignores "poweroff" and runs systemctl poweroff itself.
        # The connection often dies mid-shutdown; that counts as success.
        ok = r.returncode == 0 or "closed by remote host" in r.stderr or "closed by" in r.stderr
        detail = (r.stderr or r.stdout).strip()[-300:]
        self.history.event("shutdown" if ok else "shutdown_failed", f"{reason}: {detail or 'ok'}")
        return ok, detail or "shutdown command sent"


# =========================================================================== http

class Handler(BaseHTTPRequestHandler):
    server_version = f"pilot-light/{VERSION}"
    LOCAL_GET = {"/api/state", "/api/layout", "/api/history"}  # display process, no login

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.client_address[0], fmt % args)

    @property
    def app(self):
        return self.server.app

    # --- responses
    def _send(self, code, body, ctype, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj, headers=None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8", headers)

    def _err(self, code, msg):
        self._json(code, {"ok": False, "error": msg})

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ValueError("request too large")
        raw = self.rfile.read(n) if n else b""
        return json.loads(raw or b"{}")

    def _is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _authed(self):
        c = cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except cookies.CookieError:
            return False
        m = c.get(SESSION_COOKIE)
        return bool(m) and check_session(self.app.cfg.settings["auth"]["secret"], m.value)

    # --- dispatch
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def _dispatch(self, method):
        u = urlparse(self.path)
        path, q = u.path, parse_qs(u.query)
        try:
            if method == "GET" and (path == "/" or path.startswith("/static/")):
                return self._static(path)
            # CSRF: browsers can't add custom headers cross-site without a preflight we never allow.
            if method != "GET" and self.headers.get("X-Panel") != "1":
                return self._err(403, "missing X-Panel header")
            if path == "/api/login" and method == "POST":
                return self.r_login(q)
            if path == "/api/session" and method == "GET":
                return self._json(200, {"authed": self._authed(), "version": VERSION,
                                        "password_set": bool(self.app.cfg.settings["auth"].get("password_hash"))})
            if not (method == "GET" and path in self.LOCAL_GET and self._is_local()):
                if not self.app.cfg.settings["auth"].get("password_hash"):
                    return self._err(403, "no password set: run 'panel_core.py set-password' on the Pi")
                if not self._authed():
                    return self._err(401, "login required")
            route = ROUTES.get((method, path))
            if route is None:
                return self._err(404, "not found")
            return route(self, q)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ValueError as e:
            self._err(400, str(e))
        except Exception as e:
            log.exception("error handling %s %s", method, path)
            self._err(500, f"{type(e).__name__}: {e}")

    def _static(self, path):
        name = "index.html" if path == "/" else os.path.basename(path)
        full = os.path.join(WEB_DIR, name)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or not os.path.isfile(full):
            return self._err(404, "not found")
        ctype = {"html": "text/html; charset=utf-8", "js": "text/javascript", "css": "text/css",
                 "svg": "image/svg+xml", "png": "image/png", "ico": "image/x-icon"}.get(name.rsplit(".", 1)[-1],
                                                                                         "application/octet-stream")
        with open(full, "rb") as f:
            self._send(200, f.read(), ctype)

    # --- routes
    def r_login(self, q):
        ip, now = self.client_address[0], time.time()
        count, first = self.app.login_fails.get(ip, (0, now))
        if now - first > 300:
            count, first = 0, now
        if count >= 5:
            return self._err(429, "too many attempts, wait 5 minutes")
        stored = self.app.cfg.settings["auth"].get("password_hash")
        if not stored:
            return self._err(403, "no password set: run 'panel_core.py set-password' on the Pi")
        if not check_password(str(self._body().get("password", "")), stored):
            self.app.login_fails[ip] = (count + 1, first)
            time.sleep(1)
            return self._err(401, "wrong password")
        self.app.login_fails.pop(ip, None)
        tok = make_session(self.app.cfg.settings["auth"]["secret"])
        self._json(200, {"ok": True}, headers={
            "Set-Cookie": f"{SESSION_COOKIE}={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_DAYS * 86400}"})

    def r_logout(self, q):
        self._json(200, {"ok": True}, headers={"Set-Cookie": f"{SESSION_COOKIE}=; Path=/; Max-Age=0"})

    def r_state(self, q):
        self._json(200, self.app.public_state())

    def r_layout_get(self, q):
        scenes = self.app.cfg.ui["scenes"]
        want = (q.get("scene") or [None])[0]
        resolved = (q.get("resolved") or ["0"])[0] == "1"
        sc = self.app.cfg.ui["scene_cfg"]
        if want is not None:  # the editor (raw) or the display preloading a scene (resolved)
            if want not in scenes:
                return self._err(404, f"no scene called {want!r}")
            lay = scenes[want]
            if resolved:
                lay = {**lay, "theme": resolve_theme(sc, lay.get("theme"))}
            return self._json(200, {"rev": self.app.layout_rev(), "scene": want, "layout": lay})
        name = self.app.showing_scene()  # the display asking what to show
        if name == BLANK_SCENE:
            base = scenes[sc["active"]]
            return self._json(200, {"rev": self.app.layout_rev(), "scene": name,
                                    "layout": {"size": base.get("size", [1024, 600]),
                                               "theme": resolve_theme(sc, base.get("theme")),
                                               "fps": 10, "widgets": []}})
        lay = scenes[name]
        self._json(200, {"rev": self.app.layout_rev(), "scene": name,
                         "layout": {**lay, "theme": resolve_theme(sc, lay.get("theme"))}})

    def r_themes(self, q):
        themes = load_themes()
        sc = self.app.cfg.ui["scene_cfg"]
        out = []
        for tid, t in themes.items():
            th = t["theme"]
            out.append({"id": tid, "title": t.get("title", tid), "description": t.get("description", ""),
                        "swatch": [th.get(k) for k in ("bg", "panel", "accent", "accent2", "fg", "crit") if th.get(k)],
                        "font": th.get("font_bold") or th.get("font") or ""})
        order = ["pilot", "tactical", "knight", "noir", "deco"]
        out.sort(key=lambda x: (order.index(x["id"]) if x["id"] in order else 99, x["title"]))
        self._json(200, {"themes": out, "current": sc.get("theme", "pilot"),
                         "overrides": sc.get("theme_overrides") or {},
                         "resolved": resolve_theme(sc)})

    def r_layout_put(self, q):
        body = self._body()
        lay = validate_layout(body.get("layout", body))
        name = validate_scene_name(body.get("scene") or self.app.cfg.ui["scene_cfg"]["active"])
        scenes = dict(self.app.cfg.ui["scenes"])
        scenes[name] = lay
        self.app.cfg.set_ui("scenes", scenes)
        self.app.history.event("config", f"scene '{name}' saved")
        self._json(200, {"ok": True, "scene": name, "rev": self.app.layout_rev()})

    def r_scenes_get(self, q):
        self._json(200, {"scenes": list(self.app.cfg.ui["scenes"]), "cfg": self.app.cfg.ui["scene_cfg"],
                         "showing": self.app.showing_scene()})

    def r_scenes_cfg_put(self, q):
        cfg = validate_scene_cfg(self._body(), self.app.cfg.ui["scenes"])
        self.app.cfg.set_ui("scene_cfg", cfg)
        self._json(200, {"ok": True, "showing": self.app.showing_scene()})

    def r_scenes_copy(self, q):
        body = self._body()
        scenes = dict(self.app.cfg.ui["scenes"])
        src = body.get("from")
        new = validate_scene_name(body.get("to"))
        if new in scenes:
            return self._err(409, f"scene {new!r} already exists")
        if src:
            if src not in scenes:
                return self._err(404, f"no scene called {src!r}")
            scenes[new] = json.loads(json.dumps(scenes[src]))
        else:  # blank scene, same size and theme as the active one
            base = scenes[self.app.cfg.ui["scene_cfg"]["active"]]
            scenes[new] = {"size": base.get("size", [1024, 600]), "fps": base.get("fps", 20),
                           "theme": dict(base.get("theme", {})), "widgets": []}
        self.app.cfg.set_ui("scenes", scenes)
        self._json(200, {"ok": True, "scene": new})

    def r_scenes_delete(self, q):
        name = self._body().get("name")
        scenes = dict(self.app.cfg.ui["scenes"])
        if name not in scenes:
            return self._err(404, f"no scene called {name!r}")
        if len(scenes) == 1:
            return self._err(400, "can't delete the last scene")
        del scenes[name]
        sc = dict(self.app.cfg.ui["scene_cfg"])
        if sc["active"] == name:
            sc["active"] = next(iter(scenes))
        sc["rotate"] = [r for r in sc.get("rotate", []) if r != name]
        for key in ("alert_scene", "intro_scene", "saver_scene"):
            if sc.get(key) == name:
                sc[key] = ""
        with self.app.cfg.lock:
            self.app.cfg.ui["scenes"] = scenes
            self.app.cfg.set_ui("scene_cfg", sc)
        self._json(200, {"ok": True})

    def r_intro_test(self, q):
        sc = self.app.cfg.ui["scene_cfg"]
        if not sc.get("intro_scene"):
            return self._err(400, "no intro scene set")
        if self.app.pc_on() is False:
            return self._err(409, "the PC is off, so the screen has no power: nothing to see")
        self.app.start_intro("preview from phone")
        secs = self.app.intro_until - self.app.intro_start
        self._json(200, {"ok": True, "message": f"Playing '{sc['intro_scene']}' for {secs:.1f}s after a {float(sc.get('intro_delay_s', 0)):.1f}s lead-in."})

    def _media_dir(self):
        d = os.path.join(DATA_DIR, "media")
        os.makedirs(d, exist_ok=True)
        return d

    def r_media_list(self, q):
        d = self._media_dir()
        items = []
        for n in sorted(os.listdir(d)):
            if n.lower().endswith(MEDIA_EXT) and not n.startswith("."):
                st = os.stat(os.path.join(d, n))
                info = {} if n.lower().endswith(FONT_EXT) else (media_info(os.path.join(d, n)) or {})
                items.append({"name": n, "size": st.st_size, "mtime": st.st_mtime,
                              "frames": info.get("frames"), "duration_s": info.get("duration_s"),
                              "dims": info.get("size")})
        self._json(200, items)

    def r_media_upload(self, q):
        name = media_name((q.get("name") or [""])[0])
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return self._err(400, "empty upload")
        if n > MEDIA_MAX_BYTES:
            return self._err(413, f"too big: {n // 1048576} MB (max {MEDIA_MAX_BYTES // 1048576} MB)")
        data = self.rfile.read(n)
        sig = data[:12]
        is_font = name.lower().endswith(FONT_EXT)
        ok_sig = (sig[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"true")) if is_font else (
            sig.startswith(b"GIF8") or sig.startswith(b"\x89PNG") or sig.startswith(b"\xff\xd8")
            or (sig[:4] == b"RIFF" and sig[8:12] == b"WEBP"))
        if not ok_sig:
            return self._err(400, "that isn't a valid font file" if is_font else "that isn't a GIF, PNG, JPEG or WebP file")
        d = self._media_dir()
        tmp = os.path.join(d, f".{name}.part")
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(d, name))
        self.app.cfg.layout_rev += 1  # make the display reload, in case the file replaced one in use
        self.app.history.event("media", f"uploaded {name} ({n // 1024} KB)")
        self._json(200, {"ok": True, "name": name})

    def r_media_delete(self, q):
        name = media_name(self._body().get("name"))
        path = os.path.join(self._media_dir(), name)
        if not os.path.exists(path):
            return self._err(404, "no such file")
        os.remove(path)
        self.app.history.event("media", f"deleted {name}")
        self._json(200, {"ok": True})

    def r_media_file(self, q):
        name = media_name((q.get("name") or [""])[0])
        path = os.path.join(self._media_dir(), name)
        if not os.path.isfile(path):
            return self._err(404, "no such file")
        ext = name.rsplit(".", 1)[-1].lower()
        ctype = {"gif": "image/gif", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                 "webp": "image/webp", "ttf": "font/ttf", "otf": "font/otf"}[ext]
        with open(path, "rb") as f:
            self._send(200, f.read(), ctype)

    def r_metrics_get(self, q):
        self._json(200, self.app.cfg.ui.get("metrics") or {})

    def r_metrics_put(self, q):
        m = validate_metrics(self._body())
        self.app.cfg.set_ui("metrics", m)
        with self.app.lock:  # remap the last snapshot right away
            if self.app.snapshot is not None:
                self.app.metrics = compute_metrics(self.app.snapshot, m)
        self.app.history.event("config", "metrics saved")
        self._json(200, {"ok": True})

    def r_alerts_get(self, q):
        self._json(200, self.app.cfg.ui.get("alerts") or [])

    def r_alerts_put(self, q):
        a = validate_alerts(self._body())
        self.app.cfg.set_ui("alerts", a)
        self.app.history.event("config", "alerts saved")
        self._json(200, {"ok": True})

    def r_sensors(self, q):
        with self.app.lock:
            snap = self.app.snapshot
            age = time.time() - self.app.snapshot_ts if self.app.snapshot_ts else None
        if snap is None:
            return self._json(200, {"age_s": None, "sensors": []})
        rows = [{"path": p, "value": v} for p, v in flatten(snap)
                if not p.startswith(("ts", "boot_id")) and p != "uptime_s"]
        self._json(200, {"age_s": round(age, 1) if age is not None else None, "sensors": rows})

    def r_history(self, q):
        metric = (q.get("metric") or [""])[0]
        if not metric:
            raise ValueError("metric required")
        self._json(200, self.app.history_query(metric, parse_range((q.get("range") or [""])[0])))

    def r_export(self, q):
        seconds = parse_range((q.get("range") or ["7d"])[0], 7 * 86400)
        metric = (q.get("metric") or [None])[0]
        names = [metric] if metric else list((self.app.cfg.ui.get("metrics") or {}).keys())
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time_utc", "unix_ts", "metric", "avg", "min", "max", "source"])
        for name in names:
            h = self.app.history_query(name, seconds, 0)
            for t, a, mn, mx in h["points"]:
                w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)), t, name, a, mn, mx, h["source"]])
        self._send(200, buf.getvalue().encode(), "text/csv; charset=utf-8",
                   {"Content-Disposition": f'attachment; filename="pilot-light-{metric or "all"}.csv"'})

    def r_events(self, q):
        self._json(200, self.app.history.events(int((q.get("limit") or ["100"])[0])))

    def r_widgets(self, q):
        cat = read_json(os.path.join(RUN_DIR, "widgets.json"), None)
        if cat is None:
            return self._err(503, "display not running (no widget catalog yet)")
        self._json(200, cat)

    def r_screen(self, q):
        req = os.path.join(RUN_DIR, "shot.request")
        png = os.path.join(RUN_DIR, "screen.png")
        t0 = time.time()
        with open(req, "w") as f:
            f.write(str(t0))
        fresh = False
        while time.time() - t0 < 4:
            try:
                if os.path.getmtime(png) >= t0 - 0.05:
                    fresh = True
                    break
            except OSError:
                pass
            time.sleep(0.1)
        if not os.path.exists(png):
            return self._err(503, "display not running")
        with open(png, "rb") as f:
            self._send(200, f.read(), "image/png", {"X-Fresh": "1" if fresh else "0"})

    def r_power_on(self, q):
        app = self.app
        if not app.power.can_press:
            return self._err(400, "no power control wired/configured")
        if app.pc_on() is True:
            return self._err(409, "PC is already on")
        try:
            app.power.press(long=False)
        except PowerBusy as e:
            return self._err(409, str(e))
        app.history.event("power_button", "short press (power on) from web")
        if app.pc_state is None:  # no sense wire: this press is the only power-on signal we get
            app.start_intro("remote power on")
        app.wake.set()
        self._json(200, {"ok": True, "message": "Power button pressed. Give it a few seconds."})

    def r_power_off(self, q):
        if self.app.pc_on() is False:
            return self._err(409, "PC is already off")
        ok, msg = self.app.graceful_shutdown("web")
        self._json(200 if ok else 502, {"ok": ok, "message": msg} if ok else {"ok": False, "error": msg})

    def r_power_force(self, q):
        if self._body().get("confirm") != "FORCE":
            return self._err(400, "send {\"confirm\": \"FORCE\"}")
        try:
            self.app.power.press(long=True)
        except PowerBusy as e:
            return self._err(409, str(e))
        except RuntimeError as e:
            return self._err(400, str(e))
        self.app.history.event("power_button", "long press (FORCE OFF) from web")
        self.app.wake.set()
        self._json(200, {"ok": True, "message": "Held power for a forced off."})

    def r_power_reset(self, q):
        if self._body().get("confirm") != "RESET":
            return self._err(400, "send {\"confirm\": \"RESET\"}")
        try:
            self.app.power.reset()
        except PowerBusy as e:
            return self._err(409, str(e))
        except RuntimeError as e:
            return self._err(400, str(e))
        self.app.history.event("reset_button", "reset from web")
        self._json(200, {"ok": True, "message": "Reset pressed."})

    def r_notify_test(self, q):
        ok, msg = self.app.notify("PC panel test", "If you can read this, alerts will reach you.")
        self._json(200 if ok else 502, {"ok": ok, "message": msg} if ok else {"ok": False, "error": msg})


ROUTES = {
    ("POST", "/api/logout"): Handler.r_logout,
    ("GET", "/api/state"): Handler.r_state,
    ("GET", "/api/layout"): Handler.r_layout_get,
    ("PUT", "/api/layout"): Handler.r_layout_put,
    ("GET", "/api/scenes"): Handler.r_scenes_get,
    ("PUT", "/api/scenes/config"): Handler.r_scenes_cfg_put,
    ("POST", "/api/scenes/copy"): Handler.r_scenes_copy,
    ("POST", "/api/scenes/delete"): Handler.r_scenes_delete,
    ("POST", "/api/scenes/intro-test"): Handler.r_intro_test,
    ("GET", "/api/themes"): Handler.r_themes,
    ("GET", "/api/media"): Handler.r_media_list,
    ("POST", "/api/media/upload"): Handler.r_media_upload,
    ("POST", "/api/media/delete"): Handler.r_media_delete,
    ("GET", "/api/media/file"): Handler.r_media_file,
    ("GET", "/api/metrics"): Handler.r_metrics_get,
    ("PUT", "/api/metrics"): Handler.r_metrics_put,
    ("GET", "/api/alerts"): Handler.r_alerts_get,
    ("PUT", "/api/alerts"): Handler.r_alerts_put,
    ("GET", "/api/sensors"): Handler.r_sensors,
    ("GET", "/api/history"): Handler.r_history,
    ("GET", "/api/export.csv"): Handler.r_export,
    ("GET", "/api/events"): Handler.r_events,
    ("GET", "/api/widgets"): Handler.r_widgets,
    ("GET", "/api/screen.png"): Handler.r_screen,
    ("POST", "/api/power/on"): Handler.r_power_on,
    ("POST", "/api/power/off"): Handler.r_power_off,
    ("POST", "/api/power/force"): Handler.r_power_force,
    ("POST", "/api/power/reset"): Handler.r_power_reset,
    ("POST", "/api/notify/test"): Handler.r_notify_test,
}


# =========================================================================== cli

def cmd_serve():
    os.makedirs(DATA_DIR, exist_ok=True)
    app = App()
    if not app.cfg.settings["auth"].get("password_hash"):
        log.warning("no web password set: the phone UI will refuse logins until you run set-password")
    app.start()
    lc = app.cfg.settings.get("listen", {})
    port = int(os.environ.get("PILOTLIGHT_PORT") or lc.get("port", 80))
    srv = ThreadingHTTPServer((lc.get("host", "0.0.0.0"), port), Handler)
    srv.daemon_threads = True
    srv.app = app

    def on_term(*_):
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_term)
    log.info("pilot-light core %s listening on %s:%s, data=%s", VERSION, lc.get("host", "0.0.0.0"), port, DATA_DIR)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
        log.info("stopped")


def cmd_configure():
    cfg = Config()
    s = cfg.settings

    def ask(prompt, cur):
        v = input(f"{prompt} [{'' if cur is None else cur}]: ").strip()
        return v if v else cur

    print("pilot-light setup. Enter keeps the value in brackets.\n")
    s["pc"]["host"] = ask("PC IP address or hostname (give the PC a fixed IP on your router)", s["pc"]["host"])
    s["pc"]["port"] = int(ask("PC agent port", s["pc"]["port"]))
    s["pc"]["token"] = ask("PC agent token (PILOTLIGHT_AGENT_TOKEN in ~/.config/pilot-light/env on the PC)", s["pc"]["token"])
    s["pc"]["ssh_user"] = ask("PC username for clean remote shutdown (blank = disabled)", s["pc"]["ssh_user"])
    print("GPIO numbers are BCM numbers, not physical pin numbers. For the BliKVM ATXA, take them from BliKVM's docs.")
    s["gpio"]["power_pin"] = int(ask("GPIO (BCM) driving the power button", s["gpio"]["power_pin"]))
    sense = ask("GPIO (BCM) for the PC-on sense (power LED) input ('none' = not wired)", s["gpio"]["sense_pin"])
    s["gpio"]["sense_pin"] = None if str(sense).lower() == "none" else int(sense)
    if s["gpio"]["sense_pin"] is not None:
        al = ask("Sense input is active-LOW (pin reads 0 while PC is on)? yes/no",
                 "yes" if s["gpio"].get("sense_active_low", True) else "no")
        s["gpio"]["sense_active_low"] = str(al).lower().startswith("y")
    reset = ask("GPIO (BCM) driving the reset button ('none' = not wired)", s["gpio"]["reset_pin"] or "none")
    s["gpio"]["reset_pin"] = None if str(reset).lower() == "none" else int(reset)
    s["notify"]["ntfy_url"] = ask("ntfy topic URL for phone alerts (blank = off), e.g. https://ntfy.sh/<long-random-name>",
                                  s["notify"]["ntfy_url"])
    cfg.save_settings()
    print(f"\nSaved {cfg.settings_path}. Restart: sudo systemctl restart pilot-light-core")


def cmd_set_password(from_stdin):
    cfg = Config()
    if from_stdin:
        pw = sys.stdin.readline().rstrip("\n")
    else:
        pw = getpass.getpass("New web UI password: ")
        if pw != getpass.getpass("Again: "):
            sys.exit("Passwords don't match.")
    if len(pw) < 8:
        sys.exit("Use at least 8 characters. This password can power your PC on and off.")
    cfg.settings["auth"]["password_hash"] = hash_password(pw)
    cfg.settings["auth"]["secret"] = secrets.token_hex(32)  # logs out every existing session
    cfg.save_settings()
    print("Password set. Restart the service to apply: sudo systemctl restart pilot-light-core")


def cmd_show_config():
    cfg = Config()
    s = json.loads(json.dumps(cfg.settings))
    s["auth"] = {"password_set": bool(s["auth"].get("password_hash"))}
    if s["pc"].get("token"):
        s["pc"]["token"] = s["pc"]["token"][:4] + "…"
    print(json.dumps({"data_dir": DATA_DIR, "settings": s}, indent=2, ensure_ascii=False))


def main():
    logging.basicConfig(level=os.environ.get("PILOTLIGHT_LOG", "INFO"), format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description="pilot-light core")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("serve")
    sub.add_parser("configure")
    sp = sub.add_parser("set-password")
    sp.add_argument("--stdin", action="store_true", help="read the password from stdin (scripts)")
    sub.add_parser("show-config")
    a = p.parse_args()
    if a.cmd in (None, "serve"):
        cmd_serve()
    elif a.cmd == "configure":
        cmd_configure()
    elif a.cmd == "set-password":
        cmd_set_password(a.stdin)
    elif a.cmd == "show-config":
        cmd_show_config()


if __name__ == "__main__":
    main()
