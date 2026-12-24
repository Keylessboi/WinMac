#!/usr/bin/env python3
"""Turn the results of a scene run into a short Markdown report and a verdict.

    report.py OUT_DIR            print the report, exit 0 for pass, 1 for look, 2 for fail

Python 3.9, standard library only. OUT_DIR holds `<scene>/<side><n>/` folders (side a is the
baseline, side b the change, n counts the repeats), each with run.json, game.log and shots/.

Verdict
  fail  a crash or hang, GPU errors, or an error line (by signature) that only the change shows
  look  slower, slower frames or more pauses than the repeats can explain; a picture pair that
        differs more with the change than without it (or over a fixed limit when there is no
        baseline); a warning that is new; a run that did not finish; no results at all
  pass  none of the above. It never means "no bug": the last section says what was not covered.

How two sets of repeats are compared (the same rule for every number)
  The spread is the larger of: the range of the baseline's repeats, the range of the change's
  repeats, and a small floor for that number (so two lucky equal runs do not make a zero spread).
  With only one run on a side the floor is doubled. A difference counts only if the two sets of
  values do not overlap AND the difference of their averages is larger than the spread. Everything
  else is "no measurable difference". Two repeats give a rough spread, not a measured one.
"""
import json
import os
import re
import sys

try:
    from . import metrics, picture
except ImportError:  # run as a script from its own folder
    import metrics
    import picture

# metric: (label, floor as a share of the baseline average, absolute floor, higher is better, decides the verdict)
SPEED = {
    "fps": ("fps", 0.05, 0.5, True, True),
    "p95_ms": ("p95 frame ms", 0.10, 2.0, False, True),
    "pauses_100ms": ("pauses >=100 ms", 0.0, 2.0, False, True),
    "gpu_ms": ("GPU ms/frame", 0.05, 0.5, False, False),
    "worst_ms": ("worst frame ms", 0.25, 20.0, False, False),
}
# For a pair of pictures that should look alike: (label, floor share, absolute floor, fixed limit when there is no baseline)
PAIR = {
    "difference": ("difference", 0.25, 0.01, 0.10),
    "black_change": ("black change", 0.0, 0.02, 0.08),
    "burnt_change": ("burnt change", 0.0, 0.01, 0.04),
}
# For a burst: what shows in some pictures only (label, floor share, absolute floor). No fixed limit without a baseline: a
# street has people and cars that come and go.
BURST = {
    "share": ("pictures with a visitor", 0.25, 0.10),
    "area": ("area of the visitors", 0.25, 0.0005),
}
BURST_RUNS = 4        # runs a side before a burst may decide anything: such things come and go in clusters
BLANK = 0.93          # a shot with this share of black (or white) pixels shows nothing
NOT_COVERED = (
    "Sound, input feel, controller and anything that needs the person to play are not tested.",
    "Only the scenes listed above ran, from one save, on one Mac. Other places and other Macs may differ.",
    "Speed numbers come from the log's 5 second summaries; the first summary of a window is only a "
    "starting point, so up to 5 seconds at the start of each window are not counted.",
    "Two repeats give a rough spread. A difference inside it is reported as no measurable difference, "
    "which is not the same as no difference.",
    "A picture check looks for dark, burnt-out and sparkling areas and edge noise. One picture cannot prove "
    "a bug: a night scene is dark and a sunny window is white. Only `same` pairs and the comparison with "
    "the baseline carry weight. A bug that does not change brightness or dots is not seen.",
    "The log may be missing lines the game did not write (see the notes per run).",
)


# ----------------------------------------------------------------------------- small helpers

def clean_text(text):
    """Remove user names from paths in a text that is about to be pasted into a report."""
    text = str(text)
    text = re.sub(r"(/Users/|/home/)[^/\s\"']+", r"\1~", text)
    text = re.sub(r"([A-Za-z]:\\Users\\)[^\\\s\"']+", r"\1~", text)
    return text.replace("|", "/").replace("\n", " ")


def _fmt(value, digits=1):
    if value is None:
        return "n/a"
    if isinstance(value, int) or (isinstance(value, float) and value == int(value) and digits == 0):
        return str(int(value))
    return ("%." + str(digits) + "f") % value


