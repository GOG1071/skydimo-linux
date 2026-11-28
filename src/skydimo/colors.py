"""Colour names and parsing, shared by the CLI, the engine and the GUI."""

from __future__ import annotations

COLORS = {
    "red": (255, 0, 0), "green": (0, 255, 0), "blue": (0, 0, 255),
    "white": (255, 255, 255), "warm": (255, 170, 90), "cool": (200, 220, 255),
    "yellow": (255, 220, 0), "orange": (255, 110, 0), "purple": (160, 0, 255),
    "pink": (255, 60, 140), "cyan": (0, 220, 255), "off": (0, 0, 0),
}


def parse_color(text: str) -> tuple[int, int, int]:
    """Read a name, #rrggbb or r,g,b. Raises ValueError for anything else."""
    t = str(text).strip().lower()
    if t in COLORS:
        return COLORS[t]
    h = t.lstrip("#")
    if len(h) == 6 and all(c in "0123456789abcdef" for c in h):
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    if "," in t:
        parts = [p.strip() for p in t.split(",")]
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            v = [max(0, min(255, int(p))) for p in parts]
            return (v[0], v[1], v[2])
    raise ValueError(
        f"Cannot read colour {text!r}. Use a name ({', '.join(sorted(COLORS))}), "
        "#rrggbb, or r,g,b."
    )
