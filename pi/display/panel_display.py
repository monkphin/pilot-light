#!/usr/bin/env python3
"""
pilot-light display — draws the layout on the 7" screen.

pygame straight onto KMS/DRM: no desktop, no browser. Pulls state from the core's
localhost API, so if this process crashes (a bad plugin, say) remote boot keeps working
and systemd restarts this.

  panel_display.py                       normal (fullscreen, kmsdrm)
  panel_display.py --windowed            on a desktop (Mac/Linux) for development
  panel_display.py --shot out.png --seconds 8   render headless, save a PNG, exit

The layout has a logical size (layout.size, default 1024x600). If the physical screen
differs (e.g. the 800x600 prototype panel) the frame is scaled to fit and letterboxed, so
you can develop the final layout on the prototype.

Environment: PILOTLIGHT_CORE (default http://127.0.0.1:80), PILOTLIGHT_RUN, PILOTLIGHT_DATA,
             PILOTLIGHT_SIZE (physical WxH; default: current HDMI mode on the Pi, else 1024x600),
             PILOTLIGHT_FONT / PILOTLIGHT_FONT_BOLD (TTF paths)
"""

import argparse
import collections
import glob
import importlib.util
import inspect
import json
import os
import sys
import threading
import time
import traceback
import urllib.request
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

ap = argparse.ArgumentParser()
ap.add_argument("--windowed", action="store_true")
ap.add_argument("--shot", help="render headless and save a PNG here")
ap.add_argument("--seconds", type=float, default=6.0, help="with --shot: how long to run first")
ARGS = ap.parse_args()

if ARGS.shot:
    os.environ["SDL_VIDEODRIVER"] = "dummy"
elif not ARGS.windowed:
    os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import pygame  # noqa: E402

from pilot_widget import Widget, fit_text  # noqa: E402

CORE = os.environ.get("PILOTLIGHT_CORE", "http://127.0.0.1:80").rstrip("/")
RUN_DIR = os.environ.get("PILOTLIGHT_RUN", "/run/pilot-light")
DATA_DIR = os.environ.get("PILOTLIGHT_DATA", "/var/lib/pilot-light")
SIZE_ENV = os.environ.get("PILOTLIGHT_SIZE")  # physical screen size; unset on the Pi = use the current HDMI mode
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
BLANK_SCENE = "__blank__"
# pixel shift: the whole picture moves a few pixels every 2 minutes, round a small square
SHIFTS = [(0, 0), (3, 0), (3, 3), (0, 3), (-3, 3), (-3, 0), (-3, -3), (0, -3), (3, -3)]

DEFAULT_THEME = {
    "bg": "#04070c", "panel": "#0c1320", "track": "#1a2436", "fg": "#e8eef8", "dim": "#7d8ba3",
    "accent": "#38bdf8", "accent2": "#a78bfa", "ok": "#34d399", "warn": "#fbbf24", "crit": "#f43f5e",
    "cold": "#38bdf8", "hot": "#f97316",
}
FONT_DIRS = [os.path.join(HERE, "fonts"), os.path.join(DATA_DIR, "fonts"), os.path.join(DATA_DIR, "media")]
FONT_KEYS = ("font", "font_bold", "font_label", "value_scale", "label_scale", "label_case",
             "label_prefix", "label_spacing")
FONT_REG = [os.environ.get("PILOTLIGHT_FONT"), "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/TTF/DejaVuSans.ttf", "/Library/Fonts/Arial Unicode.ttf"]
FONT_BOLD = [os.environ.get("PILOTLIGHT_FONT_BOLD"), "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
             "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"]


def first_existing(paths):
    for p in paths:
        if p and os.path.isfile(p):
            return p
    return None


def hex_rgb(s):
    s = s.lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


# ======================================================================== context