def _list(values, digits=1):
    return ", ".join(_fmt(v, digits) for v in values) if values else "n/a"


def judge(base, change, rel, floor, higher_is_better=None):
    """Compare two sets of repeats. Returns a dict:

    status   'unknown' (a side has no values), 'same' (no measurable difference), 'better' or 'worse'
             (worse is only used when higher_is_better is not None)
    diff     average of change minus average of base
    spread   the spread the difference had to beat
    """
    base = [v for v in base if v is not None]
    change = [v for v in change if v is not None]
    if not base or not change:
        return {"status": "unknown", "diff": None, "spread": None}
    mb, mc = sum(base) / len(base), sum(change) / len(change)
    allowed = max(floor, rel * abs(mb))
    if len(base) < 2 or len(change) < 2:
        allowed *= 2
    spread = max(max(base) - min(base), max(change) - min(change), allowed)
    diff = mc - mb
    gap = max(min(change) - max(base), min(base) - max(change))
    clear = gap > 0 and abs(diff) > spread
    status = "same"
    if clear:
        if higher_is_better is None:
            status = "higher" if diff > 0 else "lower"
        else:
            status = "better" if (diff > 0) == higher_is_better else "worse"
    return {"status": status, "diff": diff, "spread": spread}


# ----------------------------------------------------------------------------- reading the results

class Run(object):
    def __init__(self, path, side, n):
        self.path, self.side, self.n = path, side, n
        self.name = "%s%d" % (side, n)
        self.meta = None
        self.notes = []
        self.outcome = "missing"
        self.reason = ""
        self.log = None
        self.windows = {}     # window name -> metrics dict
        self.pairs = {}       # (shot a, shot b) -> picture.compare dict
        self.shots = {}       # shot name -> picture.measure dict
        self.bursts = {}      # burst name -> picture.visitors_rgb dict


def _load_json(path):
    with open(path, "r") as f:
        return json.load(f)


def read_run(path, side, n, load_image):
    run = Run(path, side, n)
    meta_path = os.path.join(path, "run.json")
    try:
        run.meta = _load_json(meta_path)
        if not isinstance(run.meta, dict):
            raise ValueError("run.json is not an object")
    except (OSError, ValueError) as error:
        run.notes.append("run.json missing or unreadable (%s)" % clean_text(error))
        return run
    run.outcome = str(run.meta.get("outcome", "missing"))
    run.reason = clean_text(run.meta.get("reason", "") or "")
    log_path = os.path.join(path, "game.log")
    if os.path.exists(log_path):
        try:
            run.log = metrics.read_log(log_path)
        except OSError as error:
            run.notes.append("game.log unreadable (%s)" % clean_text(error))
    else:
        run.notes.append("game.log missing")
    for w in run.meta.get("windows") or []:
        try:
            name, t0, t1 = str(w["name"]), float(w["t0"]), float(w["t1"])
        except (KeyError, TypeError, ValueError):
            run.notes.append("a window entry is incomplete")
            continue
        if run.log is not None:
            run.windows[name] = metrics.window_of(run.log, t0, t1)
    images = {}
    for shot in run.meta.get("shots") or []:
        try:
            name, rel = str(shot["name"]), str(shot["file"])
        except (KeyError, TypeError):
            run.notes.append("a shot entry is incomplete")
            continue
        full = os.path.normpath(os.path.join(path, rel))
        if not full.startswith(os.path.normpath(path) + os.sep):
            run.notes.append("shot %s points outside the run folder" % name)
            continue
        try:
            images[name] = load_image(full)
        except (OSError, ValueError, RuntimeError) as error:
            run.notes.append("shot %s not read (%s)" % (name, clean_text(error)))
            continue
        run.shots[name] = picture.measure_rgb(*images[name])
    for burst in run.meta.get("bursts") or []:
        try:
            name, files = str(burst["name"]), [str(f) for f in burst["files"]]
        except (KeyError, TypeError):
            run.notes.append("a burst entry is incomplete")
            continue
        pictures = []
        for rel in files:
            full = os.path.normpath(os.path.join(path, rel))
            if not full.startswith(os.path.normpath(path) + os.sep):
                run.notes.append("burst %s points outside the run folder" % name)
                break
            try:
                pictures.append(load_image(full, picture.BURST_WIDTH))
            except (OSError, ValueError, RuntimeError) as error:
                run.notes.append("a picture of burst %s not read (%s)" % (name, clean_text(error)))
        try:
            run.bursts[name] = picture.visitors_rgb(pictures)
        except ValueError as error:
            run.notes.append("burst %s not judged (%s)" % (name, clean_text(error)))
    for pair in run.meta.get("same") or []:
        try:
            a, b = str(pair[0]), str(pair[1])
        except (IndexError, TypeError):
            run.notes.append("a same pair is incomplete")
            continue
        if a in images and b in images:
            run.pairs[(a, b)] = picture.compare_rgb(images[a], images[b])
        else:
            run.notes.append("pair %s/%s not compared: a shot is missing" % (a, b))
    return run


