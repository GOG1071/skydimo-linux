"""What each LED looks like: its colour, and the light effect over it.

The two are independent. `palette` gives every LED a colour (one colour, a
gradient along the strip, or a rainbow); an effect gives every LED a level in
0..1. A frame is colour times level.
"""

from __future__ import annotations

import numpy as np

from .colors import parse_color

COLOR_STYLES = ("solid", "gradient", "rainbow")
EFFECTS = ("static", "blink", "breathe", "sweep")

SWEEP_WIDTH = 0.25  # of the strip
# seconds for one cycle at effect_speed 1.0
PERIODS = {"blink": 1.0, "breathe": 4.0, "sweep": 2.5}


def parse_gradient(value) -> list[tuple[tuple[int, int, int], float]]:
    """Read [[colour, position 0..1], ...]; returned sorted by position."""
    try:
        stops = [(parse_color(c), float(p)) for c, p in value]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Cannot read gradient {value!r}: {exc}") from exc
    if len(stops) < 2 or not all(0.0 <= p <= 1.0 for _, p in stops):
        raise ValueError(
            "A gradient needs at least two [colour, position] stops, "
            'positions 0..1, e.g. [["red", 0], ["blue", 1]]'
        )
    return sorted(stops, key=lambda s: s[1])


def gradient_at(stops, positions) -> np.ndarray:
    """Colours of parsed `stops` at each position; float (n, 3) in 0..255."""
    at = [p for _, p in stops]
    return np.column_stack(
        [np.interp(positions, at, [c[k] for c, _ in stops]) for k in range(3)]
    )


def hsv_to_rgb(h: np.ndarray, s: float, v: np.ndarray) -> np.ndarray:
    """Vectorised HSV->RGB. h in 0..1, returns (n, 3) float 0..255."""
    h = np.asarray(h, dtype=np.float64) % 1.0
    v = np.asarray(v, dtype=np.float64)
    i = np.floor(h * 6.0)
    f = h * 6.0 - i
    p = v * (1.0 - s)
    q = v * (1.0 - s * f)
    t = v * (1.0 - s * (1.0 - f))
    i = i.astype(int) % 6
    out = np.empty((h.size, 3), dtype=np.float64)
    for idx, (r, g, b) in enumerate(
        [(v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q)]
    ):
        m = i == idx
        if m.any():
            out[m, 0] = np.broadcast_to(r, h.shape)[m]
            out[m, 1] = np.broadcast_to(g, h.shape)[m]
            out[m, 2] = np.broadcast_to(b, h.shape)[m]
    return out * 255.0


def palette(cfg: dict, leds: int) -> np.ndarray:
    """The configured colour of every LED, first to last; float (leds, 3)."""
    style = cfg["color_style"]
    if style == "solid":
        return np.tile(np.array(parse_color(cfg["color"]), float), (leds, 1))
    if style == "gradient":
        return gradient_at(parse_gradient(cfg["gradient"]),
                           np.linspace(0.0, 1.0, leds))
    if style == "rainbow":
        return hsv_to_rgb(np.arange(leds) / leds, 1.0, np.ones(leds))
    raise ValueError(
        f"unknown color_style {style!r}; use one of {', '.join(COLOR_STYLES)}"
    )


def effect_levels(effect: str, t: float, leds: int, speed: float = 1.0) -> np.ndarray:
    """Level of every LED, 0..1, `t` seconds into `effect`."""
    if effect == "static":
        return np.ones(leds)
    if effect not in PERIODS:
        raise ValueError(
            f"unknown effect {effect!r}; use one of {', '.join(EFFECTS)}"
        )
    phase = (t * speed / PERIODS[effect]) % 1.0
    if effect == "blink":
        return np.full(leds, 1.0 if phase < 0.5 else 0.0)
    if effect == "breathe":
        return np.full(leds, 0.5 - 0.5 * np.cos(2.0 * np.pi * phase))
    # sweep: a soft band that enters at the first LED and leaves past the last
    half = SWEEP_WIDTH / 2.0
    head = -half + phase * (1.0 + SWEEP_WIDTH)
    return np.clip(1.0 - np.abs(np.linspace(0.0, 1.0, leds) - head) / half, 0.0, 1.0)
