#!/usr/bin/env python3
"""
pilot-light-agent — serves this PC's sensor data as JSON for the Pi panel, and keeps the
long-term history on the PC's own disk.

Design goals:
  * Python stdlib only. Nothing to pip install, nothing to layer with rpm-ostree,
    nothing pacman will wipe on a SteamOS update.
  * Lives entirely in $HOME, so it survives Bazzite updates AND the move to SteamOS.
  * Samples on a background thread; HTTP requests just return the latest snapshot.
  * History: every numeric sensor, 1-minute avg/min/max, written once a minute to SQLite
    on the PC's NVMe. Hourly rollups for the long haul. It only runs while the PC is on,
    by definition, and the Pi's SD card never sees it.
  * Logs EVERY sensor, not just the ones the Pi currently shows: if you map your pump
    next month, its history from today is already there.
  * Degrades gracefully: missing sensors become null, never a crash.

Endpoints (all need X-Token if PILOTLIGHT_AGENT_TOKEN is set):
  GET /health
  GET /stats                                   latest snapshot
  GET /history?path=<p>&range=<sec>&points=N   [[ts, avg, min, max], ...]  (points=0: no downsampling)
  GET /history/paths                           every logged sensor path
  GET /export.csv?paths=a,b&range=<sec>        raw minute (or hour) rows

Config (environment, or ~/.config/pilot-light/env via the systemd unit):
  PILOTLIGHT_AGENT_BIND          default 0.0.0.0
  PILOTLIGHT_AGENT_PORT          default 9876
  PILOTLIGHT_AGENT_INTERVAL      seconds between samples, default 2
  PILOTLIGHT_AGENT_TOKEN         shared secret with the Pi
  PILOTLIGHT_AGENT_HISTORY       1 (default) or 0 to disable logging
  PILOTLIGHT_AGENT_HISTORY_DB    default ~/.local/share/pilot-light/history.db
  PILOTLIGHT_AGENT_MINUTE_DAYS   keep 1-minute rows this long (default 30)
  PILOTLIGHT_AGENT_HOUR_DAYS     keep hourly rows this long (default 1825 = 5 years)
"""

import csv
import glob
import hmac
import io
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "0.2.0"

BIND = os.environ.get("PILOTLIGHT_AGENT_BIND", "0.0.0.0")
PORT = int(os.environ.get("PILOTLIGHT_AGENT_PORT", "9876"))
INTERVAL = float(os.environ.get("PILOTLIGHT_AGENT_INTERVAL", "2"))
TOKEN = os.environ.get("PILOTLIGHT_AGENT_TOKEN", "")
HISTORY_ON = os.environ.get("PILOTLIGHT_AGENT_HISTORY", "1") not in ("0", "false", "no", "off")
HISTORY_DB = os.path.expanduser(os.environ.get("PILOTLIGHT_AGENT_HISTORY_DB", "~/.local/share/pilot-light/history.db"))
MINUTE_DAYS = float(os.environ.get("PILOTLIGHT_AGENT_MINUTE_DAYS", "30"))
HOUR_DAYS = float(os.environ.get("PILOTLIGHT_AGENT_HOUR_DAYS", "1825"))

# nvidia-smi fields we care about. Order matters: parsed positionally.
NVIDIA_FIELDS = [
    "name",
    "temperature.gpu",
    "utilization.gpu",
    "utilization.memory",
    "memory.used",
    "memory.total",
    "power.draw",
    "power.limit",
    "fan.speed",
    "clocks.gr",
    "clocks.mem",
]

# Numeric paths not worth logging: timestamps, counters that only grow, fixed totals/limits.
NO_LOG = re.compile(r"(^|/)(ts|uptime_s)$|(^|/|_)total$|power_limit$")


# --------------------------------------------------------------------------- helpers

def read(path):
    """Read a small sysfs/procfs file, return stripped text or None."""
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def num(text):
    """Parse nvidia-smi style numbers; '[N/A]', '' etc. become None."""
    if text is None:
        return None
    text = text.strip()
    try:
        return float(text)
    except ValueError:
        return None


def pct(used, total):
    if not total:
        return None
    return round(100.0 * used / total, 1)


def flatten(obj, prefix=""):
    """{'a': {'b': 1}} -> [('a/b', 1)]. Only numbers; bools and strings are skipped."""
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


