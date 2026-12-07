# C-lern for macOS

The native window of the platform. `C-lern.app` starts the supervisor
(`python -m clern.desktop run --watch-stdin`), which starts everything else (database, web
server, runner, sandbox); shows a launch screen while it starts; shows the pages in a
`WKWebView` once they are served; and stops the supervisor when the window is closed. If
something fails, it shows what happened, with «Повторить» and «Открыть журналы».

Swift and AppKit only: no Xcode project, no third-party dependencies, macOS 13 or later.

| File | What it does |
|---|---|
| `build.sh` | compiles, draws the icon, assembles and signs `build/C-lern.app`; `--install` |
| `Info.plist` | the bundle's properties; `build.sh` fills in the version from `pyproject.toml` |
| `Sources/AppDelegate.swift` | launch, quit, status → screen, Help menu, signals |
| `Sources/MainMenu.swift` | the menu bar |
| `Sources/Supervisor.swift` | the child process: its pipes, log, exit |
| `Sources/SupervisorStatus.swift` | the status line (below) |
| `Sources/LaunchDescription.swift` | `launch.json`: what to start, with which environment |
| `Sources/MainWindowController.swift` | the window: screens, title, subtitle, View and Go menus |
| `Sources/WebController.swift` | the web view: origin policy, retries, dialogs, zoom |
| `Sources/Screens.swift` | launch, failure and "server restarting" screens; colours of `app.css` |
| `Sources/AppLog.swift` | `window.log`, log files |
| `Sources/SelfTest.swift` | a hidden self-check for development (below) |
| `icon/make-icon.swift` | draws the 1024 px icon master |
| `world/` | the valley behind the pages, standing still, for the launch and failure screens (baked by `tools/world/bake.mjs`) |
| `dev/fake-supervisor.py` | a stand-in for the supervisor, for developing the window |
| `dev/run-fake.sh` | runs the built app against the fake |

## Build and install

```sh
macos/build.sh             # -> build/C-lern.app, signed ad hoc
macos/build.sh --install   # also copies it to /Applications (or ~/Applications)
```

It needs Xcode or its command line tools, and builds with no compiler warnings (warnings
are errors). `--install` does not replace a copy that is running. The app runs the checkout
it was built from (`.venv` must exist: `uv sync`); moving the checkout means building again.

If the checkout is inside `~/Documents`, `~/Desktop` or `~/Downloads`, macOS asks once
whether C-lern may access that folder: the supervisor reads the checkout. An ad hoc
signature changes with every build, so macOS asks again after each rebuild. A checkout
elsewhere (say `~/Developer`) is never asked about.

## Launch description

`Contents/Resources/launch.json`, written by `build.sh` for the checkout it runs in:

```json
{"command": ["/abs/path/.venv/bin/python", "-m", "clern.desktop", "run", "--watch-stdin"],
 "directory": "/abs/path/to/the/checkout",
 "environment": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}}
```

The child gets a small, explicit environment: `HOME`, `USER`, `LOGNAME`, `TMPDIR`,
`LANG=en_US.UTF-8`, plus everything in `environment` (an application started from Finder
has no shell `PATH`). A program name without a slash is looked up in that `PATH`.
`CLERN_DESKTOP_LOGS` in `environment` moves the logs of both the supervisor and the window.
During development `CLERN_APP_LAUNCH=/path/to/other.json` replaces the bundled file.

## Talking to the supervisor

- **Standard output**: one JSON object per line, each a complete snapshot; the last line is
  the truth. Flush after every line. Lines that are not JSON objects, objects without a
  known `phase`, and unknown fields are ignored.
- **Standard error** is appended to `~/Library/Logs/C-lern/supervisor.log`. The window keeps
  its own `window.log` next to it.
- **Standard input** is a pipe the window never writes to. End of file on it means "shut
  everything down": the window closes it when it quits, and the kernel closes it when the
  window dies. On quit the window also sends SIGTERM, waits at most half a second, and
  exits; the supervisor finishes its shutdown alone. After that, writing to standard
  output fails (EPIPE, `BrokenPipeError` in Python): the supervisor must carry on.
