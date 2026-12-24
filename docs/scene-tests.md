# Scene tests

A scene test plays a short, fixed stretch of the game by itself, with and without your change, and writes a short report you can paste into a pull request. It tells you about speed, pauses, errors and a few signs of a broken picture. It is a second pair of eyes. It is not a proof.

Run it before you open a pull request that touches the GPU layer, memory, input or timing.

## What it does

1. It starts the game from your checkout, loads your save, and waits until the 3D world shows.
   On a first start it also waits until the first pipelines are compiled, because until then cars, clothes or whole streets are missing.
2. It plays a scene: a list of waits, key presses, screenshots and timed windows (see "Writing a scene").
3. It does this for the baseline (side A), then for your change (side B), then A and B again. Two repeats of each side is the default. The order is A B A B so that a slow minute on the Mac hits both.
4. It reads the game log for each timed window and looks at each screenshot.
5. It prints a Markdown report and a verdict: `pass`, `look` or `fail`.

The runner only stops processes it started. It never writes to your save: each run uses a **copy** of the save folder and deletes the copy afterwards. Nothing is uploaded.

## What you need

- An Apple Silicon Mac with WinMac built (see the [README](../README.md)). The Mac must be on **mains power**: on battery the numbers drift, and the runner refuses to start unless you pass `--allow-battery`.
- **Your own, legally owned copy of the game**, outside this repository. Never put game files in the repository, in a pull request or in an issue ([asset policy](asset-policy.md)).
- **A save in the right place.** Each scene says what it needs in its `needs` line, for example "a save that loads inside a building by day". Pass the folder that holds your saves with `--save`. The runner copies it. Use a save you do not mind losing a copy of; the original is only read.
- **Screen Recording permission** for the Terminal (or whichever app runs the command): System Settings, Privacy & Security, Screen Recording. Without it the run goes on, but there are no pictures and the picture checks say so.
- Nothing needs the Accessibility permission. The scenes do not type into other apps: the keys reach the game through an opt-in switch inside WinMac.
- Do not use the Mac while a run goes on. A second window, a video or a build changes the numbers. The runner keeps the Mac awake.
- Frame-time percentiles and an exact count of pauses need `WINMAC_METAL_STATS=1` in the game's environment. Without it the report shows `n/a` for the percentile and counts a pause only when the slowest frame of a 5 second interval was 100 ms or more.

## A first run

Check that your scenes parse (no game is started):

```bash
python3 tools/macos/scenes/scenes.py check
```

Run the standing scene once against your current build. This takes a few minutes, most of it the game starting:

```bash
python3 tools/macos/scenes/scenes.py run "/path/to/<the game's executable>.exe" --save "/path/to/your/saves" --scene standing
```

Now compare a change. Build the baseline in one checkout and your change in another, then:

```bash
python3 tools/macos/scenes/scenes.py run "/path/to/<the game's executable>.exe" --save "/path/to/your/saves" \
  --scene pause-indoors --build-b /path/to/your/change --repeat 2
```

You can also compare two settings of one build with `--a WINMAC_X=0 --b WINMAC_X=1`. The results go to a new folder outside the repository (`--out` names it). To print the report of an earlier run again:

```bash
python3 tools/macos/scenes/scenes.py report /path/to/results
```

The exit code follows the verdict: 0 for `pass`, 3 for `look`, 4 for `fail`.

## Writing a scene

A scene is a plain text file in `tools/macos/scenes/`, named `<name>.scene`, one step a line. A line starting with `#` is a comment.

```text
title Pause menu indoors
why   Light or water that is wrong after the pause menu
needs a save that loads inside a building by day
wait 8
shot before
measure before 10
press Esc 0.2
wait 3
press Back 0.2
wait 5
shot after1
same before after1
```

- `wait 8` waits 8 seconds. `press Esc 0.2` taps a key for 0.2 seconds. `hold W+L 6` holds both keys for 6 seconds; a trailing `&` lets the hold run in the background while the next steps go on.
- `shot NAME` takes a screenshot. `measure NAME 20` marks a 20 second window whose speed is read from the log.
- `burst NAME 60 0.5` takes 60 pictures, half a second apart. Use it with a standing camera for things that show only now and then: smoke that turns into solid balls was in a fifth to a half of the pictures, so a single shot mostly missed it.
- `same A B` says that shots A and B were taken from the same place and should look alike. These pairs are the most useful picture check (see below).

Run `scenes.py check` after you edit. A word it does not know is an error with the file and line. Keep a scene short and put the place it needs in `needs`. Do not name real people, places in a save, or anything from the game's story in a scene file.

Take shots before and after the thing you test, from a standing camera. A shot taken while the camera moves cannot be compared with another.

## Reading the report

The top of the report is the verdict and the reasons for it.

