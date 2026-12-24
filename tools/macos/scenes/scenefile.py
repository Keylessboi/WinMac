#!/usr/bin/env python3
"""The scene file: plain text, one step a line, `#` starts a comment.

    title Pause menu indoors
    why   Light or water that is wrong after the pause menu
    needs a save that loads inside a building by day
    wait 8
    press Esc 0.2
    hold W+L 6          (keys held for 6 s, then released)
    hold W 60 &         (the keys stay held for 60 s while the next steps go on)
    shot NAME           (a picture of the game window, kept as shots/NAME.png)
    burst NAME 60 0.5   (60 pictures, 0.5 s apart, from a standing camera: finds what shows in a few of them only)
    measure NAME 20     (a timed window of 20 s: the log between its two times is scored)
    same A B            (shots A and B were taken from the same place and should look alike)

Keys are the names `WINMAC_KEYS_FILE` takes (docs/tuning.md): a letter or a digit, `Enter`, `Esc`, `Tab`, `Back`,
`Up`, `Down`, `Left`, `Right` or `F10`. Joined with `+` they are held together. Every problem is reported with the
file and the line; nothing is guessed. Python 3.9, standard library only.
"""
import re
from dataclasses import dataclass, field
from pathlib import Path

KEY_WORDS = ("Enter", "Esc", "Tab", "Back", "Up", "Down", "Left", "Right", "F10")
MAX_STEP_SECONDS = 7200.0
MAX_PRESS_SECONDS = 30.0
MAX_SCENE_SECONDS = 4 * 3600.0
MAX_KEYS_TOGETHER = 6
MIN_BURST, MAX_BURST = 10, 200
NAME = re.compile(r"[A-Za-z0-9_-]{1,40}$")
SCENE_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*$")


