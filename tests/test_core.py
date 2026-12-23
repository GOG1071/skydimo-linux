"""Tests for the parts that do not need hardware or a desktop session.

Runs in CI without GTK, GStreamer, a display or the adapter. `skydimo.gui` is
never imported, and `skydimo.ambilight` imports `skydimo.capture` lazily inside
`run()` so its sampling helpers stay usable here.
"""

import json
import unittest

import numpy as np

from skydimo import layout, music, paint
from skydimo.device import COLOR_ORDERS, Skydimo
from skydimo.render import Shaper, gamma_lut


def bare_device(leds, color_order="rgb", white_cal=None):
    """A Skydimo instance with no serial port attached."""
    d = Skydimo.__new__(Skydimo)
    d.leds = leds
    d.color_order = color_order
    d.white_cal = tuple(white_cal) if white_cal else None
    d.s = None
    d._ws = None
    d._header = d._build_header()
    return d


class TestNetworkTransport(unittest.TestCase):
    def _sent(self, leds, pixel=(1, 2, 3)):
        sent = []

        class WS:
            def send(self, msg):
                sent.append(json.loads(msg))

            def recv(self, timeout=None):
                raise TimeoutError

        d = bare_device(leds, color_order="bgr")
        d._ws = WS()
        d.write([pixel] * leds)
        return sent

    def test_replies_from_wled_are_drained(self):
        inbox = ['{"state":{}}'] * 40

        class WS:
            def send(self, msg):
                pass

            def recv(self, timeout=None):
                assert timeout == 0, "draining must never block a frame"
                if not inbox:
                    raise TimeoutError
                return inbox.pop()

        d = bare_device(4)
        d._ws = WS()
        d.write([(1, 2, 3)] * 4)
        self.assertEqual(inbox, [])

    def _flaky(self, reconnect):
        from websockets.exceptions import ConnectionClosedError

        class Dead:
            def send(self, msg):
                raise ConnectionClosedError(None, None)

            def close(self):
                pass

        d = bare_device(4)
        d._ws = Dead()
        d._host = "wled"
        d.reconnect = reconnect
        return d

    def test_one_shot_commands_still_fail_on_a_lost_link(self):
        from websockets.exceptions import ConnectionClosedError

        with self.assertRaises(ConnectionClosedError):
            self._flaky(reconnect=False).write([(1, 2, 3)] * 4)

    def test_engine_reconnects_after_a_lost_link(self):
        from unittest import mock
        from websockets.exceptions import InvalidMessage

        sent, boosts = [], []

        class Live:
            def send(self, msg):
                sent.append(msg)

            def recv(self, timeout=None):
                raise TimeoutError

        d = self._flaky(reconnect=True)
        d._boosted = True
        clock = [100.0]
        links = [InvalidMessage("controller still booting"), Live()]

        def link(host):
            result = links.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        frame = [(1, 2, 3)] * 4
        with mock.patch("skydimo.device._ws_link", link), \
                mock.patch("skydimo.device.time.monotonic", lambda: clock[0]), \
                mock.patch("skydimo.device.wled_json",
                           lambda host, path, body=None: boosts.append(body)):
            d.write(frame)  # link lost
            d.write(frame)  # first retry fails
            d.write(frame)  # too soon to retry again
            self.assertEqual((len(links), sent), (1, []))
            clock[0] += 5
            d.write(frame)
        self.assertEqual(len(sent), 1)
        self.assertEqual(boosts[-1], {"on": True, "bri": 255})

    def _close_calls(self, blank, boost):
        from unittest import mock
        calls = []

        class WS:
            def close(self):
                pass

        d = bare_device(4)
        d._ws = WS()
        d._host = "wled"
        d._net_state = {"on": True, "bri": 13}
        with mock.patch("skydimo.device.wled_json",
                        lambda host, path, body=None: calls.append(body)):
            if boost:
                d.boost_brightness()
            d.close(blank=blank)
        return calls

    def test_boosted_brightness_is_restored_on_close(self):
        for blank in (True, False):
            self.assertEqual(self._close_calls(blank, boost=True),
                             [{"on": True, "bri": 255}, {"on": True, "bri": 13}])

    def test_brightness_untouched_without_boost(self):
        self.assertEqual(self._close_calls(True, boost=False), [])

    def test_target_host(self):
        from skydimo.device import is_network, target_host
        self.assertEqual(target_host("192.168.1.38"), "192.168.1.38")
        self.assertEqual(target_host("ws://192.168.1.38:80/"), "192.168.1.38:80")
        self.assertTrue(is_network("192.168.1.38"))
        self.assertFalse(is_network("/dev/ttyUSB0"))

    def test_single_message_for_small_strip(self):
        (msg,) = self._sent(144)
        seg = msg["seg"][0]
        self.assertEqual(seg["i"][0], 0)
        self.assertEqual(seg["i"][1:], ["010203"] * 144)
        self.assertFalse(msg["v"])

    def test_color_order_is_ignored(self):
        # WLED owns the colour order; a "bgr" config must not swap channels
        (msg,) = self._sent(2, pixel=(255, 0, 0))
        self.assertEqual(msg["seg"][0]["i"][1:], ["ff0000"] * 2)

    def test_large_strip_is_chunked_with_start_offsets(self):
        sent = self._sent(400)
        starts = [m["seg"][0]["i"][0] for m in sent]
        self.assertEqual(starts, [0, 192, 384])
        self.assertEqual(sum(len(m["seg"][0]["i"]) - 1 for m in sent), 400)


