"""Bitrate -> resolution/framerate policy for camwall.

Pure Python, no GStreamer imports, so it can be unit tested anywhere.

Two things use the same numbers, which is what makes a small tile end up
encoded at roughly its own size:

* the per-viewer cap: a tile that needs W x H pixels at F fps gets at most
  W * H * F * bits_per_pixel bits/s (``cap_for_size``);
* the curve: given a bitrate, pick the largest resolution (source aspect,
  even dimensions, never above the source) whose bits-per-pixel is still at
  least ``bits_per_pixel`` (``Levels.index_for_bitrate``). Below the height
  floor only the framerate goes down.

The curve is quantised into small geometric steps (about 8 % in height by
default). Every caps change makes the hardware encoder re-initialise and
emit a key frame, so following every wiggle of the congestion controller
continuously would hurt more than it helps. ``StepGovernor`` adds
hysteresis per viewer: it steps down immediately, and steps up only once the
bitrate has exceeded the next step's threshold by a margin for a while.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction

FITS = ("letterbox", "stretch", "cut")


def even_floor(x: float) -> int:
    """Largest even integer <= x (at least 2)."""
    return max(2, int(math.floor(x)) // 2 * 2)


def even_round(x: float) -> int:
    """Nearest even integer to x (at least 2)."""
    return max(2, int(round(x / 2.0)) * 2)


@dataclass(frozen=True)
class Level:
    width: int
    height: int
    fps: Fraction          # frames per second actually encoded
    threshold: int         # minimum bitrate (bit/s) at which this level is used
    scaled: bool           # resolution differs from the source
    resampled: bool        # framerate differs from the source


class Levels:
    """The resolution/framerate steps available for one source.

    ``levels[0]`` is the full source; thresholds strictly decrease with the
    index. ``index_for_bitrate`` is the curve.
    """

    def __init__(self, src_w: int, src_h: int, src_fps: Fraction | None,
                 bits_per_pixel: float, min_height: int = 180,
                 min_fps: float = 5.0, step: float = 2 ** (-1 / 8),
                 fallback_fps: float = 20.0):
        if src_w <= 0 or src_h <= 0:
            raise ValueError("source size must be positive")
        if not (0.0 < step < 1.0):
            raise ValueError("step must be between 0 and 1")
        self.src_w, self.src_h = int(src_w), int(src_h)
        self.fps_known = bool(src_fps) and src_fps > 0
        self.src_fps = Fraction(src_fps) if self.fps_known else Fraction(fallback_fps).limit_denominator(1001)
        self.bpp = float(bits_per_pixel)
        aspect = self.src_w / self.src_h

        heights = [self.src_h]
        floor_h = min(int(min_height), self.src_h)
        h = float(self.src_h)
        while True:
            h *= step
            if h < floor_h:
                break
            heights.append(even_floor(h))
        if heights[-1] != floor_h and floor_h < self.src_h:
            heights.append(even_floor(floor_h))

        sizes: list[tuple[int, int]] = []
        for i, hh in enumerate(heights):
            if i == 0:
                w, hh2 = self.src_w, self.src_h
            else:
                hh2 = min(hh, self.src_h)
                w = min(even_round(hh2 * aspect), self.src_w)
            if not sizes or (w * hh2) < sizes[-1][0] * sizes[-1][1]:
                sizes.append((w, hh2))

        levels: list[Level] = []
        for i, (w, hh) in enumerate(sizes):
            levels.append(self._level(w, hh, self.src_fps, scaled=(i > 0), resampled=False))

        # Below the size floor, reduce framerate (only if the source framerate
        # is known: webrtcsink only inserts videorate in that case).
        if self.fps_known:
            fw, fh = sizes[-1]
            for factor in (Fraction(3, 4), Fraction(1, 2), Fraction(1, 3), Fraction(1, 4), Fraction(1, 6)):
                f = self.src_fps * factor
                if float(f) < float(min_fps):
                    break
                levels.append(self._level(fw, fh, f, scaled=len(sizes) > 1, resampled=True))
        self.levels = levels

    def _level(self, w: int, h: int, fps: Fraction, scaled: bool, resampled: bool) -> Level:
        thr = int(math.ceil(w * h * float(fps) * self.bpp))
        return Level(w, h, fps, thr, scaled, resampled)

    def __len__(self) -> int:
        return len(self.levels)

    def __getitem__(self, i: int) -> Level:
        return self.levels[i]

    def index_for_bitrate(self, bitrate: float) -> int:
        """The curve: best level whose threshold the bitrate meets."""
        for i, lv in enumerate(self.levels):
            if bitrate >= lv.threshold:
                return i
        return len(self.levels) - 1

    def for_bitrate(self, bitrate: float) -> Level:
        return self.levels[self.index_for_bitrate(bitrate)]

    def full_rate(self) -> int:
        """Bitrate at which the full source is used."""
        return self.levels[0].threshold


def needed_size(tile_w: float, tile_h: float, fit: str, src_w: int, src_h: int) -> tuple[int, int]:
    """Pixels of the source that a tile can actually show.

    letterbox: whole frame visible, scaled by the smaller ratio.
    cut / stretch: the frame fills the tile, scaled by the larger ratio
    (stretch is treated like cut: each axis needs at most that many pixels).
    Never above the source size.
    """
    if tile_w <= 0 or tile_h <= 0:
        return (2, 2)
    sx, sy = tile_w / src_w, tile_h / src_h
    scale = min(sx, sy) if fit == "letterbox" else max(sx, sy)
    scale = min(scale, 1.0)
    return (min(src_w, max(2, int(math.ceil(src_w * scale)))),
            min(src_h, max(2, int(math.ceil(src_h * scale)))))


def cap_for_size(w: int, h: int, fps: float, bits_per_pixel: float,
                 min_bitrate: int, max_bitrate: int) -> int:
    """Per-viewer bitrate cap for a needed display size."""
    cap = int(math.ceil(w * h * float(fps) * bits_per_pixel))
    return max(int(min_bitrate), min(int(max_bitrate), cap))


class StepGovernor:
    """Per-viewer hysteresis on top of ``Levels``.

    ``update`` takes the bitrate the congestion controller (already capped)
    allows and returns (level index, bitrate to give the encoder). The
    returned bitrate always maps back to the returned level through
    ``Levels.index_for_bitrate``, so the mitigation-caps handler, which has
    no viewer id, ends up choosing the same level.
    """

    def __init__(self, levels: Levels, up_margin: float = 0.15, up_hold: float = 4.0):
        self.levels = levels
        self.up_margin = up_margin
        self.up_hold = up_hold
        self.current: int | None = None
        self._up_since: float | None = None
        self._last_cap: int | None = None

    def update(self, bitrate: int, now: float, cap: int | None = None) -> tuple[int, int]:
        lv = self.levels
        raw = lv.index_for_bitrate(bitrate)
        cap_changed = cap is not None and cap != self._last_cap
        self._last_cap = cap
        if self.current is None or raw >= self.current or cap_changed:
            # first call, going down, or the tile size changed: follow at once
            if self.current is None or raw != self.current:
                self._up_since = None
            self.current = raw
        else:
            # The curve says a better level; only climb past a margin, after a hold.
            target = None
            for j in range(self.current):
                if bitrate >= lv[j].threshold * (1.0 + self.up_margin):
                    target = j
                    break
            if target is None:
                self._up_since = None
            else:
                if self._up_since is None:
                    self._up_since = now
                if now - self._up_since >= self.up_hold:
                    self.current = target
                    self._up_since = None
        out = int(bitrate)
        if self.current > 0:
            # stay strictly below the next better level's threshold
            out = min(out, lv[self.current - 1].threshold - 1)
        return self.current, out
