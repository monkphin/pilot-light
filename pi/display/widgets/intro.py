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
import os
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
        "style": {"type": "choice", "default": "theme", "choices": ["theme", "bolt", "searchlight"],
                  "label": "Animation (theme = whatever the theme picks)"},
        "emblem": {"type": "media", "default": "",
                   "label": "Searchlight emblem (PNG with transparency; projected as a silhouette)"},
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
        self._sky = None       # cached cloud layer (searchlight)
        self._sky_key = None
        self._emblem = None    # loaded emblem surface
        self._emblem_tried = False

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
        style = self.opts["style"]
        if style == "theme":
            style = self.ctx.theme.get("intro", "bolt")
        if style == "searchlight":
            return self._draw_searchlight(surf, t)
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
                spaced = " ".join(o["subtitle"]) if not ctx.theme.get("label_spacing") else o["subtitle"]
                sub = fit_text(ctx, spaced, int(r.w * 0.9), int(r.h * 0.04), mix(bg, c1, tf), label=True)
                surf.blit(sub, sub.get_rect(center=(r.centerx, r.y + r.h * 0.86)))

    # ================================================================ searchlight
    def _load_emblem(self):
        self._emblem_tried = True
        name = self.opts.get("emblem")
        if not name:
            return
        path = os.path.join(os.environ.get("PILOTLIGHT_DATA", "/var/lib/pilot-light"), "media", os.path.basename(name))
        try:
            img = pygame.image.load(path).convert_alpha()
        except Exception as e:
            print(f"surge: emblem {name}: {e}", flush=True)
            return
        # silhouette: keep the alpha, make every pixel black (a shadow cast into the beam)
        img.fill((0, 0, 0, 255), special_flags=pygame.BLEND_RGBA_MULT)
        self._emblem = img

    def _clouds(self, w, h, bg, cloud):
        key = (w, h, bg, cloud)
        if self._sky_key == key:
            return self._sky
        rnd = random.Random(7)
        sky = pygame.Surface((w * 2, h)).convert()  # twice as wide: it drifts sideways
        sky.fill(bg)
        for _ in range(140):
            x, y = rnd.uniform(0, w * 2), rnd.uniform(-h * 0.1, h * 0.75)
            rx, ry = rnd.uniform(60, 220), rnd.uniform(18, 60)
            f = rnd.uniform(0.25, 1.0)
            pygame.draw.ellipse(sky, mix(bg, cloud, f), (x - rx, y - ry, rx * 2, ry * 2))
        self._sky, self._sky_key = sky, key
        return sky

    def _draw_searchlight(self, surf, t):
        """
        Timeline: sky + clouds fade up, a beam swings in from the lower left, a light disc opens on
        the clouds with the emblem (if any) as a silhouette, title fades in, everything fades out.
        """
        ctx, o, r = self.ctx, self.opts, self.rect
        dur = max(1.5, float(o["duration_s"] or 3.5))
        e = (t - self.t0) / dur
        if e >= 1.0:
            return
        if not self._emblem_tried:
            self._load_emblem()
        bg = ctx.color("bg")
        c1 = ctx.color(o["color"])
        white = (255, 255, 255)
        warm = mix(c1, white, 0.55)
        fade = 1.0 - window(e, 0.82, 1.0)
        up = window(e, 0.0, 0.15)

        # sky: clouds lit a little by the beam, drifting
        cloud = mix(bg, mix(c1, (90, 90, 100), 0.6), 0.22)
        sky = self._clouds(r.w, r.h, bg, cloud)
        drift = int((t - self.t0) * 18) % r.w
        if up * fade > 0.02:
            surf.blit(sky, r.topleft, area=pygame.Rect(drift, 0, r.w, r.h))
            if up * fade < 0.98:  # fade the sky in/out by darkening toward bg
                veil = pygame.Surface((r.w, r.h)).convert()
                veil.fill(bg)
                veil.set_alpha(int(255 * (1 - up * fade)))
                surf.blit(veil, r.topleft)

        # beam: from below the bottom-left edge to the disc
        src = (r.x + r.w * 0.18, r.bottom + 20)
        target = (r.x + r.w * 0.58, r.y + r.h * 0.33)
        swing = ease_out(window(e, 0.06, 0.32))
        tx = src[0] + (target[0] - src[0]) * (0.55 + 0.45 * swing)
        ty = src[1] + (target[1] - src[1]) * (0.35 + 0.65 * swing)
        disc_r = r.h * 0.25 * ease_out(window(e, 0.22, 0.40))
        if swing > 0:
            ang = math.atan2(ty - src[1], tx - src[0])
            nx, ny = -math.sin(ang), math.cos(ang)
            for width, strength in ((1.0, 0.14), (0.65, 0.22), (0.35, 0.32)):
                hw = max(disc_r, r.h * 0.10) * width
                pts = [(src[0] + nx * 6, src[1] + ny * 6), (src[0] - nx * 6, src[1] - ny * 6),
                       (tx - nx * hw, ty - ny * hw), (tx + nx * hw, ty + ny * hw)]
                pygame.draw.polygon(surf, mix(bg, warm, strength * fade * swing), pts)

        # disc on the clouds, with soft rings
        if disc_r > 2:
            cx, cy = int(tx), int(ty)
            for grow, strength in ((1.35, 0.12), (1.18, 0.25), (1.07, 0.45)):
                rr = int(disc_r * grow)
                pygame.draw.ellipse(surf, mix(bg, warm, strength * fade),
                                    (cx - rr, cy - int(rr * 0.62), rr * 2, int(rr * 1.24)))
            rr = int(disc_r)
            disc = pygame.Rect(cx - rr, cy - int(rr * 0.62), rr * 2, int(rr * 1.24))
            pygame.draw.ellipse(surf, mix(bg, mix(warm, white, 0.35), fade), disc)
            if self._emblem is not None:
                em = self._emblem
                k = min(disc.w * 0.82 / em.get_width(), disc.h * 0.78 / em.get_height())
                sized = pygame.transform.smoothscale(em, (max(1, int(em.get_width() * k)),
                                                          max(1, int(em.get_height() * k))))
                if fade < 1:
                    sized.set_alpha(int(255 * fade))
                surf.blit(sized, sized.get_rect(center=disc.center))

        # title
        tf = window(e, 0.38, 0.55) * fade
        if tf > 0:
            title = o["title"] or (ctx.state.get("hostname") or "PC").upper()
            img = fit_text(ctx, title, int(r.w * 0.9), int(r.h * 0.11), mix(bg, ctx.color("fg"), tf), bold=True)
            surf.blit(img, img.get_rect(center=(r.centerx, r.y + r.h * 0.78)))
            if o["subtitle"]:
                sub = fit_text(ctx, o["subtitle"], int(r.w * 0.9), int(r.h * 0.045), mix(bg, c1, tf), label=True)
                surf.blit(sub, sub.get_rect(center=(r.centerx, r.y + r.h * 0.88)))
