#!/usr/bin/env python3
"""Tests of the scene parser and the runner: synthetic data and a fake game, so they run on any host.

    python3 tools/macos/scenes/test_run.py

The fake game is a small script that prints log lines, reads WINMAC_KEYS_FILE and writes into WINMAC_DATA_DIR;
each test makes its own fake checkouts, save folders and results folder in a temporary folder.
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import scenefile  # noqa: E402
import scenes  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"

FAKE_GAME = textwrap.dedent('''
    import os, signal, subprocess, sys, time

    def posix(p):
        return p[2:].replace("\\\\", "/") if p[:2] == "Z:" else p

    def log(text):
        print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " INFO " + text, flush=True)

    mode = os.environ.get("WINMAC_FAKE_MODE", "ok")
    data = posix(os.environ.get("WINMAC_DATA_DIR", ""))
    keys = posix(os.environ.get("WINMAC_KEYS_FILE", ""))
    log("fake game starting; save folder " + data)
    log("CONTROLS " + os.environ.get("WINMAC_CONTROLS_FILE", ""))
    log("HOSTKEYS " + os.environ.get("WINMAC_HOST_KEYS", ""))
    child = subprocess.Popen(["sleep", "300"])
    log("CHILD %d" % child.pid)
    if data and os.path.isdir(data):
        first = sorted(os.listdir(data))
        log("DATA " + " ".join(first))
        with open(os.path.join(data, "written-by-game.sav"), "w") as f:
            f.write("x")
    time.sleep(float(os.environ.get("WINMAC_FAKE_WORLD_DELAY", "0.3")))
    if mode == "noworld":
        time.sleep(300)
    log("MetalFX upscaling recorded")
    log("WINMAC_KEYS_FILE: live key file in use")
    start = time.time()
    last = None
    while True:
        try:
            now = open(keys).read().split()
        except OSError:
            now = ["<unreadable>"]
        if now != last:
            log("KEYS_NOW " + " ".join(now))
            last = now
        if mode == "crash" and time.time() - start > 0.6:
            log("fatal: simulated crash")
            sys.exit(3)
        time.sleep(0.01)
''')


def make_checkout(root, name, target=True):
    """A fake checkout: tools/macos/repro-native.sh starts the fake game."""
    co = Path(root) / name
    (co / "tools" / "macos").mkdir(parents=True)
    (co / "tools" / "macos" / "fakegame.py").write_text(FAKE_GAME)
    launcher = co / "tools" / "macos" / "repro-native.sh"
    launcher.write_text(f"#!/bin/sh\nexec '{sys.executable}' \"$(dirname \"$0\")/fakegame.py\" \"$@\"\n")
    launcher.chmod(0o755)
    if target:
        (co / "target").mkdir()
    return co


class FakeSystem(scenes.System):
    """The Mac's helpers, made up. Process listing and killing stay real."""

    def __init__(self):
        self.battery = False
        self.running = False
        self.access = True
        self.window = 77
        self.capture_result = (True, "")
        self.captures = 0
        self.on_capture = None

    def is_mac(self):
        return True

    def on_battery(self):
        return self.battery

    def game_running(self):
        return self.running

    def mac_info(self):
        return {"chip": "Apple Test", "os": "99.0", "memory_gb": 24}

    def gpu_memory(self):
        return None

    def screen_access(self):
        return self.access

    def find_window(self, pids):
        return self.window

    def capture(self, window_id, path):
        self.captures += 1
        if self.on_capture:
            self.on_capture()
        ok, why = self.capture_result
        if ok:
            Path(path).write_bytes(PNG)
        return ok, why

    def caffeinate(self):
        return None


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)
        self.fake = FakeSystem()
        self._old_sys = scenes.SYS
        scenes.SYS = self.fake
        self.addCleanup(setattr, scenes, "SYS", self._old_sys)
        self.save = self.tmp / "saves"
        (self.save / "title" / "saves").mkdir(parents=True)
        (self.save / "title" / "saves" / "slot1.sav").write_text("live save")
        (self.save / "controls.ini").write_text("; keys\n")
        self.exe = self.tmp / "game" / "title.exe"
        self.exe.parent.mkdir()
        self.exe.write_text("not a real game")
        self.out = self.tmp / "out"
        self.co_a = make_checkout(self.tmp, "co-a")
        self.co_b = make_checkout(self.tmp, "co-b")

    SCENE = ("title Test scene\nwhy testing\nneeds nothing\n"
             "wait 0.2\nhold W 0.5 &\nshot first\nmeasure m1 1\npress Esc 0.2\nshot second\nsame first second\n")

    def settings(self, scene_text=None, b=False, build_b=False, repeat=1, **kw):
        scene = scenefile.parse_scene(scene_text or self.SCENE, "t.scene", "t")
        s = scenes.Settings(
            exe=self.exe, save=self.save, out=self.out, scenes=[scene],
            checkout={"a": self.co_a, "b": self.co_b if build_b else None},
            settings={"a": {}, "b": dict(kw.pop("b_settings", {}))}, has_b=b or build_b, repeat=repeat,
            gap=0.0, settle=0.1, world_timeout=10.0, quiet_timeout=0.0)
        for k, v in kw.items():
            setattr(s, k, v)
        return s

    def run_json(self, scene, run):
        return json.loads((self.out / scene / run / "run.json").read_text())

    def game_log(self, scene, run):
        return (self.out / scene / run / "game.log").read_text()


