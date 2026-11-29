"""Built-in widgets: value, gauge, bar, graph, clock, text, status, cores."""

import math
import time

import pygame
import pygame.gfxdraw

from pilot_widget import Widget, clamp, draw_arc, draw_poly, fit_text, mix, segment_polys

LEVELS = {
    "warn": {"type": "num", "default": None, "label": "Warn at"},
    "crit": {"type": "num", "default": None, "label": "Critical at"},
}


class Value(Widget):
    NAME = "value"
    TITLE = "Big number"
    DESCRIPTION = "Label plus one large value."
    OPTIONS = {
        "metric": {"type": "metric", "default": "cpu_temp"},
        "label": {"type": "str", "default": "", "label": "Label (blank = metric's)"},
        "color": {"type": "color", "default": "fg"},
        **LEVELS,
    }

    def draw(self, surf, t):
        r, ctx, o = self.rect, self.ctx, self.opts
        self.panel(surf)
        v = ctx.value(o["metric"])
        col = ctx.level_color(v, o["warn"], o["crit"], default=o["color"])
        lab = fit_text(ctx, ctx.label(o["metric"], o["label"]), r.w - 24, max(12, r.h // 7), "dim", label=True)
        surf.blit(lab, (r.x + 14, r.y + 10))
        num = fit_text(ctx, ctx.fmt(o["metric"]), r.w - 28, int(r.h * 0.5), col, bold=True)
        surf.blit(num, (r.right - 14 - num.get_width(), r.bottom - 8 - num.get_height()))


class Gauge(Widget):
    NAME = "gauge"
    TITLE = "Arc gauge"
    DESCRIPTION = "270° ring with the value in the middle and an optional second metric underneath."
    OPTIONS = {
        "metric": {"type": "metric", "default": "cpu_temp"},
        "label": {"type": "str", "default": ""},
        "sub": {"type": "metric", "default": "", "label": "Second metric (small)"},
        "min": {"type": "num", "default": 0},
        "max": {"type": "num", "default": 100},
        "color": {"type": "color", "default": "accent"},
        "thickness": {"type": "num", "default": 0.11, "label": "Ring thickness (0-0.3)"},
        **LEVELS,
    }

    def setup(self):
        r = self.rect
        self.cx, self.cy = r.centerx, r.centery + int(r.h * 0.04)
        self.r_out = min(r.w, r.h) * 0.43
        self.r_in = self.r_out * (1 - clamp(float(self.opts["thickness"]), 0.03, 0.3) * 2)
        self._segs = None

    def draw(self, surf, t):
        ctx, o = self.ctx, self.opts
        self.panel(surf)
        v = ctx.value(o["metric"])
        lo, hi = float(o["min"]), float(o["max"])
        col = ctx.level_color(v, o["warn"], o["crit"], default=o["color"])
        f = clamp((v - lo) / (hi - lo), 0.0, 1.0) if (v is not None and hi > lo) else 0.0
        if ctx.theme.get("gauge_style") == "segments":
            if self._segs is None:
                self._segs = segment_polys(self.cx, self.cy, self.r_out, self.r_in)
            lit = round(f * len(self._segs)) if v is not None else 0
            track = ctx.color("track")
            for i, poly in enumerate(self._segs):
                draw_poly(surf, col if i < lit else track, poly)
        else:
            draw_arc(surf, ctx.color("track"), self.cx, self.cy, self.r_out, self.r_in, 225, -45)
            if f > 0.005:
                draw_arc(surf, col, self.cx, self.cy, self.r_out, self.r_in, 225, 225 - 270 * f)
        if v is not None and hi > lo:
            # tick for the warn threshold
            if o["warn"] is not None:
                fw = clamp((float(o["warn"]) - lo) / (hi - lo), 0, 1)
                a = math.radians(225 - 270 * fw)
                p1 = (self.cx + (self.r_out + 4) * math.cos(a), self.cy - (self.r_out + 4) * math.sin(a))
                p2 = (self.cx + (self.r_in - 4) * math.cos(a), self.cy - (self.r_in - 4) * math.sin(a))
                pygame.draw.line(surf, ctx.color("warn"), p1, p2, 2)
        num = fit_text(ctx, ctx.fmt(o["metric"]), int(self.r_in * 1.6), int(self.r_in * 0.62), "fg", bold=True)
        surf.blit(num, num.get_rect(center=(self.cx, self.cy - self.r_in * 0.08)))
        lab = fit_text(ctx, ctx.label(o["metric"], o["label"]), int(self.r_in * 1.4),
                       max(12, int(self.r_in * 0.2)), "dim", label=True)
        surf.blit(lab, lab.get_rect(center=(self.cx, self.cy + self.r_in * 0.42)))
        if o["sub"]:
            sub = ctx.text(ctx.fmt(o["sub"]), max(11, int(self.r_in * 0.2)), col)
            surf.blit(sub, sub.get_rect(center=(self.cx, self.cy + self.r_out * 0.86)))


class Bar(Widget):
    NAME = "bar"
    TITLE = "Bar"
    DESCRIPTION = "Horizontal bar with label and value."
    OPTIONS = {
        "metric": {"type": "metric", "default": "cpu_load"},
        "label": {"type": "str", "default": ""},
        "min": {"type": "num", "default": 0},
        "max": {"type": "num", "default": 100},
        "color": {"type": "color", "default": "accent"},
        **LEVELS,
    }

    def draw(self, surf, t):
        r, ctx, o = self.rect, self.ctx, self.opts
        self.panel(surf, radius=10)
        pad = 10
        size = max(11, min(22, r.h // 3))
        lab = ctx.label_img(ctx.label(o["metric"], o["label"]), size, "dim")
        val = ctx.text(ctx.fmt(o["metric"]), size, "fg", bold=True)
        surf.blit(lab, (r.x + pad, r.y + pad // 2))
        surf.blit(val, (r.right - pad - val.get_width(), r.y + pad // 2))
        bar_h = max(4, r.h - lab.get_height() - pad * 2)
        track = pygame.Rect(r.x + pad, r.bottom - pad - bar_h, r.w - pad * 2, bar_h)
        v = ctx.value(o["metric"])
        lo, hi = float(o["min"]), float(o["max"])
        f = clamp((v - lo) / (hi - lo), 0, 1) if (v is not None and hi > lo) else 0.0
        col = ctx.level_color(v, o["warn"], o["crit"], o["color"])
        if ctx.theme.get("bar_style") == "segments":
            n = max(4, track.w // 12)
            sw = (track.w - (n - 1) * 3) / n
            lit = round(f * n) if v is not None else 0
            for i in range(n):
                seg = pygame.Rect(int(track.x + i * (sw + 3)), track.y, max(1, int(sw)), track.h)
                pygame.draw.rect(surf, col if i < lit else ctx.color("track"), seg)
        else:
            pygame.draw.rect(surf, ctx.color("track"), track, border_radius=bar_h // 2)
            if v is not None and hi > lo:
                fill = track.copy()
                fill.w = max(bar_h, int(track.w * f))
                pygame.draw.rect(surf, col, fill, border_radius=bar_h // 2)


class Graph(Widget):
    NAME = "graph"
    TITLE = "Graph"
    DESCRIPTION = "Line graph of the last N seconds (prefilled from the logger after restarts)."
    OPTIONS = {
        "metric": {"type": "metric", "default": "cpu_temp"},
        "label": {"type": "str", "default": ""},
        "window_s": {"type": "num", "default": 600, "label": "Window (seconds)"},
        "min": {"type": "num", "default": None, "label": "Y min (blank = auto)"},
        "max": {"type": "num", "default": None, "label": "Y max (blank = auto)"},
        "color": {"type": "color", "default": "accent"},
        "fill": {"type": "bool", "default": True},
    }

    def setup(self):
        if self.opts["metric"]:
            self.ctx.prefill_requests.add((self.opts["metric"], max(60, int(float(self.opts["window_s"])))))

    def draw(self, surf, t):
        r, ctx, o = self.rect, self.ctx, self.opts
        self.panel(surf)
        col = ctx.color(o["color"])
        lab = ctx.label_img(f"{ctx.label(o['metric'], o['label'])}  ·  {int(float(o['window_s']) // 60)} min", 14, "dim")
        surf.blit(lab, (r.x + 14, r.y + 10))
        cur = ctx.text(ctx.fmt(o["metric"]), 22, "fg", bold=True)
        surf.blit(cur, (r.right - 14 - cur.get_width(), r.y + 6))
        area = pygame.Rect(r.x + 14, r.y + 40, r.w - 28, r.h - 52)
        now = time.time()
        t0 = now - float(o["window_s"])
        pts = [(ts, v) for ts, v in ctx.history(o["metric"]) if ts >= t0]
        if len(pts) < 2:
            msg = ctx.text("collecting…", 14, "dim")
            surf.blit(msg, msg.get_rect(center=area.center))
            return
        vals = [v for _, v in pts]
        lo = float(o["min"]) if o["min"] is not None else min(vals)
        hi = float(o["max"]) if o["max"] is not None else max(vals)
        if hi - lo < 1e-6:
            lo, hi = lo - 1, hi + 1
        pad = (hi - lo) * 0.12
        lo, hi = lo - pad, hi + pad

        def xy(ts, v):
            return (area.x + (ts - t0) / (now - t0) * area.w,
                    area.bottom - (clamp(v, lo, hi) - lo) / (hi - lo) * area.h)

        line = [xy(ts, v) for ts, v in pts]
        for frac in (0.25, 0.5, 0.75):
            y = area.y + area.h * frac
            pygame.draw.line(surf, ctx.color("track"), (area.x, y), (area.right, y), 1)
        if o["fill"]:
            draw_poly(surf, mix(col, ctx.color("panel"), 0.78), [(line[0][0], area.bottom)] + line + [(line[-1][0], area.bottom)])
        pygame.draw.aalines(surf, col, False, line)
        pygame.draw.lines(surf, col, False, line, 2)
        x, y = line[-1]
        pygame.gfxdraw.filled_circle(surf, int(x), int(y), 4, col)
        hi_t = ctx.text(f"{max(vals):.1f}", 11, "dim")
        lo_t = ctx.text(f"{min(vals):.1f}", 11, "dim")
        surf.blit(hi_t, (area.x + 2, area.y))
        surf.blit(lo_t, (area.x + 2, area.bottom - lo_t.get_height()))


class Clock(Widget):
    NAME = "clock"
    TITLE = "Clock"
    OPTIONS = {
        "format": {"type": "str", "default": "%H:%M"},
        "date_format": {"type": "str", "default": "%a %d %b"},
        "color": {"type": "color", "default": "fg"},
        "panel": {"type": "bool", "default": False},
    }

    def draw(self, surf, t):
        r, ctx, o = self.rect, self.ctx, self.opts
        self.panel(surf)
        now = time.localtime()
        tm = fit_text(ctx, time.strftime(o["format"], now), int(r.w * 0.6), int(r.h * 0.8), o["color"], bold=True)
        surf.blit(tm, tm.get_rect(midright=(r.right - 8, r.centery)))
        if o["date_format"]:
            d = ctx.label_img(time.strftime(o["date_format"], now), max(11, r.h // 4), "dim")
            surf.blit(d, d.get_rect(midright=(r.right - 16 - tm.get_width(), r.centery + 2)))


class Text(Widget):
    NAME = "text"
    TITLE = "Text"
    OPTIONS = {
        "text": {"type": "str", "default": "O11D EVO XL"},
        "size": {"type": "num", "default": 28},
        "color": {"type": "color", "default": "fg"},
        "bold": {"type": "bool", "default": True},
        "align": {"type": "choice", "default": "left", "choices": ["left", "center", "right"]},
        "panel": {"type": "bool", "default": False},
    }

    def draw(self, surf, t):
        r, o = self.rect, self.opts
        self.panel(surf)
        img = fit_text(self.ctx, o["text"], r.w - 16, int(float(o["size"])), o["color"], o["bold"])
        rect = img.get_rect(centery=r.centery)
        if o["align"] == "center":
            rect.centerx = r.centerx
        elif o["align"] == "right":
            rect.right = r.right - 8
        else:
            rect.x = r.x + 8
        surf.blit(img, rect)


def _dur(s):
    if s is None:
        return ""
    s = int(s)
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


class Status(Widget):
    NAME = "status"
    TITLE = "Status line"
    DESCRIPTION = "PC power, agent link, uptime and any active alerts (blinking)."
    OPTIONS = {
        "title": {"type": "str", "default": "", "label": "Title (blank = PC hostname)"},
        "panel": {"type": "bool", "default": False},
    }

    def draw(self, surf, t):
        r, ctx, st = self.rect, self.ctx, self.ctx.state
        self.panel(surf)
        alerts = st.get("alerts") or []
        x = r.x + 6
        cy = r.centery
        if alerts:
            on = int(t * 2) % 2 == 0
            col = ctx.color("crit") if on else ctx.color("panel")
            pygame.gfxdraw.filled_circle(surf, x + 8, cy, 8, col)
            msg = "  ·  ".join(f"{a['name']} {ctx.fmt(a['metric'], a['value'])}" for a in alerts)
            img = fit_text(ctx, "ALERT  " + msg, r.w - 40, 22, "crit", bold=True)
            surf.blit(img, img.get_rect(midleft=(x + 26, cy)))
            return
        pc_on, agent = st.get("pc_on"), st.get("agent_ok")
        if agent:
            col, text = ctx.color("ok"), "ONLINE"
        elif pc_on:
            col, text = ctx.color("warn"), "NO DATA"
        elif pc_on is False:
            col, text = ctx.color("dim"), "OFF"
        else:
            col, text = ctx.color("dim"), "UNKNOWN"
        pulse = 6 + 2 * math.sin(t * 3) if agent else 7
        pygame.gfxdraw.filled_circle(surf, x + 8, cy, int(pulse), col)
        pygame.gfxdraw.aacircle(surf, x + 8, cy, int(pulse), col)
        title = self.opts["title"] or (st.get("hostname") or "PC").upper()
        a = ctx.text(title, 24, "fg", bold=True)
        surf.blit(a, a.get_rect(midleft=(x + 26, cy)))
        b = ctx.label_img(text, 15, col)
        bx = x + 40 + a.get_width()
        surf.blit(b, b.get_rect(midleft=(bx, cy + 1)))
        if agent and st.get("pc_uptime_s") is not None:
            c = ctx.text(f"up {_dur(st['pc_uptime_s'])}", 15, "dim")
            surf.blit(c, c.get_rect(midleft=(bx + b.get_width() + 14, cy + 1)))
        elif not agent and st.get("agent_error") and pc_on:
            c = fit_text(ctx, st["agent_error"], r.right - bx - b.get_width() - 20, 13, "dim")
            surf.blit(c, c.get_rect(midleft=(bx + b.get_width() + 14, cy + 1)))


class Cores(Widget):
    NAME = "cores"
    TITLE = "CPU threads"
    DESCRIPTION = "One bar per thread (24 on a 5900X)."
    OPTIONS = {
        "label": {"type": "str", "default": "THREADS"},
        "metric": {"type": "metric", "default": "cpu_load", "label": "Headline metric"},
        "color": {"type": "color", "default": "accent"},
        "hot": {"type": "color", "default": "accent2"},
    }

    def setup(self):
        self.smooth = []

    def draw(self, surf, t):
        r, ctx, o = self.rect, self.ctx, self.opts
        self.panel(surf)
        lab = ctx.label_img(o["label"], 14, "dim")
        surf.blit(lab, (r.x + 14, r.y + 10))
        if o["metric"]:
            head = ctx.text(ctx.fmt(o["metric"]), 22, "fg", bold=True)
            surf.blit(head, (r.right - 14 - head.get_width(), r.y + 6))
        cores = (ctx.state.get("extras") or {}).get("cpu_per_core") or []
        area = pygame.Rect(r.x + 14, r.y + 40, r.w - 28, r.h - 52)
        if not cores:
            msg = ctx.text("no data", 14, "dim")
            surf.blit(msg, msg.get_rect(center=area.center))
            return
        if len(self.smooth) != len(cores):
            self.smooth = [c or 0 for c in cores]
        n = len(cores)
        gap = 3
        bw = max(2, (area.w - gap * (n - 1)) / n)
        c1, c2, track = ctx.color(o["color"]), ctx.color(o["hot"]), ctx.color("track")
        for i, c in enumerate(cores):
            self.smooth[i] += ((c or 0) - self.smooth[i]) * 0.25
            v = clamp(self.smooth[i], 0, 100) / 100
            x = area.x + i * (bw + gap)
            rad = 3 if ctx.theme.get("panel_style", "round") == "round" else 0
            pygame.draw.rect(surf, track, (x, area.y, bw, area.h), border_radius=rad)
            hgt = max(3, int(area.h * v))
            pygame.draw.rect(surf, mix(c1, c2, v), (x, area.bottom - hgt, bw, hgt), border_radius=rad)