def read_results(out_dir, load_image=picture.load):
    """{scene: {'a': [Run], 'b': [Run]}} from the folders under out_dir."""
    scenes = {}
    if not os.path.isdir(out_dir):
        return scenes
    for scene in sorted(os.listdir(out_dir)):
        sdir = os.path.join(out_dir, scene)
        if not os.path.isdir(sdir):
            continue
        sides = {"a": [], "b": []}
        for entry in sorted(os.listdir(sdir)):
            m = re.match(r"^([ab])(\d+)$", entry)
            if m and os.path.isdir(os.path.join(sdir, entry)):
                sides[m.group(1)].append(read_run(os.path.join(sdir, entry), m.group(1), int(m.group(2)), load_image))
        if sides["a"] or sides["b"]:
            for runs in sides.values():
                runs.sort(key=lambda r: r.n)
            scenes[scene] = sides
    return scenes


# ----------------------------------------------------------------------------- judging

class Findings(object):
    def __init__(self):
        self.items = []    # (level, text); level is fail, look or note

    def add(self, level, text):
        if (level, text) not in self.items:
            self.items.append((level, text))

    def verdict(self):
        levels = set(level for level, _ in self.items)
        return "fail" if "fail" in levels else ("look" if "look" in levels else "pass")


def _good(runs):
    return [r for r in runs if r.outcome == "ok"]


def _values(runs, window, key):
    return [r.windows[window].get(key) for r in runs if window in r.windows]


def _gpu_errors(runs):
    out = []
    for r in runs:
        for name, w in r.windows.items():
            if w.get("gpu_errors"):
                out.append((r.name, name, w["gpu_errors"]))
    return out


def _signatures(runs):
    errors, warnings = {}, {}
    for r in runs:
        if r.log is None:
            continue
        sig = metrics.signatures_of(r.log)
        for key, bucket in (("errors", errors), ("warnings", warnings)):
            for text, count in sig[key].items():
                bucket[text] = bucket.get(text, 0) + count
    return errors, warnings


def _speed_rows(scene, base, change, findings):
    """Table rows for every window and metric, and the findings they cause."""
    rows = []
    names = []
    for r in base + change:
        for n in r.windows:
            if n not in names:
                names.append(n)
    for name in names:
        for key, (label, rel, floor, better_high, decides) in SPEED.items():
            a = _values(base, name, key)
            b = _values(change, name, key)
            if not any(v is not None for v in a + b):
                rows.append((name, label, "n/a", "n/a", "not in the log"))
                continue
            digits = 0 if key == "pauses_100ms" else 1
            if not change or not base:
                rows.append((name, label, _list(a, digits), _list(b, digits), ""))
                continue
            j = judge(a, b, rel, floor, better_high)
            if j["status"] == "unknown":
                text = "no values on one side"
            elif j["status"] == "same":
                text = "no measurable difference"
            else:
                word = {"better": "better", "worse": "worse"}[j["status"]]
                text = "%s by %s (spread %s)" % (word, _fmt(abs(j["diff"]), digits if key != "fps" else 1),
                                                 _fmt(j["spread"], digits if key != "fps" else 1))
                if decides and j["status"] == "worse":
                    findings.add("look", "%s, %s: %s, %s against %s (spread %s)" % (
                        scene, name, label, _list(b, digits), _list(a, digits), _fmt(j["spread"], digits)))
                if not decides:
                    text += ", not used for the verdict"
            rows.append((name, label, _list(a, digits), _list(b, digits), text))
    return rows