| Verdict | Meaning |
| --- | --- |
| `fail` | The game crashed or hung. Or there were GPU errors (more than the baseline had). Or an error line that only the change wrote. |
| `look` | Something may be worse: slower, a slower p95 frame, or more pauses than the repeats can explain. A picture pair that differs more with the change than without it (or over a fixed limit when there is no baseline). A shot that is almost all black or white. A new warning. A run that did not finish, or no results. A person should look. |
| `pass` | None of the above. It does not mean there is no bug. |

Under the verdict come the Mac, the commits and settings of both sides, then one section per scene:

- **Speed.** For each timed window: fps, p95 frame time, pauses of 100 ms or more, GPU time per frame, and the worst frame. The values of each repeat are listed, baseline first. Only fps, p95 and pauses can change the verdict. GPU time and the worst frame are shown for your information: the worst frame is one number out of thousands and moves a lot by chance.
- **Pictures that should look alike.** For each `same` pair: `difference` (how far the two blurred pictures are apart, 0 means alike), `black change` and `burnt change` (how much the share of very dark or nearly white pixels grew from the first shot to the second).
- **Bursts.** For each `burst`: the share of pictures with something pale that the pictures just before and after do not have, and how much of the picture it covers. People, cars and birds that pass count as well, so only the comparison with the baseline means anything. The numbers of the pictures are listed so you can open them. Such things come and go in clusters: the same build gave them in 1 to 46 of 70 pictures from one start to the next. A burst therefore decides nothing before each side has 4 runs (`--repeat 4`), and even then open the pictures.
- **Each shot.** The share of very dark pixels (`black`), nearly white pixels (`burnt`), lone bright dots (`sparkle`) and hard edges (`edge`), in per cent. The bars at the top and bottom of the picture and the frame counter in the corner are left out. Sparkle ignores the bottom of the picture, where subtitles are.

### When the report says "no measurable difference"

Every run has some scatter: a car in view, a cloud, the Mac's own timing. With two repeats you can see only a rough sample of it. The rule is the same for every number:

1. The **spread** is the largest of: the range of the baseline's repeats, the range of the change's repeats, and a small floor for that number (5 % for fps, 10 % for p95, 2 pauses). With only one run on a side the floor is doubled.
2. A difference counts only when the two sets of values **do not overlap** and the difference of the averages is **larger than the spread**.
3. Anything else is written as "no measurable difference". The report never says "faster" or "slower" inside the spread.

"No measurable difference" does not mean "no difference". Two repeats cannot show a small one. If the change matters for speed, run more repeats (`--repeat 4`) and look at the values, not only at the verdict.

## What the picture checks can and cannot tell

The scenes exist because of one kind of bug: after the pause menu is opened and closed indoors by day, people and furniture turn almost black, sunlit floors and bottles burn out to white, and white sparkles and jagged light edges appear. The picture numbers are chosen to move when that happens.

But **one picture cannot prove a bug**. A night scene is dark. A sunny window is white. A busy plant leaf has hard edges. That is why the pairs matter:

- A `same` pair is two shots of one place. If the second is much darker, much whiter or sparklier than the first, something changed, whatever the scene.
- The A and B runs make the same pair. If the pair moves on B and not on A, the change did it. If it moves on both, the scene itself moves (a person walked out of view) and the report says "no measurable difference".
- With no baseline the report uses fixed limits (difference 0.10, black change 0.08, burnt change 0.04). These are rough numbers, taken from made-up pictures and a few broken ones. A `look` there means "open the pictures and see".

The picture checks look at brightness only, after shrinking the picture to 640 pixels wide. Bursts are shrunk to 240 pixels and find pale things only, not dark ones. They do not see a wrong colour, a missing object or a shifted shadow that keeps the same brightness. Always open the screenshots of a `look`; they are kept in the results folder, and are never to be committed or posted.

## What it cannot tell

- Sound, how the controls feel, and anything that needs a person to play.
- Places and Macs other than the ones in the report. A scene runs from one save.
- Anything shorter than the log's 5 second intervals, apart from the worst frame and the pause count.
- Whether two settings differ in a way the numbers do not carry (colour, sharpness, a missing object).
- Whether the baseline itself is healthy. If A is broken, B is only compared with a broken A. Look at the pictures of A too.

The last section of every report, "Not covered", repeats this.

## Files

| File | What it is |
| --- | --- |
| `tools/macos/scenes/scenes.py` | The command line and the runner. |
| `tools/macos/scenes/scenefile.py` | Reads scene files. |
| `tools/macos/scenes/*.scene` | The shipped scenes. |
| `tools/macos/scenes/metrics.py` | The game log, for a stretch of time, to numbers. |
| `tools/macos/scenes/picture.py` | A screenshot to numbers (uses `sips` on a Mac). |
| `tools/macos/scenes/report.py` | The results to Markdown and the verdict. |
| `tools/macos/tests/scenes.sh` | Runs the tests of the scene tools. They need no Mac and no game. |

Nothing from a run (logs, screenshots, saves) goes into the repository. `cargo xtask policy` would refuse it.