class Ctx:
    def __init__(self):
        self.state = {}
        self.theme = dict(DEFAULT_THEME)
        self._smooth = {}
        self._hist = collections.defaultdict(lambda: collections.deque(maxlen=3600))
        self._last_hist = 0.0
        self._fonts = {}
        self._text = collections.OrderedDict()
        self.font_reg = first_existing(FONT_REG)
        self.font_bold = first_existing(FONT_BOLD) or self.font_reg
        self.prefill_requests = set()

    # theme / colour
    def set_theme(self, theme):
        new = dict(DEFAULT_THEME)
        new.update(theme or {})
        if any(new.get(k) != self.theme.get(k) for k in FONT_KEYS):
            self._fonts.clear()   # fonts/label style changed: drop every cached glyph surface
            self._text.clear()
        self.theme = new

    def _font_path(self, role):
        name = self.theme.get({"regular": "font", "bold": "font_bold", "label": "font_label"}[role])
        if role == "label" and not name:
            name = self.theme.get("font_bold") or self.theme.get("font")
        if role == "bold" and not name:
            name = None
        if name:
            if os.path.isabs(name) and os.path.isfile(name):
                return name
            for d in FONT_DIRS:
                p = os.path.join(d, os.path.basename(name))
                if os.path.isfile(p):
                    return p
        return self.font_bold if role in ("bold", "label") else self.font_reg

    def color(self, c):
        if isinstance(c, (tuple, list)):
            return tuple(c[:3])
        c = self.theme.get(c, c) if c else self.theme["fg"]
        try:
            return hex_rgb(c)
        except (ValueError, AttributeError):
            return hex_rgb(self.theme["fg"])

    def level_color(self, v, warn=None, crit=None, default="accent", invert=False):
        if v is not None:
            if crit is not None and (v <= crit if invert else v >= crit):
                return self.color("crit")
            if warn is not None and (v <= warn if invert else v >= warn):
                return self.color("warn")
        return self.color(default)

    # text
    def font(self, size, bold=False, role=None):
        role = role or ("bold" if bold else "regular")
        key = (size, role)
        f = self._fonts.get(key)
        if f is None:
            path = self._font_path(role)
            f = pygame.font.Font(path, size)
            if role != "regular" and path is None:
                f.set_bold(True)
            self._fonts[key] = f
        return f

    def _cache(self, key, make):
        img = self._text.get(key)
        if img is None:
            img = make()
            self._text[key] = img
            if len(self._text) > 600:
                self._text.popitem(last=False)
        else:
            self._text.move_to_end(key)
        return img

    def text(self, s, size, color, bold=False):
        """Bold = the theme's value font (big numbers, titles), scaled by value_scale."""
        if bold:
            size = size * float(self.theme.get("value_scale", 1))
        size = max(6, int(size))
        rgb = self.color(color)
        return self._cache(("T", str(s), size, rgb, bold),
                           lambda: self.font(size, bold).render(str(s), True, rgb))

    def label_img(self, s, size, color="dim"):
        """A label in the theme's label style: font, case, prefix, letter spacing."""
        th = self.theme
        s = str(s)
        case = th.get("label_case", "upper")
        s = s.upper() if case == "upper" else s.lower() if case == "lower" else s
        s = (th.get("label_prefix") or "") + s
        size = max(6, int(size * float(th.get("label_scale", 1))))
        rgb = self.color(color)
        sp = int(th.get("label_spacing", 0) or 0)

        def make():
            f = self.font(size, role="label")
            if sp <= 0:
                return f.render(s, True, rgb)
            glyphs = [f.render(ch, True, rgb) for ch in s]
            w = sum(g.get_width() for g in glyphs) + sp * (len(glyphs) - 1)
            out = pygame.Surface((max(1, w), f.get_height()), pygame.SRCALPHA)
            x = 0
            for g in glyphs:
                out.blit(g, (x, 0))
                x += g.get_width() + sp
            return out
        return self._cache(("L", s, size, rgb, sp), make)

    # metrics
    def meta(self, name):
        return (self.state.get("metrics") or {}).get(name) or {}

    def raw(self, name):
        return self.meta(name).get("value")

    def value(self, name):
        return self._smooth.get(name)

    def label(self, name, override=""):
        return override or self.meta(name).get("label") or name or ""

    def fmt(self, name, v=None, unit=True):
        m = self.meta(name)
        v = self.value(name) if v is None else v
        if v is None:
            return "—"
        s = f"{v:.{int(m.get('decimals', 0))}f}"
        u = m.get("unit", "") if unit else ""
        if not u:
            return s
        return f"{s}{u}" if u in ("%", "°C", "°", "°F") else f"{s} {u}"

    def history(self, name):
        return self._hist[name]

    def prefill(self, name, points):
        h = self._hist[name]
        oldest = h[0][0] if h else time.time()
        older = sorted((t, v) for t, v in points if t < oldest - 30)
        for p in reversed(older):  # only ever prepend: live points stay in time order
            h.appendleft(p)

    def update(self, state, dt):
        self.state = state or {}
        k = min(1.0, dt * 6.0)
        now = time.time()
        metrics = self.state.get("metrics") or {}
        for name, m in metrics.items():
            v = m.get("value")
            if v is None:
                self._smooth[name] = None
                continue
            cur = self._smooth.get(name)
            self._smooth[name] = v if cur is None else cur + (v - cur) * k
        if now - self._last_hist >= 1.0:
            self._last_hist = now
            for name, m in metrics.items():
                if m.get("value") is not None:
                    self._hist[name].append((now, m["value"]))


