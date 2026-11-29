"""
Widget plugin API for the pilot-light display.

A plugin is any .py file in display/widgets/ (built-ins) or <data dir>/widgets/ (yours).
Every Widget subclass with a NAME in it gets registered. Minimal example:

    from pilot_widget import Widget

    class Hello(Widget):
        NAME = "hello"
        TITLE = "Hello"
        OPTIONS = {"text": {"type": "str", "default": "hi"}}

        def draw(self, surf, t):
            self.panel(surf)
            img = self.ctx.text(self.opts["text"], 32, "fg", bold=True)
            surf.blit(img, img.get_rect(center=self.rect.center))

Option types the phone editor understands:
  metric  - pick one of your named metrics
  media   - pick an uploaded image/GIF (files live in <data dir>/media)
  str, num, bool
  color   - a theme key ("accent", "warn", ...) or "#rrggbb"
  choice  - needs "choices": [...]

ctx (self.ctx) gives you:
  ctx.value(name)         smoothed value (animates between polls) or None
  ctx.raw(name)           latest raw value or None
  ctx.fmt(name, v=None)   "54°C" / "312 W" / "—"
  ctx.label(name, override="")
  ctx.history(name)       deque of (wall_time, value), ~1/s, prefilled from the logger
  ctx.color(c)            theme key or hex -> (r, g, b)
  ctx.level_color(v, warn, crit, default="accent")
  ctx.text(str, size, color, bold=False) -> cached Surface
  ctx.state               full /api/state dict (pc_on, alerts, extras...)
"""

import math

import pygame
import pygame.gfxdraw


class Widget:
    NAME = None
    TITLE = ""
    DESCRIPTION = ""
    OPTIONS = {}
    BASE_OPTIONS = {
        "panel": {"type": "bool", "default": True, "label": "Panel background"},
        "show_when": {"type": "choice", "default": "always", "label": "Show when",
                      "choices": ["always", "pc_on", "no_data", "alert", "no_alert"]},
    }

    def __init__(self, ctx, rect, opts):
        self.ctx = ctx
        self.rect = pygame.Rect(rect)
        merged = {**self.BASE_OPTIONS, **self.OPTIONS}
        self.opts = {k: spec.get("default") for k, spec in merged.items()}
        self.opts.update({k: v for k, v in (opts or {}).items() if v is not None and v != ""})
        self.setup()

    # override these
    def setup(self):
        pass

    def update(self, dt, t):
        pass

    def on_show(self, t):
        """Called each time this widget's scene comes on screen (restart one-shot animations here)."""
        pass

    def prepare(self):
        """Called every loop, even while the screen is off: finish background loading here."""
        pass

    def draw(self, surf, t):
        raise NotImplementedError

    # helpers
    def visible(self):
        st = self.ctx.state
        mode = self.opts.get("show_when") or "always"
        alert = bool(st.get("alerts"))
        data = bool(st.get("agent_ok"))
        return {"always": True, "pc_on": data, "no_data": not data,
                "alert": alert, "no_alert": not alert}.get(mode, True)

    def panel(self, surf, radius=14):
        if self.opts.get("panel", True):
            pygame.draw.rect(surf, self.ctx.color("panel"), self.rect, border_radius=radius)

    @classmethod
    def describe(cls):
        return {"name": cls.NAME, "title": cls.TITLE or cls.NAME, "description": cls.DESCRIPTION,
                "options": {**cls.BASE_OPTIONS, **cls.OPTIONS}}


# ------------------------------------------------------------------ drawing helpers

def clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def lerp(a, b, f):
    return a + (b - a) * f


def lerp_color(c1, c2, f):
    f = clamp(f, 0.0, 1.0)
    return tuple(int(lerp(a, b, f)) for a, b in zip(c1, c2))


def mix(c1, c2, f):
    """Blend c1 toward c2 by f (fake transparency without per-pixel alpha, which is slow)."""
    return lerp_color(c1, c2, f)


def arc_points(cx, cy, r_out, r_in, a0, a1, step_deg=3.0):
    """Polygon for a thick arc. Angles in degrees, 0 = 3 o'clock, positive = counter-clockwise."""
    steps = max(2, int(abs(a1 - a0) / step_deg))
    outer, inner = [], []
    for i in range(steps + 1):
        a = math.radians(a0 + (a1 - a0) * i / steps)
        ca, sa = math.cos(a), math.sin(a)
        outer.append((cx + r_out * ca, cy - r_out * sa))
        inner.append((cx + r_in * ca, cy - r_in * sa))
    return outer + inner[::-1]


def draw_poly(surf, color, pts):
    if len(pts) < 3:
        return
    pygame.draw.polygon(surf, color, pts)
    pygame.gfxdraw.aapolygon(surf, [(int(x), int(y)) for x, y in pts], color)


def draw_arc(surf, color, cx, cy, r_out, r_in, a0, a1):
    if abs(a1 - a0) < 0.5:
        return
    draw_poly(surf, color, arc_points(cx, cy, r_out, r_in, a0, a1))
    # round caps
    rc = (r_out - r_in) / 2
    rm = (r_out + r_in) / 2
    for a in (a0, a1):
        x = cx + rm * math.cos(math.radians(a))
        y = cy - rm * math.sin(math.radians(a))
        pygame.gfxdraw.aacircle(surf, int(x), int(y), int(rc), color)
        pygame.gfxdraw.filled_circle(surf, int(x), int(y), int(rc), color)


def fit_text(ctx, text, max_w, size, color, bold=False, min_size=10):
    img = ctx.text(text, size, color, bold)
    while img.get_width() > max_w and size > min_size:
        size = int(size * 0.9)
        img = ctx.text(text, size, color, bold)
    return img