class TestPortFromUserInput(unittest.TestCase):
    def test_address_is_reduced_to_host(self):
        from skydimo.device import normalize_address
        for typed in ("192.168.1.38", " http://192.168.1.38/ ",
                      "ws://192.168.1.38/ws", "wled://192.168.1.38"):
            self.assertEqual(normalize_address(typed), "192.168.1.38", typed)
        self.assertEqual(normalize_address("wled.local:8080"), "wled.local:8080")

    def test_blank_or_device_path_is_not_an_address(self):
        from skydimo.device import normalize_address
        for typed in ("", "   ", "/dev/ttyUSB0"):
            self.assertEqual(normalize_address(typed), "", typed)

    def test_switching_to_usb(self):
        from skydimo.device import usb_port
        self.assertEqual(usb_port("192.168.1.38"), "auto")
        self.assertEqual(usb_port("auto"), "auto")
        self.assertEqual(usb_port("/dev/ttyUSB1"), "/dev/ttyUSB1")


class TestFrameFormat(unittest.TestCase):
    def test_header_plain(self):
        # 3 LEDs, no white calibration -> 'T','n','h', count-1 big-endian, xor check
        d = bare_device(3)
        self.assertEqual(d._header, bytes([0x54, 0x6E, 0x68, 0x00, 0x02, 0x57]))

    def test_header_white_cal(self):
        d = bare_device(300, white_cal=(255, 255, 255, 255))
        n = 299
        hi, lo = (n >> 8) & 0xFF, n & 0xFF
        self.assertEqual(
            d._header, bytes([0x54, 0x6E, 0x54, hi, lo, hi ^ lo ^ 0x55])
        )

    def test_header_count_boundaries(self):
        for leds in (1, 2, 256, 257, 512, 600):
            d = bare_device(leds)
            n = leds - 1
            hi, lo = (n >> 8) & 0xFF, n & 0xFF
            self.assertEqual(d._header[3], hi)
            self.assertEqual(d._header[4], lo)
            self.assertEqual(d._header[5], hi ^ lo ^ 0x55)

    def test_fletcher_matches_reference(self):
        d = bare_device(1)
        for body in (b"", bytes(range(0, 255, 7)), bytes(256), bytes(range(256))):
            f1 = f2 = ext = 0
            for i, b in enumerate(body):
                ext = (ext + (b ^ (i & 0xFF))) % 255
                f1 = (f1 + b) % 255
                f2 = (f2 + f1) % 255
            expect = bytes((f1, f2, ext if ext != 0x41 else 0xAA))
            self.assertEqual(d._trailer(body), expect)

    def test_fletcher_reserves_0x41(self):
        """0x41 must never appear as the third trailer byte."""
        d = bare_device(1)
        found = False
        for length in range(1, 400):
            body = bytes((i * 3) % 256 for i in range(length))
            ext = 0
            for i, b in enumerate(body):
                ext = (ext + (b ^ (i & 0xFF))) % 255
            trailer = d._trailer(body)
            if ext == 0x41:
                found = True
                self.assertEqual(trailer[2], 0xAA)
            else:
                self.assertEqual(trailer[2], ext)
        self.assertTrue(found, "no sample produced ext == 0x41; test is not exercising it")

    def test_frame_length(self):
        d = bare_device(10)
        sent = {}
        d.write_raw = lambda b: sent.__setitem__("b", bytes(b))
        d.write([(1, 2, 3)] * 10)
        self.assertEqual(len(sent["b"]), 30)

    def test_write_raw_rejects_wrong_length(self):
        d = bare_device(4)
        with self.assertRaises(ValueError):
            d.write_raw(b"\x00" * 11)