- «Повторить» closes standard input of the old supervisor, sends SIGTERM, waits up to
  20 seconds for it to exit, and starts a new one.

The status object, as `src/clern/desktop/state.py` defines it (change both together):

```json
{"version": 1, "phase": "running", "url": "http://127.0.0.1:8766/", "sandbox": "starting",
 "message": "Песочница запускается…", "detail": null}
```

| Field | Values | Meaning |
|---|---|---|
| `version` | `1` | format of the object |
| `phase` | `starting`, `running`, `stopping`, `stopped`, `failed` | `starting` until the pages can be opened, `running` from then on, `failed` when they cannot be served at all (the supervisor exits after printing it) |
| `url` | `null` or an address with a trailing slash | where the pages are; set from `running` on |
| `sandbox` | `off`, `starting`, `ready`, `failed` | whether code can be checked; starts after the pages and may fail on its own |
| `message` | `null` or text | for the learner, in Russian: what is starting, or what went wrong |
| `detail` | `null` or text | the technical cause, in English, for the failure screen and the log |

What the window does with it:

| Status | Window |
|---|---|
| `starting` | launch screen with a spinner and `message` |
| `running` with `url` | loads `url` out of sight, then fades from the launch screen to the page |
| `failed` | failure screen «C-lern не запустился» («C-lern перестал работать» once the pages were shown): `message`, `detail`, «Повторить», «Открыть журналы» |
| the process exits unasked | the same failure screen, with the exit status and the last lines of `supervisor.log` |
| `sandbox`: `starting` / `failed` | window subtitle «Песочница запускается…» / «Песочница недоступна»; `ready` and `off` show nothing |

Help › «Состояние песочницы…» shows the latest `message` and `detail`.

## The window

- Only the supervisor's origin (scheme, host, port of `url`) is shown; every other link,
  `target="_blank"` included, opens in the default browser. `target="_blank"` links to the
  same origin open in the window.
- A page that cannot be loaded (the supervisor restarts the server) is covered with
  «Сервер перезапускается…» and retried every second; after 30 seconds the failure screen
  says «Сервер C-lern не отвечает».
- Size, position and page zoom (⌘+, ⌘−, ⌘0) are remembered. ⌘R reloads, ⌘[ and ⌘] go back
  and forward, ⇧⌘H goes to the main page. JavaScript `alert`, `confirm` and `prompt` and
  file inputs use native sheets.
- Closing the window quits the application.

## Running against the fake supervisor

`dev/fake-supervisor.py` (standard library only) speaks the same protocol, serves a test
page on a free port, writes every request and event to its standard error (so to
`supervisor.log`), and stops on end of file or SIGTERM. Modes, comma-separated: `ok`,
`slow`, `failed`, `crash`, `sandbox-failed`, `server-restart`, `server-down`.

```sh
macos/build.sh
macos/dev/run-fake.sh                    # normal start
macos/dev/run-fake.sh failed             # the failure screen
macos/dev/run-fake.sh slow,sandbox-failed
```

The logs go to a new temporary directory, which the script prints. The test page has links
of every kind, text fields for the Edit menu, buttons for `alert`, `confirm`, `prompt` and a
file input.

`--self-test` makes the window check itself, in the background, without taking the focus:
it loads the page, tries the menus, links, zoom and dialogs, answers a failure with
«Повторить» once, writes everything to `window.log`, and closes the window. `--linger S`
keeps it open S seconds after the checks (reloading now and then); `--snapshots DIR` saves
pictures of every screen in the light and the dark appearance.

```sh
macos/dev/run-fake.sh crash --self-test --linger 15 --snapshots /tmp/clern-shots
```

A self-test is started through `open`, as Finder would start the app, so the folder access
question above applies to it too when the checkout is in `~/Documents`.
