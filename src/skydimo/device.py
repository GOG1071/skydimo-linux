"""Skydimo "Rainbow Music LED" USB adapter driver.

Reverse-engineered from Rainbow-Music-Led-22.9.11-Windows-AMD64.exe, which is a
rebranded HyperHDR-14 fork. The relevant vendor driver is
`sources/led-drivers/serial/DriverSerialSkydimondUsb.cpp` (device type
"skydimond-usb"), riding on `ProviderSerial.cpp`.

Wire protocol
-------------
Link: 1_000_000 baud, 8N1.

The MCU boots into a *command* mode and latches into *data* mode after a
successful handshake. It stops answering commands once latched, so the driver
always pulses DTR low to reset the MCU before handshaking -- this is the step
that makes it work from a cold or half-open state.

    handshake:  ->  b'r'    <-  b'R2A2\\r\\n'   (device id)
                ->  b'm'    <-  b'ok\\r\\n'     (enter data mode)

Frame (Adalight/AWA lineage, vendor magic):

    'T' 'n' X   hi  lo  chk   RGB*N   [wcLimit wcR wcG wcB]   f1 f2 f3

    X    'T' (0x54) when white-channel calibration is active, else 'h' (0x68)
    hi   ((N - 1) >> 8) & 0xFF
    lo    (N - 1)       & 0xFF
    chk  hi ^ lo ^ 0x55
    the four white-channel bytes are present only when calibration is active
    f1/f2/f3  Fletcher triple over the pixel bytes *and* the white-channel
              bytes, if any:
                  f1  = (f1 + b) % 255
                  f2  = (f2 + f1) % 255
                  ext = (ext + (b ^ i)) % 255      i = byte index, & 0xFF
                  f3  = ext, or 0xAA when ext == 0x41

SK-series monitor strips (SK0134 and relatives)
-----------------------------------------------
Same CH340 bridge and USB id, different firmware: 115200 baud, no reset needed.

    identify:   ->  b'Moni-A'   <-  b'SK0134,<serial bytes>\\r\\n'
    frame:      'A' 'd' 'a' 0x00  hi lo  RGB*N       hi/lo = N, not N - 1

There is no checksum. The strip goes dark by itself when frames stop, so a
still picture has to be re-sent (see `Skydimo.refresh`).

Network transport (WLED over Wi-Fi)
-----------------------------------
The Wi-Fi variant of the adapter runs WLED. When `port` is a host or IP instead
of a /dev path ("192.168.1.38") frames go to WLED's WebSocket (`/ws`) as JSON
per-LED colours, and none of the serial handshake applies:

    {"tt": 0, "v": false, "seg": [{"id": 0, "i": [start, "RRGGBB", ...]}]}

The stock realtime UDP ports (DRGB/DDP/E1.31/Art-Net) are closed on this
firmware, so UDP is not an option. WLED owns the colour order, so `color_order`
is ignored. The strip keeps its last picture until told otherwise, so the
effect running before we connected is restored on close. The engines also hold
WLED's master brightness at 255 while running and put it back afterwards.
"""

from __future__ import annotations

import glob
import json
import os
import socket
import sys
import time
import urllib.request

import serial
from serial.tools import list_ports
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect as ws_connect

BAUD = 1_000_000
SK_BAUD = 115_200
SK_IDENTIFY = b"Moni-A"
SK_REFRESH = 0.25  # seconds; these strips blank themselves when frames stop
VID_CH340 = 0x1A86
PID_CH340 = 0x7523
UDEV_SYMLINK = "/dev/skydimo"  # created by packaging/70-skydimo.rules

HDR_MAGIC0 = 0x54  # 'T'
HDR_MAGIC1 = 0x6E  # 'n'
HDR_PLAIN = 0x68  # 'h'  -- no white-channel calibration
HDR_WHITE = 0x54  # 'T'  -- white-channel calibration appended

WS_CHUNK = 192  # LEDs per message; keeps each JSON small for the ESP8266's heap
WS_STALL_LIMIT_MS = 5000  # frames unacknowledged this long mean a dead link
WS_RETRY_SECONDS = 2.0
HEADER_SIZE = 6

COLOR_ORDERS = {
    "rgb": (0, 1, 2),
    "rbg": (0, 2, 1),
    "grb": (1, 0, 2),
    "gbr": (1, 2, 0),
    "brg": (2, 0, 1),
    "bgr": (2, 1, 0),
}