class FakeSerial:
    """Stands in for serial.Serial; `replies` maps (baud, command) to bytes."""

    replies = {}
    opened = []

    def __init__(self, port, baud, **kw):
        self.baud, self.sent, self.pending = baud, [], b""
        FakeSerial.opened.append(self)

    def write(self, data):
        self.sent.append(bytes(data))
        self.pending = self.replies.get((self.baud, bytes(data)), b"")

    def read_until(self, _end):
        return self.pending

    def flush(self): pass
    def close(self): pass
    def reset_input_buffer(self): pass
    def reset_output_buffer(self): pass


class TestSerialFamilies(unittest.TestCase):
    def _open(self, replies, leds=2):
        from unittest import mock
        FakeSerial.replies, FakeSerial.opened = replies, []
        with mock.patch("skydimo.device.serial.Serial", FakeSerial), \
             mock.patch("skydimo.device.time.sleep"):
            return Skydimo(port="/dev/fake", leds=leds, attempts=1)

    def test_sk_series_identified_and_framed(self):
        d = self._open(
            {(115200, b"Moni-A"): b"SK0134,\x01\x02\r\x03\r\n"}, leds=300)
        self.assertEqual((d.device_id, d.baud), (b"SK0134", 115200))
        self.assertIsNotNone(d.refresh)
        d.write([(1, 2, 3)] * 300)
        self.assertEqual(
            d.s.sent[-1], b"Ada\x00\x01\x2c" + b"\x01\x02\x03" * 300)

    def test_rainbow_adapter_still_uses_its_own_protocol(self):
        d = self._open({(1000000, b"r"): b"R2A2\r\n",
                        (1000000, b"m"): b"ok\r\n"})
        self.assertEqual((d.device_id, d.baud), (b"R2A2", 1000000))
        self.assertIsNone(d.refresh)
        d.write([(1, 2, 3)] * 2)
        self.assertEqual(d.s.sent[-1][:3], b"Tnh")

    def test_silent_adapter_is_an_error(self):
        from skydimo.device import HandshakeError
        with self.assertRaises(HandshakeError):
            self._open({})


class TestColorOrder(unittest.TestCase):
    def test_all_orders(self):
        expected = {
            "rgb": (10, 20, 30), "rbg": (10, 30, 20), "grb": (20, 10, 30),
            "gbr": (20, 30, 10), "brg": (30, 10, 20), "bgr": (30, 20, 10),
        }
        self.assertEqual(set(expected), set(COLOR_ORDERS))
        for order, want in expected.items():
            d = bare_device(1, color_order=order)
            sent = {}
            d.write_raw = lambda b: sent.__setitem__("b", bytes(b))
            d.write([(10, 20, 30)])
            self.assertEqual(sent["b"], bytes(want), order)

    def test_rejects_unknown_order(self):
        with self.assertRaises(ValueError):
            Skydimo(port="/dev/null", color_order="xyz", open_now=False)


