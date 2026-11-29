"""
Image / animated GIF widget.

Upload files from the phone (Screen tab -> Media). They land in <data dir>/media/.
Animated GIF and WebP play at their own frame timings; PNG/JPG are static.

The Zero 2 W has 512 MB of RAM for everything, and a decoded full-screen frame is
1024 x 600 x 4 bytes = 2.4 MB. So frames are pre-scaled to the widget's size once, at load,
and if the whole animation won't fit in the RAM budget, frames are skipped evenly (the
timing stays right, it just gets choppier). 150 full-screen frames is about the limit
before that kicks in at the default budget.
"""

import math
import os
import threading

import pygame

from pilot_widget import Widget, fit_text

MEDIA_DIR = os.path.join(os.environ.get("PILOTLIGHT_DATA", "/var/lib/pilot-light"), "media")


class Media(Widget):
    NAME = "media"
    TITLE = "Image / GIF"
    DESCRIPTION = ("An uploaded GIF, WebP, PNG or JPG. Animated ones play. Size it 1024x600 at 0,0 "
                   "and it is the whole screen.")
    OPTIONS = {
        "file": {"type": "media", "default": ""},
        "fit": {"type": "choice", "default": "contain", "choices": ["contain", "cover", "stretch", "center"],
                "label": "Fit (contain = whole image, cover = fill and crop)"},
        "speed": {"type": "num", "default": 1.0, "label": "Speed (1 = as authored)"},
        "max_mb": {"type": "num", "default": 48, "label": "RAM budget, MB"},
        "panel": {"type": "bool", "default": False},
    }

    def setup(self):
        self.frames = []        # [(Surface, seconds)]
        self.raw = None         # decoded bytes waiting for the main thread to turn into Surfaces
        self.error = None
        self.note = None
        self.alpha = False
        self.offset = (0, 0)
        self.idx = 0
        self.acc = 0.0
        self.loading = bool(self.opts["file"])
        if self.loading:
            threading.Thread(target=self._load, daemon=True, name=f"media-{self.opts['file']}").start()

    # ------------------------------------------------------------------ loading (background thread)
    def _geometry(self, iw, ih):
        """-> (out_w, out_h, offset_x, offset_y, crop_box_or_None) for the chosen fit."""
        rw, rh = self.rect.w, self.rect.h
        fit = self.opts["fit"]
        if fit == "stretch":
            return rw, rh, 0, 0, None
        if fit == "cover":
            k = max(rw / iw, rh / ih)
            cw, ch = rw / k, rh / k
            x0, y0 = (iw - cw) / 2, (ih - ch) / 2
            return rw, rh, 0, 0, (int(x0), int(y0), int(x0 + cw), int(y0 + ch))
        if fit == "center":
            w, h = min(iw, rw), min(ih, rh)
            x0, y0 = (iw - w) // 2, (ih - h) // 2
            crop = None if (w, h) == (iw, ih) else (x0, y0, x0 + w, y0 + h)
            return w, h, (rw - w) // 2, (rh - h) // 2, crop
        k = min(rw / iw, rh / ih)  # contain
        w, h = max(1, int(iw * k)), max(1, int(ih * k))
        return w, h, (rw - w) // 2, (rh - h) // 2, None

    def _load(self):
        try:
            from PIL import Image, ImageSequence
        except ImportError:
            self.error = "Pillow missing: sudo apt install python3-pil"
            self.loading = False
            return
        path = os.path.join(MEDIA_DIR, os.path.basename(self.opts["file"]))
        try:
            im = Image.open(path)
            n = getattr(im, "n_frames", 1)
            fw, fh, ox, oy, crop = self._geometry(*im.size)
            budget = max(4.0, float(self.opts["max_mb"])) * 1024 * 1024
            every = max(1, math.ceil(n * fw * fh * 4 / budget))
            self.alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
            raw = []
            for i, frame in enumerate(ImageSequence.Iterator(im)):
                dur = (frame.info.get("duration") or im.info.get("duration") or 100) / 1000.0
                dur = max(0.02, dur)
                if i % every and raw:
                    raw[-1][2] += dur  # skipped frame: stretch the previous one so timing holds
                    continue
                f = frame.convert("RGBA")
                if crop:
                    f = f.crop(crop)
                if f.size != (fw, fh):
                    f = f.resize((fw, fh), Image.BILINEAR)
                raw.append([f.tobytes(), (fw, fh), dur])
            self.offset = (ox, oy)
            if every > 1:
                self.note = f"1 in {every} frames shown (RAM budget)"
            self.raw = raw
        except FileNotFoundError:
            self.error = f"missing file: {self.opts['file']}"
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self.loading = False

    # ------------------------------------------------------------------ main thread
    def on_show(self, t):
        self.idx, self.acc = 0, 0.0  # play from the first frame every time the scene appears

    def prepare(self):
        if self.raw is not None:  # Surfaces are made here, on the main thread, ahead of time
            raw, self.raw = self.raw, None
            out = []
            for data, size, dur in raw:
                surf = pygame.image.frombuffer(data, size, "RGBA")
                out.append((surf.convert_alpha() if self.alpha else surf.convert(), dur))
            self.frames = out

    def update(self, dt, t):
        self.prepare()
        if len(self.frames) > 1:
            self.acc += dt * max(0.05, float(self.opts["speed"]))
            while self.acc >= self.frames[self.idx][1]:
                self.acc -= self.frames[self.idx][1]
                self.idx = (self.idx + 1) % len(self.frames)

    def draw(self, surf, t):
        self.panel(surf)
        r = self.rect
        if self.frames:
            surf.blit(self.frames[self.idx][0], (r.x + self.offset[0], r.y + self.offset[1]))
            return
        if not self.opts["file"]:
            msg, col = "pick a file", "dim"
        elif self.error:
            msg, col = self.error, "crit"
        else:
            msg, col = "loading…", "dim"
        img = fit_text(self.ctx, msg, r.w - 16, 16, col)
        surf.blit(img, img.get_rect(center=r.center))