class HandshakeError(RuntimeError):
    """The adapter did not complete the r/m handshake."""


def is_network(port: str) -> bool:
    """True when `port` names a host rather than a serial device path."""
    return not port.startswith("/")


def target_host(port: str) -> str:
    """Strip an optional scheme from "[ws://|http://|wled://]host[:port]"."""
    return port.split("://", 1)[-1].rstrip("/")


def normalize_address(text: str) -> str:
    """Reduce typed input ("http://wled.local/ws") to "host[:port]".

    Returns "" for blank input or a device path, neither of which is a host.
    """
    text = text.strip()
    if text.startswith("/"):
        return ""
    return target_host(text).split("/", 1)[0]


def usb_port(current: str) -> str:
    """The `port` to save for USB: keep a pinned /dev path, else auto-detect."""
    return "auto" if current != "auto" and is_network(current) else current


def wled_json(host: str, path: str, body: dict | None = None, timeout: float = 3.0):
    """GET (or POST `body` to) a WLED JSON endpoint. Raises OSError if unreachable."""
    req = urllib.request.Request(f"http://{host}/json/{path}")
    if body is not None:
        req = urllib.request.Request(
            req.full_url, json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def find_port() -> str:
    """Locate the adapter's serial port (CH340 bridge)."""
    # The udev rule names the adapter, so this never has to guess.
    if os.path.exists(UDEV_SYMLINK):
        return UDEV_SYMLINK
    for p in list_ports.comports():
        if p.vid == VID_CH340 and p.pid == PID_CH340:
            return p.device
    # Fall back to USB serial bridges only. The CH340 never enumerates as
    # ttyACM, and ttyACM nodes are other people's CDC devices (LCD panels,
    # microcontrollers): the DTR reset and 1 Mbaud handshake would disrupt them.
    found = sorted(glob.glob("/dev/ttyUSB*"))
    if found:
        return found[0]
    raise FileNotFoundError(
        "No USB serial adapter found. Is the Skydimo adapter plugged in?"
    )


def _ws_link(host: str):
    ws = ws_connect(
        f"ws://{host}/ws", open_timeout=5, close_timeout=1, max_size=None,
    )
    # A controller that reboots or drops off Wi-Fi says nothing. Without a
    # limit the kernel retries for about 15 minutes while send() blocks.
    ws.socket.setsockopt(
        socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, WS_STALL_LIMIT_MS
    )
    return ws


class Skydimo:
    """A connected Skydimo LED adapter."""

    sk_series = False  # True once an SK-series strip has identified itself
    _boosted = False  # True once we have overridden WLED's master brightness
    reconnect = False  # WLED only: ride out a lost link instead of raising
    _retry_at: float | None = None  # set while that link is down

    def __init__(
        self,
        port: str | None = None,
        leds: int = 60,
        color_order: str = "rgb",
        white_cal: tuple[int, int, int, int] | None = None,
        settle: float = 2.0,
        attempts: int = 4,
        open_now: bool = True,
        reconnect: bool = False,
    ):
        if leds < 1:
            raise ValueError("leds must be >= 1")
        if color_order not in COLOR_ORDERS:
            raise ValueError(f"color_order must be one of {sorted(COLOR_ORDERS)}")
        self.port = port or find_port()
        self.leds = leds
        self.color_order = color_order
        self.white_cal = tuple(white_cal) if white_cal else None
        self.settle = settle
        self.reconnect = reconnect
        self.attempts = attempts
        self.device_id: bytes = b""
        self.s: serial.Serial | None = None
        self._ws = None
        self._host = ""
        self.net_info: dict = {}
        self._net_state: dict = {}
        self._header = self._build_header()
        if open_now:
            self.open()

    # ---------------------------------------------------------------- link

    def open(self) -> None:
        """Open the port, reset the MCU, and complete the handshake."""
        if is_network(self.port):
            return self._open_network()
        last = None
        for attempt in range(1, self.attempts + 1):
            try:
                self._open_once()
                return
            except (serial.SerialException, HandshakeError, OSError) as exc:
                last = exc
                self._quiet_close()
                # ModemManager or a previous client may still be probing the
                # port right after plug-in; back off and retry.
                time.sleep(0.6 * attempt)
        hint = ""
        if last is not None and "lock" in str(last).lower():
            hint = (
                " Something else already holds the port -- most likely the "
                "engine. Try: systemctl --user stop skydimo"
            )
        raise HandshakeError(
            f"Could not initialise adapter on {self.port} after "
            f"{self.attempts} attempts: {last}.{hint}"
        )

    @property
    def baud(self) -> int:
        return SK_BAUD if self.sk_series else BAUD

    @property
    def refresh(self) -> float | None:
        """Longest gap allowed between frames, or None if the strip latches."""
        return SK_REFRESH if self.sk_series else None

    def _open_sk_series(self) -> bool:
        """Identify an SK-series strip. False (port closed) if it is not one."""
        self.s = serial.Serial(
            self.port, SK_BAUD, timeout=0.4, write_timeout=3, exclusive=True
        )
        for _ in range(3):
            self.s.reset_input_buffer()
            self.s.write(SK_IDENTIFY)
            self.s.flush()
            reply = self.s.read_until(b"\r\n")
            model, comma, _serial = reply.partition(b",")
            if comma and model.startswith(b"SK") and model.isalnum():
                self.device_id = model
                self.sk_series = True
                return True
        self._quiet_close()
        return False

    def _open_once(self) -> None:
        # Both families share a USB id, so ask. If this is a Rainbow
        # adapter, the reset below clears whatever it made of the query.
        self.sk_series = False
        if self._open_sk_series():
            return
        self.s = serial.Serial(
            self.port, BAUD, timeout=1.5, write_timeout=3, exclusive=True
        )
        # Reset the MCU. Without this the adapter stays latched in data mode
        # from a previous session and never answers the handshake.
        self.s.dtr = False
        self.s.rts = False
        time.sleep(0.3)
        self.s.dtr = True
        self.s.rts = True
        time.sleep(self.settle)  # matches the vendor's delayAfterConnect
        self.s.reset_input_buffer()
        self.s.reset_output_buffer()

        self.device_id = self._command(b"r").strip()
        ack = self._command(b"m")
        if b"ok" not in ack:
            raise HandshakeError(
                f'adapter did not acknowledge data mode; "m" returned {ack!r}'
            )

    def _open_network(self) -> None:
        self._host = target_host(self.port)
        try:
            self.net_info = wled_json(self._host, "info")
            self._net_state = wled_json(self._host, "state")
            self._ws = _ws_link(self._host)
        except (OSError, ValueError, WebSocketException) as exc:
            raise HandshakeError(f"Could not reach WLED at {self._host}: {exc}") from exc
        self.device_id = (
            f"WLED {self.net_info.get('ver', '?')} "
            f"{self.net_info.get('name', '')}".strip().encode()
        )

    def boost_brightness(self) -> None:
        """Run WLED at full master brightness until close(). No-op over serial.

        WLED scales every pixel by its own brightness, so a low setting turns
        dim screen colours completely off. The engines call this so that the
        `brightness` config value alone decides the level.
        """
        if self._ws is None:
            return
        self._boosted = True
        wled_json(self._host, "state", {"on": True, "bri": 255})

    def _restore_brightness(self) -> None:
        saved = {k: self._net_state[k] for k in ("on", "bri") if k in self._net_state}
        if saved:
            wled_json(self._host, "state", saved)
        self._boosted = False

    def _restore_network(self) -> None:
        """Put back the effect that was running before we took over."""
        seg = (self._net_state.get("seg") or [{}])[0]
        keys = ("fx", "sx", "ix", "pal", "col")
        if not all(k in seg for k in keys):
            return
        wled_json(self._host, "state", {
            "seg": [{"id": seg.get("id", 0), **{k: seg[k] for k in keys}}],
            "transition": self._net_state.get("transition", 7),
        })

    def _command(self, cmd: bytes) -> bytes:
        assert self.s is not None
        self.s.write(cmd)
        self.s.flush()
        reply = self.s.read_until(b"\n")
        if not reply:
            raise HandshakeError(f"no reply to command {cmd!r}")
        return reply

    def _quiet_close(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self.s is not None:
            try:
                self.s.close()
            except Exception:
                pass
            self.s = None

    def close(self, blank: bool = True) -> None:
        if self._ws is not None:
            if blank:
                try:
                    self._restore_network()
                except Exception:
                    pass
            if self._boosted:
                try:
                    self._restore_brightness()
                except Exception as exc:
                    print(f"could not restore WLED brightness: {exc}",
                          file=sys.stderr)
        elif self.s is not None and blank:
            try:
                self.fill(0, 0, 0)
                time.sleep(0.05)
            except Exception:
                pass
        self._quiet_close()

    def __enter__(self) -> "Skydimo":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -------------------------------------------------------------- frames

    def set_leds(self, leds: int) -> None:
        """Change the LED count (rebuilds the frame header)."""
        if leds < 1:
            raise ValueError("leds must be >= 1")
        self.leds = leds
        self._header = self._build_header()

    def _build_header(self) -> bytes:
        n = self.leds - 1
        hi, lo = (n >> 8) & 0xFF, n & 0xFF
        magic2 = HDR_WHITE if self.white_cal else HDR_PLAIN
        return bytes([HDR_MAGIC0, HDR_MAGIC1, magic2, hi, lo, hi ^ lo ^ 0x55])

    def _trailer(self, body: bytes | bytearray) -> bytes:
        f1 = f2 = ext = 0
        for i, b in enumerate(body):
            ext = (ext + (b ^ (i & 0xFF))) % 255
            f1 = (f1 + b) % 255
            f2 = (f2 + f1) % 255
        return bytes((f1, f2, ext if ext != 0x41 else 0xAA))

    def write_raw(self, rgb: bytes | bytearray) -> None:
        """Send one frame. `rgb` must be exactly leds*3 bytes, already ordered."""
        if len(rgb) != self.leds * 3:
            raise ValueError(
                f"expected {self.leds * 3} bytes ({self.leds} LEDs), got {len(rgb)}"
            )
        if self._ws is not None:
            return self._send_ws(rgb)
        if self.s is None:
            raise RuntimeError("device is not open")
        if self.sk_series:
            self.s.write(b"Ada\x00" + self.leds.to_bytes(2, "big") + bytes(rgb))
            self.s.flush()
            return
        body = bytearray(rgb)
        if self.white_cal:
            body += bytes(self.white_cal)
        body += self._trailer(body)
        self.s.write(self._header + bytes(body))
        self.s.flush()

    def _send_ws(self, rgb: bytes | bytearray) -> None:
        assert self._ws is not None
        if self._retry_at is not None and not self._relink():
            return  # still down: drop this frame, the next one is newer anyway
        hexes = [rgb[i:i + 3].hex() for i in range(0, len(rgb), 3)]
        try:
            for start in range(0, len(hexes), WS_CHUNK):
                self._ws.send(json.dumps(
                    {"tt": 0, "v": False,
                     "seg": [{"id": 0,
                              "i": [start, *hexes[start:start + WS_CHUNK]]}]},
                    separators=(",", ":"),
                ))
            self._drain_ws()
        except (OSError, WebSocketException) as exc:
            if not self.reconnect:
                raise
            print(f"lost the link to WLED at {self._host} ({exc}); reconnecting",
                  file=sys.stderr, flush=True)
            self._retry_at = time.monotonic()

    def _relink(self) -> bool:
        """Try to replace a lost WebSocket, at most every WS_RETRY_SECONDS."""
        if time.monotonic() < self._retry_at:
            return False
        try:
            self._ws.close()
            if self._boosted:  # a rebooted controller forgot the override
                self.boost_brightness()
            self._ws = _ws_link(self._host)
        except (OSError, ValueError, WebSocketException):
            self._retry_at = time.monotonic() + WS_RETRY_SECONDS
            return False
        self._retry_at = None
        print(f"reconnected to WLED at {self._host}", file=sys.stderr, flush=True)
        return True

    def _drain_ws(self) -> None:
        """Discard what WLED has pushed to us.

        WLED sends state updates to every client. Left unread they fill the
        receive queue, the library stops reading the socket, the keepalive pong
        is never seen and the connection drops with "ping timeout".
        """
        assert self._ws is not None
        try:
            while True:
                self._ws.recv(timeout=0)
        except TimeoutError:
            pass

    def write(self, pixels) -> None:
        """Send one frame from an iterable of (r, g, b) triples."""
        # WLED applies its own colour order, so send plain RGB to it.
        order = "rgb" if self._ws is not None else self.color_order
        i0, i1, i2 = COLOR_ORDERS[order]
        body = bytearray()
        for px in pixels:
            body += bytes((px[i0] & 0xFF, px[i1] & 0xFF, px[i2] & 0xFF))
        self.write_raw(body)

    def fill(self, r: int, g: int, b: int) -> None:
        self.write([(r, g, b)] * self.leds)