class TestLayout(unittest.TestCase):
    TOPOLOGIES = [
        (4, "bl", True), (4, "bl", False), (4, "tl", True),
        (4, "tr", False), (4, "br", True), (3, "bl", True), (3, "br", True),
    ]

    def test_zone_count_and_bounds(self):
        for sides, start, cw in self.TOPOLOGIES:
            for n in (1, 2, 30, 96, 118, 133, 240, 600):
                for aspect in (16 / 9, 2.389, 1.0, 4 / 3):
                    z = layout.build_zones(
                        n, sides=sides, start=start, clockwise=cw, aspect=aspect
                    )
                    self.assertEqual(len(z), n, (sides, start, cw, n))
                    for x0, y0, x1, y1 in z:
                        self.assertTrue(0.0 <= x0 < x1 <= 1.0, (x0, x1))
                        self.assertTrue(0.0 <= y0 < y1 <= 1.0, (y0, y1))

    def test_counts_sum_to_total(self):
        for sides, start, cw in self.TOPOLOGIES:
            edges = layout.edge_sequence(sides, start, cw)
            for n in (1, 2, 3, 4, 5, 30, 97, 118, 599):
                for aspect in (1.0, 16 / 9, 2.389, 10.0):
                    counts = layout.split_counts(n, edges, aspect)
                    self.assertEqual(sum(counts), n, (sides, start, n, counts))
                    self.assertEqual(len(counts), len(edges))
                    self.assertTrue(all(c >= 0 for c in counts), counts)
                    # With plenty of LEDs to go round, no edge should be starved.
                    if n >= 8 * len(edges):
                        self.assertTrue(all(c >= 1 for c in counts), counts)

    def test_split_terminates_when_total_below_edge_count(self):
        """Regression: the old drift-correction loop spun forever here."""
        for sides, start, cw in self.TOPOLOGIES:
            edges = layout.edge_sequence(sides, start, cw)
            for n in (1, 2, 3):
                counts = layout.split_counts(n, edges, 16 / 9)
                self.assertEqual(sum(counts), n)
                self.assertEqual(len(layout.build_zones(
                    n, sides=sides, start=start, clockwise=cw,
                    aspect=16 / 9, counts=counts)), n)

    def test_long_edges_get_more_leds(self):
        edges = layout.edge_sequence(4, "bl", True)
        counts = dict(
            zip((e[0] for e in edges), layout.split_counts(200, edges, 2.389))
        )
        self.assertGreater(counts["top"], counts["left"])
        self.assertEqual(counts["top"], counts["bottom"])
        self.assertEqual(counts["left"], counts["right"])

    def test_three_sided_skips_bottom(self):
        for start in ("bl", "br"):
            names = [e[0] for e in layout.edge_sequence(3, start, True)]
            self.assertNotIn("bottom", names)
            self.assertEqual(len(names), 3)

    def test_three_sided_rejects_top_start(self):
        for bad in ("tl", "tr"):
            with self.assertRaises(ValueError):
                layout.edge_sequence(3, bad, True)

    def test_edges_are_adjacent_and_unique(self):
        for sides, start, cw in self.TOPOLOGIES:
            edges = layout.edge_sequence(sides, start, cw)
            self.assertEqual(edges[0][1], start)
            self.assertEqual(len({e[0] for e in edges}), len(edges))
            for i in range(len(edges) - 1):
                self.assertEqual(edges[i][2], edges[i + 1][1])

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            layout.build_zones(0)
        with self.assertRaises(ValueError):
            layout.edge_sequence(5, "bl", True)
        with self.assertRaises(ValueError):
            layout.build_zones(10, counts=[10])          # wrong edge count
        with self.assertRaises(ValueError):
            layout.build_zones(10, counts=[1, 1, 1, 1])  # wrong sum


