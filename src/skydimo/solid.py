"""Solid colour mode: the configured colour and effect, following edits live."""

from __future__ import annotations

import time

import numpy as np

from . import config as cfgmod
from .device import Skydimo
from .paint import effect_levels, palette
from .render import Shaper

POLL = 0.1        # how often to look for a config edit
REFRESH = 1.0     # static: resend this often, so a power-cycled strip recovers
ANIMATE = 1 / 20  # seconds per frame of a moving effect; WLED manages ~18/s


def renderer(cfg: dict):
    """A function of time giving the shaped (leds, 3) frame.

    Raises ValueError for an unreadable colour or effect setting.
    """
    leds = int(cfg["led_count"])
    colors = palette(cfg, leds)
    effect = cfg["effect"]
    speed = float(cfg["effect_speed"])
    effect_levels(effect, 0.0, leds, speed)  # reject a bad name up front
    # Same gamma and brightness as the other modes; nothing to smooth or boost.
    shaper = Shaper(
        leds, brightness=cfg["brightness"], gamma=cfg["gamma"],
        saturation=1.0, smoothing=0.0,
    )

    def render(t: float) -> np.ndarray:
        return shaper(colors * effect_levels(effect, t, leds, speed)[:, None])

    return render


def run(cfg: dict, stop_check=None) -> str | None:
    """Drive the strip. Returns "restart" on a structural config change."""
    try:
        render = renderer(cfg)
    except ValueError as exc:
        raise SystemExit(str(exc))

    leds = int(cfg["led_count"])
    dev = Skydimo(
        port=None if cfg["port"] == "auto" else cfg["port"],
        leds=leds,
        color_order=cfg["color_order"],
        white_cal=cfg.get("white_cal"),
        reconnect=True,
    )
    result = None
    try:
        dev.boost_brightness()
        print(f"Solid colour mode ({cfg['color_style']}, {cfg['effect']}) on "
              f"{dev.port} ({leds} LEDs). Ctrl-C to stop.")
        last_mtime = cfgmod.mtime()
        next_send = 0.0
        started = time.monotonic()
        while True:
            if stop_check is not None and stop_check():
                break
            m = cfgmod.mtime()
            if m != last_mtime:
                last_mtime = m
                new = cfgmod.load()
                if any(new.get(k) != cfg.get(k) for k in cfgmod.STRUCTURAL):
                    result = "restart"
                    break
                try:
                    render = renderer(new)
                    next_send = 0.0
                    cfg = new
                except ValueError as exc:
                    print(f"keeping the current settings: {exc}", flush=True)
            now = time.monotonic()
            animated = cfg["effect"] != "static"
            if animated or now >= next_send:
                dev.write(render(now - started))
                next_send = now + min(REFRESH, dev.refresh or REFRESH)
            time.sleep(ANIMATE if animated else POLL)
    except KeyboardInterrupt:
        pass
    finally:
        dev.close()
    return result
