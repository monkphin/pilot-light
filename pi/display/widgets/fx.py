"""Animated widgets: ambient particles and the coolant loop."""

import math
import random

import pygame
import pygame.gfxdraw

from pilot_widget import Widget, clamp, fit_text, lerp_color, mix


class Particles(Widget):
    NAME = "particles"
    TITLE = "Particles (background)"
    DESCRIPTION = "Slow drifting dots; speed and brightness follow a metric. Put it first so it's behind everything."
    OPTIONS = {
        "metric": {"type": "metric", "default": "gpu_load", "label": "Drives speed (0-100)"},
        "count": {"type": "num", "default": 40, "label": "Count (keep < 80 on a Zero 2 W)"},
        "color": {"type": "color", "default": "accent"},
        "panel": {"type": "bool", "default": False},
    }

    def setup(self):
        rnd = random.Random(7)
        self.p = []
        for _ in range(int(clamp(float(self.opts["count"]), 0, 200))):
            z = rnd.uniform(0.2, 1.0)  # depth: near ones are bigger, brighter, faster
            ang = rnd.uniform(0, math.tau)
            self.p.append([rnd.uniform(0, self.rect.w), rnd.uniform(0, self.rect.h),
                           math.cos(ang) * 14 * z, math.sin(ang) * 10 * z - 6 * z, z])

    def update(self, dt, t):
        v = self.ctx.value(self.opts["metric"]) if self.opts["metric"] else None
        speed = 0.35 + 2.2 * clamp((v or 0) / 100.0, 0, 1)
        w, h = self.rect.w, self.rect.h
        for p in self.p:
            p[0] = (p[0] + p[2] * dt * speed) % w
            p[1] = (p[1] + p[3] * dt * speed) % h

    def draw(self, surf, t):
        bg = self.ctx.color("bg")
        col = self.ctx.color(self.opts["color"])
        v = self.ctx.value(self.opts["metric"]) if self.opts["metric"] else None
        glow = 0.25 + 0.45 * clamp((v or 0) / 100.0, 0, 1)
        for x, y, _, _, z in self.p:
            c = mix(bg, col, glow * z)
            pygame.gfxdraw.filled_circle(surf, int(self.rect.x + x), int(self.rect.y + y), max(1, int(3 * z)), c)


def rounded_loop(rect, radius, step=3.0):
    """Evenly spaced points around a rounded rectangle, clockwise from the top-left straight."""
    x0, y0, x1, y1 = rect.left, rect.top, rect.right, rect.bottom
    r = min(radius, rect.w / 2, rect.h / 2)
    segs = []

    def line(ax, ay, bx, by):
        segs.append(("l", ax, ay, bx, by))

    def arc(cx, cy, a0):
        segs.append(("a", cx, cy, a0))

    line(x0 + r, y0, x1 - r, y0)
    arc(x1 - r, y0 + r, -90)
    line(x1, y0 + r, x1, y1 - r)
    arc(x1 - r, y1 - r, 0)
    line(x1 - r, y1, x0 + r, y1)
    arc(x0 + r, y1 - r, 90)
    line(x0, y1 - r, x0, y0 + r)
    arc(x0 + r, y0 + r, 180)
    pts = []
    for s in segs:
        if s[0] == "l":
            _, ax, ay, bx, by = s
            n = max(1, int(math.hypot(bx - ax, by - ay) / step))
            pts += [(ax + (bx - ax) * i / n, ay + (by - ay) * i / n) for i in range(n)]
        else:
            _, cx, cy, a0 = s
            n = max(1, int((math.pi / 2 * r) / step))
            for i in range(n):
                a = math.radians(a0 + 90 * i / n)
                pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


