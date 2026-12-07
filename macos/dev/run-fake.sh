#!/usr/bin/env bash
# Runs build/C-lern.app against the fake supervisor instead of the real one.
#
#   macos/dev/run-fake.sh [mode] [arguments for the app…]
#
# mode: a comma-separated list of fake-supervisor.py modes (default: ok), e.g.
# sandbox-failed or slow,server-restart. The launch description and the logs go to a new
# temporary directory (or to $CLERN_FAKE_DIR), never to ~/Library/Logs/C-lern. The window's
# log is printed here; the fake's requests and events are in <dir>/logs/supervisor.log.
#
# With --self-test [--linger S] [--snapshots DIR] the window checks itself, without taking
# the focus, and quits (see Sources/SelfTest.swift).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
checkout="$(cd "$here/../.." && pwd)"
app="$checkout/build/C-lern.app/Contents/MacOS/C-lern"
[[ -x "$app" ]] || {
  echo "run-fake.sh: build the app first: macos/build.sh" >&2
  exit 1
}

mode="${1:-ok}"
[[ $# -gt 0 ]] && shift
directory="${CLERN_FAKE_DIR:-$(mktemp -d -t clern-fake)}"
mkdir -p "$directory"
python="$checkout/.venv/bin/python"
[[ -x "$python" ]] || python="$(command -v python3)"

cat >"$directory/launch.json" <<EOF
{
  "command": ["$python", "$here/fake-supervisor.py", "run", "--watch-stdin", "--mode", "$mode"],
  "directory": "$checkout",
  "environment": {
    "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    "CLERN_DESKTOP_LOGS": "$directory/logs"
  }
}
EOF
echo "run-fake.sh: logs in $directory/logs" >&2
if [[ " $* " == *" --self-test "* ]]; then
  # Started the way Finder starts it (no shell environment), but in the background: a
  # test must not take the keyboard focus from whoever is typing. Waits until it quits.
  open -g -n -W --env "CLERN_APP_LAUNCH=$directory/launch.json" \
    --stderr "$directory/window.err" "$checkout/build/C-lern.app" --args "$@"
  cat "$directory/logs/window.log"
else
  CLERN_APP_LAUNCH="$directory/launch.json" exec "$app" "$@"
fi
