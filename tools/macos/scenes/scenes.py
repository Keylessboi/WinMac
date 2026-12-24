#!/usr/bin/env python3
"""Scene tests: the game plays demanding scenes by itself, with and without a change, and a report comes out.

    scenes.py list                          the shipped scenes
    scenes.py check                         parse every shipped scene (no game, no Mac needed)
    scenes.py run <game exe> --save DIR [--scene NAME ...] [--a K=V ...] [--b K=V ...] [--build-b CHECKOUT]
                 [--repeat N] [--out DIR]
    scenes.py report DIR                    the Markdown report of an earlier run

`--a` is the baseline and `--b` the change: settings (environment variables, `WINMAC_X=1`) and/or another
checkout (`--build-b`, already built) with its own tools/macos/repro-native.sh. Without a B side each scene is
checked once with the current build. Runs go A B A B ..., 25 s apart. The game's own launcher starts it; only
the processes this runner started are ever stopped. The player's save folder is only read: every run gets a
fresh COPY of `--save` as its data folder (WINMAC_DATA_DIR) and the copy is deleted afterwards.

Read docs/scene-tests.md first. Python 3.9, standard library only; the screenshots need macOS and the Screen
Recording permission for the terminal that runs this (without it the run goes on without pictures).
"""
import argparse
import datetime
import getpass
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import scenefile  # noqa: E402

ROOT = HERE.parents[2]
LAUNCHERS = ("tools/macos/repro-native.sh", "tools/macos/play-main-mac.sh")
# The world is reached when the first upscaler dispatch of the 3D picture is logged: "MetalFX upscaling recorded" or
# "Metal bilinear upscaling recorded" (crates/winmac-hle/src/modules/fidelityfx/spatial.rs), or the bridge's line for
# FSR 4 (tools/metal/bridge/mtl4-cmd-submit.h). The menus never log it.
WORLD_PATTERN = r"upscaling recorded|first FSR 4 frame encoded"
DEFAULT_SCENE_SKIP = ("soak",)          # twenty minutes: only when asked for
RESERVED = ("WINMAC_DATA_DIR", "WINMAC_CONTROLS_FILE", "WINMAC_SUPPORT_DIR", "WINMAC_KEYS_FILE", "WINMAC_KEYS",
            "WINMAC_SAVES_FOLDER")
SETTING_NAME = re.compile(r"(WINMAC_|WINE|FEX_)[A-Z0-9_]*$|RAYS$")
MAX_SAVE_BYTES = 4 << 30                # a saves folder is megabytes; more means the wrong folder was given
GPU_IDLE_BYTES = 3_000_000_000          # as tools/macos/bench-native.sh
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
VERDICT_EXIT = {"pass": 0, "look": 3, "fail": 4}


class Refusal(Exception):
    """The runner will not start (the reason is printed as it is)."""


class SessionAbort(Exception):
    """Stops the whole session: the Mac was unplugged, the owner pressed Ctrl+C, a game is running."""


class Interrupted(KeyboardInterrupt):
    pass


class GameEnded(Exception):
    pass


class WorldTimeout(Exception):
    pass


def say(message):
    print(message, flush=True)


# ---------------------------------------------------------------------------------------------------------------
# What the runner asks of the Mac. Tests replace SYS with a fake.

