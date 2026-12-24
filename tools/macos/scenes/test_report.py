#!/usr/bin/env python3
"""Tests for metrics.py, picture.py and report.py. Synthetic logs and pictures only; no Mac, no game.

    python3 -m unittest tools/macos/scenes/test_report.py      (from the repository root)
    python3 tools/macos/scenes/test_report.py
"""
import datetime
import json
import os
import random
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import metrics  # noqa: E402
import picture  # noqa: E402
import report  # noqa: E402

T0 = 1798077000.0     # a time in UTC epoch seconds; the logs start here


# ----------------------------------------------------------------------------- synthetic pictures

def image(w, h, pixel):
    """Raw RGB for a w x h picture; pixel(x, y) gives an (r, g, b) triple or one brightness."""
    out = bytearray()
    for y in range(h):
        for x in range(w):
            v = pixel(x, y)
            out += bytes(v) if isinstance(v, tuple) else bytes((v, v, v))
    return (w, h, bytes(out))


def scene(grain=0.0, seed=1, shift=0, gain=1.0, bars=12, w=160, h=120, dots=(), burnt=None, dark=None):
    """A made-up room: a smooth gradient with a few soft shapes, black bars top and bottom.

    grain: noise amplitude; shift: whole picture moved sideways; gain: brightness factor.
    dots: (x, y) of lone bright dots; burnt: (x0, y0, x1, y1) set to white; dark: the same set to black.
    """
    rng = random.Random(seed)

    def pixel(x, y):
        if y < bars or y >= h - bars:
            return 0
        sx = x + shift
        base = 70 + 0.5 * (y - bars) + 35.0 * ((sx // 20) % 3) / 2.0 + 25.0 * (((sx // 8) + (y // 8)) % 2)
        v = base * gain + (rng.random() - 0.5) * 2 * grain
        if burnt and burnt[0] <= x < burnt[2] and burnt[1] <= y < burnt[3]:
            v = 255
        if dark and dark[0] <= x < dark[2] and dark[1] <= y < dark[3]:
            v = 8
        if (x, y) in dots:
            v = 255
        return max(0, min(255, int(v)))

    return image(w, h, pixel)


# ----------------------------------------------------------------------------- synthetic logs

def stamp(t):
    d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + ("%06d" % d.microsecond) + "Z"


def field(name, value):
    # the real log writes colour codes around the name and the equals sign
    return "\x1b[3m%s\x1b[0m\x1b[2m=\x1b[0m%s" % (name, value)


def line(t, level, module, text, **fields):
    color = {"INFO": "32", "WARN": "33", "ERROR": "31"}[level]
    tail = " ".join(field(k, v) for k, v in fields.items())
    return "\x1b[2m%s\x1b[0m \x1b[%sm%5s\x1b[0m \x1b[2m%s\x1b[0m\x1b[2m:\x1b[0m %s %s" % (
        stamp(t), color, level, module, text, tail)


def make_log(fps=20.0, gpu=30.0, seconds=60, errors_at=None, over=0, stats=True, worst=40, extra=(), start_frame=100):
    """Lines of a log: a frame summary (and breakdown) every 5 s from T0+5 on."""
    lines = ["msync: up and running.", line(T0, "INFO", "winmac_gpu::metal", "native Metal backend enabled")]
    frame = start_frame
    for k in range(1, seconds // 5 + 1):
        t = T0 + 5 * k
        frame += int(round(fps * 5))
        gpu_errors = 0
        if errors_at is not None and t >= T0 + errors_at:
            gpu_errors = 3
        lines.append(line(t, "INFO", "winmac_gpu::metal", "metal frame summary", frame=frame, fps="%.2f" % fps,
                          frame_ms="%.1f" % (1000.0 / fps), gpu_ms="%.1f" % gpu, gpu_errors=gpu_errors,
                          worst_ms=worst))
        if stats:
            lines.append(line(t, "INFO", "winmac_gpu::metal", "metal cpu breakdown", frame=frame,
                              p95_ms="%.1f" % (1000.0 / fps * 1.3), over_100ms=over))
    lines.extend(extra)
    return "\n".join(lines) + "\n"


def make_run(root, scene_name, side, n, log=None, outcome="ok", fps=20.0, shots=None, same=(), windows=None,
             meta_extra=None, write_meta=True, **log_args):
    """Write one run folder like the runner does. shots: {name: raw rgb}."""
    path = os.path.join(root, scene_name, "%s%d" % (side, n))
    os.makedirs(os.path.join(path, "shots"))
    if log is None:
        log = make_log(fps=fps, **log_args)
    with open(os.path.join(path, "game.log"), "w") as f:
        f.write(log)
    files = []
    for name, (w, h, rgb) in (shots or {}).items():
        with open(os.path.join(path, "shots", name + ".png"), "wb") as f:     # a BMP under a PNG name is read as BMP
            f.write(picture.write_bmp(w, h, rgb))
        files.append({"name": name, "file": "shots/%s.png" % name, "t": T0})
    meta = {"scene": scene_name, "side": side, "n": n, "settings": {"WINMAC_X": "1"} if side == "b" else {},
            "commit": "abc1234def", "mac": {"chip": "Apple M4", "os": "26.0", "memory_gb": 24},
            "outcome": outcome, "reason": "", "started": T0,
            "windows": windows if windows is not None else [{"name": "measure1", "t0": T0 + 10, "t1": T0 + 50}],
            "shots": files, "same": [list(p) for p in same]}
    meta.update(meta_extra or {})
    if write_meta:
        with open(os.path.join(path, "run.json"), "w") as f:
            json.dump(meta, f)
    return path


class PictureTests(unittest.TestCase):
    def test_black_picture(self):
        m = picture.measure_rgb(*image(64, 48, lambda x, y: 3))
        self.assertGreater(m["black"], 0.99)
        self.assertEqual(m["burnt"], 0.0)
        self.assertEqual(m["sparkle"], 0.0)

    def test_dark_scene_is_not_a_picture_of_bars(self):
        w, h, rgb = scene(dark=(0, 0, 160, 120))     # the whole content dark, bars black too
        m = picture.measure_rgb(w, h, rgb)
        self.assertGreater(m["black"], 0.95)

    def test_burnt_share(self):
        w, h, rgb = scene(burnt=(40, 30, 100, 70))
        m = picture.measure_rgb(w, h, rgb)
        clean = picture.measure_rgb(*scene())
        self.assertGreater(m["burnt"], 0.10)
        self.assertLess(clean["burnt"], 0.01)
        self.assertGreater(m["mean"], clean["mean"])

    def test_dark_patch_raises_black_only(self):
        dark = picture.measure_rgb(*scene(dark=(10, 20, 110, 90)))
        clean = picture.measure_rgb(*scene())
        self.assertGreater(dark["black"], clean["black"] + 0.3)
        self.assertLess(abs(dark["burnt"] - clean["burnt"]), 0.01)

    def test_sparkle_found_and_lines_and_edges_ignored(self):
        dots = {(30 + 9 * i, 40 + 5 * (i % 7)) for i in range(12)}
        sparkled = picture.measure_rgb(*scene(gain=0.5, dots=dots))
        clean = picture.measure_rgb(*scene(gain=0.5))
        self.assertGreater(sparkled["sparkle"], 0.0004)
        self.assertEqual(clean["sparkle"], 0.0)
        # a bright vertical line and a bright block are not sparkles
        w, h = 160, 120
        lined = image(w, h, lambda x, y: 255 if (x == 80 and 20 < y < 90) or (100 <= x < 130 and 30 <= y < 60) else 40)
        self.assertEqual(picture.measure_rgb(*lined)["sparkle"], 0.0)

    def test_sparkle_ignores_the_subtitle_band(self):
        w, h = 160, 120
        band = image(w, h, lambda x, y: 255 if y == 108 and x % 6 == 0 and 20 < x < 140 else 30)
        self.assertEqual(picture.measure_rgb(*band)["sparkle"], 0.0)

    def test_grain_is_not_sparkle(self):
        m = picture.measure_rgb(*scene(grain=12, seed=5, gain=0.8))
        self.assertLess(m["sparkle"], 0.0002)

    def test_bars_are_ignored(self):
        with_bars = picture.measure_rgb(*scene(bars=24))
        without = picture.measure_rgb(*scene(bars=0, h=72))
        for key in ("black", "burnt", "mean", "edge_noise"):
            self.assertAlmostEqual(with_bars[key], without[key], delta=0.03, msg=key)
        self.assertLess(with_bars["black"], 0.05)           # the bars did not count as black
        box = picture.content_box(picture._luma_rows(*scene(bars=24)))
        self.assertEqual((box[1], box[3]), (24, 96))

    def test_counter_corner_is_ignored(self):
        w, h, rgb = scene(bars=12)
        px = bytearray(rgb)
        for y in range(14, 19):                    # a small bright counter in the top left of the picture
            for x in range(2, 30):
                px[(y * w + x) * 3:(y * w + x) * 3 + 3] = b"\xff\xff\xff"
        marked = picture.measure_rgb(w, h, bytes(px))
        clean = picture.measure_rgb(w, h, rgb)
        self.assertAlmostEqual(marked["burnt"], clean["burnt"], delta=0.002)

    def test_compare_robust_to_grain_and_small_motion(self):
        base = scene()
        moved = scene(grain=10, seed=9, shift=1)
        other = picture.compare_rgb(base, scene(gain=0.45))
        same = picture.compare_rgb(base, moved)
        self.assertLess(same["difference"], 0.03)
        self.assertGreater(other["difference"], 0.15)
        self.assertGreater(other["difference"], 5 * same["difference"])
        self.assertLess(abs(same["black_change"]), 0.02)
        self.assertLess(abs(same["burnt_change"]), 0.02)

    def test_compare_names_the_kind_of_change(self):
        base = scene()
        darker = picture.compare_rgb(base, scene(dark=(10, 20, 110, 90)))
        burnt = picture.compare_rgb(base, scene(burnt=(40, 30, 120, 90)))
        self.assertGreater(darker["black_change"], 0.3)
        self.assertGreater(burnt["burnt_change"], 0.2)
        self.assertEqual(picture.compare_rgb(base, base)["difference"], 0.0)

    def test_compare_different_sizes(self):
        c = picture.compare_rgb(scene(w=160, h=120), scene(w=200, h=150, bars=15))
        self.assertLess(c["difference"], 0.08)

    def test_bmp_round_trip_and_formats(self):
        w, h, rgb = scene(w=37, h=21, bars=2)         # a width that needs row padding
        self.assertEqual(picture.read_bmp(picture.write_bmp(w, h, rgb)), (w, h, rgb))
        # 32 bit, top-down
        import struct
        rows = [rgb[y * w * 3:(y + 1) * w * 3] for y in range(h)]
        body = b"".join(b"".join(bytes((r[3 * i + 2], r[3 * i + 1], r[3 * i], 255)) for i in range(w)) for r in rows)
        head = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54)
        head += struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, len(body), 0, 0, 0, 0)
        self.assertEqual(picture.read_bmp(head + body), (w, h, rgb))
        with self.assertRaises(ValueError):
            picture.read_bmp(b"not a bmp at all, just text" * 5)
        with self.assertRaises(ValueError):
            picture.measure_rgb(4, 4, b"\0" * 5)


def street(k, ball=None, w=160, h=120):
    """Picture k of a burst: a standing scene with a flickering thin twig and, at `ball` (x, y), a pale ball."""
    def pixel(x, y):
        v = 70 + (x * 7 + y * 13) % 30
        if ball and (x - ball[0]) ** 2 + (y - ball[1]) ** 2 <= 49:
            return (v + 90, v + 88, v + 80)
        if x == 90 and k % 2:                     # one pixel wide: not a visitor
            return (v + 90, v + 90, v + 90)
        if 20 <= x < 40 and 80 <= y < 95 and k % 3 == 0:
            return (v, v + 60, v)                 # a leaf in the sun: brighter in one colour only
        return (v, v, v)
    return image(w, h, pixel)


class BurstTests(unittest.TestCase):
    def test_a_ball_in_some_pictures_is_found_there(self):
        pictures = [street(k, (30 + 6 * k, 50) if 5 <= k <= 9 else None) for k in range(20)]
        seen = picture.visitors_rgb(pictures)
        self.assertEqual(seen["at"], [6, 7, 8, 9, 10])
        self.assertAlmostEqual(seen["share"], 0.25)
        self.assertGreater(seen["area"], 0)

    def test_standing_things_twigs_and_leaves_are_not_visitors(self):
        self.assertEqual(picture.visitors_rgb([street(k, (60, 50)) for k in range(15)])["at"], [])

    def test_too_few_pictures_say_nothing(self):
        self.assertIsNone(picture.visitors_rgb([street(0)] * 3)["share"])

    def test_report_tells_more_visitors_with_the_change(self):
        text, verdict = self.burst_report(4)
        self.assertEqual(verdict, "look")
        self.assertIn("burst air", text)
        self.assertIn("more with the change", text)

    def test_two_runs_a_side_say_nothing_about_a_burst(self):
        text, verdict = self.burst_report(2)
        self.assertEqual(verdict, "pass")
        self.assertIn("needs 4 runs a side", text)

    def burst_report(self, repeats):
        with tempfile.TemporaryDirectory() as out:
            for side, balls in (("a", 0), ("b", 6)):
                for n in range(1, repeats + 1):
                    path = make_run(out, "standing", side, n, meta_extra={
                        "bursts": [{"name": "air", "files": ["shots/air-%03d.png" % k for k in range(12)]}]})
                    for k in range(12):
                        w, h, rgb = street(k, (30 + 8 * k, 50) if k < balls else None)
                        with open(os.path.join(path, "shots", "air-%03d.png" % k), "wb") as f:
                            f.write(picture.write_bmp(w, h, rgb))
            return report.build(out)


class MetricsTests(unittest.TestCase):
    def parse(self, text):
        return metrics.parse(text.splitlines(True))

    def test_window_numbers_with_colour_codes(self):
        log = self.parse(make_log(fps=20.0, gpu=30.0, over=2, worst=140))
        w = metrics.window_of(log, T0 + 10, T0 + 50)
        self.assertAlmostEqual(w["fps"], 20.0, places=3)
        self.assertAlmostEqual(w["gpu_ms"], 30.0, places=3)
        self.assertAlmostEqual(w["p95_ms"], 65.0, places=3)
        self.assertEqual(w["worst_ms"], 140)
        self.assertEqual(w["pauses_100ms"], 2 * 8)        # 8 intervals after the first one (the summary at 10 s is the starting point)
        self.assertEqual(w["gpu_errors"], 0)
        self.assertEqual(w["new_errors"], [])

    def test_missing_values_are_none(self):
        log = self.parse(make_log(stats=False, worst=30))
        w = metrics.window_of(log, T0 + 10, T0 + 50)
        self.assertIsNone(w["p95_ms"])
        self.assertEqual(w["pauses_100ms"], 0)            # no interval had a frame of 100 ms: exactly zero
        log = self.parse(make_log(stats=False, worst=250))
        self.assertGreaterEqual(metrics.window_of(log, T0 + 10, T0 + 50)["pauses_100ms"], 1)
        # a window with fewer than two summaries
        w = metrics.window_of(self.parse(make_log()), T0 + 11, T0 + 14)
        for key in ("fps", "p95_ms", "worst_ms", "gpu_ms", "pauses_100ms", "gpu_errors"):
            self.assertIsNone(w[key], key)
        # nothing at all
        w = metrics.window_of(self.parse(""), T0, T0 + 100)
        self.assertIsNone(w["fps"])
        self.assertEqual(w["new_errors"], [])
        # garbage lines do not raise
        w = metrics.window_of(self.parse("\x00\x01 junk\nmetal frame summary fps=abc\n\r\r\n"), T0, T0 + 5)
        self.assertIsNone(w["fps"])

    def test_gpu_errors_are_counted_inside_the_window(self):
        log = self.parse(make_log(errors_at=30))
        self.assertEqual(metrics.window_of(log, T0 + 10, T0 + 50)["gpu_errors"], 3)
        self.assertEqual(metrics.window_of(log, T0 + 35, T0 + 55)["gpu_errors"], 0)   # already counted before
        self.assertEqual(metrics.window_of(log, T0 + 10, T0 + 25)["gpu_errors"], 0)

    def test_read_log_from_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "game.log")
            with open(p, "w") as f:
                f.write(make_log())
            self.assertAlmostEqual(metrics.window(p, T0 + 10, T0 + 50)["fps"], 20.0, places=3)

    def test_error_signatures(self):
        extra = [
            line(T0 + 20, "ERROR", "winmac_gpu::list", "draw refused: pipeline 0x7f3a at Z:\\Users\\someone\\x.bin", id=123),
            line(T0 + 21, "ERROR", "winmac_gpu::list", "draw refused: pipeline 0x9b11 at Z:\\Users\\someone\\y.bin", id=999),
            line(T0 + 22, "WARN", "winmac_gpu::pipeline", "mesh shader outputs exceed Metal's limit; its draws are likely dropped", hash="abcdef0123456789"),
            line(T0 + 23, "INFO", "winmac_gpu::metal::rt", "metal rt: positions' pool: 3 copies refused", n=3),
            line(T0 + 24, "WARN", "winmac_gpu::texback", "something odd happened with 12 textures"),
            line(T0 + 25, "INFO", "winmac_gpu::metal", "thread 'main' panicked at src/x.rs:1"),
            "0024:err:module:import_dll Library X not found",
        ]
        log = self.parse(make_log(extra=extra))
        sig = metrics.signatures_of(log)
        self.assertEqual(len(sig["errors"]), 2)               # the two refused draws are one signature
        self.assertEqual(sorted(sig["errors"].values()), [1, 2])
        joined = " ".join(sig["errors"])
        self.assertIn("refused", joined)
        self.assertNotIn("0x7f3a", joined)
        self.assertNotIn("someone", joined)
        self.assertEqual(len(sig["warnings"]), 2)             # the odd texture warning and the wine err line
        self.assertFalse(any("mesh shader" in s for s in list(sig["warnings"]) + list(sig["errors"])))
        self.assertFalse(any("copies refused" in s for s in sig["errors"]))

    def test_new_errors_in_window(self):
        early = line(T0 + 2, "ERROR", "winmac_hle", "old problem 1")
        inside = [line(T0 + 20, "ERROR", "winmac_hle", "fresh problem 7"), line(T0 + 21, "ERROR", "winmac_hle", "old problem 2")]
        log = self.parse(make_log(extra=[early] + inside))
        # the lines were appended after the summaries, but carry their own times
        w = metrics.window_of(log, T0 + 10, T0 + 50)
        self.assertEqual(len(w["new_errors"]), 1)
        self.assertIn("fresh problem", w["new_errors"][0])