# ======================================================================== theme surfaces

def build_background(ctx, size):
    """Static backdrop for the theme, drawn once and cached: grid / hex / sunburst / grime."""
    import math
    import random
    th = ctx.theme
    w, h = size
    surf = pygame.Surface(size).convert()
    bg = ctx.color("bg")
    surf.fill(bg)
    style = th.get("bg_style", "flat")
    k = float(th.get("bg_detail", 0.5))
    line = lambda f: tuple(int(a + (b - a) * f) for a, b in zip(bg, ctx.color("accent")))  # noqa: E731
    rnd = random.Random(42)
    if style == "grid":
        step = 32
        for i, x in enumerate(range(0, w, step)):
            pygame.draw.line(surf, line(k * (0.16 if i % 4 == 0 else 0.07)), (x, 0), (x, h))
        for i, y in enumerate(range(0, h, step)):
            pygame.draw.line(surf, line(k * (0.16 if i % 4 == 0 else 0.07)), (0, y), (w, y))
    elif style == "hex":
        r = 18
        dx, dy = r * math.sqrt(3), r * 1.5
        for row in range(int(h / dy) + 2):
            for col in range(int(w / dx) + 2):
                cx = col * dx + (dx / 2 if row % 2 else 0)
                cy = row * dy
                pts = [(cx + r * math.cos(math.radians(60 * i + 30)), cy + r * math.sin(math.radians(60 * i + 30)))
                       for i in range(6)]
                pygame.draw.polygon(surf, line(k * 0.1), pts, 1)
    elif style == "sunburst":
        cx, cy = w / 2, h * 1.15
        rays = 48
        for i in range(rays):
            a0 = math.pi + math.pi * i / rays
            a1 = a0 + math.pi / rays * 0.5
            far = max(w, h) * 1.6
            pts = [(cx, cy), (cx + far * math.cos(a0), cy + far * math.sin(a0)),
                   (cx + far * math.cos(a1), cy + far * math.sin(a1))]
            pygame.draw.polygon(surf, line(k * 0.09), pts)
        for y in (6, 10, h - 11, h - 7):  # deco rules top and bottom
            pygame.draw.line(surf, line(k * 0.5), (0, y), (w, y))
    elif style == "grime":
        dark = tuple(max(0, c - 6) for c in bg)
        for _ in range(int(900 * k)):  # mottling
            x, y = rnd.randrange(w), rnd.randrange(h)
            rr = rnd.randint(8, 60)
            f = rnd.uniform(0.0, 0.05) * k
            pygame.draw.circle(surf, line(f) if rnd.random() < 0.5 else dark, (x, y), rr)
        for _ in range(int(40 * k)):  # streaks / scratches
            x = rnd.randrange(w)
            pygame.draw.line(surf, line(k * 0.06), (x, rnd.randrange(h)), (x + rnd.randint(-30, 30), rnd.randrange(h)))
        for _ in range(int(2500 * k)):  # film grain specks
            v = rnd.choice((0.12, 0.2, -1))
            surf.set_at((rnd.randrange(w), rnd.randrange(h)), line(v * k) if v > 0 else (0, 0, 0))
    return surf


