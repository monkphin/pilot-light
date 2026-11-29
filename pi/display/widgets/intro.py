"""
Surge: a procedural power-on animation, so the intro works before you've made a GIF.

Timeline (scaled to duration_s, default 3.5 s):
  0.00-0.10  CRT switch-on: a hot line stretches across the middle, then opens vertically
  0.08-0.70  lightning bolt slams in (overshoot + shake), arcs crackle off it, shockwave ring
  0.30-0.85  title + subtitle fade in under the bolt
  0.80-1.00  everything fades back to the background, ready for the main scene

Everything is drawn with solid colours blended toward the background (no per-pixel alpha),
which keeps it smooth on a Pi Zero 2 W.
"""

import math
import random

import pygame
import pygame.gfxdraw

from pilot_widget import Widget, clamp, draw_poly, fit_text, mix

# classic bolt glyph, normalised 0..1
BOLT = [(0.58, 0.00), (0.12, 0.56), (0.44, 0.56), (0.32, 1.00), (0.88, 0.40), (0.55, 0.40), (0.72, 0.00)]


def ease_out(x):
    x = clamp(x, 0.0, 1.0)
    return 1 - (1 - x) ** 3


def ease_out_back(x, k=1.9):
    x = clamp(x, 0.0, 1.0) - 1
    return 1 + (k + 1) * x ** 3 + k * x ** 2


def window(e, a, b):
    """0 before a, ramps 0->1 between a and b, 1 after."""
    return clamp((e - a) / max(1e-6, b - a), 0.0, 1.0)


class Surge(Widget):
    NAME = "surge"
    TITLE = "Power-on surge (intro)"
    DESCRIPTION = ("Built-in power-on animation: CRT line, lightning bolt, arcs, shockwave, title. "
                   "Restarts every time its scene comes on. Make it full screen in your intro scene.")
    OPTIONS = {
        "title": {"type": "str", "default": "", "label": "Title (blank = PC hostname)"},
        "subtitle": {"type": "str", "default": "SYSTEM ONLINE"},
        "color": {"type": "color", "default": "accent"},
        "color2": {"type": "color", "default": "accent2", "label": "Arc colour"},
        "duration_s": {"type": "num", "default": 3.5, "label": "Length (seconds)"},
        "panel": {"type": "bool", "default": False},
    }

    def setup(self):
        self.t0 = None
        self.rng = random.Random()
        self.arcs = []
        self.arc_t = -1.0

    def on_show(self, t):
        self.t0 = t
        self.arc_t = -1.0

    # ---------------------------------------------------------------- geometry
    def _bolt_points(self, scale, shake):
        r = self.rect
        h = r.h * 0.46 * scale
        w = h * 0.62
        cx, cy = r.centerx + shake[0], r.y + r.h * 0.40 + shake[1]
        return [(cx + (x - 0.5) * w, cy + (y - 0.5) * h) for x, y in BOLT]

    def _make_arcs(self, pts):
        r = self.rect
        arcs = []
        for _ in range(self.rng.randint(3, 6)):
            sx, sy = self.rng.choice(pts)
            ang = self.rng.uniform(0, math.tau)
            length = self.rng.uniform(r.h * 0.18, r.h * 0.55)
            ex, ey = sx + math.cos(ang) * length, sy + math.sin(ang) * length
            n = self.rng.randint(5, 9)
            line = [(sx, sy)]
            for i in range(1, n):
                f = i / n
                jit = length * 0.12
                line.append((sx + (ex - sx) * f + self.rng.uniform(-jit, jit),
                             sy + (ey - sy) * f + self.rng.uniform(-jit, jit)))
            line.append((ex, ey))
            arcs.append(line)
        return arcs

    # ---------------------------------------------------------------- draw
    def draw(self, surf, t):
        if self.t0 is None:
            self.t0 = t
        ctx, o, r = self.ctx, self.opts, self.rect
        dur = max(1.0, float(o["duration_s"] or 3.5))
        e = (t - self.t0) / dur  # 0..1 over the whole animation
        if e >= 1.0:
            return
        bg = ctx.color("bg")
        c1, c2 = ctx.color(o["color"]), ctx.color(o["color2"])
        white = (255, 255, 255)
        fade = 1.0 - window(e, 0.80, 1.0)  # global fade-out

        # 1. CRT switch-on
        if e < 0.12:
            f = window(e, 0.0, 0.10)
            lw = int(r.w * ease_out(min(1.0, f * 1.6)))
            lh = max(2, int(r.h * 0.5 * max(0.0, f - 0.6) / 0.4))
            line = pygame.Rect(0, 0, lw, lh)
            line.center = r.center
            pygame.draw.rect(surf, mix(bg, mix(c1, white, 0.7), 1 - window(e, 0.08, 0.12)), line)

        # 2. bolt
        if e >= 0.08:
            k = ease_out_back(window(e, 0.08, 0.22))
            shake_amt = r.h * 0.015 * (1 - window(e, 0.10, 0.30))
            shake = (self.rng.uniform(-shake_amt, shake_amt), self.rng.uniform(-shake_amt, shake_amt))
            pts = self._bolt_points(0.6 + 0.4 * k, shake)
            flash = 1 - window(e, 0.10, 0.25)  # starts white-hot, settles to the accent colour
            body = mix(bg, mix(c1, white, 0.75 * flash), fade)
            # glow: a few expanded, darker copies behind it
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2  # bbox centre, so the glow sits evenly
            for grow, strength in ((1.18, 0.18), (1.09, 0.32)):
                glow = [(cx + (x - cx) * grow, cy + (y - cy) * grow) for x, y in pts]
                draw_poly(surf, mix(bg, c1, strength * fade), glow)
            draw_poly(surf, body, pts)

            # 3. arcs: re-randomised every 60 ms while the surge is "live"
            if e < 0.70:
                if t - self.arc_t > 0.06:
                    self.arc_t = t
                    self.arcs = self._make_arcs(pts)
                live = 1 - window(e, 0.45, 0.70)
                for line in self.arcs:
                    col = mix(bg, mix(c2, white, 0.35 * self.rng.random()), live * fade)
                    pygame.draw.lines(surf, col, False, line, 2)
                    pygame.draw.aalines(surf, mix(bg, white, 0.6 * live * fade), False, line)

            # 4. shockwave ring
            sw = window(e, 0.10, 0.45)
            if 0 < sw < 1:
                rad = int(r.h * 0.12 + sw * max(r.w, r.h) * 0.75)
                col = mix(bg, c1, (1 - sw) * 0.8 * fade)
                pygame.draw.circle(surf, col, (int(cx), int(cy)), rad, max(2, int(6 * (1 - sw))))

        # 5. text
        tf = window(e, 0.30, 0.50) * fade
        if tf > 0:
            title = o["title"] or (ctx.state.get("hostname") or "PC").upper()
            img = fit_text(ctx, title, int(r.w * 0.9), int(r.h * 0.11), mix(bg, ctx.color("fg"), tf), bold=True)
            surf.blit(img, img.get_rect(center=(r.centerx, r.y + r.h * 0.76)))
            if o["subtitle"]:
                spaced = " ".join(o["subtitle"])  # letter-spaced
                sub = fit_text(ctx, spaced, int(r.w * 0.9), int(r.h * 0.04), mix(bg, c1, tf), bold=True)
                surf.blit(sub, sub.get_rect(center=(r.centerx, r.y + r.h * 0.86)))