class System:
    def is_mac(self):
        return platform.system() == "Darwin"

    def run(self, argv, timeout=15):
        """(returncode, stdout) of a short helper command; (None, '') when it is missing or hangs."""
        try:
            p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                               timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None, ""
        return p.returncode, p.stdout.decode("utf-8", "replace")

    def on_battery(self):
        code, out = self.run(["pmset", "-g", "batt"])
        if code != 0:
            return None
        if "Battery Power" in out:
            return True
        if "AC Power" in out:
            return False
        return None

    def game_running(self):
        code, _ = self.run(["pgrep", "-f", r"winmac\.exe"])
        return code == 0 if code in (0, 1) else None

    def mac_info(self):
        info = {"chip": None, "os": None, "memory_gb": None}
        if not self.is_mac():
            return info
        code, out = self.run(["sysctl", "-n", "machdep.cpu.brand_string"])
        info["chip"] = out.strip() or None
        code, out = self.run(["sw_vers", "-productVersion"])
        info["os"] = out.strip() or None
        code, out = self.run(["sysctl", "-n", "hw.memsize"])
        if out.strip().isdigit():
            info["memory_gb"] = int(round(int(out) / 2 ** 30))
        return info

    def gpu_memory(self):
        """Bytes the GPU holds ('In use system memory'), or None when it cannot be read."""
        if not self.is_mac():
            return None
        code, out = self.run(["ioreg", "-r", "-d", "1", "-c", "AGXAccelerator", "-w0"])
        m = re.search(r'"In use system memory"=(\d+)', out)
        return int(m.group(1)) if m else None

    def screen_access(self):
        """True or False from the Screen Recording permission of this terminal; None when unknown."""
        if not self.is_mac():
            return None
        script = 'ObjC.import("CoreGraphics"); String(!!$.CGPreflightScreenCaptureAccess())'
        code, out = self.run(["osascript", "-l", "JavaScript", "-e", script])
        if code != 0:
            return None
        return {"true": True, "false": False}.get(out.strip())

    def process_table(self):
        """{pid: (ppid, pgid)} of every process."""
        table = {}
        code, out = self.run(["ps", "-A", "-o", "pid=,ppid=,pgid="])
        if code == 0:
            for line in out.splitlines():
                f = line.split()
                if len(f) == 3 and all(x.isdigit() for x in f):
                    table[int(f[0])] = (int(f[1]), int(f[2]))
            return table
        proc = Path("/proc")
        if proc.is_dir():
            for d in proc.iterdir():
                if d.name.isdigit():
                    try:
                        rest = (d / "stat").read_text().rsplit(")", 1)[1].split()
                        table[int(d.name)] = (int(rest[1]), int(rest[2]))
                    except (OSError, IndexError, ValueError):
                        pass
        return table

    def family(self, root):
        """The pids this runner started under `root`: the root's descendants and what is left of its group."""
        table = self.process_table()
        found = {root} if root in table else set()
        grew = True
        while grew:
            grew = False
            for pid, (ppid, pgid) in table.items():
                if pid not in found and (ppid in found or pgid == root):
                    found.add(pid)
                    grew = True
        return sorted(found)

    def find_window(self, pids):
        """The id of the largest ordinary window owned by one of `pids`, or None."""
        script = ('ObjC.import("CoreGraphics");'
                  'var l=ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(1,0)));'
                  'l.map(function(w){var b=w.kCGWindowBounds||{};'
                  'return [w.kCGWindowNumber,w.kCGWindowOwnerPID,w.kCGWindowLayer,b.Width,b.Height].join("\\t");})'
                  '.join("\\n");')
        code, out = self.run(["osascript", "-l", "JavaScript", "-e", script])
        if code != 0:
            return None
        return pick_window(out, pids)

    def capture(self, window_id, path):
        """(ok, why) for one screencapture of window `window_id` into `path`."""
        code, _ = self.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(window_id), str(path)], timeout=20)
        if code is None:
            return False, "screencapture did not run or did not finish"
        if code != 0:
            return False, f"screencapture failed (code {code})"
        return True, ""

    def caffeinate(self):
        """Keeps the Mac and its display awake while this runner lives; returns the helper process or None."""
        if not (self.is_mac() and shutil.which("caffeinate")):
            return None
        try:
            return subprocess.Popen(["caffeinate", "-d", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return None


SYS = System()


def pick_window(listing, pids):
    """The id of the largest layer-0 window (at least 200x200) of `pids` in a `id pid layer width height` listing."""
    best, best_area = None, 0
    pids = set(pids)
    for line in listing.splitlines():
        f = line.split("\t")
        if len(f) != 5:
            continue
        try:
            wid, pid, layer, w, h = int(f[0]), int(f[1]), int(f[2]), float(f[3]), float(f[4])
        except ValueError:
            continue
        if pid in pids and layer == 0 and w >= 200 and h >= 200 and w * h > best_area:
            best, best_area = wid, w * h
    return best


# ---------------------------------------------------------------------------------------------------------------
# Small helpers

def utc_stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")


def wine_path(path):
    """The Z: drive path Wine gives the same file (as tools/macos/winmac.sh does)."""
    return "Z:" + str(path).replace("/", "\\")


def is_within(path, folder):
    path, folder = Path(os.path.realpath(path)), Path(os.path.realpath(folder))
    return path == folder or folder in path.parents


def scrub(value):
    """`value` with every home folder and user name taken out, for run.json."""
    if isinstance(value, dict):
        return {scrub(k): scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    if not isinstance(value, str):
        return value
    home = str(Path.home())
    if len(home) > 1:
        value = value.replace(home, "~")
    value = re.sub(r"/(Users|home)/[^/\s\"']+", "~", value)
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no user name known: nothing to take out
        user = ""
    if len(user) >= 3:
        value = re.sub(r"\b" + re.escape(user) + r"\b", "user", value)
    return value


def write_json(path, data):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(scrub(data), indent=2, sort_keys=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def git_commit(checkout):
    """Short commit of `checkout`, with +dirty when tracked files differ; None when unknown."""
    code, out = SYS.run(["git", "-C", str(checkout), "rev-parse", "--short", "HEAD"])
    if code != 0 or not out.strip():
        return None
    commit = out.strip()
    code, out = SYS.run(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=no"])
    return commit + "+dirty" if code == 0 and out.strip() else commit


def fingerprint(folder):
    """A hash of the names, sizes and times of everything under `folder` (to see that nothing wrote to it)."""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames.sort()
        for name in sorted(filenames):
            p = os.path.join(dirpath, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            h.update(f"{os.path.relpath(p, folder)}\0{st.st_size}\0{st.st_mtime_ns}\n".encode("utf-8", "replace"))
    return h.hexdigest()


def survey(folder):
    """(bytes, files, symlinks) under `folder`."""
    size = files = 0
    links = []
    for dirpath, dirnames, filenames in os.walk(folder):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            if os.path.islink(p):
                links.append(os.path.relpath(p, folder))
        for name in filenames:
            try:
                size += os.lstat(os.path.join(dirpath, name)).st_size
                files += 1
            except OSError:
                pass
    return size, files, links


def copy_tree(src, dst):
    """Copies folder `src` to the new folder `dst` (an APFS clone where the Mac can make one)."""
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if SYS.is_mac():
        code, _ = SYS.run(["cp", "-cR", str(src), str(dst)], timeout=600)
        if code == 0:
            return
        shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, symlinks=True)


def parse_settings(items):
    """['K=V', ...] -> {K: V}; refuses names the runner owns or that are not game switches."""
    out = {}
    for item in items or []:
        key, eq, value = item.partition("=")
        if not eq:
            raise Refusal(f"'{item}' is not K=V")
        if not SETTING_NAME.match(key):
            raise Refusal(f"'{key}' is not a WinMac switch (WINMAC_*, RAYS, WINE*, FEX_*)")
        if key in RESERVED:
            raise Refusal(f"{key} is set by the runner itself (saves and keys); leave it out")
        if "\n" in value or "\0" in value:
            raise Refusal(f"the value of {key} has a line break")
        out[key] = value
    return out


# ---------------------------------------------------------------------------------------------------------------
# Held keys

class Keys:
    """The keys the game holds right now: a file the game re-reads (WINMAC_KEYS_FILE), rewritten as holds start
    and end. Written whole and moved into place, so the game never reads half a line."""

    def __init__(self, path, clock=time.monotonic):
        self.path = Path(path)
        self.clock = clock
        self.holds = []                 # (keys, until)
        self.written = None
        self.history = []               # (clock, names) for each change written
        self.write(())

    def hold(self, keys, seconds):
        self.holds.append((tuple(keys), self.clock() + seconds))
        self.tick()

    def current(self):
        now = self.clock()
        names = []
        for keys, until in self.holds:
            if until > now:
                for k in keys:
                    if k not in names:
                        names.append(k)
        return tuple(names)

    def next_expiry(self):
        ends = [until for _, until in self.holds]
        return min(ends) if ends else None

    def tick(self):
        now = self.clock()
        self.holds = [(k, u) for k, u in self.holds if u > now]
        names = self.current()
        if names != self.written:
            self.write(names)

    def write(self, names):
        tmp = Path(str(self.path) + ".new")
        tmp.write_text(" ".join(names) + "\n", encoding="ascii")
        os.replace(tmp, self.path)
        self.written = tuple(names)
        self.history.append((self.clock(), tuple(names)))

    def clear(self):
        """Nothing held any more, whatever happens next (also called when the run failed)."""
        self.holds = []
        try:
            self.write(())
        except OSError:
            try:
                self.path.write_text("\n")
            except OSError:
                pass


class LogTail:
    """Reads what the game has printed since the last look."""

    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0
        self.rest = ""

    def lines(self):
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return []
        self.offset += len(data)
        text = self.rest + data.decode("utf-8", "replace")
        parts = text.split("\n")
        self.rest = parts.pop()
        return [ANSI.sub("", p) for p in parts]


# ---------------------------------------------------------------------------------------------------------------
# Plan and refusals

class Settings:
    """Everything one invocation decided, so that tests build it without the command line."""

    def __init__(self, **kw):
        self.exe = None
        self.save = None
        self.out = None
        self.scenes = []                # Scene objects
        self.checkout = {"a": ROOT, "b": None}
        self.settings = {"a": {}, "b": {}}
        self.has_b = False
        self.repeat = 1
        self.gap = 25.0
        self.settle = 30.0
        self.world_timeout = 600.0
        self.quiet_timeout = 300.0      # how long to wait for the first pipelines; 0: do not look
        self.world_pattern = WORLD_PATTERN
        self.allow_battery = False
        self.pictures = True
        self.__dict__.update(kw)


def plan_runs(scenes, has_b, repeat):
    """[(scene, side, n)] in the order they run: per scene A1 B1 A2 B2 ..."""
    runs = []
    for scene in scenes:
        for n in range(1, repeat + 1):
            runs.append((scene, "a", n))
            if has_b:
                runs.append((scene, "b", n))
    return runs


def find_launcher(checkout):
    for rel in LAUNCHERS:
        p = Path(checkout) / rel
        if p.is_file():
            return p
    return None


def require_idle(error):
    running = SYS.game_running()
    if running is None:
        raise error("cannot check for a running game (pgrep)")
    if running:
        raise error("a WinMac game is already running; this runner never stops a game it did not start")
    # stop_family needs the process table even when no screenshots are taken.
    if os.getpid() not in SYS.process_table():
        raise error("cannot read the process table (ps) to stop the game after the run")


def preflight(s):
    """Raises Refusal when this invocation must not start. Reads only; writes nothing."""
    if not SYS.is_mac():
        raise Refusal("the game runs only on an Apple Silicon Mac (scenes.py check and list work anywhere)")
    exe = Path(s.exe)
    if not exe.is_file():
        raise Refusal("the game executable is not a file you can read: " + str(exe))
    save = Path(s.save)
    if not save.is_dir():
        raise Refusal("--save must be a saves folder (it is not a folder): " + str(save))
    out = Path(s.out)
    for side in ("a", "b"):
        co = s.checkout.get(side)
        if co is None:
            continue
        if find_launcher(co) is None:
            raise Refusal(f"checkout {side.upper()} has no tools/macos/repro-native.sh: {co}")
        if side == "b" and not (Path(co) / "target").is_dir():
            raise Refusal(f"checkout B has no target/ folder: build it first, a build inside the run would time out: {co}")
        if is_within(out, co):
            raise Refusal("--out is inside a checkout; results and pictures must not land in a git tree: " + str(out))
    if s.has_b and s.settings["a"] == s.settings["b"] and not s.checkout.get("b"):
        raise Refusal("A and B are the same: give --b settings or --build-b")
    if s.checkout.get("b") and os.path.realpath(s.checkout["b"]) == os.path.realpath(s.checkout["a"]) \
            and s.settings["a"] == s.settings["b"]:
        raise Refusal("A and B are the same checkout with the same settings")
    if is_within(out, save) or is_within(save, out):
        raise Refusal("--out and --save must be separate folders")
    if is_within(exe, save):
        raise Refusal("--save holds the game executable: give the saves folder, not the game's folder")
    size, files, links = survey(save)
    if links:
        raise Refusal("the save folder holds symbolic links, which a copy would keep pointing at the live folder: "
                      + ", ".join(links[:3]))
    if files == 0:
        raise Refusal("the save folder has no files in it")
    if size > MAX_SAVE_BYTES:
        raise Refusal(f"the save folder is {size >> 20} MiB: a saves folder is small, so this is probably the wrong "
                      "folder (never the game's own files)")
    probe = out
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        free = None
    if free is not None and free < 2 * size + (256 << 20):
        raise Refusal("not enough free space to copy the save folder for a run")
    if not s.scenes:
        raise Refusal("no scene to run")
    if out.exists() and any(out.iterdir()):
        for scene, side, n in plan_runs(s.scenes, s.has_b, s.repeat):
            if (out / scene.name / f"{side}{n}").exists():
                raise Refusal(f"{out / scene.name / f'{side}{n}'} already exists: give a new --out")
    require_idle(Refusal)
    if SYS.on_battery() and not s.allow_battery:
        raise Refusal("the Mac is on battery power: plug it in (the numbers drift on battery), or --allow-battery")
    return size, files


# ---------------------------------------------------------------------------------------------------------------
# One run

class RunState:
    def __init__(self, s, scene, side, n):
        self.s, self.scene, self.side, self.n = s, scene, side, n
        self.dir = Path(s.out) / scene.name / f"{side}{n}"
        self.work = Path(s.out) / ".work" / f"{scene.name}-{side}{n}"
        self.proc = None
        self.keys = None
        self.tail = None
        self.notes = []
        self.shots = []
        self.bursts = []
        self.windows = []
        self.t_start = None
        self.world_after = None
        self.step = None
        self.keys_used = False
        self.last_battery = time.monotonic()
        self.shot_failures = 0

    def label(self):
        return f"{self.side}{self.n} {self.scene.name}"


def build_env(s, side, keys_path, data, support):
    env = {k: v for k, v in os.environ.items() if k not in RESERVED}
    env["WINMAC_HOST_KEYS"] = "0"        # keys typed at the Mac must not reach the game (docs/tuning.md)
    env["NO_COLOR"] = "1"
    env["WINMAC_METAL_STATS"] = "1"      # report.py needs it for p95 and exact pause counts; --a/--b may set it
    env.update(s.settings[side])
    env["WINMAC_DATA_DIR"] = wine_path(data)
    env["WINMAC_CONTROLS_FILE"] = wine_path(Path(data) / "controls.ini")
    env["WINMAC_SUPPORT_DIR"] = str(support)      # saves-folder.sh is never run with WINMAC_DATA_DIR set; this is a net
    env["WINMAC_KEYS_FILE"] = wine_path(keys_path)
    return env


def check_health(r):
    """Raises when the run has to end: the game is gone, the user pressed Ctrl+C, the Mac was unplugged."""
    code = r.proc.poll()
    if code is not None:
        raise GameEnded(code)
    if not r.s.allow_battery and time.monotonic() - r.last_battery > 30:
        r.last_battery = time.monotonic()
        if SYS.on_battery():
            raise SessionAbort("the Mac was unplugged during the run")


def pause(r, seconds, until_pattern=None):
    """Waits `seconds`, keeping the held keys right and noticing a dead game. Returns True when the pattern showed."""
    end = time.monotonic() + seconds
    pattern = re.compile(until_pattern) if until_pattern else None
    while True:
        r.keys.tick()
        check_health(r)
        if pattern:
            for line in r.tail.lines():
                if pattern.search(line):
                    return True
        now = time.monotonic()
        if now >= end:
            return False
        nap = min(0.25, end - now)
        nxt = r.keys.next_expiry()
        if nxt is not None:
            nap = min(nap, max(0.002, nxt - now))
        time.sleep(max(0.002, nap))


PIPELINES = re.compile(r"metal frame summary.*?\bpipelines=\[([0-9, ]+)\]")
QUIET_GROWTH = 10                       # new pipelines between two summaries (5 s) that still count as quiet


def wait_for_pipelines(r):
    """On a first start the world appears bit by bit while its pipelines are compiled: black, then without cars or
    heads. Waits until two summaries in a row bring (almost) no new ones, so that a scene never starts on that."""
    if not r.s.quiet_timeout:
        return
    begin = time.monotonic()
    last, quiet, seen = None, 0, begin
    while time.monotonic() - begin < r.s.quiet_timeout:
        for line in r.tail.lines():
            m = PIPELINES.search(line)
            if not m:
                continue
            made = sum(int(x) for x in m.group(1).split(","))
            quiet = quiet + 1 if last is not None and made - last <= QUIET_GROWTH else 0
            last, seen = made, time.monotonic()
        if quiet >= 2:
            waited = time.monotonic() - begin
            if waited > 20:
                r.notes.append(f"waited {waited:.0f} s for the first pipelines to be compiled")
            return
        if time.monotonic() - seen > 20:
            r.notes.append("the log has no frame summaries to tell whether pipelines are still being compiled")
            return
        pause(r, 1.0)
    r.notes.append(f"pipelines were still being compiled after {r.s.quiet_timeout:.0f} s: things may be missing in the "
                   "pictures and the speed is not the usual one; run it again")


def take_burst(r, step):
    """`count` pictures, a step apart (or as fast as screencapture goes), kept under shots/NAME-001.png ..."""
    files = []
    for i in range(1, step.count + 1):
        due = time.monotonic() + step.seconds
        name = f"{step.name}-{i:03d}"
        if take_shot(r, name, keep=False):
            files.append(f"shots/{name}.png")
        if not r.s.pictures:
            break
        pause(r, max(0.0, due - time.monotonic()))
    if files:
        r.bursts.append({"name": step.name, "files": files})


def take_shot(r, name, keep=True):
    """True when the picture was taken; `keep`: it is a shot of its own, not one of a burst."""
    s = r.s
    if not s.pictures:
        return False
    pids = SYS.family(r.proc.pid)
    wid = SYS.find_window(pids)
    path = r.dir / "shots" / f"{name}.png"
    ok, why = False, "no game window found to take a picture of"
    if wid is not None:
        ok, why = SYS.capture(wid, path)
        if ok:
            try:
                good = path.stat().st_size > 0 and path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
            except OSError:
                good = False
            if not good:
                ok, why = False, "screencapture wrote no usable picture"
    if ok:
        r.shot_failures = 0
        if keep:
            r.shots.append({"name": name, "file": f"shots/{name}.png", "t": time.time()})
        return True
    r.shot_failures += 1
    try:
        if path.exists() and path.stat().st_size == 0:
            path.unlink()
    except OSError:
        pass
    r.notes.append(f"shot {name} failed: {why}")
    if not r.shots and not r.bursts and r.shot_failures >= 2:
        s.pictures = False
        message = ("pictures are off: " + why + ". The terminal needs the Screen Recording permission "
                   "(System Settings, Privacy & Security, Screen & System Audio Recording). Going on without pictures.")
        r.notes.append(message)
        say("  " + message)
    return False


def run_steps(r):
    for step in r.scene.steps:
        r.step = step
        if step.kind == "wait":
            pause(r, step.seconds)
        elif step.kind == "press":
            r.keys_used = True
            r.keys.hold(step.keys, step.seconds)
            pause(r, step.seconds)
        elif step.kind == "hold":
            r.keys_used = True
            r.keys.hold(step.keys, step.seconds)
            if not step.background:
                pause(r, step.seconds)
        elif step.kind == "shot":
            take_shot(r, step.name)
        elif step.kind == "burst":
            take_burst(r, step)
        elif step.kind == "measure":
            t0 = time.time()
            pause(r, step.seconds)
            r.windows.append({"name": step.name, "t0": t0, "t1": time.time()})
        # `same` is only a statement about two shots, kept in run.json


def stop_family(proc, root_pids_hint=()):
    """Stops what this runner started: SIGTERM, a wait, then SIGKILL for what is left. Nothing else is touched."""
    def alive():
        return [p for p in SYS.family(proc.pid) if p != os.getpid()]

    for sig, wait in ((signal.SIGTERM, 15.0), (signal.SIGKILL, 5.0)):
        victims = alive()
        if not victims:
            if proc.poll() is not None:
                break
            # ps can fail after launch. Only signal the private group while our own
            # child still leads the session made by start_new_session=True.
            try:
                if os.getsid(proc.pid) == proc.pid:
                    os.killpg(proc.pid, sig)
                else:
                    proc.send_signal(sig)
            except ProcessLookupError:
                pass
        for pid in victims:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        end = time.monotonic() + wait
        while time.monotonic() < end:
            if proc.poll() is not None and not alive():
                break
            time.sleep(0.1)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def wait_gpu_idle(timeout=60.0):
    end = time.monotonic() + timeout
    while True:
        held = SYS.gpu_memory()
        if held is None or held < GPU_IDLE_BYTES:
            return
        if time.monotonic() > end:
            raise SessionAbort(f"the GPU still holds {held >> 20} MiB from an earlier run: wait, or reboot")
        time.sleep(2)


def execute(s, scene, side, n):
    """One run. Returns the run.json dict; raises SessionAbort (after writing it) when the whole session must stop."""
    r = RunState(s, scene, side, n)
    checkout = s.checkout["b"] if side == "b" and s.checkout["b"] else s.checkout["a"]
    launcher = find_launcher(checkout)
    r.dir.mkdir(parents=True, exist_ok=False)
    (r.dir / "shots").mkdir()
    r.work.mkdir(parents=True)
    data, support = r.work / "data", r.work / "support"
    support.mkdir()
    result = {
        "scene": scene.name, "side": side, "n": n, "settings": dict(s.settings[side]),
        "commit": git_commit(checkout), "mac": SYS.mac_info(), "outcome": "aborted", "reason": "not finished",
        "started": time.time(), "windows": [], "shots": [], "bursts": [], "same": [], "notes": [],
    }
    write_json(r.dir / "run.json", result)
    outcome, reason, abort = "aborted", "not finished", None
    before = fingerprint(s.save)
    try:
        wait_gpu_idle()
        require_idle(SessionAbort)
        copy_tree(s.save, data)
        r.keys = Keys(r.work / "keys.txt")
        env = build_env(s, side, r.work / "keys.txt", data, support)
        log = open(r.dir / "game.log", "wb")
        try:
            r.proc = subprocess.Popen([str(launcher), str(s.exe)], cwd=str(checkout), env=env, stdin=subprocess.DEVNULL,
                                      stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        finally:
            log.close()
        r.tail = LogTail(r.dir / "game.log")
        r.t_start = time.monotonic()
        result["started"] = time.time()
        say(f"  started the game (scene {scene.name}, {scene.title or ''}); waiting up to {s.world_timeout:.0f} s for the world")
        if not pause_for_world(r):
            outcome, reason = "timeout", f"the world was not reached within {s.world_timeout:.0f} s"
        else:
            r.world_after = time.monotonic() - r.t_start
            say(f"  world after {r.world_after:.0f} s; settling {s.settle:.0f} s")
            pause(r, s.settle)
            wait_for_pipelines(r)
            run_steps(r)
            outcome, reason = "ok", "the scene ran to its end"
    except GameEnded as ended:
        where = "before the world" if r.world_after is None else f"at line {r.step.line} ({r.step.kind})" if r.step else "while settling"
        code = ended.args[0]
        how = f"killed by signal {-code}" if code < 0 else f"exit code {code}"
        outcome, reason = "crash", f"the game ended ({how}) {where}, {time.monotonic() - r.t_start:.0f} s after the start"
    except SessionAbort as e:
        outcome, reason, abort = "aborted", str(e), e
    except KeyboardInterrupt:
        outcome, reason, abort = "aborted", "interrupted (Ctrl+C or a stop signal)", SessionAbort("interrupted")
    except Exception as e:  # noqa: BLE001 - the run keeps what it has and says what broke
        outcome, reason = "aborted", f"the runner failed: {e.__class__.__name__}: {e}"
        abort = SessionAbort(reason)
    finally:
        try:
            if r.keys is not None:
                r.keys.clear()
        finally:
            try:
                if r.proc is not None:
                    stop_family(r.proc)
            finally:
                shutil.rmtree(r.work, ignore_errors=True)
    if r.keys_used and r.tail is not None:
        text = (r.dir / "game.log").read_text("utf-8", "replace") if (r.dir / "game.log").exists() else ""
        if "WINMAC_KEYS_FILE" not in text:
            r.notes.append("the game log never mentions WINMAC_KEYS_FILE: this build may lack the switch, "
                           "and then the scene's keys did nothing")
    if fingerprint(s.save) != before:
        r.notes.append("the save folder changed while this run was going (the runner only reads it: something else wrote)")
    if r.world_after is not None:
        result["world_seconds"] = round(r.world_after, 1)
    result.update({
        "outcome": outcome, "reason": reason, "windows": r.windows, "shots": r.shots, "bursts": r.bursts,
        "same": scene.pairs(),
        "notes": r.notes, "ended": time.time(),
    })
    write_json(r.dir / "run.json", result)
    try:
        (Path(s.out) / ".work").rmdir()
    except OSError:
        pass
    say(f"  {outcome}: {reason}")
    if abort is not None:
        raise abort
    return result


def pause_for_world(r):
    """True when the log shows the world; False after the timeout. Raises GameEnded when the game dies first."""
    return pause(r, r.s.world_timeout, r.s.world_pattern)


# ---------------------------------------------------------------------------------------------------------------
# Commands

def run_session(s):
    """Runs every planned run. Returns the list of run.json dicts written (also on an abort, via SessionAbort.results)."""
    plan = plan_runs(s.scenes, s.has_b, s.repeat)
    s.out = Path(s.out)
    s.out.mkdir(parents=True, exist_ok=True)
    results = []
    caffeine = SYS.caffeinate()
    def stop_signal(*_):
        raise Interrupted()

    old = signal.signal(signal.SIGTERM, stop_signal)
    try:
        say(f"{len(plan)} run(s): " + " ".join(f"{sc.name}:{sd}{n}" for sc, sd, n in plan))
        for i, (scene, side, n) in enumerate(plan):
            if i:
                say(f"waiting {s.gap:.0f} s before the next run")
                try:
                    time.sleep(max(0.0, s.gap))
                except KeyboardInterrupt:
                    abort = SessionAbort("interrupted")
                    abort.results = results
                    raise abort from None
            say(f"[{i + 1}/{len(plan)}] {side}{n} {scene.name}: {scene.title}")
            if scene.needs:
                say(f"  the save must be: {scene.needs}")
            try:
                results.append(execute(s, scene, side, n))
            except SessionAbort as e:
                e.results = results
                raise
    finally:
        signal.signal(signal.SIGTERM, old)
        if caffeine is not None:
            caffeine.terminate()
    return results


def shipped():
    return scenefile.load_all(HERE)


def cmd_list(args):
    scenes, problems = shipped()
    for name, sc in scenes.items():
        print(f"{name:15} {sc.seconds():5.0f} s  {sc.title}")
        if sc.why:
            print(f"{'':22}why:   {sc.why}")
        if sc.needs:
            print(f"{'':22}needs: {sc.needs}")
    for p in problems:
        print(scenefile.format_problem(p), file=sys.stderr)
    return 1 if problems else 0


def cmd_check(args):
    scenes, problems = shipped()
    for name, sc in scenes.items():
        print(f"ok  {name}: {len(sc.steps)} steps, {sc.seconds():.0f} s")
    for p in problems:
        print(scenefile.format_problem(p), file=sys.stderr)
    if not scenes and not problems:
        print("no scenes found", file=sys.stderr)
        return 1
    return 1 if problems else 0


def run_report(out):
    try:
        import report
    except ImportError:
        print("report.py is not in this folder: the results are in " + str(out), file=sys.stderr)
        return None
    markdown, verdict = report.build(Path(out))
    try:
        (Path(out) / "report.md").write_text(markdown, encoding="utf-8")
    except OSError:
        pass
    print(markdown)
    print(f"verdict: {verdict}")
    return verdict


def cmd_report(args):
    out = Path(args.dir)
    if not out.is_dir():
        print(f"{out}: not a folder", file=sys.stderr)
        return 2
    verdict = run_report(out)
    return 2 if verdict is None else VERDICT_EXIT.get(verdict, 0)


def choose_scenes(names):
    scenes, problems = shipped()
    if problems:
        raise Refusal("a shipped scene does not parse (scenes.py check): " + scenefile.format_problem(problems[0]))
    if not names:
        return [sc for n, sc in scenes.items() if n not in DEFAULT_SCENE_SKIP]
    chosen = []
    for n in names:
        if n not in scenes:
            raise Refusal(f"no scene '{n}'; the scenes are: " + ", ".join(scenes))
        if scenes[n] not in chosen:
            chosen.append(scenes[n])
    return chosen


def settings_from_args(args):
    a = parse_settings([x for group in (args.a or []) for x in group])
    b = parse_settings([x for group in (args.b or []) for x in group])
    has_b = bool(b) or bool(args.build_b)
    checkout_a = Path(args.checkout).resolve() if args.checkout else ROOT
    checkout_b = Path(args.build_b).resolve() if args.build_b else None
    if args.build_b and not checkout_b.is_dir():
        raise Refusal("--build-b is not a folder: " + args.build_b)
    repeat = args.repeat if args.repeat is not None else (2 if has_b else 1)
    if not 1 <= repeat <= 10:
        raise Refusal("--repeat must be 1 to 10")
    out = Path(args.out) if args.out else Path.home() / "Library" / "Caches" / "winmac-scenes" / utc_stamp()
    return Settings(
        exe=Path(args.exe).expanduser(), save=Path(args.save).expanduser(), out=out.expanduser(),
        scenes=choose_scenes(args.scene), checkout={"a": checkout_a, "b": checkout_b},
        settings={"a": a, "b": b}, has_b=has_b, repeat=repeat, gap=args.gap, settle=args.settle,
        world_timeout=args.world_timeout, world_pattern=args.world_pattern, allow_battery=args.allow_battery,
        pictures=not args.no_shots)


def cmd_run(args):
    try:
        s = settings_from_args(args)
        s.exe = s.exe.resolve() if s.exe.exists() else s.exe
        preflight(s)
    except Refusal as e:
        print("not started: " + str(e), file=sys.stderr)
        return 2
    if s.pictures:
        access = SYS.screen_access()
        if access is False:
            s.pictures = False
            say("pictures are off: this terminal has no Screen Recording permission (System Settings, Privacy & "
                "Security, Screen & System Audio Recording). Going on without pictures; the speed numbers are not affected.")
    live = None
    saver = find_launcher(s.checkout["a"])
    if saver is not None:
        code, out = SYS.run(["sh", str(Path(saver).parent / "saves-folder.sh"), "path"])
        live = out.strip() if code == 0 else None
    if live and os.path.realpath(live) == os.path.realpath(s.save):
        say("--save is your live saves folder: it is only read; every run plays on a copy that is deleted afterwards.")
    say("keep your hands off the keyboard and mouse while this runs, and do not lock the screen.")
    try:
        results = run_session(s)
    except SessionAbort as e:
        print(f"stopped: {e}. Results so far are in {s.out}", file=sys.stderr)
        run_report(s.out)
        return 130 if "interrupted" in str(e) else 1
    verdict = run_report(s.out)
    if verdict is None:
        return 0
    return VERDICT_EXIT.get(verdict, 0)


def build_parser():
    p = argparse.ArgumentParser(prog="scenes.py", description=__doc__.split("\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="the shipped scenes").set_defaults(func=cmd_list)
    sub.add_parser("check", help="parse every shipped scene, no game").set_defaults(func=cmd_check)
    r = sub.add_parser("run", help="play scenes and write the results")
    r.add_argument("exe", help="the game's executable (outside this repository)")
    r.add_argument("--save", required=True, help="a saves folder; it is copied, never written")
    r.add_argument("--scene", action="append", nargs="+", default=None,
                   help="scene names (default: all but soak, which takes twenty minutes)")
    r.add_argument("--a", action="append", nargs="+", metavar="K=V", help="settings of the baseline")
    r.add_argument("--b", action="append", nargs="+", metavar="K=V", help="settings of the change")
    r.add_argument("--build-b", metavar="CHECKOUT", help="a built checkout that plays B with its own launcher")
    r.add_argument("--checkout", help="the checkout that plays A (default: this one)")
    r.add_argument("--repeat", type=int, default=None, help="runs of each side (default 2 with B, else 1)")
    r.add_argument("--out", help="results folder, outside any git tree (default: ~/Library/Caches/winmac-scenes/<time>)")
    r.add_argument("--gap", type=float, default=25.0, help="seconds between runs (default 25)")
    r.add_argument("--settle", type=float, default=30.0, help="seconds after the world shows before the scene starts")
    r.add_argument("--world-timeout", type=float, default=600.0, help="seconds to wait for the world (default 600)")
    r.add_argument("--world-pattern", default=WORLD_PATTERN, help="regex of the log line that shows the world")
    r.add_argument("--allow-battery", action="store_true", help="run on battery power")
    r.add_argument("--no-shots", action="store_true", help="take no pictures")
    r.set_defaults(func=cmd_run)
    q = sub.add_parser("report", help="the report of a results folder")
    q.add_argument("dir")
    q.set_defaults(func=cmd_report)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if getattr(args, "scene", None):
        args.scene = [n for group in args.scene for n in group]
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