def build_overlay(ctx, size):
    """Multiply overlay: scanlines + vignette over everything. None when the theme has neither."""
    th = ctx.theme
    scan = float(th.get("scanlines", 0) or 0)
    vig = float(th.get("vignette", 0) or 0)
    if scan <= 0 and vig <= 0:
        return None
    w, h = size
    out = pygame.Surface(size).convert()
    out.fill((255, 255, 255))
    if vig > 0:
        sw, sh = 64, 38  # compute small, scale up smooth: fast even on a Zero
        small = pygame.Surface((sw, sh)).convert()
        for y in range(sh):
            for x in range(sw):
                dx, dy = (x + 0.5) / sw * 2 - 1, (y + 0.5) / sh * 2 - 1
                d = (dx * dx + dy * dy) ** 0.5 / 1.414
                f = max(0.0, (d - 0.35) / 0.65) ** 1.7
                v = int(255 * (1 - vig * 0.85 * f))
                small.set_at((x, y), (v, v, v))
        out = pygame.transform.smoothscale(small, size).convert()
    if scan > 0:
        lines = pygame.Surface(size).convert()
        lines.fill((255, 255, 255))
        v = int(255 * (1 - scan * 0.6))
        for y in range(0, h, 3):
            pygame.draw.line(lines, (v, v, v), (0, y), (w, y))
        out.blit(lines, (0, 0), special_flags=pygame.BLEND_MULT)
    return out


# ======================================================================== core link

class Fetcher(threading.Thread):
    """
    Polls /api/state 4x a second. Keeps the layout of the scene on screen AND of the preload
    scenes (intro, saver), so switching to them is instant: an intro GIF has to be decoded
    and waiting before the PC powers on, not start decoding when it does.
    """

    def __init__(self, ctx):
        super().__init__(daemon=True, name="fetcher")
        self.ctx = ctx
        self.lock = threading.Lock()
        self.state = {}
        self.layouts = {}
        self.cfg_rev = None
        self.ok = False
        self.error = "connecting…"

    def get_json(self, path, timeout=2.0):
        with OPENER.open(CORE + path, timeout=timeout) as r:
            return json.load(r)

    def run(self):
        while True:
            try:
                st = self.get_json("/api/state")
                cfg_rev = str(st.get("layout_rev", "")).split(":", 1)[0]
                showing = st.get("scene")
                wanted = [showing] + [p for p in st.get("preload", []) if p and p != showing]
                with self.lock:
                    have = dict(self.layouts) if cfg_rev == self.cfg_rev else {}
                for name in wanted:
                    if name and name not in have:
                        path = "/api/layout" if name == BLANK_SCENE else "/api/layout?resolved=1&scene=" + quote(name)
                        have[name] = self.get_json(path).get("layout")
                have = {k: v for k, v in have.items() if k in wanted}
                with self.lock:
                    self.state, self.layouts, self.cfg_rev = st, have, cfg_rev
                    self.ok, self.error = True, None
                for name, seconds in list(self.ctx.prefill_requests):
                    self.ctx.prefill_requests.discard((name, seconds))
                    try:
                        h = self.get_json(f"/api/history?metric={quote(name)}&range={int(seconds)}", timeout=5)
                        b = h.get("bucket_s", 60)
                        now = time.time()
                        # completed buckets only (the open one would sit in the future and zig-zag the line)
                        self.ctx.prefill(name, [(p[0] + b / 2, p[1]) for p in h.get("points", []) if p[0] + b <= now])
                    except Exception as e:
                        print(f"prefill {name} failed: {e}", flush=True)
            except Exception as e:
                with self.lock:
                    self.ok = False
                    self.error = f"core unreachable: {type(e).__name__}"
            time.sleep(0.25)

    def get(self):
        with self.lock:
            return self.state, dict(self.layouts), self.cfg_rev, self.ok, self.error


# ======================================================================== plugins

