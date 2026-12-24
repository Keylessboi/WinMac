#!/usr/bin/env python3
"""Numbers from a WinMac game log for a stretch of time.

    metrics.py game.log T0 T1        print the numbers for [T0, T1] (UTC epoch seconds) as JSON
    metrics.py game.log              print the error signatures of the whole log

Python 3.9, standard library only. Colour codes in the log are removed first.

WinMac writes a `metal frame summary` line every 5 seconds (frames, fps, GPU time, the worst frame,
a running count of GPU errors). With WINMAC_METAL_STATS=1 it also writes a `metal cpu breakdown`
line with frame-time percentiles and the number of frames over 100 ms. With WINMAC_METAL_HITCH_MS=<n>
it writes a `metal hitch` line for each frame longer than n ms. Missing values are None, never guessed.
"""
import calendar
import json
import os
import re
import sys

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
FIELD = re.compile(r'(\w+)=("[^"]*"|\[[^\]]*\]|\S+)')
HEX = re.compile(r"0x[0-9a-fA-F]+")
HASH = re.compile(r"\b[0-9a-f]{12,}\b")
NUM = re.compile(r"\d+(?:\.\d+)?")
PATH = re.compile(r'"?[A-Za-z]:\\[^\s"]*"?|(?:/Users|/home|/Volumes)/[^\s"\']*')
LEVEL = re.compile(r"^\S+\s+(WARN|ERROR|INFO|DEBUG|TRACE)\b")

PAUSE_MS = 100.0

# Lines that look like trouble and are not. Each is seen in healthy sessions.
HARMLESS = (
    "Window move completed without beginning",
    "sanitized non-finite or out-of-range",
    "a typed view outside any wrap",
    "streamed memory:",
    "texture remade",
    "no replacement shaders",
    "no usable replacement",
    "the title retries some reads",
    "texture census",
    "memory governor",
    # Said before linking; a real drop says "after linking: pipeline refused". A known false alarm.
    "mesh shader outputs exceed Metal",
)
# Words that mean a crash on any line that is not a plain INFO counter line.
CRASH_WORDS = ("panicked at", "page fault", "PAGE_FAULT", "access violation", "ACCESS_VIOLATION", "EXCEPTION_",
               "nhandled exception", "stack overflow", "SIGSEGV", "SIGABRT", "SIGBUS", "no frame for", "fatal")
ERROR_WORDS = ("refus", "ailed", "rror", "xception", "cannot", "could not", "denied")
SAVE_WORDS = ("save", "Save", "SAVE", "sarc")

_CACHE = {}


def _timestamp(line):
    """UTC epoch seconds of a stripped log line's leading timestamp, else None."""
    if len(line) > 20 and line[4] == "-" and line[10] == "T" and line[13] == ":":
        try:
            whole = calendar.timegm((int(line[:4]), int(line[5:7]), int(line[8:10]),
                                     int(line[11:13]), int(line[14:16]), int(line[17:19])))
            frac = 0.0
            if line[19:20] == ".":
                digits = re.match(r"\d+", line[20:])
                if digits:
                    frac = float("0." + digits.group(0))
            return whole + frac
        except ValueError:
            return None
    return None


def _fields(line):
    return {k: v for k, v in FIELD.findall(line)}


def _num(fields, key):
    try:
        return float(fields[key])
    except (KeyError, ValueError):
        return None


def signature(text):
    """A line with paths, addresses, hashes and numbers replaced, so the same problem has the same text."""
    x = PATH.sub("P", text)
    x = HEX.sub("H", x)
    x = HASH.sub("H", x)
    x = NUM.sub("N", x)
    x = re.sub(r"^\s*(?:WARN|ERROR|INFO)\s+", "", x)
    return re.sub(r"\s+", " ", x).strip()[:160]