class JudgeTests(unittest.TestCase):
    def test_inside_the_spread_is_the_same(self):
        j = report.judge([20.0, 20.8], [19.6, 20.3], 0.05, 0.5, True)
        self.assertEqual(j["status"], "same")

    def test_clear_difference(self):
        self.assertEqual(report.judge([20.0, 20.4], [15.0, 15.3], 0.05, 0.5, True)["status"], "worse")
        self.assertEqual(report.judge([20.0, 20.4], [25.0, 25.3], 0.05, 0.5, True)["status"], "better")
        self.assertEqual(report.judge([10, 12], [30, 33], 0.0, 2.0, False)["status"], "worse")

    def test_overlap_or_big_spread_is_not_clear(self):
        self.assertEqual(report.judge([20.0, 26.0], [22.0, 24.0], 0.05, 0.5, True)["status"], "same")
        self.assertEqual(report.judge([20.0, 30.0], [10.0, 21.0], 0.05, 0.5, True)["status"], "same")   # overlap
        self.assertEqual(report.judge([20.0, 28.0], [18.0, 19.0], 0.05, 0.5, True)["status"], "same")   # gap smaller than spread

    def test_single_runs_need_a_bigger_gap(self):
        self.assertEqual(report.judge([20.0], [19.0], 0.05, 0.5, True)["status"], "same")
        self.assertEqual(report.judge([20.0], [17.0], 0.05, 0.5, True)["status"], "worse")

    def test_missing_values(self):
        self.assertEqual(report.judge([None], [1.0], 0.05, 0.5, True)["status"], "unknown")
        self.assertEqual(report.judge([], [], 0.05, 0.5, True)["status"], "unknown")


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def build(self):
        return report.build(self.out)

    def runs(self, a=(20.0, 20.4), b=(20.1, 20.3), scene_name="drive", **kw):
        for i, f in enumerate(a, 1):
            make_run(self.out, scene_name, "a", i, fps=f, **kw)
        for i, f in enumerate(b, 1):
            make_run(self.out, scene_name, "b", i, fps=f, **kw)

    def test_alike_passes_and_says_no_measurable_difference(self):
        self.runs()
        md, verdict = self.build()
        self.assertEqual(verdict, "pass")
        self.assertIn("no measurable difference", md)
        self.assertNotIn("faster", md)
        self.assertNotIn("slower", md)
        self.assertIn("Not covered", md)
        self.assertIn("**Verdict: PASS**", md)

    def test_small_change_inside_noise_is_not_called_slower(self):
        self.runs(a=(20.0, 21.0), b=(19.5, 20.6))
        md, verdict = self.build()
        self.assertEqual(verdict, "pass")
        self.assertNotIn("worse by", md)

    def test_clear_slowdown_is_look(self):
        self.runs(a=(20.0, 20.4), b=(15.0, 15.3))
        md, verdict = self.build()
        self.assertEqual(verdict, "look")
        self.assertIn("worse by", md)
        self.assertIn("fps", md)

    def test_more_pauses_is_look(self):
        for i in (1, 2):
            make_run(self.out, "drive", "a", i, over=0)
            make_run(self.out, "drive", "b", i, over=2)         # 14 pauses in the window against 0
        md, verdict = self.build()
        self.assertEqual(verdict, "look")
        self.assertIn("pauses", md)

    def test_clear_speedup_is_still_a_pass(self):
        self.runs(a=(15.0, 15.3), b=(20.0, 20.4))
        md, verdict = self.build()
        self.assertEqual(verdict, "pass")
        self.assertIn("better by", md)

    def test_no_b_is_a_single_check(self):
        for i in (1, 2):
            make_run(self.out, "standing", "a", i, fps=24.0)
        md, verdict = self.build()
        self.assertEqual(verdict, "pass")
        self.assertIn("no baseline", md)
        self.assertNotIn("no measurable difference", md.split("## Not covered")[0])
        self.assertNotIn("Baseline (a)", md)

    def test_no_b_gpu_errors_fail(self):
        make_run(self.out, "standing", "a", 1, errors_at=30)
        md, verdict = self.build()
        self.assertEqual(verdict, "fail")
        self.assertIn("GPU errors", md)

    def test_no_b_error_line_is_look(self):
        extra = [line(T0 + 20, "ERROR", "winmac_hle", "bad thing 1")]
        make_run(self.out, "standing", "a", 1, extra=extra)
        _, verdict = self.build()
        self.assertEqual(verdict, "look")

    def test_crash_fails(self):
        self.runs()
        make_run(self.out, "spin", "a", 1)
        make_run(self.out, "spin", "b", 1, outcome="crash", meta_extra={"reason": "game exited with 139 in /Users/jo/x"})
        md, verdict = self.build()
        self.assertEqual(verdict, "fail")
        self.assertIn("crashed", md)
        self.assertNotIn("/Users/jo", md)

    def test_crashed_run_is_left_out_of_the_numbers(self):
        make_run(self.out, "spin", "a", 1, fps=20.0)
        make_run(self.out, "spin", "a", 2, fps=20.2)
        make_run(self.out, "spin", "b", 1, fps=20.1)
        make_run(self.out, "spin", "b", 2, outcome="crash", fps=3.0)
        md, verdict = self.build()
        self.assertEqual(verdict, "fail")
        section = md.split("## spin")[1]
        self.assertNotIn("3.0", section)          # the crashed run's 3 fps is not in the table

    def test_gpu_errors_on_b_fail(self):
        make_run(self.out, "drive", "a", 1)
        make_run(self.out, "drive", "b", 1, errors_at=30)
        md, verdict = self.build()
        self.assertEqual(verdict, "fail")

    def test_gpu_errors_on_both_sides_is_only_look(self):
        make_run(self.out, "drive", "a", 1, errors_at=30)
        make_run(self.out, "drive", "b", 1, errors_at=30)
        _, verdict = self.build()
        self.assertEqual(verdict, "look")

    def test_new_error_signature_on_b_only_fails(self):
        shared = line(T0 + 20, "ERROR", "winmac_hle", "known problem 1")
        new = line(T0 + 22, "ERROR", "winmac_gpu", "draw refused at 0xdead")
        make_run(self.out, "drive", "a", 1, extra=[shared])
        make_run(self.out, "drive", "b", 1, extra=[line(T0 + 20, "ERROR", "winmac_hle", "known problem 9"), new])
        md, verdict = self.build()
        self.assertEqual(verdict, "fail")
        self.assertIn("draw refused", md)
        self.assertNotIn("known problem", md.split("## drive")[0])      # the shared one is not a finding

    def test_error_on_both_sides_is_not_new(self):
        e = line(T0 + 20, "ERROR", "winmac_hle", "known problem 1")
        make_run(self.out, "drive", "a", 1, extra=[e])
        make_run(self.out, "drive", "b", 1, extra=[e])
        _, verdict = self.build()
        self.assertEqual(verdict, "pass")

    def test_known_false_alarm_is_ignored(self):
        w = line(T0 + 20, "WARN", "winmac_gpu::pipeline", "mesh shader outputs exceed Metal's limit; its draws are likely dropped", hash="abcdef0123456789")
        make_run(self.out, "drive", "a", 1)
        make_run(self.out, "drive", "b", 1, extra=[w])
        _, verdict = self.build()
        self.assertEqual(verdict, "pass")

    def test_new_warning_on_b_is_look(self):
        w = line(T0 + 20, "WARN", "winmac_gpu", "something unusual 5")
        make_run(self.out, "drive", "a", 1)
        make_run(self.out, "drive", "b", 1, extra=[w])
        _, verdict = self.build()
        self.assertEqual(verdict, "look")

    def test_one_missing_repeat_is_noted_and_still_judged(self):
        make_run(self.out, "drive", "a", 1, fps=20.0)
        make_run(self.out, "drive", "a", 2, fps=20.4)
        make_run(self.out, "drive", "b", 1, fps=15.0)
        md, verdict = self.build()
        self.assertEqual(verdict, "look")                      # 15 against 20 is far outside even the default spread
        self.assertIn("2 baseline runs but 1 runs with the change", md)
        make_run(self.out, "walk", "a", 1, fps=20.0)
        make_run(self.out, "walk", "a", 2, fps=20.4)
        make_run(self.out, "walk", "b", 1, fps=19.6)
        md, _ = self.build()
        self.assertIn("walk: 2 baseline runs but 1", md)

    def test_run_folder_without_run_json_is_look(self):
        make_run(self.out, "drive", "a", 1)
        make_run(self.out, "drive", "b", 1)
        make_run(self.out, "drive", "b", 2, write_meta=False)
        md, verdict = self.build()
        self.assertEqual(verdict, "look")
        self.assertIn("run.json missing", md)

    def test_aborted_run_is_look(self):
        make_run(self.out, "drive", "a", 1)
        make_run(self.out, "drive", "b", 1, outcome="aborted", meta_extra={"reason": "battery"})
        md, verdict = self.build()
        self.assertEqual(verdict, "look")
        self.assertIn("did not finish", md)

    def test_empty_results(self):
        md, verdict = self.build()
        self.assertEqual(verdict, "look")
        self.assertIn("No results", md)
        self.assertEqual(report.build(os.path.join(self.out, "nothing here"))[1], "look")

    def test_window_without_log_lines_does_not_break(self):
        make_run(self.out, "drive", "a", 1, log="msync: up\n")
        make_run(self.out, "drive", "b", 1, log="")
        md, verdict = self.build()
        self.assertEqual(verdict, "pass")
        self.assertIn("n/a", md)

    def test_picture_pair_worse_with_the_change(self):
        good = {"before": scene(seed=1), "after": scene(seed=2, grain=6)}
        bad = {"before": scene(seed=1), "after": scene(seed=2, grain=6, dark=(10, 20, 120, 100))}
        for i in (1, 2):
            make_run(self.out, "pause", "a", i, shots=good, same=[("before", "after")])
            make_run(self.out, "pause", "b", i, shots=bad, same=[("before", "after")])
        md, verdict = self.build()
        self.assertEqual(verdict, "look")
        self.assertIn("more with the change", md)
        self.assertIn("black change", md)

    def test_picture_pair_equal_on_both_sides_passes(self):
        shots = {"before": scene(seed=1), "after": scene(seed=2, grain=6, shift=1)}
        for i in (1, 2):
            make_run(self.out, "pause", "a", i, shots=shots, same=[("before", "after")])
            make_run(self.out, "pause", "b", i, shots=shots, same=[("before", "after")])
        md, verdict = self.build()
        self.assertEqual(verdict, "pass")
        self.assertIn("1 shot proves nothing".replace("1 shot", "One shot"), md)

    def test_picture_pair_over_the_limit_without_a(self):
        shots = {"before": scene(), "after": scene(gain=0.4, dark=(0, 0, 160, 120))}
        make_run(self.out, "pause", "a", 1, shots=shots, same=[("before", "after")])
        md, verdict = self.build()
        self.assertEqual(verdict, "look")
        self.assertIn("over the fixed limit", md)

    def test_a_black_shot_is_never_a_pass(self):
        with tempfile.TemporaryDirectory() as out:
            make_run(out, "standing", "a", 1, shots={"start": image(160, 120, lambda x, y: (1, 1, 2))})
            text, verdict = report.build(out)
        self.assertEqual(verdict, "look")
        self.assertIn("shot start is almost all black", text)
        self.assertNotIn("change (b)", text)

    def test_missing_shot_is_noted(self):
        shots = {"before": scene()}
        make_run(self.out, "pause", "a", 1, shots=shots, same=[("before", "after")])
        md, verdict = self.build()
        self.assertIn("not compared", md)

    def test_unreadable_picture_is_noted_not_fatal(self):
        path = make_run(self.out, "pause", "a", 1, shots={"before": scene(), "after": scene()}, same=[("before", "after")])
        with open(os.path.join(path, "shots", "after.png"), "wb") as f:
            f.write(b"\x89PNG not really")
        def load(p):
            with open(p, "rb") as f:
                return picture.read_bmp(f.read())

        md, verdict = report.build(self.out, load_image=load)
        self.assertIn("shot after not read", md)

    def test_no_personal_paths_in_report(self):
        extra = [line(T0 + 20, "ERROR", "winmac_hle", "cannot open /Users/someone/Downloads/x.bin and C:\\Users\\someone\\y")]
        make_run(self.out, "drive", "a", 1)
        make_run(self.out, "drive", "b", 1, extra=extra)
        md, _ = self.build()
        self.assertNotIn("someone", md)

    def test_report_is_markdown_with_header_info(self):
        self.runs()
        md, _ = self.build()
        self.assertIn("Apple M4", md)
        self.assertIn("WINMAC_X=1", md)
        self.assertTrue(md.startswith("# Scene test report"))


if __name__ == "__main__":
    unittest.main()