class Placeholder(Widget):
    NAME = "_placeholder"

    def __init__(self, ctx, rect, opts, message):
        self.message = message
        super().__init__(ctx, rect, opts)

    def draw(self, surf, t):
        pygame.draw.rect(surf, self.ctx.color("crit"), self.rect, width=2, border_radius=10)
        img = fit_text(self.ctx, self.message, self.rect.w - 16, 16, "crit")
        surf.blit(img, img.get_rect(center=self.rect.center))


def load_plugins():
    registry = {}
    files = sorted(glob.glob(os.path.join(HERE, "widgets", "*.py"))) + \
        sorted(glob.glob(os.path.join(DATA_DIR, "widgets", "*.py")))
    for path in files:
        modname = "pcw_" + os.path.splitext(os.path.basename(path))[0]
        try:
            spec = importlib.util.spec_from_file_location(modname, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:
            print(f"plugin {path} failed to load:\n{traceback.format_exc()}", flush=True)
            continue
        for _, obj in inspect.getmembers(mod, inspect.isclass):
            if issubclass(obj, Widget) and obj is not Widget and getattr(obj, "NAME", None) \
                    and not obj.NAME.startswith("_"):
                registry[obj.NAME] = obj
    return registry


def write_catalog(registry):
    os.makedirs(RUN_DIR, exist_ok=True)
    cat = sorted((cls.describe() for cls in registry.values()), key=lambda d: d["title"])
    tmp = os.path.join(RUN_DIR, "widgets.json.tmp")
    with open(tmp, "w") as f:
        json.dump(cat, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(RUN_DIR, "widgets.json"))


def build(ctx, registry, layout):
    widgets = []
    for w in (layout or {}).get("widgets", []):
        rect = (w.get("x", 0), w.get("y", 0), w.get("w", 100), w.get("h", 100))
        cls = registry.get(w.get("type"))
        try:
            if cls is None:
                widgets.append(Placeholder(ctx, rect, {}, f"unknown widget '{w.get('type')}'"))
            else:
                widgets.append(cls(ctx, rect, w.get("opts") or {}))
        except Exception as e:
            traceback.print_exc()
            widgets.append(Placeholder(ctx, rect, {}, f"{w.get('type')}: {e}"))
    return widgets


# ======================================================================== main loop

def main():
    pygame.display.init()
    pygame.font.init()
    kms = os.environ.get("SDL_VIDEODRIVER") == "kmsdrm"
    if SIZE_ENV:
        phys = tuple(int(x) for x in SIZE_ENV.lower().split("x"))
    else:
        phys = (0, 0) if kms else (1024, 600)   # (0, 0) = whatever mode HDMI is running
    screen = pygame.display.set_mode(phys, pygame.FULLSCREEN if kms else 0)
    W, H = screen.get_size()
    pygame.display.set_caption("pilot-light")
    pygame.mouse.set_visible(False)
    canvas = screen          # what widgets draw on; a separate surface when scaling or shifting
    logical = (W, H)

    ctx = Ctx()
    registry = load_plugins()
    write_catalog(registry)
    print(f"screen {W}x{H} driver={pygame.display.get_driver()} widgets={sorted(registry)}", flush=True)

    fetcher = Fetcher(ctx)
    fetcher.start()

    clock = pygame.time.Clock()
    built = {}               # scene -> {"rev", "layout", "widgets", "broken"}
    current = None
    theme_key, backdrop, overlay = None, None, None
    shot_req = os.path.join(RUN_DIR, "shot.request")
    shot_png = os.path.join(RUN_DIR, "screen.png")
    last_shot = 0.0
    t_start = time.monotonic()

    while True:
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT:
                return
        state, layouts, cfg_rev, ok, err = fetcher.get()

        # build the showing + preload scenes; widgets start loading (GIF decode etc.) right away
        for name, lay in layouts.items():
            b = built.get(name)
            if lay is not None and (b is None or b["rev"] != cfg_rev):
                built[name] = {"rev": cfg_rev, "layout": lay, "widgets": build(ctx, registry, lay), "broken": set()}
                if name == current:
                    current = None  # rebuilt under us: treat as a fresh switch
        for name in [n for n in built if n not in layouts]:
            del built[name]
        for b in built.values():  # finish background loads on the main thread, even while idle
            for w in b["widgets"]:
                try:
                    w.prepare()
                except Exception:
                    pass

        try:
            req_m = os.path.getmtime(shot_req)
        except OSError:
            req_m = 0.0
        want_shot = req_m > last_shot

        # PC off/asleep: the panel has no power. Idle cheaply, but keep checking 4x a second so
        # the intro starts on time.
        pc_on = state.get("pc_on")
        if pc_on is False and not want_shot and not ARGS.shot:
            clock.tick(4)
            continue

        showing = state.get("scene")
        lay_now = (built.get(current) or {}).get("layout") or {}
        fps = int(lay_now.get("fps", 20))
        dt = min(clock.tick(fps) / 1000.0, 0.1)
        t = time.monotonic() - t_start

        if showing in built and showing != current:
            current = showing
            lay_now = built[current]["layout"]
            ctx.set_theme(lay_now.get("theme"))
            theme_key = None  # rebuild backdrop/overlay for this scene's theme
            for w in built[current]["widgets"]:
                w.on_show(t)  # restart one-shot animations / GIFs from frame 0
            print(f"showing '{current}' ({len(built[current]['widgets'])} widgets)", flush=True)

        want_logical = tuple(int(v) for v in (lay_now.get("size") or (W, H)))
        shift = bool(state.get("pixel_shift"))
        need_sep = want_logical != (W, H) or shift
        if want_logical != logical or need_sep != (canvas is not screen):
            logical = want_logical
            canvas = pygame.Surface(logical).convert() if need_sep else screen

        key = (json.dumps(ctx.theme, sort_keys=True), logical)
        if key != theme_key:
            theme_key = key
            backdrop = build_background(ctx, logical)
            overlay = build_overlay(ctx, logical)
        canvas.blit(backdrop, (0, 0))
        cur = built.get(current)
        ctx.update(state, dt)
        for i, w in enumerate(cur["widgets"] if cur else []):
            try:
                if not w.visible():
                    continue
                w.update(dt, t)
                w.draw(canvas, t)
            except Exception as e:
                if i not in cur["broken"]:
                    cur["broken"].add(i)
                    traceback.print_exc()
                pygame.draw.rect(canvas, ctx.color("crit"), w.rect, width=2, border_radius=10)
                img = fit_text(ctx, f"{type(w).__name__}: {e}", w.rect.w - 12, 14, "crit")
                canvas.blit(img, (w.rect.x + 6, w.rect.y + 6))
        if overlay is not None:
            canvas.blit(overlay, (0, 0), special_flags=pygame.BLEND_MULT)
        if not ok:
            img = ctx.text(err or "core offline", 18, "crit", bold=True)
            r = img.get_rect(midbottom=(logical[0] // 2, logical[1] - 8))
            pygame.draw.rect(canvas, ctx.color("panel"), r.inflate(20, 10), border_radius=8)
            canvas.blit(img, r)
        if canvas is not screen:
            k = min(W / logical[0], H / logical[1])
            size = (int(logical[0] * k), int(logical[1] * k))
            dx, dy = SHIFTS[int(time.time() // 120) % len(SHIFTS)] if shift else (0, 0)
            screen.fill((0, 0, 0))
            frame = canvas if size == logical else pygame.transform.scale(canvas, size)
            screen.blit(frame, ((W - size[0]) // 2 + dx, (H - size[1]) // 2 + dy))
        pygame.display.flip()

        # live preview for the phone: core touches shot.request, we answer with screen.png
        if want_shot:
            last_shot = req_m
            tmp = os.path.join(RUN_DIR, "screen.tmp.png")
            pygame.image.save(canvas, tmp)  # the logical layout, unscaled
            os.replace(tmp, shot_png)

        if ARGS.shot and t >= ARGS.seconds:
            pygame.image.save(screen, ARGS.shot)  # what the physical screen shows
            print(f"saved {ARGS.shot}", flush=True)
            return


if __name__ == "__main__":
    main()