def classify(line):
    """('error' | 'warning' | None, signature) for one stripped log line.

    errors: ERROR lines, crash words, command-buffer failures, failed saves, bridge lines that say so.
    warnings: any other WARN line and Wine's `err:` lines. The known harmless lines are skipped.
    """
    m = LEVEL.match(line) if _timestamp(line) is not None else None
    level = m.group(1) if m else None
    body = line[m.end():].strip() if m else line.strip()
    for text in HARMLESS:
        if text in body:
            return None, None
    kind = None
    if level == "INFO":
        # An INFO line is a counter or a setting; only hard evidence counts.
        if "panicked at" in body or ("failed" in body.lower() and any(w in body for w in SAVE_WORDS)
                                     and "failed=0" not in body and "errors=" not in body):
            kind = "error"
    elif any(w in body for w in CRASH_WORDS):
        kind = "error"
    elif level == "ERROR":
        kind = "error"
    elif "ommand buffer" in body and ("rror" in body or "ailed" in body or "ault" in body):
        kind = "error"
    elif level == "WARN":
        kind = "warning"
    elif level is None:
        if body.startswith(("winmac_metal:", "WinMac:")) and any(w in body for w in ERROR_WORDS):
            kind = "error"
        elif re.match(r"^[0-9a-f]{4}:err:", body):
            kind = "warning"
    if kind is None:
        return None, None
    return kind, signature(body)


class Log:
    """A parsed log: summaries, breakdowns, hitch lines and the error and warning lines, all with times."""

    def __init__(self):
        self.summaries = []     # (t, fields)
        self.breakdowns = []    # (t, fields)
        self.hitches = []       # (t, ms)
        self.issues = []        # (t, 'error'|'warning', signature)
        self.lines = 0
        self.first = None       # time of the first and last stamped line
        self.last = None


def parse(lines):
    log = Log()
    now = None
    for raw in lines:
        segments = raw.split("\r") if "\r" in raw else (raw,)
        for seg in segments:
            if not seg.strip():
                continue
            log.lines += 1
            line = ANSI.sub("", seg) if "\x1b" in seg else seg
            line = line.rstrip("\n")
            t = _timestamp(line)
            if t is not None:
                now = t
                if log.first is None:
                    log.first = t
                log.last = t
            if "metal frame summary" in line:
                fields = _fields(line)
                if t is not None and _num(fields, "fps") is not None:
                    log.summaries.append((t, fields))
                continue
            if "metal cpu breakdown" in line:
                if t is not None:
                    log.breakdowns.append((t, _fields(line)))
                continue
            if "metal hitch:" in line:
                ms = _num(_fields(line), "ms")
                if t is not None and ms is not None:
                    log.hitches.append((t, ms))
                continue
            kind, sig = classify(line)
            if kind:
                log.issues.append((now if now is not None else 0.0, kind, sig))
    return log


def read_log(path):
    """Parse a log file, once per file state."""
    path = os.path.abspath(path)
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    if key not in _CACHE:
        _CACHE.clear()
        with open(path, "r", errors="replace") as f:
            _CACHE[key] = parse(f)
    return _CACHE[key]


def _median(values):
    v = sorted(values)
    if not v:
        return None
    mid = len(v) // 2
    return v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2.0