# --------------------------------------------------------------------------- readers

def read_hwmon():
    """
    Every hwmon chip the kernel exposes: CPU (k10temp/coretemp), NVMe drives,
    motherboard (asusec / nct6798) fans and temps, etc.

    Returns {chip_name: {label: {"kind": "temp"|"fan"|..., "value": float}}}
    Units: temp °C, fan RPM, in V, curr A, power W.
    """
    scale = {"temp": 1000.0, "fan": 1.0, "in": 1000.0, "curr": 1000.0, "power": 1e6}
    chips = {}
    for d in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = read(os.path.join(d, "name")) or os.path.basename(d)
        sensors = {}
        files = glob.glob(os.path.join(d, "*_input")) + glob.glob(os.path.join(d, "power*_average"))
        for path in sorted(files):
            fname = os.path.basename(path)
            base = fname.rsplit("_", 1)[0]          # temp1, fan2, in0, power1
            kind = base.rstrip("0123456789")
            if kind not in scale:
                continue
            raw = read(path)
            try:
                value = int(raw) / scale[kind]
            except (TypeError, ValueError):
                continue
            label = read(os.path.join(d, base + "_label")) or base
            if label in sensors:                    # duplicate labels happen on Super I/O chips
                label = f"{label} ({base})"
            sensors[label] = {"kind": kind, "value": round(value, 2)}
        if sensors:
            key, i = name, 2
            while key in chips:                     # e.g. two nvme chips
                key, i = f"{name}_{i}", i + 1
            chips[key] = sensors
    return chips


def pick_cpu_temp(hwmon):
    """Best-guess single CPU temperature across AMD/Intel drivers."""
    prefs = [
        ("k10temp", ["Tctl", "Tdie", "Tccd1"]),     # AMD
        ("zenpower", ["Tdie", "Tctl"]),             # AMD, out-of-tree driver
        ("coretemp", ["Package id 0"]),             # Intel
    ]
    for chip, labels in prefs:
        for key, sensors in hwmon.items():
            if key.split("_")[0] != chip:
                continue
            for label in labels:
                if label in sensors:
                    return sensors[label]["value"]
            temps = [s["value"] for s in sensors.values() if s["kind"] == "temp"]
            if temps:
                return max(temps)
    return None


def read_cpu_times():
    """{ 'cpu': (idle, total), 'cpu0': (...), ... } from /proc/stat."""
    out = {}
    with open("/proc/stat") as f:
        for line in f:
            if not line.startswith("cpu"):
                break
            parts = line.split()
            vals = [int(v) for v in parts[1:]]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)   # idle + iowait
            total = sum(vals[:8])                                # guest is already in user
            out[parts[0]] = (idle, total)
    return out


def read_cpu_freqs():
    freqs = []
    for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"):
        v = read(p)
        if v and v.isdigit():
            freqs.append(int(v) / 1000.0)  # kHz -> MHz
    if not freqs:
        return None
    return {"avg_mhz": round(sum(freqs) / len(freqs)), "max_mhz": round(max(freqs))}


def read_meminfo():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, rest = line.split(":", 1)
            info[key] = int(rest.split()[0]) * 1024  # kB -> bytes
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", 0)
    swap_t = info.get("SwapTotal", 0)
    swap_f = info.get("SwapFree", 0)
    return {
        "total": total,
        "used": total - avail,
        "used_pct": pct(total - avail, total),
        "swap_total": swap_t,
        "swap_used": swap_t - swap_f,
        "swap_used_pct": pct(swap_t - swap_f, swap_t),
    }


def read_net_bytes():
    """Total rx/tx bytes over all non-loopback interfaces."""
    rx = tx = 0
    with open("/proc/net/dev") as f:
        for line in f.readlines()[2:]:
            iface, data = line.split(":", 1)
            if iface.strip() == "lo":
                continue
            cols = data.split()
            rx += int(cols[0])
            tx += int(cols[8])
    return rx, tx


def read_disk():
    # Bazzite/Fedora Atomic: /home -> /var/home. SteamOS: /home is its own partition.
    out = {}
    for label, path in (("root", "/"), ("home", os.path.expanduser("~"))):
        try:
            st = os.statvfs(path)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        out[label] = {"total": total, "used": total - free, "used_pct": pct(total - free, total)}
    return out