class TestShaper(unittest.TestCase):
    def test_identity(self):
        s = Shaper(4, brightness=1.0, gamma=1.0, saturation=1.0, smoothing=0.0)
        out = s(np.array([[255, 0, 0]] * 4, dtype=float))
        self.assertEqual(out.dtype, np.uint8)
        self.assertEqual(tuple(out[0]), (255, 0, 0))

    def test_brightness_scales(self):
        s = Shaper(1, brightness=0.5, gamma=1.0, saturation=1.0, smoothing=0.0)
        self.assertEqual(s(np.array([[200, 200, 200]], float))[0][0], 100)

    def test_gamma_preserves_endpoints(self):
        lut = gamma_lut(1.8)
        self.assertEqual(lut[0], 0)
        self.assertEqual(lut[255], 255)
        self.assertTrue(np.all(np.diff(lut.astype(int)) >= 0), "LUT must be monotonic")

    def test_min_level_floor(self):
        s = Shaper(2, gamma=1.0, saturation=1.0, smoothing=0.0, min_level=7)
        self.assertTrue(np.all(s(np.zeros((2, 3))) >= 7))

    def test_smoothing_converges(self):
        s = Shaper(1, gamma=1.0, saturation=1.0, smoothing=0.5)
        target = np.array([[200.0, 200.0, 200.0]])
        s(np.zeros((1, 3)))
        for _ in range(60):
            out = s(target)
        self.assertGreater(out[0][0], 190)

    def test_live_update(self):
        s = Shaper(1, brightness=1.0, gamma=1.0, saturation=1.0, smoothing=0.0)
        s.update(brightness=0.25)
        self.assertEqual(s(np.array([[200, 200, 200]], float))[0][0], 50)
        s.update(min_level=9)
        self.assertTrue(np.all(s(np.zeros((1, 3))) >= 9))

    def test_output_always_in_range(self):
        s = Shaper(3, brightness=1.0, gamma=1.8, saturation=2.5, smoothing=0.3)
        for frame in (np.zeros((3, 3)), np.full((3, 3), 255.0),
                      np.array([[255, 0, 0], [0, 255, 0], [0, 0, 255]], float)):
            out = s(frame)
            self.assertEqual(out.dtype, np.uint8)
            self.assertTrue(out.min() >= 0 and out.max() <= 255)


class TestMusic(unittest.TestCase):
    def test_band_tracking_follows_frequency(self):
        n, sr = music.CHUNK, music.RATE
        t = np.arange(n) / sr
        peaks = []
        for freq in (60, 1000, 8000):
            a = music.Analyser(24)
            for _ in range(12):
                levels, _ = a(0.5 * np.sin(2 * np.pi * freq * t))
            peaks.append(int(np.argmax(levels)))
        self.assertEqual(peaks, sorted(peaks), f"peak bands not ascending: {peaks}")
        self.assertLess(peaks[0], peaks[-1])

    def test_silence_is_quiet(self):
        a = music.Analyser(24)
        for _ in range(12):
            levels, rms = a(np.zeros(music.CHUNK))
        self.assertAlmostEqual(rms, 0.0, places=6)
        self.assertLess(levels.mean(), 0.01)

    def test_frame_shapes(self):
        levels = np.linspace(0, 1, 16)
        for leds in (1, 2, 59, 60, 118, 133):
            for frame in (
                music._levels_spectrum(levels, leds),
                music._levels_pulse(levels, leds),
                music._levels_vu(0.4, leds, 1.0),
            ):
                self.assertEqual(frame.shape, (leds,), leds)
                self.assertTrue(frame.min() >= 0.0)
                self.assertTrue(frame.max() <= 1.0)

    def test_spectrum_is_mirrored(self):
        levels = np.linspace(0, 1, 16)
        frame = music._levels_spectrum(levels, 60)
        np.testing.assert_allclose(frame[0], frame[-1], atol=1e-9)
        np.testing.assert_allclose(frame[29], frame[30], atol=1e-9)

    def test_hsv_primaries(self):
        rgb = paint.hsv_to_rgb(np.array([0.0, 1 / 3, 2 / 3]), 1.0, np.ones(3))
        np.testing.assert_allclose(rgb[0], [255, 0, 0], atol=1)
        np.testing.assert_allclose(rgb[1], [0, 255, 0], atol=1)
        np.testing.assert_allclose(rgb[2], [0, 0, 255], atol=1)