def window_of(log, t0, t1):
    """The numbers for [t0, t1] of a parsed log. See the module text for what each one is.

    fps        frames per second over the whole 5 s intervals after the first summary in the window
               (the first one is the starting point, so up to 5 s at the start are not counted)
    p95_ms     the middle value of those intervals' p95 frame times; None without WINMAC_METAL_STATS
    worst_ms   the slowest single frame in those intervals (and any hitch line in the window)
    gpu_ms     GPU time per frame, weighted by frames
    pauses_100ms  frames of 100 ms or more. Exact with WINMAC_METAL_STATS; otherwise the number of
               intervals whose slowest frame was 100 ms or more (at least that many)
    gpu_errors GPU errors counted in the window (the log's running count, then minus before)
    new_errors error signatures first seen inside the window
    intervals  how many 5 s intervals the numbers rest on
    """
    out = {"fps": None, "p95_ms": None, "worst_ms": None, "gpu_ms": None, "pauses_100ms": None,
           "gpu_errors": None, "new_errors": [], "intervals": 0}
    inside = [(t, f) for t, f in log.summaries if t0 <= t <= t1]
    before = [(t, f) for t, f in log.summaries if t < t0]
    if inside:
        base = _num(before[-1][1], "gpu_errors") if before else 0.0
        last = _num(inside[-1][1], "gpu_errors")
        if last is not None and base is not None:
            out["gpu_errors"] = int(max(0.0, last - base))
    used = []
    frames = seconds = gpu_weighted = 0.0
    for (pt, pf), (ct, cf) in zip(inside, inside[1:]):
        df = (_num(cf, "frame") or 0) - (_num(pf, "frame") or 0)
        dt = ct - pt
        if df > 0 and dt > 0:
            used.append((ct, cf))
            frames += df
            seconds += dt
            gpu = _num(cf, "gpu_ms")
            if gpu is not None:
                gpu_weighted += df * gpu
    out["intervals"] = len(used)
    if used and seconds > 0:
        out["fps"] = frames / seconds
        gpu_seen = [f for _, f in used if _num(f, "gpu_ms") is not None]
        if len(gpu_seen) == len(used):
            out["gpu_ms"] = gpu_weighted / frames
        worsts = [_num(f, "worst_ms") for _, f in used]
        worsts = [w for w in worsts if w is not None]
        hitch_ms = [ms for t, ms in log.hitches if used[0][0] - 5.0 < t <= used[-1][0]]
        if worsts or hitch_ms:
            out["worst_ms"] = max(worsts + hitch_ms)
        # frame-time percentiles belong to the summary of the same frame
        wanted = set(_num(f, "frame") for _, f in used)
        mine = [f for _, f in log.breakdowns if _num(f, "frame") in wanted]
        p95 = [_num(f, "p95_ms") for f in mine if _num(f, "p95_ms") is not None]
        if p95:
            out["p95_ms"] = _median(p95)
        over = [_num(f, "over_100ms") for f in mine]
        if len(mine) == len(used) and all(o is not None for o in over):
            out["pauses_100ms"] = int(sum(over))
        elif len(worsts) == len(used):
            long_ones = [w for w in worsts if w >= PAUSE_MS]
            if hitch_ms:
                long_ones = [ms for ms in hitch_ms if ms >= PAUSE_MS]
                out["pauses_100ms"] = max(len(long_ones), sum(1 for w in worsts if w >= PAUSE_MS))
            else:
                out["pauses_100ms"] = len(long_ones)
    seen_before = set(sig for t, kind, sig in log.issues if kind == "error" and t < t0)
    out["new_errors"] = sorted(set(sig for t, kind, sig in log.issues
                                   if kind == "error" and t0 <= t <= t1 and sig not in seen_before))
    return out


def window(log_path, t0, t1):
    """window_of for a log file: {"fps","p95_ms","worst_ms","gpu_ms","pauses_100ms","gpu_errors","new_errors"}."""
    return window_of(read_log(log_path), t0, t1)


def signatures_of(log):
    """{"errors": {signature: count}, "warnings": {signature: count}} for the whole log."""
    out = {"errors": {}, "warnings": {}}
    for _, kind, sig in log.issues:
        bucket = out["errors" if kind == "error" else "warnings"]
        bucket[sig] = bucket.get(sig, 0) + 1
    return out


def signatures(log_path):
    return signatures_of(read_log(log_path))


def main(argv):
    try:
        if len(argv) == 4:
            print(json.dumps(window(argv[1], float(argv[2]), float(argv[3])), indent=2))
        elif len(argv) == 2:
            print(json.dumps(signatures(argv[1]), indent=2))
        else:
            print(__doc__)
            return 2
    except (OSError, ValueError) as error:
        print("metrics.py: %s" % error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