def _pair_rows(scene, base, change, findings):
    rows = []
    keys = []
    for r in base + change:
        for k in r.pairs:
            if k not in keys:
                keys.append(k)
    for k in keys:
        name = "%s / %s" % k
        problems = []
        for metric, (label, rel, floor, limit) in PAIR.items():
            a = [abs(r.pairs[k][metric]) for r in base if k in r.pairs]
            b = [abs(r.pairs[k][metric]) for r in change if k in r.pairs]
            if not b and not a:
                continue
            text = ""
            if a and b:
                j = judge(a, b, rel, floor, False)
                if j["status"] == "worse":
                    text = "more with the change (spread %s)" % _fmt(j["spread"], 3)
                    problems.append("%s %s with the change against %s without" % (label, _list(b, 3), _list(a, 3)))
                elif j["status"] == "better":
                    text = "less with the change"
                else:
                    text = "no measurable difference"
            elif b and not base:
                if max(b) > limit:
                    text = "over the limit %s" % _fmt(limit, 2)
                    problems.append("%s %s is over the fixed limit %s (no baseline to compare with)" % (
                        label, _list(b, 3), _fmt(limit, 2)))
                else:
                    text = "inside the limit %s" % _fmt(limit, 2)
            rows.append((name, label, _list(a, 3), _list(b, 3), text))
        if problems:
            findings.add("look", "%s, pair %s should look alike: %s" % (scene, name, "; ".join(problems)))
    return rows


def _burst_rows(scene, base, change, findings):
    rows = []
    for name in sorted({n for r in base + change for n in r.bursts}):
        for metric, (label, rel, floor) in BURST.items():
            a, b = ([r.bursts[name][metric] for r in runs if name in r.bursts and r.bursts[name][metric] is not None]
                    for runs in (base, change))
            if not a and not b:
                continue
            text = ""
            if a and b:
                j = judge(a, b, rel, floor, False)
                text = {"worse": "more with the change", "better": "less with the change"}.get(j["status"], "no measurable difference")
                if min(len(a), len(b)) < BURST_RUNS:
                    text = "needs %d runs a side to say anything" % BURST_RUNS
                elif j["status"] == "worse":
                    findings.add("look", "%s, burst %s: %s %s with the change against %s without: open the pictures" % (
                        scene, name, label, _list([v * 100 for v in b], 2), _list([v * 100 for v in a], 2)))
            rows.append((name, label + ", %", _list([v * 100 for v in a], 2), _list([v * 100 for v in b], 2), text))
        for r in base + change:
            if name in r.bursts and r.bursts[name]["at"]:
                at = r.bursts[name]["at"]
                rows.append((name, "seen in %s" % r.name, "", "", "pictures " + ", ".join(map(str, at[:15])) + (" ..." if len(at) > 15 else "")))
    return rows


def _shot_rows(sides):
    """(header, rows) of per-shot numbers. `sides` is [(label, runs)]; the label prefixes the columns."""
    names = []
    for _, runs in sides:
        for r in runs:
            for n in r.shots:
                if n not in names:
                    names.append(n)
    head = ["shot"]
    for label, _ in sides:
        head.extend((label + " " + k).strip() for k in ("black", "burnt", "sparkle", "edge"))
    rows = []
    for n in names:
        cells = [n]
        for _, runs in sides:
            vals = [r.shots[n] for r in runs if n in r.shots]
            for key in ("black", "burnt", "sparkle", "edge_noise"):
                cells.append(_list([v[key] * 100 for v in vals], 2) if vals else "-")
        rows.append(cells)
    return head, rows