class TestAmbilightSampling(unittest.TestCase):
    def test_zones_map_to_pixels(self):
        from skydimo.ambilight import sample, zone_slices
        zones = layout.build_zones(60, sides=4, start="bl", clockwise=True,
                                   aspect=2.389)
        for w, h in ((160, 67), (64, 36), (8, 8)):
            slices = zone_slices(zones, w, h)
            self.assertEqual(len(slices), 60)
            for y0, y1, x0, x1 in slices:
                self.assertTrue(0 <= y0 < y1 <= h)
                self.assertTrue(0 <= x0 < x1 <= w)
            frame = np.zeros((h, w, 4), dtype=np.uint8)
            frame[:, :, 0] = 200          # blue channel in BGRx
            out = sample(frame, slices)
            self.assertEqual(out.shape, (60, 3))
            np.testing.assert_allclose(out[:, 2], 200)   # -> RGB blue
            np.testing.assert_allclose(out[:, 0], 0)

    def test_sampling_picks_up_edge_position(self):
        """A bright band at the top of the frame must light the top zones only."""
        from skydimo.ambilight import sample, zone_slices
        counts = [10, 30, 10, 30]
        zones = layout.build_zones(80, sides=4, start="bl", clockwise=True,
                                   aspect=3.0, counts=counts)
        w, h = 120, 40
        slices = zone_slices(zones, w, h)
        frame = np.zeros((h, w, 4), dtype=np.uint8)
        frame[0:4, :, 2] = 255                      # red band along the top
        out = sample(frame, slices)
        # strip order is left(10), top(30), right(10), bottom(30)
        top = out[10:40, 0]
        bottom = out[50:80, 0]
        self.assertGreater(top.mean(), bottom.mean() + 10)


class TestFindPort(unittest.TestCase):
    def _find(self, exists=False, comports=(), globbed=()):
        from unittest import mock
        from skydimo import device
        with mock.patch.object(device.os.path, "exists", return_value=exists), \
             mock.patch.object(device.list_ports, "comports", return_value=list(comports)), \
             mock.patch.object(device.glob, "glob",
                               side_effect=lambda pat: [g for g in globbed if g.startswith(pat[:-1])]):
            return device.find_port()

    def test_prefers_udev_symlink(self):
        self.assertEqual(self._find(exists=True, globbed=["/dev/ttyUSB0"]), "/dev/skydimo")

    def test_never_falls_back_to_ttyacm(self):
        # e.g. an LCD panel on ttyACM0 with no Skydimo adapter plugged in
        with self.assertRaises(FileNotFoundError):
            self._find(globbed=["/dev/ttyACM0"])

    def test_falls_back_to_ttyusb(self):
        self.assertEqual(self._find(globbed=["/dev/ttyACM0", "/dev/ttyUSB1"]), "/dev/ttyUSB1")


class TestAmbilightStillScreen(unittest.TestCase):
    def _writes(self, refresh):
        import sys
        from unittest import mock
        from skydimo import ambilight, config
        cap = mock.MagicMock(new_restore_token=None)
        frame = np.full((90, 160, 4), 200, np.uint8)
        cap.read.side_effect = [frame, None, None]
        module = mock.MagicMock(ScreenCapture=mock.Mock(return_value=cap))
        ticks = iter([False, False, False, True])
        cfg = {**config.DEFAULTS, "led_count": 3,
               "zones": layout.build_zones(3, sides=3)}
        with mock.patch.dict(sys.modules, {"skydimo.capture": module}), \
             mock.patch.object(ambilight, "Skydimo") as dev, \
             mock.patch("builtins.print"):
            dev.return_value.refresh = refresh
            ambilight.run(cfg, stop_check=lambda: next(ticks))
        return dev.return_value.write.call_count

    def test_last_frame_is_resent_only_when_the_strip_needs_it(self):
        self.assertEqual(self._writes(0.25), 3)
        self.assertEqual(self._writes(None), 1)