class SceneFileTests(unittest.TestCase):
    def test_shipped_scenes_parse(self):
        found, problems = scenefile.load_all(HERE)
        self.assertEqual(problems, [])
        for name in ("standing", "drive", "spin", "pause-indoors", "map", "soak"):
            self.assertIn(name, found)
        for sc in found.values():
            self.assertTrue(sc.title)
            self.assertTrue(sc.windows(), sc.title)
        self.assertGreater(found["soak"].seconds(), 1000)
        self.assertEqual(found["pause-indoors"].pairs(), [["before", "after1"], ["before", "after3"]])

    def test_every_step_kind(self):
        sc = scenefile.parse_scene(textwrap.dedent("""
            # a comment
            title Everything   # trailing comment
            why   Because
            needs a thing
            wait 8
            press Esc 0.2
            press Enter
            hold W+L 6
            hold c 60 &
            shot A
            measure Win 20
            shot B
            same A B
        """), "x.scene", "x")
        self.assertEqual(sc.title, "Everything")
        kinds = [s.kind for s in sc.steps]
        self.assertEqual(kinds, ["wait", "press", "press", "hold", "hold", "shot", "measure", "shot", "same"])
        self.assertEqual(sc.steps[2].seconds, 0.2)
        self.assertEqual(sc.steps[3].keys, ("W", "L"))
        self.assertEqual(sc.steps[4].keys, ("C",))
        self.assertTrue(sc.steps[4].background)
        self.assertEqual(sc.seconds(), 8 + 0.2 + 0.2 + 6 + 20)

    def test_errors_name_file_and_line(self):
        text = "title T\n\n# note\nwait 5\njump 3\npress Bogus 1\nhold W\nshot a b\nsame a b\nmeasure m x\nwait -1\n"
        with self.assertRaises(scenefile.SceneError) as ctx:
            scenefile.parse_scene(text, "bad.scene", "bad")
        lines = {p[1]: p[2] for p in ctx.exception.problems}
        self.assertIn("unknown word 'jump'", lines[5])
        self.assertIn("'Bogus' is not a key name", lines[6])
        self.assertIn("'hold' takes", lines[7])
        self.assertIn("'shot' takes", lines[8])
        self.assertIn("no earlier 'shot'", lines[9])
        self.assertIn("not a number", lines[10])
        self.assertIn("too short", lines[11])
        self.assertTrue(str(ctx.exception).startswith("bad.scene:5: "))

    def test_more_errors(self):
        def problems(text):
            with self.assertRaises(scenefile.SceneError) as ctx:
                scenefile.parse_scene(text, "p.scene", "p")
            return [(p[1], p[2]) for p in ctx.exception.problems]
        self.assertIn((0, "the scene has no 'title' line"), problems("wait 1\n"))
        self.assertIn((0, "the scene has no steps"), problems("title T\n"))
        self.assertIn("is given twice", problems("title A\ntitle B\nwait 1\n")[0][1])
        self.assertIn("already taken at line 2", problems("title T\nshot a\nshot a\n")[0][1])
        self.assertIn("'press' takes", problems("title T\npress W 1 &\n")[0][1])
        self.assertIn("listed twice", problems("title T\nhold W+W 1\n")[0][1])
        self.assertIn("too long", problems("title T\nwait 99999\n")[0][1])
        self.assertIn("different", problems("title T\nshot a\nsame a a\n")[0][1])
        self.assertIn("scene name", self.bad_name()[0][1])

    def bad_name(self):
        with self.assertRaises(scenefile.SceneError) as ctx:
            scenefile.parse_scene("title T\nwait 1\n", "Bad_Name.scene", "Bad_Name")
        return [(p[1], p[2]) for p in ctx.exception.problems]

    def test_hash_inside_a_word_is_not_a_comment(self):
        sc = scenefile.parse_scene("title Level 2#3\nwait 1\n", "h.scene", "h")
        self.assertEqual(sc.title, "Level 2#3")

    def test_one_broken_file_does_not_hide_the_others(self):
        d = Path(tempfile.mkdtemp())
        try:
            (d / "good.scene").write_text("title G\nwait 1\n")
            (d / "bad.scene").write_text("title B\nfly 1\n")
            found, problems = scenefile.load_all(d)
            self.assertEqual(list(found), ["good"])
            self.assertEqual(problems, [("bad.scene", 2, problems[0][2])])
            (d / "binary.scene").write_bytes(b"\xff\xfe\x00")
            _, problems = scenefile.load_all(d)
            self.assertEqual(len(problems), 2)
        finally:
            for f in d.iterdir():
                f.unlink()
            d.rmdir()