def _table(head, rows):
    out = ["| " + " | ".join(head) + " |", "|" + "|".join(" --- " for _ in head) + "|"]
    for row in rows:
        out.append("| " + " | ".join(clean_text(c) for c in row) + " |")
    return out


def _compared(head, rows, with_baseline):
    """A table of base and change; without a baseline its column goes."""
    if not with_baseline:
        head, rows = head[:2] + ["values"] + head[4:], [row[:2] + row[3:] for row in rows]
    return _table(head, rows)


def _describe_side(runs):
    if not runs:
        return "none"
    meta = next((r.meta for r in runs if r.meta), None) or {}
    bits = []
    if meta.get("commit"):
        bits.append("commit %s" % clean_text(str(meta["commit"])[:12]))
    settings = meta.get("settings") or {}
    bits.append(", ".join("%s=%s" % (clean_text(k), clean_text(v)) for k, v in sorted(settings.items())) or "no settings")
    return "; ".join(bits)


def build(out_dir, load_image=picture.load):
    """(markdown, verdict) for a results folder. verdict is 'pass', 'look' or 'fail'."""
    scenes = read_results(out_dir, load_image)
    findings = Findings()
    body = []
    if not scenes:
        findings.add("look", "No results found in the results folder.")
    mac = None
    for sides in scenes.values():
        for runs in sides.values():
            for r in runs:
                if mac is None and r.meta and isinstance(r.meta.get("mac"), dict):
                    mac = r.meta["mac"]
    for scene, sides in scenes.items():
        a_all, b_all = sides["a"], sides["b"]
        single = not (a_all and b_all)
        # the side being judged: b when there is one, otherwise a
        target_all = b_all if b_all else a_all
        base_all = a_all if b_all else []
        label = "the change" if b_all else "the build"
        base, target = _good(base_all), _good(target_all)

        for r in a_all + b_all:
            for note in r.notes:
                findings.add("note", "%s %s: %s" % (scene, r.name, note))
        # outcomes
        for r in target_all:
            if r.outcome in ("crash", "timeout"):
                findings.add("fail", "%s %s: %s%s" % (scene, r.name, "the game crashed" if r.outcome == "crash"
                                                     else "the game hung (timeout)", (": " + r.reason) if r.reason else ""))
            elif r.outcome != "ok":
                findings.add("look", "%s %s: the run did not finish (%s)%s; it is left out of the numbers" % (
                    scene, r.name, r.outcome, (": " + r.reason) if r.reason else ""))
        for r in base_all:
            if r.outcome != "ok":
                findings.add("note", "%s %s: the baseline run ended with %s%s; it is left out of the numbers" % (
                    scene, r.name, r.outcome, (": " + r.reason) if r.reason else ""))
        if a_all and b_all and len(a_all) != len(b_all):
            findings.add("note", "%s: %d baseline runs but %d runs with the change; the spread is a weaker guide" % (
                scene, len(a_all), len(b_all)))
        if target_all and len(target) == 1 and len(target_all) == 1 and not single:
            findings.add("note", "%s: one run per side, so the spread is only a default (--repeat 2 or more)" % scene)
        # GPU errors
        t_err, b_err = _gpu_errors(target), _gpu_errors(base)
        if t_err:
            text = "%s: GPU errors %s" % (scene, ", ".join("%s %s=%d" % t for t in t_err))
            if b_err and not single:
                findings.add("look", text + " (the baseline had GPU errors too)")
            else:
                findings.add("fail", text)
        # error lines
        t_errors, t_warn = _signatures(target)
        b_errors, b_warn = _signatures(base)
        if base:
            for sig in sorted(set(t_errors) - set(b_errors)):
                findings.add("fail", "%s: new error only with the change: %s" % (scene, clean_text(sig)))
            for sig in sorted(set(t_warn) - set(b_warn)):
                findings.add("look", "%s: new warning only with the change: %s" % (scene, clean_text(sig)))
        else:
            for sig in sorted(t_errors):
                findings.add("look", "%s: error line in the log (no baseline to tell if it is new): %s" % (scene, clean_text(sig)))
            for sig in sorted(t_warn):
                findings.add("note", "%s: warning line in the log: %s" % (scene, clean_text(sig)))

        # the scene's section
        body.append("")
        body.append("## %s" % clean_text(scene))
        body.append("")
        runs_rows = [(r.name, r.outcome, r.reason or "", "; ".join(r.notes)) for r in a_all + b_all]
        body.extend(_table(["run", "outcome", "reason", "notes"], runs_rows))
        if not (base_all and target_all):
            body.append("")
            body.append("Single check, no baseline: numbers only, no comparison.")
        speed = _speed_rows(scene, base, target, findings)
        body.append("")
        if not speed:
            body.append("No timed window with numbers in the log for this scene.")
        elif b_all:
            body.extend(_table(["window", "number", "baseline (a)", "change (b)", "result"], speed))
        else:
            body.extend(_table(["window", "number", "values (each run)"], [(r[0], r[1], r[3]) for r in speed]))
        pairs = _pair_rows(scene, base, target, findings)
        if pairs:
            body.append("")
            body.append("Pictures that should look alike (`same` pairs), 0 = alike:")
            body.append("")
            body.extend(_compared(["pair", "number", "baseline (a)", "change (b)", "result"], pairs, b_all))
        bursts = _burst_rows(scene, base, target, findings)
        if bursts:
            body.append("")
            body.append("Bursts: what is in some pictures of a standing camera only (smoke, flashes, but people and cars too):")
            body.append("")
            body.extend(_compared(["burst", "number", "baseline (a)", "change (b)", "result"], bursts, b_all))
        for r in target:
            for name, m in sorted(r.shots.items()):
                for key, word in (("black", "black"), ("burnt", "white")):
                    if m[key] >= BLANK:
                        findings.add("look", "%s %s: shot %s is almost all %s (%.0f %%): a loading screen or a broken picture, "
                                             "so this run says little" % (scene, r.name, name, word, 100 * m[key]))
        shots = _shot_rows([("a", base_all), ("b", target_all)] if b_all else [("", target_all)])
        if shots[1]:
            body.append("")
            body.append("Each shot, share of pixels in per cent (black = very dark, burnt = nearly white, "
                        "sparkle = lone bright dots, edge = hard edges). One shot proves nothing.")
            body.append("")
            body.extend(_table(shots[0], shots[1]))

    verdict = findings.verdict()
    head = ["# Scene test report", "",
            "**Verdict: %s**" % verdict.upper(), ""]
    reasons = [(l, t) for l, t in findings.items if l != "note"]
    reasons.sort(key=lambda x: 0 if x[0] == "fail" else 1)
    if reasons:
        for level, text in reasons:
            head.append("- %s: %s" % (level, clean_text(text)))
    else:
        head.append("- Nothing stood out: no crash, no GPU error, no new error line, no measurable slowdown, "
                    "no picture pair that changed more than expected.")
    notes = [t for l, t in findings.items if l == "note"]
    if notes:
        head.append("")
        head.append("Notes:")
        for t in notes:
            head.append("- %s" % clean_text(t))
    head.append("")
    some = next(iter(scenes.values()), {"a": [], "b": []})
    info = []
    if mac:
        info.append("Mac: %s, macOS %s, %s GB" % (clean_text(mac.get("chip", "?")), clean_text(mac.get("os", "?")),
                                                   clean_text(mac.get("memory_gb", "?"))))
    if some["a"] and some["b"]:
        info.append("Baseline (a): %s" % _describe_side(some["a"]))
        info.append("Change (b): %s" % _describe_side(some["b"]))
    else:
        info.append("Build: %s" % _describe_side(some["a"] or some["b"]))
    info.append("Scenes: %s" % (", ".join(clean_text(s) for s in scenes) or "none"))
    head.extend("%s  " % line for line in info)
    tail = ["", "## Not covered", ""]
    tail.extend("- %s" % line for line in NOT_COVERED)
    return "\n".join(head + body + tail) + "\n", verdict


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 64
    text, verdict = build(argv[1])
    sys.stdout.write(text)
    return {"pass": 0, "look": 1, "fail": 2}[verdict]


if __name__ == "__main__":
    sys.exit(main(sys.argv))