class TestSolidColour(unittest.TestCase):
    CFG = {"led_count": 3, "color": "#ff8000", "brightness": 1.0, "gamma": 1.0,
           "port": "auto", "color_order": "rgb", "color_style": "solid",
           "effect": "static", "effect_speed": 1.0}

    def test_parse_color_forms(self):
        from skydimo.colors import parse_color
        for text in ("#ff8000", "FF8000", "255,128,0"):
            self.assertEqual(parse_color(text), (255, 128, 0), text)
        for text in ("nope", "#ff80", "+1+2+3"):
            with self.assertRaises(ValueError, msg=text):
                parse_color(text)

    def test_brightness_scales_every_led(self):
        from skydimo import solid
        out = solid.renderer({**self.CFG, "brightness": 0.5})(0.0)
        self.assertEqual(out.tolist(), [[127, 64, 0]] * 3)

    def test_edits_apply_live_and_bad_colour_is_ignored(self):
        from unittest import mock
        from skydimo import config, solid
        edits = [{**self.CFG, "color": "nope"}, {**self.CFG, "color": "blue"}]
        mtimes = iter([0.0, 1.0, 2.0])
        ticks = iter([False, False, True])
        with mock.patch.object(solid, "Skydimo",
                               **{"return_value.refresh": None}) as dev, \
             mock.patch.object(solid.time, "sleep"), \
             mock.patch.object(config, "mtime", lambda: next(mtimes)), \
             mock.patch.object(config, "load", side_effect=edits):
            self.assertIsNone(solid.run(self.CFG, stop_check=lambda: next(ticks)))
        sent = [c.args[0][0].tolist() for c in dev.return_value.write.call_args_list]
        self.assertEqual(sent, [[255, 128, 0], [0, 0, 255]])
        dev.return_value.close.assert_called_once()

    def test_structural_change_restarts(self):
        from unittest import mock
        from skydimo import config, solid
        mtimes = iter([0.0, 1.0])
        with mock.patch.object(solid, "Skydimo",
                               **{"return_value.refresh": None}), \
             mock.patch.object(config, "mtime", lambda: next(mtimes)), \
             mock.patch.object(config, "load",
                               return_value={**self.CFG, "mode": "music"}):
            self.assertEqual(solid.run(self.CFG), "restart")


class TestColourAndEffect(unittest.TestCase):
    CFG = {"color_style": "gradient", "color": "red",
           "gradient": [["blue", 1.0], ["red", 0.0], ["#00ff00", 0.25]]}

    def test_gradient_stops_sit_where_they_are_put(self):
        out = paint.palette(self.CFG, 5)
        self.assertEqual(out[0].tolist(), [255, 0, 0])
        self.assertEqual(out[1].tolist(), [0, 255, 0])
        self.assertEqual(out[4].tolist(), [0, 0, 255])

    def test_bad_gradients_are_rejected(self):
        for bad in ([["red", 0]], [["red", 0], ["blue", 2]], [["nope", 0], ["red", 1]],
                    "red", None, [["red"], ["blue"]]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                paint.parse_gradient(bad)

    def test_rainbow_ignores_the_picked_colour(self):
        out = paint.palette({**self.CFG, "color_style": "rainbow"}, 3)
        self.assertEqual(out.round().tolist(),
                         [[255, 0, 0], [0, 255, 0], [0, 0, 255]])

    def test_effects_over_time(self):
        level = lambda name, t, **kw: paint.effect_levels(name, t, 5, **kw)
        self.assertEqual(level("static", 9.0).tolist(), [1] * 5)
        self.assertEqual(level("blink", 0.1).tolist(), [1] * 5)
        self.assertEqual(level("blink", 0.6).tolist(), [0] * 5)
        self.assertEqual(level("blink", 0.3, speed=2.0).tolist(), [0] * 5)
        self.assertAlmostEqual(float(level("breathe", 0.0)[0]), 0.0)
        self.assertAlmostEqual(float(level("breathe", 2.0)[0]), 1.0)
        self.assertEqual(int(level("sweep", 1.25).argmax()), 2)
        with self.assertRaises(ValueError):
            level("strobe", 0.0)


class TestMusicEngineColour(unittest.TestCase):
    def test_audio_moves_the_light_in_the_chosen_colour(self):
        import io
        from unittest import mock
        from skydimo import config
        t = np.arange(music.CHUNK) / music.RATE
        mono = (0.5 * np.sin(2 * np.pi * 1000 * t) * 32767).astype("<i2")
        chunk = np.repeat(mono, music.CHANNELS).tobytes()
        cfg = {**config.DEFAULTS, "led_count": 12, "color": "#0000ff",
               "music_mode": "pulse", "gamma": 1.0}
        with mock.patch.object(music, "Skydimo") as dev, \
             mock.patch.object(music, "_monitor_source", return_value="x"), \
             mock.patch.object(music, "_open_stream") as stream, \
             mock.patch("builtins.print"):
            stream.return_value.stdout = io.BytesIO(chunk * 3)
            music.run(cfg)
        frames = [c.args[0] for c in dev.return_value.write.call_args_list]
        self.assertEqual(len(frames), 3)
        for frame in frames:
            self.assertTrue((frame[:, :2] == 0).all())
        self.assertGreater(int(frames[-1][:, 2].max()), 0)


if __name__ == "__main__":
    unittest.main()