class SceneError(Exception):
    """One or more problems in a scene file; `problems` is a list of (file, line, message)."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("\n".join(format_problem(p) for p in self.problems))


def format_problem(problem):
    file, line, message = problem
    return f"{file}:{line}: {message}" if line else f"{file}: {message}"


@dataclass
class Step:
    kind: str                      # wait press hold shot burst measure same
    line: int
    seconds: float = 0.0           # wait, press, hold, measure; burst: between two pictures
    keys: tuple = ()               # press, hold
    background: bool = False       # hold ... &
    name: str = ""                 # shot, burst, measure
    count: int = 0                 # burst
    pair: tuple = ()               # same


@dataclass
class Scene:
    name: str
    title: str = ""
    why: str = ""
    needs: str = ""
    steps: list = field(default_factory=list)

    def seconds(self):
        """The time the steps take (a background hold takes none of its own)."""
        total = 0.0
        for s in self.steps:
            if s.kind in ("wait", "press", "measure") or (s.kind == "hold" and not s.background):
                total += s.seconds
            elif s.kind == "burst":
                total += s.seconds * s.count
        return total

    def shots(self):
        return [s.name for s in self.steps if s.kind == "shot"]

    def windows(self):
        return [s.name for s in self.steps if s.kind == "measure"]

    def pairs(self):
        return [list(s.pair) for s in self.steps if s.kind == "same"]


def key_name(word):
    """The canonical key name for `word`, or None."""
    if word in KEY_WORDS:
        return word
    if len(word) == 1 and word.isascii() and word.isalnum():
        return word.upper()
    return None


def strip_comment(raw):
    """The line without its comment: a `#` at the start or after white space begins one."""
    m = re.search(r"(^|\s)#", raw)
    return (raw[: m.start()] if m else raw).strip()


def number(word, low, high):
    """A positive number of seconds within [low, high], or raises ValueError with the reason."""
    try:
        value = float(word)
    except ValueError:
        raise ValueError(f"'{word}' is not a number of seconds") from None
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"'{word}' is not a number of seconds")
    if value < low:
        raise ValueError(f"{word} s is too short (at least {low:g})")
    if value > high:
        raise ValueError(f"{word} s is too long (at most {high:g})")
    return value


def parse_keys(word):
    """'W+Enter' -> ('W', 'Enter'); raises ValueError."""
    names = []
    for part in word.split("+"):
        name = key_name(part)
        if name is None:
            raise ValueError(f"'{part}' is not a key name (letters, digits, {', '.join(KEY_WORDS)})")
        if name in names:
            raise ValueError(f"key {name} is listed twice")
        names.append(name)
    if len(names) > MAX_KEYS_TOGETHER:
        raise ValueError(f"at most {MAX_KEYS_TOGETHER} keys together")
    return tuple(names)


def parse_scene(text, filename="<scene>", name=None):
    """Parses the text of a scene file into a Scene or raises SceneError listing every problem."""
    if name is None:
        name = Path(filename).stem
    problems = []

    def bad(line, message):
        problems.append((filename, line, message))

    if not SCENE_NAME.match(name):
        bad(0, f"the scene name '{name}' must be lower case letters, digits and single hyphens")
    scene = Scene(name=name)
    shots = {}
    windows = set()
    seen_header = set()
    for number_, raw in enumerate(text.splitlines(), 1):
        if len(raw) > 300:
            bad(number_, "line is longer than 300 characters")
            continue
        line = strip_comment(raw)
        if not line:
            continue
        parts = line.split(None, 1)
        word, rest = parts[0], (parts[1].strip() if len(parts) > 1 else "")
        args = rest.split()
        if word in ("title", "why", "needs"):
            if not rest:
                bad(number_, f"'{word}' needs some text")
            elif word in seen_header:
                bad(number_, f"'{word}' is given twice")
            else:
                seen_header.add(word)
                setattr(scene, word, rest)
            continue
        try:
            step = parse_step(word, args, number_, shots, windows, [s.line for s in scene.steps if s.kind == "burst"])
        except ValueError as error:
            bad(number_, str(error))
            continue
        scene.steps.append(step)
    if "title" not in seen_header:
        bad(0, "the scene has no 'title' line")
    if not scene.steps and not problems:
        bad(0, "the scene has no steps")
    if scene.seconds() > MAX_SCENE_SECONDS:
        bad(0, f"the steps take {scene.seconds():.0f} s, more than the limit of {MAX_SCENE_SECONDS:.0f} s")
    if problems:
        raise SceneError(problems)
    return scene


def parse_step(word, args, line, shots, windows, bursts=()):
    """One step line; fills `shots`/`windows` with the names it defines. Raises ValueError."""
    def want(count, usage):
        if len(args) != count:
            raise ValueError(f"'{word}' takes {usage}")

    if word == "wait":
        want(1, "a number of seconds: wait 8")
        return Step("wait", line, seconds=number(args[0], 0.05, MAX_STEP_SECONDS))
    if word == "press":
        if len(args) not in (1, 2):
            raise ValueError("'press' takes keys and optionally seconds: press Esc 0.2")
        seconds = number(args[1], 0.05, MAX_PRESS_SECONDS) if len(args) == 2 else 0.2
        return Step("press", line, seconds=seconds, keys=parse_keys(args[0]))
    if word == "hold":
        background = bool(args) and args[-1] == "&"
        if background:
            args = args[:-1]
        if len(args) != 2:
            raise ValueError("'hold' takes keys and seconds, and '&' to go on meanwhile: hold W+L 6 &")
        return Step("hold", line, seconds=number(args[1], 0.05, MAX_STEP_SECONDS), keys=parse_keys(args[0]),
                    background=background)
    if word == "shot":
        want(1, "a name: shot NAME")
        name = args[0]
        if not NAME.match(name):
            raise ValueError(f"'{name}' is not a name (letters, digits, - and _, up to 40)")
        if name in shots:
            raise ValueError(f"shot '{name}' is already taken at line {shots[name]}")
        shots[name] = line
        return Step("shot", line, name=name)
    if word == "burst":
        want(3, "a name, how many pictures and the seconds between them: burst NAME 60 0.5")
        name = args[0]
        if not NAME.match(name):
            raise ValueError(f"'{name}' is not a name (letters, digits, - and _, up to 40)")
        if name in shots:
            raise ValueError(f"shot '{name}' is already taken at line {shots[name]}")
        if not args[1].isdigit() or not MIN_BURST <= int(args[1]) <= MAX_BURST:
            raise ValueError(f"'{args[1]}' is not a number of pictures ({MIN_BURST} to {MAX_BURST})")
        shots[name] = line
        return Step("burst", line, name=name, count=int(args[1]), seconds=number(args[2], 0.1, 60.0))
    if word == "measure":
        want(2, "a name and seconds: measure NAME 20")
        name = args[0]
        if not NAME.match(name):
            raise ValueError(f"'{name}' is not a name (letters, digits, - and _, up to 40)")
        if name in windows:
            raise ValueError(f"measure '{name}' is already taken")
        windows.add(name)
        return Step("measure", line, name=name, seconds=number(args[1], 1.0, MAX_STEP_SECONDS))
    if word == "same":
        want(2, "two shot names: same A B")
        a, b = args
        for n in (a, b):
            if n not in shots:
                raise ValueError(f"'same' names shot '{n}', which no earlier 'shot' line made")
            if shots[n] in bursts:
                raise ValueError(f"'{n}' is a burst; 'same' compares two single shots")
        if a == b:
            raise ValueError("'same' needs two different shots")
        return Step("same", line, pair=(a, b))
    raise ValueError(f"unknown word '{word}' (the words are title, why, needs, wait, press, hold, shot, burst, measure, same)")


def load_scene(path):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise SceneError([(path.name, 0, f"cannot read: {error.__class__.__name__}")]) from None
    return parse_scene(text, path.name, path.stem)


def load_all(folder):
    """Every `*.scene` in `folder`: ({name: Scene}, [problems]). A broken file does not hide the others."""
    scenes, problems = {}, []
    for path in sorted(Path(folder).glob("*.scene")):
        try:
            scenes[path.stem] = load_scene(path)
        except SceneError as error:
            problems.extend(error.problems)
    return scenes, problems