class PlanAndKeysTests(unittest.TestCase):
    def test_ab_order(self):
        a = scenefile.parse_scene("title A\nwait 1\n", "a.scene", "a")
        b = scenefile.parse_scene("title B\nwait 1\n", "b.scene", "b")
        order = [(sc.name, side, n) for sc, side, n in scenes.plan_runs([a, b], True, 2)]
        self.assertEqual(order, [("a", "a", 1), ("a", "b", 1), ("a", "a", 2), ("a", "b", 2),
                                 ("b", "a", 1), ("b", "b", 1), ("b", "a", 2), ("b", "b", 2)])
        self.assertEqual([(s, n) for _, s, n in scenes.plan_runs([a], False, 2)], [("a", 1), ("a", 2)])

    def test_keys_file_follows_holds_and_is_whole(self):
        d = Path(tempfile.mkdtemp())
        try:
            now = [100.0]
            k = scenes.Keys(d / "keys.txt", clock=lambda: now[0])
            read = lambda: (d / "keys.txt").read_text()
            self.assertEqual(read(), "\n")
            k.hold(("W", "L"), 6)
            self.assertEqual(read(), "W L\n")
            now[0] = 102
            k.hold(("Enter",), 1)
            k.hold(("W",), 10)               # W is held twice: listed once
            self.assertEqual(read(), "W L Enter\n")
            now[0] = 103.5
            k.tick()
            self.assertEqual(read(), "W L\n")
            now[0] = 106.5
            k.tick()
            self.assertEqual(read(), "W\n")
            self.assertEqual(sorted(os.listdir(d)), ["keys.txt"])      # no half-written file left over
            k.clear()
            self.assertEqual(read(), "\n")
            self.assertEqual(k.holds, [])
            self.assertEqual([names for _, names in k.history], [(), ("W", "L"), ("W", "L", "Enter"), ("W", "L"), ("W",), ()])
        finally:
            for f in d.iterdir():
                f.unlink()
            d.rmdir()

    def test_settings(self):
        self.assertEqual(scenes.parse_settings(["WINMAC_X=1", "RAYS=compute"]), {"WINMAC_X": "1", "RAYS": "compute"})
        for bad in ("PATH=/x", "WINMAC_DATA_DIR=/x", "WINMAC_KEYS=1:Enter", "WINMAC_KEYS_FILE=x", "nonsense", "WINMAC_X=a\nb"):
            with self.assertRaises(scenes.Refusal, msg=bad):
                scenes.parse_settings([bad])

    def test_window_pick(self):
        listing = "5\t100\t0\t1920\t1080\n6\t100\t25\t3000\t30\n7\t200\t0\t3000\t2000\n8\t101\t0\t800\t600\nbad\n"
        self.assertEqual(scenes.pick_window(listing, [100, 101]), 5)
        self.assertEqual(scenes.pick_window(listing, [300]), None)

    def test_scrub_takes_out_home_and_user(self):
        out = scenes.scrub({"p": str(Path.home() / "x" / "y"), "q": "/Users/someone/Library/z", "n": 3})
        self.assertNotIn(str(Path.home()), json.dumps(out))
        self.assertEqual(out["q"], "~/Library/z")
        self.assertEqual(out["n"], 3)

    def test_wine_path(self):
        self.assertEqual(scenes.wine_path("/a/b c/d"), "Z:\\a\\b c\\d")

    def test_world_pattern_matches_every_upscaler(self):
        import re
        pat = re.compile(scenes.WORLD_PATTERN)
        for line in ("2026-12-20T10:00:00Z  INFO MetalFX upscaling recorded m=Quality",
                     "2026-12-20T10:00:00Z  INFO Metal bilinear upscaling recorded input=[1,2]"):
            self.assertTrue(pat.search(line))
        self.assertFalse(pat.search("2026-12-20T10:00:00Z  INFO presenting to a window"))


