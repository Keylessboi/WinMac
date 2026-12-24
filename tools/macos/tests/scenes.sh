#!/bin/sh
# The scene-test harness: its parser, runner and report code, on synthetic data and a fake game (no Mac, no game).
# Needs Python 3.9 or newer; the runner tests also need the ps command and /bin/sh.
set -eu
cd "$(dirname "$0")/../scenes"
py=${PYTHON:-python3}
"$py" -I scenes.py check
"$py" -I test_run.py
if [ -f test_report.py ]; then "$py" -I test_report.py; fi
