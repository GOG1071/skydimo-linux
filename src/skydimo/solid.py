"""Solid colour: hold one colour on the strip, following config edits live."""

from __future__ import annotations

import time

import numpy as np

from . import config as cfgmod
from .colors import parse_color
from .device import Skydimo
from .render import Shaper

POLL = 0.1      # how often to look for a config edit
REFRESH = 1.0   # resend this often, so a power-cycled strip gets its colour back


def frame(cfg: dict) -> np.ndarray:
    """The shaped (leds, 3) frame for the configured colour."""
    leds = int(cfg["led_count"])
    rgb = np.tile(np.array(parse_color(cfg["color"]), dtype=np.float64), (leds, 1))
    # Same gamma and brightness as the other modes; nothing to smooth or boost.
    return Shaper(
        leds, brightness=cfg["brightness"], gamma=cfg["gamma"],
        saturation=1.0, smoothing=0.0,
    )(rgb)


def run(cfg: dict, stop_check=None) -> str | None:
    """Hold the colour. Returns "restart" on a structural config change."""
    try:
        pixels = frame(cfg)
    except ValueError as exc:
        raise SystemExit(str(exc))

    leds = int(cfg["led_count"])
    dev = Skydimo(
        port=None if cfg["port"] == "auto" else cfg["port"],
        leds=leds,
        color_order=cfg["color_order"],
        white_cal=cfg.get("white_cal"),
    )
    result = None
    try:
        dev.boost_brightness()
        print(f"Solid colour {cfg['color']} on {dev.port} ({leds} LEDs). "
              "Ctrl-C to stop.")
        last_mtime = cfgmod.mtime()
        next_send = 0.0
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
                    pixels = frame(new)
                    next_send = 0.0
                    cfg = new
                except ValueError as exc:
                    print(f"keeping the current colour: {exc}", flush=True)
            now = time.monotonic()
            if now >= next_send:
                dev.write(pixels)
                next_send = now + REFRESH
            time.sleep(POLL)
    except KeyboardInterrupt:
        pass
    finally:
        dev.close()
    return result