def read_nvidia(nvsmi):
    """One entry per NVIDIA GPU, or [] if nvidia-smi is missing/broken."""
    if not nvsmi:
        return []
    try:
        res = subprocess.run(
            [nvsmi, "--query-gpu=" + ",".join(NVIDIA_FIELDS), "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0:
        return []
    gpus = []
    for line in res.stdout.strip().splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) != len(NVIDIA_FIELDS):
            continue
        g = {"name": cols[0]}
        for field, raw in zip(NVIDIA_FIELDS[1:], cols[1:]):
            g[field.replace(".", "_")] = num(raw)
        g["memory_used_pct"] = pct(g["memory_used"] or 0, g["memory_total"])
        gpus.append(g)
    return gpus


# --------------------------------------------------------------------------- history

class Recorder:
    """
    1-minute buckets in RAM -> one SQLite transaction per minute on the PC's disk.
    Series paths are stored once in a lookup table so rows stay small.
    On a clean shutdown (systemd sends SIGTERM) the open minute is flushed too.
    """

    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS series (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL)")
        for t in ("m1", "h1"):
            self.db.execute(f"""CREATE TABLE IF NOT EXISTS {t} (
                series INTEGER NOT NULL, ts INTEGER NOT NULL, avg REAL, min REAL, max REAL,
                PRIMARY KEY (series, ts)) WITHOUT ROWID""")
        self.ids = dict(self.db.execute("SELECT path, id FROM series").fetchall())
        self.acc = {}
        self.bucket = None
        self.last_maint = 0.0

    def add(self, snap, ts):
        bucket = int(ts // 60) * 60
        with self.lock:
            if self.bucket is not None and bucket != self.bucket:
                self._write()
            self.bucket = bucket
            for p, v in flatten(snap):
                if NO_LOG.search(p):
                    continue
                a = self.acc.get(p)
                if a is None:
                    self.acc[p] = [v, v, v, 1]
                else:
                    a[0] += v
                    a[1] = min(a[1], v)
                    a[2] = max(a[2], v)
                    a[3] += 1
            if ts - self.last_maint >= 3600:
                self._maintain(ts)

    def _sid(self, path):
        sid = self.ids.get(path)
        if sid is None:
            sid = self.db.execute("INSERT INTO series(path) VALUES (?)", (path,)).lastrowid
            self.ids[path] = sid
        return sid

    def _write(self):
        if not self.acc or self.bucket is None:
            return
        try:
            self.db.execute("BEGIN")
            rows = [(self._sid(p), self.bucket, s / n, mn, mx) for p, (s, mn, mx, n) in self.acc.items()]
            self.db.executemany("INSERT OR REPLACE INTO m1 VALUES (?,?,?,?,?)", rows)
            self.db.execute("COMMIT")
        except sqlite3.Error as e:
            self.db.execute("ROLLBACK")
            print(f"history write failed: {e}", flush=True)
        self.acc = {}

    def _maintain(self, now):
        cur_hour = int(now // 3600) * 3600
        last = self.db.execute("SELECT MAX(ts) FROM h1").fetchone()[0]
        first = self.db.execute("SELECT MIN(ts) FROM m1").fetchone()[0]
        start = last if last is not None else first      # redo the last hour: idempotent
        if start is not None and start < cur_hour:
            self.db.execute(
                "INSERT OR REPLACE INTO h1 SELECT series, (ts/3600)*3600 AS t, AVG(avg), MIN(min), MAX(max) "
                "FROM m1 WHERE ts >= ? AND ts < ? GROUP BY series, t", (int(start // 3600) * 3600, cur_hour))
        self.db.execute("DELETE FROM m1 WHERE ts < ?", (now - MINUTE_DAYS * 86400,))
        self.db.execute("DELETE FROM h1 WHERE ts < ?", (now - HOUR_DAYS * 86400,))
        self.last_maint = now

    def flush(self):
        with self.lock:
            self._write()
            self.bucket = None

    def paths(self):
        with self.lock:
            return sorted(set(self.ids) | set(self.acc))

    def query(self, path, seconds, max_points=500):
        now = time.time()
        since = int(now - seconds)
        use_min = seconds <= MINUTE_DAYS * 86400
        base = 60 if use_min else 3600
        b = base if max_points <= 0 else max(base, (int(seconds / max_points) // base) * base)
        with self.lock:
            sid = self.ids.get(path)
            if sid is None:
                rows = []
            elif use_min:
                rows = self.db.execute(
                    f"SELECT (ts/{b})*{b} AS t, AVG(avg), MIN(min), MAX(max) FROM m1 "
                    "WHERE series = ? AND ts >= ? GROUP BY t ORDER BY t", (sid, since)).fetchall()
            else:
                # hourly rows, plus minute rows newer than the last rollup (the current hour)
                last_h = self.db.execute("SELECT MAX(ts) FROM h1 WHERE series = ?", (sid,)).fetchone()[0]
                m_from = max(since, last_h + 3600) if last_h is not None else since
                rows = self.db.execute(
                    f"SELECT (ts/{b})*{b} AS t, AVG(avg), MIN(min), MAX(max) FROM ("
                    "SELECT ts, avg, min, max FROM h1 WHERE series = ? AND ts >= ? "
                    "UNION ALL SELECT ts, avg, min, max FROM m1 WHERE series = ? AND ts >= ?"
                    ") GROUP BY t ORDER BY t", (sid, since, sid, m_from)).fetchall()
            open_bucket = None
            if use_min and self.bucket is not None and path in self.acc:
                s, mn, mx, n = self.acc[path]
                open_bucket = ((self.bucket // b) * b, s / n, mn, mx)
        pts = [[t, round(a, 3), round(mn, 3), round(mx, 3)] for t, a, mn, mx in rows]
        if open_bucket:
            t, a, mn, mx = open_bucket
            if pts and pts[-1][0] == t:
                p = pts[-1]
                pts[-1] = [t, round((p[1] + a) / 2, 3), min(p[2], mn), max(p[3], mx)]
            else:
                pts.append([t, round(a, 3), round(mn, 3), round(mx, 3)])
        return {"path": path, "bucket_s": b, "points": pts}


RECORDER = None


# --------------------------------------------------------------------------- sampler

class Sampler(threading.Thread):
    def __init__(self, interval):
        super().__init__(daemon=True)
        self.interval = interval
        self.lock = threading.Lock()
        self.snapshot = {"ok": False, "reason": "warming up"}
        self.nvsmi = shutil.which("nvidia-smi")
        self.boot_id = read("/proc/sys/kernel/random/boot_id")
        self.hostname = socket.gethostname()
        self._prev_cpu = None
        self._prev_net = None
        self._prev_t = None

    def get(self):
        with self.lock:
            return self.snapshot

    def run(self):
        while True:
            started = time.monotonic()
            try:
                snap = self.sample()
            except Exception as e:  # never let the thread die
                snap = {"ok": False, "error": repr(e), "ts": time.time()}
            with self.lock:
                self.snapshot = snap
            if RECORDER is not None and snap.get("ok") and self._prev_t is not None:
                try:
                    RECORDER.add(snap, snap["ts"])
                except Exception as e:
                    print(f"history: {e!r}", flush=True)
            time.sleep(max(0.1, self.interval - (time.monotonic() - started)))

    def sample(self):
        now = time.monotonic()

        # CPU load: delta of /proc/stat since last sample
        cpu_now = read_cpu_times()
        cpu_load, per_core = None, []
        if self._prev_cpu:
            for name, (idle, total) in cpu_now.items():
                p_idle, p_total = self._prev_cpu.get(name, (idle, total))
                d_total = total - p_total
                load = None if d_total <= 0 else round(100.0 * (1 - (idle - p_idle) / d_total), 1)
                if name == "cpu":
                    cpu_load = load
                else:
                    per_core.append(load)
        self._prev_cpu = cpu_now

        # Network rate
        rx, tx = read_net_bytes()
        net = {"rx_total": rx, "tx_total": tx, "rx_bps": None, "tx_bps": None}
        had_prev = self._prev_t is not None
        if self._prev_net and had_prev:
            dt = now - self._prev_t
            if dt > 0:
                net["rx_bps"] = round((rx - self._prev_net[0]) / dt)
                net["tx_bps"] = round((tx - self._prev_net[1]) / dt)
        self._prev_net = (rx, tx)
        self._prev_t = now

        hwmon = read_hwmon()
        gpus = read_nvidia(self.nvsmi)
        mem = read_meminfo()
        load1, load5, load15 = os.getloadavg()
        uptime = float((read("/proc/uptime") or "0").split()[0])
        gpu0 = gpus[0] if gpus else {}

        return {
            "ok": True,
            "agent": VERSION,
            "history": RECORDER is not None,
            "ts": time.time(),
            "hostname": self.hostname,
            "boot_id": self.boot_id,   # changes every boot: lets the Pi count sessions
            "uptime_s": round(uptime),
            # Flat, display-friendly numbers. The Pi widgets mostly read these.
            "summary": {
                "cpu_load": cpu_load,
                "cpu_temp": pick_cpu_temp(hwmon),
                "gpu_load": gpu0.get("utilization_gpu"),
                "gpu_temp": gpu0.get("temperature_gpu"),
                "gpu_power_w": gpu0.get("power_draw"),
                "gpu_mem_pct": gpu0.get("memory_used_pct"),
                "mem_pct": mem["used_pct"],
                "net_rx_bps": net["rx_bps"],
                "net_tx_bps": net["tx_bps"],
            },
            "cpu": {
                "load": cpu_load,
                "per_core": per_core,
                "freq": read_cpu_freqs(),
                "loadavg": [round(load1, 2), round(load5, 2), round(load15, 2)],
            },
            "memory": mem,
            "gpus": gpus,
            "disk": read_disk(),
            "net": net,
            "hwmon": hwmon,
        }


# --------------------------------------------------------------------------- http

SAMPLER = Sampler(INTERVAL)


def qint(q, key, default):
    try:
        return int(float((q.get(key) or [default])[0]))
    except (TypeError, ValueError):
        return default


class Handler(BaseHTTPRequestHandler):
    server_version = f"pilot-light-agent/{VERSION}"

    def log_message(self, *args):  # keep the journal quiet
        pass

    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode())

    def do_GET(self):
        if TOKEN and not hmac.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            return self._json(401, {"error": "bad or missing X-Token"})
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        q = parse_qs(u.query)
        if path == "/health":
            snap = SAMPLER.get()
            return self._json(200, {"ok": True, "agent": VERSION, "sampling": snap.get("ok", False),
                                    "history": RECORDER is not None})
        if path == "/stats":
            return self._json(200, SAMPLER.get())
        if path.startswith("/history") or path == "/export.csv":
            if RECORDER is None:
                return self._json(404, {"error": "history disabled (PILOTLIGHT_AGENT_HISTORY=0)"})
            if path == "/history/paths":
                return self._json(200, {"paths": RECORDER.paths()})
            seconds = max(60, qint(q, "range", 3600))
            if path == "/history":
                p = (q.get("path") or [""])[0]
                if not p:
                    return self._json(400, {"error": "path required"})
                return self._json(200, RECORDER.query(p, seconds, qint(q, "points", 500)))
            paths = [p for p in (q.get("paths") or [""])[0].split(",") if p]
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["time_utc", "unix_ts", "path", "avg", "min", "max"])
            for p in paths or RECORDER.paths():
                for t, a, mn, mx in RECORDER.query(p, seconds, 0)["points"]:
                    w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)), t, p, a, mn, mx])
            return self._send(200, buf.getvalue().encode(), "text/csv; charset=utf-8")
        return self._json(404, {"error": "not found",
                                "endpoints": ["/health", "/stats", "/history", "/history/paths", "/export.csv"]})


def main():
    global RECORDER
    if HISTORY_ON:
        RECORDER = Recorder(HISTORY_DB)
    SAMPLER.start()
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    server.daemon_threads = True

    def on_term(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_term)  # systemd stop / PC shutdown
    print(f"pilot-light-agent {VERSION} on {BIND}:{PORT}, sampling every {INTERVAL}s, "
          f"nvidia-smi: {SAMPLER.nvsmi or 'not found'}, history: {HISTORY_DB if RECORDER else 'off'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if RECORDER is not None:
            RECORDER.flush()  # keep the last partial minute before power-off
            print("history flushed", flush=True)


if __name__ == "__main__":
    main()
