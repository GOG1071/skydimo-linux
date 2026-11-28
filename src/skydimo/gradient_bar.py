"""A draggable gradient editor: a colour bar with one round handle per stop."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, GObject, Graphene, Gsk, Gtk  # noqa: E402

from .paint import gradient_at  # noqa: E402

RADIUS = 11      # handle radius, px
HIT = 14         # how close a press must be to grab a handle, px
BAR_HEIGHT = 12
HEIGHT = 34


def _rgba(color, alpha: float = 1.0) -> Gdk.RGBA:
    out = Gdk.RGBA()
    out.red, out.green, out.blue = (v / 255.0 for v in color)
    out.alpha = alpha
    return out


def _rect(x, y, w, h) -> Graphene.Rect:
    return Graphene.Rect().init(x, y, w, h)


def _push_round(snapshot, rect, radius) -> None:
    clip = Gsk.RoundedRect()
    # not chained: the value init_from_rect returns clips everything away
    clip.init_from_rect(rect, radius)
    snapshot.push_rounded_clip(clip)


class GradientBar(Gtk.Widget):
    """Stops are [(r, g, b), position 0..1] lists, kept in the order added.

    Press a handle to select and drag it; press the empty bar to add a stop
    there. `changed` fires on any edit, `selected` when the selection moves.
    """

    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "selected": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self):
        super().__init__(hexpand=True, height_request=HEIGHT)
        self.stops: list[list] = [[(255, 0, 0), 0.0], [(0, 0, 255), 1.0]]
        self.index = 0
        self._drag_from = 0.0
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._on_begin)
        drag.connect("drag-update", self._on_update)
        self.add_controller(drag)

    # -- model ---------------------------------------------------------------

    def set_stops(self, stops) -> None:
        """Load parsed stops without emitting `changed`."""
        self.stops = [[tuple(c), float(p)] for c, p in stops]
        self.index = 0
        self.queue_draw()
        self.emit("selected")

    def ordered(self) -> list:
        return sorted(self.stops, key=lambda s: s[1])

    def color_at(self, position: float) -> tuple:
        return tuple(int(round(v)) for v in gradient_at(self.ordered(), [position])[0])

    def add_stop(self, position: float) -> None:
        position = min(1.0, max(0.0, position))
        self.stops.append([self.color_at(position), position])
        self.select(len(self.stops) - 1)
        self._edited()

    def add_in_widest_gap(self) -> None:
        at = [p for _, p in self.ordered()]
        gaps = [(b - a, (a + b) / 2) for a, b in zip([0.0] + at, at + [1.0])]
        self.add_stop(max(gaps)[1])

    def remove_selected(self) -> None:
        if len(self.stops) <= 2:
            return
        del self.stops[self.index]
        self.select(min(self.index, len(self.stops) - 1))
        self._edited()

    def select(self, index: int) -> None:
        self.index = index
        self.queue_draw()
        self.emit("selected")

    def set_selected_color(self, color) -> None:
        if tuple(color) != self.stops[self.index][0]:
            self.stops[self.index][0] = tuple(color)
            self._edited()

    def set_selected_position(self, position: float) -> None:
        position = min(1.0, max(0.0, position))
        if abs(position - self.stops[self.index][1]) > 1e-6:
            self.stops[self.index][1] = position
            self._edited()

    def _edited(self) -> None:
        self.queue_draw()
        self.emit("changed")

    # -- input ---------------------------------------------------------------

    def _span(self) -> float:
        return max(1.0, self.get_width() - 2 * RADIUS)

    def _on_begin(self, _gesture, x, _y):
        at = lambda i: RADIUS + self.stops[i][1] * self._span()
        near = min(range(len(self.stops)), key=lambda i: abs(at(i) - x))
        if abs(at(near) - x) <= HIT:
            self.select(near)
        else:
            self.add_stop((x - RADIUS) / self._span())
        self._drag_from = self.stops[self.index][1]

    def _on_update(self, _gesture, dx, _dy):
        self.set_selected_position(self._drag_from + dx / self._span())
        self.emit("selected")  # keeps the position field in step

    # -- drawing -------------------------------------------------------------

    def _disc(self, snapshot, cx, cy, radius, color):
        rect = _rect(cx - radius, cy - radius, 2 * radius, 2 * radius)
        _push_round(snapshot, rect, radius)
        snapshot.append_color(color, rect)
        snapshot.pop()

    def do_snapshot(self, snapshot):
        width, mid, span = self.get_width(), self.get_height() / 2, self._span()
        stops = []
        for color, position in self.ordered():
            stop = Gsk.ColorStop()
            stop.offset, stop.color = position, _rgba(color)
            stops.append(stop)
        bar = _rect(RADIUS, mid - BAR_HEIGHT / 2, width - 2 * RADIUS, BAR_HEIGHT)
        _push_round(snapshot, bar, BAR_HEIGHT / 2)
        snapshot.append_linear_gradient(
            bar, Graphene.Point().init(RADIUS, mid),
            Graphene.Point().init(width - RADIUS, mid), stops)
        snapshot.pop()
        # selected handle last, so it stays on top of any it overlaps
        for i in sorted(range(len(self.stops)), key=lambda i: i == self.index):
            color, position = self.stops[i]
            cx = RADIUS + position * span
            ring = (53, 132, 228) if i == self.index else (60, 60, 60)
            self._disc(snapshot, cx, mid, RADIUS, _rgba(ring))
            self._disc(snapshot, cx, mid, RADIUS - 2, _rgba((255, 255, 255)))
            self._disc(snapshot, cx, mid, RADIUS - 5, _rgba(color))