class Coolant(Widget):
    NAME = "coolant"
    TITLE = "Coolant loop"
    DESCRIPTION = ("Animated loop: bubble speed follows flow, colour follows coolant temp. "
                   "One temp (e.g. High Flow NEXT) or two (in/out, shows ΔT). Optional pump and heat rows.")
    OPTIONS = {
        "temp_in": {"type": "metric", "default": "water_temp", "label": "Coolant temp (or 'in')"},
        "temp_out": {"type": "metric", "default": "", "label": "Second temp ('out', optional)"},
        "flow": {"type": "metric", "default": "water_flow"},
        "pump": {"type": "metric", "default": "pump_rpm"},
        "heat": {"type": "metric", "default": "loop_heat", "label": "Heat / power (optional)"},
        "flow_max": {"type": "num", "default": 250, "label": "Flow value = full bubble speed"},
        "cold_at": {"type": "num", "default": 28, "label": "Fully 'cold' colour at °C"},
        "hot_at": {"type": "num", "default": 45, "label": "Fully 'hot' colour at °C"},
        "warn": {"type": "num", "default": 40, "label": "Coolant warn °C"},
        "crit": {"type": "num", "default": 48, "label": "Coolant critical °C"},
        "title": {"type": "str", "default": "LOOP"},
    }

    def setup(self):
        r = self.rect
        loop_w = int(r.w * 0.46)
        self.loop_rect = pygame.Rect(r.x + 22, r.y + 44, loop_w - 30, r.h - 66)
        self._rad = 34
        self.path = rounded_loop(self.loop_rect, self._rad)
        self.offset = 0.0
        self.text_x = r.x + loop_w + 8

    def _v(self, key):
        m = self.opts.get(key)
        return self.ctx.value(m) if m else None

    def update(self, dt, t):
        rad = 34 if self.ctx.theme.get("panel_style", "round") in ("round", "deco") else 10
        if rad != self._rad:  # keep the bubbles on the pipe when the theme changes its corners
            self._rad = rad
            self.path = rounded_loop(self.loop_rect, rad)
            self.offset %= len(self.path)
        f = clamp((self._v("flow") or 0) / max(1.0, float(self.opts["flow_max"])), 0, 1.5)
        self.offset = (self.offset + dt * (10 + 160 * f) / 3.0) % len(self.path)  # points/s (3 px each)

    def draw(self, surf, t):
        ctx, o, r = self.ctx, self.opts, self.rect
        self.panel(surf)
        tin, tout = self._v("temp_in"), self._v("temp_out")
        tref = tout if tout is not None else tin
        if tref is None:
            pipe_col = ctx.color("track")
        else:
            # 3 stops (cold -> ok -> hot): a straight blue->orange blend goes muddy grey in the middle
            f = clamp((tref - float(o["cold_at"])) / max(0.1, float(o["hot_at"]) - float(o["cold_at"])), 0, 1)
            if f < 0.5:
                pipe_col = lerp_color(ctx.color("cold"), ctx.color("ok"), f * 2)
            else:
                pipe_col = lerp_color(ctx.color("ok"), ctx.color("hot"), (f - 0.5) * 2)

        title = ctx.label_img(o["title"], 14, "dim")
        surf.blit(title, (r.x + 14, r.y + 10))

        # pipe
        rad = self._rad
        pygame.draw.rect(surf, mix(pipe_col, ctx.color("panel"), 0.6), self.loop_rect, width=14, border_radius=rad)
        pygame.draw.rect(surf, mix(pipe_col, ctx.color("panel"), 0.2), self.loop_rect, width=2, border_radius=rad)
        # bubbles
        n = len(self.path)
        flowing = (self._v("flow") or 0) > 0
        bubble = pipe_col if flowing else ctx.color("dim")
        cx, cy = self.loop_rect.center
        for k in range(0, n, 14):
            x, y = self.path[int(k + self.offset) % n]
            dx, dy = cx - x, cy - y
            d = math.hypot(dx, dy) or 1
            pygame.gfxdraw.filled_circle(surf, int(x + dx / d * 7), int(y + dy / d * 7), 3, bubble)

        # centre: ΔT with two sensors, otherwise the coolant temp itself
        two = o["temp_in"] and o["temp_out"]
        if two:
            centre = "—" if (tin is None or tout is None) else f"Δ{tout - tin:.1f}°"
            ccol = "fg"
        else:
            centre = ctx.fmt(o["temp_in"]) if o["temp_in"] else "—"
            ccol = ctx.level_color(tref, o["warn"], o["crit"], default="fg")
        mid = fit_text(ctx, centre, self.loop_rect.w - 50, 32, ccol, bold=True)
        surf.blit(mid, mid.get_rect(center=self.loop_rect.center))

        # readouts: only rows that are configured
        rows = []
        if two:
            rows.append(("IN", ctx.fmt(o["temp_in"]), "fg"))
            rows.append(("OUT", ctx.fmt(o["temp_out"]), ctx.level_color(tout, o["warn"], o["crit"], default="fg")))
        for key, label in (("flow", "FLOW"), ("pump", "PUMP"), ("heat", "HEAT")):
            if o.get(key):
                rows.append((label, ctx.fmt(o[key]), "fg"))
        if not rows:
            return
        y = r.y + 40
        row_h = (r.bottom - 14 - y) / max(len(rows), 3)
        y += ((r.bottom - 14 - y) - row_h * len(rows)) / 2
        for label, val, col in rows:
            lab = ctx.label_img(label, 13, "dim")
            surf.blit(lab, (self.text_x, y + row_h / 2 - lab.get_height() / 2))
            v = fit_text(ctx, val, r.right - self.text_x - 80, int(min(34, row_h * 0.7)), col, bold=True)
            surf.blit(v, (r.right - 16 - v.get_width(), y + row_h / 2 - v.get_height() / 2))
            y += row_h