class RefusalTests(Base):
    def refuses(self, text, writes_nothing=True, **kw):
        s = self.settings(**kw)
        with self.assertRaises(scenes.Refusal) as ctx:
            scenes.preflight(s)
        self.assertIn(text, str(ctx.exception))
        if writes_nothing:
            self.assertFalse(self.out.exists() and any(self.out.iterdir()), "a refusal writes nothing")

    def test_accepts_a_good_setup(self):
        size, files = scenes.preflight(self.settings(b=True, b_settings={"WINMAC_X": "1"}))
        self.assertEqual(files, 2)

    def test_not_a_mac(self):
        self.fake.is_mac = lambda: False
        self.refuses("Apple Silicon Mac")

    def test_missing_exe_and_save(self):
        self.exe.unlink()
        self.refuses("executable")

    def test_save_is_not_a_folder(self):
        self.refuses("must be a saves folder", save=self.tmp / "nope")

    def test_empty_save(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        self.refuses("no files", save=empty)

    def test_symlink_in_save(self):
        (self.save / "link").symlink_to(self.tmp)
        self.refuses("symbolic links")

    def test_big_save(self):
        old = scenes.MAX_SAVE_BYTES
        scenes.MAX_SAVE_BYTES = 5
        self.addCleanup(setattr, scenes, "MAX_SAVE_BYTES", old)
        self.refuses("probably the wrong folder")

    def test_out_inside_a_checkout_or_save(self):
        self.refuses("inside a checkout", out=self.co_a / "results")
        self.refuses("separate folders", out=self.save / "results")
        self.refuses("separate folders", out=self.tmp)       # the save folder is inside it

    def test_save_holding_the_game(self):
        (self.save / "game").mkdir()
        exe = self.save / "game" / "t.exe"
        exe.write_text("x")
        self.refuses("holds the game executable", exe=exe)

    def test_a_and_b_the_same(self):
        self.refuses("A and B are the same", has_b=True)

    def test_b_checkout_not_built(self):
        co = make_checkout(self.tmp, "co-unbuilt", target=False)
        self.refuses("build it first", checkout={"a": self.co_a, "b": co}, has_b=True)

    def test_checkout_without_launcher(self):
        (self.co_b / "tools" / "macos" / "repro-native.sh").unlink()
        self.refuses("no tools/macos/repro-native.sh", checkout={"a": self.co_a, "b": self.co_b}, has_b=True)

    def test_missing_process_table_refuses_before_launch(self):
        self.fake.process_table = lambda: {}
        self.refuses("process table")

    def test_failed_game_check_is_not_an_idle_mac(self):
        self.fake.game_running = lambda: scenes.System.game_running(self.fake)
        for code in (None, 2):
            with self.subTest(code=code):
                self.fake.run = lambda argv, timeout=15: (code, "")
                self.refuses("check for a running game")

    def test_game_already_running(self):
        self.fake.running = True
        self.refuses("already running")

    def test_battery(self):
        self.fake.battery = True
        self.refuses("battery")
        scenes.preflight(self.settings(allow_battery=True))

    def test_existing_results(self):
        (self.out / "t" / "a1").mkdir(parents=True)
        self.refuses("already exists", writes_nothing=False)

    def test_command_line_refuses_with_a_message_and_status_2(self):
        err = self.tmp / "err.txt"
        old = sys.stderr
        sys.stderr = err.open("w")
        try:
            code = scenes.main(["run", str(self.exe), "--save", str(self.save), "--scene", "nope", "--out", str(self.out)])
        finally:
            sys.stderr.close()
            sys.stderr = old
        self.assertEqual(code, 2)
        self.assertIn("no scene 'nope'", err.read_text())

    def test_check_and_list_commands(self):
        self.assertEqual(scenes.main(["check"]), 0)
        self.assertEqual(scenes.main(["list"]), 0)


class RunTests(Base):
    def test_process_table_lost_after_preflight(self):
        s = self.settings()
        self.fake.process_table = lambda: {os.getpid(): (os.getppid(), os.getpgrp())}
        scenes.preflight(s)
        self.fake.process_table = lambda: {}
        with self.assertRaisesRegex(scenes.SessionAbort, "process table"):
            scenes.run_session(s)
        self.assertFalse((self.out / "t" / "a1" / "game.log").exists())

    def test_stop_when_the_process_table_disappears(self):
        self.fake.process_table = lambda: {}
        with subprocess.Popen(["sleep", "2"], start_new_session=True) as owned, \
                subprocess.Popen(["sleep", "5"], start_new_session=True) as other:
            try:
                scenes.stop_family(owned)
                self.assertEqual(owned.returncode, -signal.SIGTERM)
                self.assertIsNone(other.poll())
            finally:
                other.kill()
                owned.kill()

    def test_env_points_the_game_at_the_copy(self):
        os.environ["WINMAC_KEYS"] = "1:Enter"
        os.environ["WINMAC_DATA_DIR"] = "/live"
        self.addCleanup(os.environ.pop, "WINMAC_KEYS", None)
        self.addCleanup(os.environ.pop, "WINMAC_DATA_DIR", None)
        s = self.settings(b_settings={"WINMAC_Q": "2"}, b=True)
        env = scenes.build_env(s, "b", self.tmp / "k.txt", self.tmp / "copy", self.tmp / "sup")
        self.assertEqual(env["WINMAC_DATA_DIR"], scenes.wine_path(self.tmp / "copy"))
        self.assertEqual(env["WINMAC_CONTROLS_FILE"], scenes.wine_path(self.tmp / "copy" / "controls.ini"))
        self.assertEqual(env["WINMAC_KEYS_FILE"], scenes.wine_path(self.tmp / "k.txt"))
        self.assertEqual(env["WINMAC_SUPPORT_DIR"], str(self.tmp / "sup"))
        self.assertNotIn("WINMAC_KEYS", env)
        self.assertEqual(env["WINMAC_Q"], "2")
        self.assertEqual(env["WINMAC_HOST_KEYS"], "0")
        self.assertNotIn("WINMAC_Q", scenes.build_env(s, "a", self.tmp / "k", self.tmp / "c", self.tmp / "s"))

    def test_a_burst_is_listed_as_one_thing(self):
        scene = scenefile.parse_scene("title B\nneeds x\nwait 0.1\nburst air 10 0.1\nshot end\n", "t.scene", "t")
        scenes.run_session(self.settings(scenes=[scene]))
        r = self.run_json("t", "a1")
        self.assertEqual(r["bursts"], [{"name": "air", "files": [f"shots/air-{i:03d}.png" for i in range(1, 11)]}])
        self.assertEqual([x["name"] for x in r["shots"]], ["end"])
        self.assertTrue((self.out / "t" / "a1" / "shots" / "air-010.png").exists())

    def test_the_scene_waits_for_the_first_pipelines(self):
        log = self.tmp / "log"
        log.write_text("")
        r = scenes.RunState(self.settings(quiet_timeout=30.0), scenefile.parse_scene("title T\nwait 1\n", "t.scene", "t"), "a", 1)
        r.tail = scenes.LogTail(log)
        counts = iter([[100, 5], [400, 90], [700, 95], [702, 95], [703, 95]])
        waits = []

        def fake_pause(run, seconds, until_pattern=None):
            waits.append(seconds)
            with open(log, "a") as f:
                f.write("x INFO winmac_gpu::metal: metal frame summary frame=1 fps=9.0 pipelines=%s gpu_errors=0\n" % next(counts))
        real, scenes.pause = scenes.pause, fake_pause
        self.addCleanup(setattr, scenes, "pause", real)
        scenes.wait_for_pipelines(r)
        self.assertEqual(len(waits), 5)                    # the fourth and fifth line bring almost nothing new
        self.assertEqual(r.notes, [])

    def test_burst_mistakes_are_told(self):
        for text, part in (("burst a 5 0.5", "number of pictures"), ("burst a 60", "burst NAME 60 0.5"),
                           ("shot a\nburst a 60 0.5", "already taken"), ("burst a 60 0.5\nshot b\nsame a b", "is a burst")):
            with self.assertRaises(scenefile.SceneError) as e:
                scenefile.parse_scene("title T\n" + text + "\n", "t.scene", "t")
            self.assertIn(part, str(e.exception))

    def test_a_good_run_on_a_copy(self):
        live_before = scenes.fingerprint(self.save)
        decoy = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.addCleanup(decoy.wait, timeout=5)
        self.addCleanup(decoy.kill)
        results = scenes.run_session(self.settings())
        self.assertEqual(len(results), 1)
        r = self.run_json("t", "a1")
        self.assertEqual((r["scene"], r["side"], r["n"], r["outcome"]), ("t", "a", 1, "ok"))
        self.assertEqual(r["mac"], {"chip": "Apple Test", "os": "99.0", "memory_gb": 24})
        self.assertEqual([w["name"] for w in r["windows"]], ["m1"])
        w = r["windows"][0]
        self.assertAlmostEqual(w["t1"] - w["t0"], 1.0, delta=0.4)
        self.assertEqual([s["name"] for s in r["shots"]], ["first", "second"])
        self.assertEqual(r["same"], [["first", "second"]])
        self.assertTrue((self.out / "t" / "a1" / "shots" / "first.png").read_bytes().startswith(b"\x89PNG"))
        # The live folder is untouched; the game wrote into a copy that is gone now.
        self.assertEqual(scenes.fingerprint(self.save), live_before)
        self.assertFalse((self.save / "written-by-game.sav").exists())
        log = self.game_log("t", "a1")
        data_line = [l for l in log.splitlines() if " DATA " in l][0]
        self.assertIn("controls.ini", data_line)
        self.assertIn("title", data_line)
        self.assertIn(str(self.out), log)             # the save folder the game saw is under the results folder
        self.assertNotIn(str(self.save), log.split("fake game starting")[1].split("\n")[0])
        self.assertFalse((self.out / ".work").exists())
        self.assertIn("HOSTKEYS 0", log)
        # The keys went through the file: W held, then Esc, then nothing.
        seen = [l.split("KEYS_NOW ")[1].strip() for l in log.splitlines() if "KEYS_NOW" in l]
        self.assertEqual(seen[0], "")
        self.assertIn("W", seen)
        self.assertIn("Esc", seen)
        self.assertEqual(seen[-1], "")
        self.assertLess(seen.index("W"), seen.index("Esc"))
        # Everything the runner started is stopped; what it did not start is not.
        child = int([l for l in log.splitlines() if " CHILD " in l][0].split()[-1])
        time.sleep(0.2)
        self.assertFalse(self.alive(child), "the game's child process is still running")
        self.assertTrue(self.alive(decoy.pid), "a process the runner did not start was stopped")
        # No personal path or user name in run.json.
        text = (self.out / "t" / "a1" / "run.json").read_text()
        self.assertNotIn(str(Path.home()), text)
        self.assertNotIn(str(self.tmp), text)

    @staticmethod
    def alive(pid):
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], stdout=subprocess.PIPE).stdout.decode().strip()
        return bool(state) and not state.startswith("Z")

    def test_ab_runs_and_a_crash_on_b(self):
        s = self.settings(b=True, repeat=2, b_settings={"WINMAC_FAKE_MODE": "crash"})
        s.settings["a"] = {}
        scene = "title C\nwait 0.3\nmeasure m 1\nwait 1\n"
        s.scenes = [scenefile.parse_scene(scene, "c.scene", "c")]
        results = scenes.run_session(s)
        self.assertEqual([(r["side"], r["n"], r["outcome"]) for r in results],
                         [("a", 1, "ok"), ("b", 1, "crash"), ("a", 2, "ok"), ("b", 2, "crash")])
        starts = [self.run_json("c", d)["started"] for d in ("a1", "b1", "a2", "b2")]
        self.assertEqual(starts, sorted(starts))
        crash = self.run_json("c", "b1")
        self.assertIn("exit code 3", crash["reason"])
        self.assertEqual(crash["settings"], {"WINMAC_FAKE_MODE": "crash"})
        self.assertIn("simulated crash", self.game_log("c", "b1"))

    def test_second_checkout_runs_its_own_launcher(self):
        marker = self.co_b / "tools" / "macos" / "fakegame.py"
        marker.write_text(marker.read_text().replace('log("fake game starting', 'log("checkout B here; fake game starting'))
        s = self.settings(build_b=True, scene_text="title C\nwait 0.2\nmeasure m 1\n")
        scenes.run_session(s)
        self.assertNotIn("checkout B here", self.game_log("t", "a1"))
        self.assertIn("checkout B here", self.game_log("t", "b1"))

    def test_timeout_when_the_world_never_shows(self):
        s = self.settings(b_settings={}, world_timeout=1.5)
        s.settings["a"] = {"WINMAC_FAKE_MODE": "noworld"}
        results = scenes.run_session(s)
        self.assertEqual(results[0]["outcome"], "timeout")
        self.assertIn("world was not reached", results[0]["reason"])
        log = self.game_log("t", "a1")
        child = int([l for l in log.splitlines() if " CHILD " in l][0].split()[-1])
        time.sleep(0.2)
        self.assertFalse(self.alive(child))

    def test_crash_before_the_world(self):
        s = self.settings()
        s.settings["a"] = {"WINMAC_FAKE_MODE": "crash", "WINMAC_FAKE_WORLD_DELAY": "0"}
        s.world_pattern = "will never match"
        s.world_timeout = 3
        # The fake game dies only after its world line; here the pattern never matches, so the crash comes first.
        results = scenes.run_session(s)
        self.assertEqual(results[0]["outcome"], "crash")
        self.assertIn("exit code 3", results[0]["reason"])

    def test_interrupt_keeps_earlier_results_and_clears_the_keys(self):
        made = []
        real = scenes.Keys

        class Spy(real):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                made.append(self)

        scenes.Keys = Spy
        self.addCleanup(setattr, scenes, "Keys", real)
        calls = []

        def capture_then_interrupt():
            calls.append(1)
            if len(calls) == 3:             # the first shot of the second run
                raise KeyboardInterrupt()

        self.fake.on_capture = capture_then_interrupt
        s = self.settings(repeat=2)
        with self.assertRaises(scenes.SessionAbort) as ctx:
            scenes.run_session(s)
        self.assertEqual(len(ctx.exception.results), 1)
        self.assertEqual(self.run_json("t", "a1")["outcome"], "ok")
        second = self.run_json("t", "a2")
        self.assertEqual(second["outcome"], "aborted")
        self.assertIn("interrupted", second["reason"])
        self.assertEqual(made[1].written, ())
        self.assertEqual(made[1].holds, [])
        log = self.game_log("t", "a2")
        child = int([l for l in log.splitlines() if " CHILD " in l][0].split()[-1])
        time.sleep(0.2)
        self.assertFalse(self.alive(child))
        self.assertFalse((self.out / ".work").exists())

    def test_runner_bug_still_writes_run_json_and_stops_the_game(self):
        def boom():
            raise ValueError("synthetic failure")
        self.fake.on_capture = boom
        with self.assertRaises(scenes.SessionAbort):
            scenes.run_session(self.settings())
        r = self.run_json("t", "a1")
        self.assertEqual(r["outcome"], "aborted")
        self.assertIn("ValueError", r["reason"])

    def test_pictures_not_possible_goes_on_without(self):
        self.fake.capture_result = (False, "no permission")
        s = self.settings()
        results = scenes.run_session(s)
        r = self.run_json("t", "a1")
        self.assertEqual(r["outcome"], "ok")
        self.assertEqual(r["shots"], [])
        self.assertTrue(any("shot first failed: no permission" in n for n in r["notes"]))
        self.assertTrue(any("Screen Recording" in n for n in r["notes"]))
        self.assertFalse(s.pictures)
        self.assertEqual(self.fake.captures, 2)            # it stopped trying after the second failure
        self.assertEqual(r["windows"][0]["name"], "m1")    # the numbers are still taken

    def test_no_window_is_a_failed_picture_too(self):
        self.fake.window = None
        scenes.run_session(self.settings())
        r = self.run_json("t", "a1")
        self.assertEqual((r["outcome"], r["shots"]), ("ok", []))
        self.assertTrue(any("no game window" in n for n in r["notes"]))

    def test_a_blank_file_is_not_a_picture(self):
        def empty(window, path):
            Path(path).write_bytes(b"")
            return True, ""
        self.fake.capture = empty
        scenes.run_session(self.settings())
        r = self.run_json("t", "a1")
        self.assertEqual(r["shots"], [])
        self.assertFalse((self.out / "t" / "a1" / "shots" / "first.png").exists())

    def test_no_shots_option_takes_none(self):
        scenes.run_session(self.settings(pictures=False))
        self.assertEqual(self.fake.captures, 0)

    def test_a_write_to_the_live_save_during_a_run_is_noticed(self):
        live = self.save / "title" / "saves" / "slot1.sav"
        self.fake.on_capture = lambda: live.write_text("changed by someone else")
        scenes.run_session(self.settings())
        r = self.run_json("t", "a1")
        self.assertTrue(any("save folder changed" in n for n in r["notes"]))

    def test_each_run_gets_a_fresh_copy(self):
        scenes.run_session(self.settings(repeat=2))
        for run in ("a1", "a2"):
            data_line = [l for l in self.game_log("t", run).splitlines() if " DATA " in l][0]
            self.assertNotIn("written-by-game", data_line)     # the first run's writes are not in the second's copy

    def test_unplugging_aborts_the_session(self):
        s = self.settings()
        orig = scenes.check_health

        def unplug(r):
            self.fake.battery = True
            r.last_battery = 0
            return orig(r)
        scenes.check_health = unplug
        self.addCleanup(setattr, scenes, "check_health", orig)
        with self.assertRaises(scenes.SessionAbort):
            scenes.run_session(s)
        self.assertEqual(self.run_json("t", "a1")["outcome"], "aborted")

    def test_game_started_by_someone_else_during_the_gap_stops_the_session(self):
        s = self.settings(repeat=2)
        scenes.run_session(self.settings())      # a1 exists
        self.out_second = self.tmp / "out2"
        s.out = self.out_second
        flips = []
        orig = self.fake.game_running
        self.fake.game_running = lambda: (flips.append(1) or len(flips) > 0)
        with self.assertRaises(scenes.SessionAbort):
            scenes.run_session(s)
        self.assertEqual(self.run_json_in(self.out_second, "t", "a1")["outcome"], "aborted")

    def run_json_in(self, out, scene, run):
        return json.loads((out / scene / run / "run.json").read_text())

    def test_report_command_runs_report_py_when_there(self):
        calls = []

        class FakeReport:
            @staticmethod
            def build(path):
                calls.append(path)
                return "# report\n", "look"
        sys.modules["report"] = FakeReport
        self.addCleanup(sys.modules.pop, "report", None)
        self.out.mkdir()
        self.assertEqual(scenes.main(["report", str(self.out)]), 3)
        self.assertEqual(calls, [self.out])
        self.assertEqual((self.out / "report.md").read_text(), "# report\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
