#!/usr/bin/env python3
"""A stand-in for `python -m clern.desktop run --watch-stdin`, for developing the window.

It speaks the same protocol as the real supervisor: one JSON status object per line on
standard output (see `src/clern/desktop/state.py` and `macos/README.md`). It serves a small
test page on a free port of 127.0.0.1, writes every request and every event to standard
error (the window appends that to `supervisor.log`), and stops when its standard input
reaches end of file or on SIGTERM.

The behaviour is chosen with `--mode` or the FAKE_SUPERVISOR_MODE variable, a comma-separated
list of:

  ok              start normally (the default)
  slow            take about 20 seconds to start
  failed          report phase=failed and exit with status 1
  crash           run, then die after a few seconds without a word on standard output
  sandbox-failed  run, but the sandbox fails to start
  server-restart  run, then stop answering for a few seconds and come back
  server-down     run, then stop answering for good

Standard library only.
"""

import argparse
import json
import os
import signal
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODES = {"ok", "slow", "failed", "crash", "sandbox-failed", "server-restart", "server-down"}

stop = threading.Event()
stop_reason = "unknown"
stdout_gone = False


def log(message: str) -> None:
    stamp = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
    sys.stderr.write(f"{stamp} fake-supervisor[{os.getpid()}] {message}\n")
    sys.stderr.flush()


def emit_line(line: str) -> None:
    """Writes one line to the window. Once the window has gone, writing fails: ignore it."""
    global stdout_gone
    if stdout_gone:
        return
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        stdout_gone = True
        # Python would complain again when it flushes standard output at exit.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        log("standard output is closed: the window has gone")


def emit(
    phase: str,
    url: str | None = None,
    sandbox: str = "off",
    message: str | None = None,
    detail: str | None = None,
) -> None:
    status = {
        "version": 1,
        "phase": phase,
        "url": url,
        "sandbox": sandbox,
        "message": message,
        "detail": detail,
    }
    log(f"status phase={phase} sandbox={sandbox} url={url}")
    emit_line(json.dumps(status, ensure_ascii=False, separators=(",", ":")))


def wait(seconds: float) -> bool:
    """Sleeps, waking early when asked to stop. True when the scenario should go on."""
    return not stop.wait(seconds)


PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; --bg: #ffffff; --fg: #1f2328; --muted: #59636e;
          --accent: #0969da; --border: rgb(31 35 40 / 12%); }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg: #0d1117; --fg: #e6edf3; --muted: #9198a1; --accent: #4493f8;
            --border: rgb(240 246 252 / 10%); }}
  }}
  body {{ margin: 0; padding: 2rem 3rem; background: var(--bg); color: var(--fg);
         font: 14px/1.5 -apple-system, sans-serif; }}
  a {{ color: var(--accent); }}
  p.muted {{ color: var(--muted); }}
  section {{ border: 1px solid var(--border); border-radius: 12px; padding: 1rem 1.25rem;
            margin-block: 1rem; max-width: 46rem; }}
  textarea {{ width: 100%; height: 6rem; font: 13px ui-monospace, monospace; }}
  li {{ margin-block: 0.25rem; }}
</style>
</head>
<body>
<h1>{heading}</h1>
<p class="muted">Тестовая страница поддельного супервизора, порт {port}.</p>
<section>
  <h2>Ссылки</h2>
  <ul>
    <li><a id="second" href="/second">Вторая страница (внутри окна)</a></li>
    <li><a id="home" href="/">Главная (внутри окна)</a></li>
    <li><a id="blank-inside" href="/second" target="_blank">
      Вторая страница с target=_blank (внутри окна)</a></li>
    <li><a id="outside" href="https://example.com/">example.com (в браузере)</a></li>
    <li><a id="outside-blank" href="https://example.com/" target="_blank">
      example.com с target=_blank (в браузере)</a></li>
  </ul>
</section>
<section>
  <h2>Правка</h2>
  <p class="muted">Вырезать, скопировать, вставить, отменить, выбрать всё:</p>
  <textarea id="text">int main(void) {{ return 0; }}</textarea>
  <p><input id="line" type="text" value="одна строка"></p>
</section>
<section>
  <h2>Окна JavaScript и файлы</h2>
  <p>
    <button id="alert" type="button">alert</button>
    <button id="confirm" type="button">confirm</button>
    <button id="prompt" type="button">prompt</button>
    <input id="file" type="file">
  </p>
  <p class="muted" id="result">Результат появится здесь и в журнале.</p>
</section>
<script>
  function report(name, value) {{
    document.getElementById("result").textContent = name + ": " + value;
    fetch("/log?" + new URLSearchParams({{ [name]: String(value) }}));
  }}
  const on = (id, event, handler) => document.getElementById(id).addEventListener(event, handler);
  on("alert", "click", () => {{ alert("Проверка alert"); report("alert", "closed"); }});
  on("confirm", "click", () => report("confirm", confirm("Проверка confirm")));
  on("prompt", "click", () => report("prompt", prompt("Проверка prompt", "ответ")));
  on("file", "change", (e) => report("file", Array.from(e.target.files, (f) => f.name).join(", ")));
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        agent = self.headers.get("User-Agent", "-")
        log(f"request GET {self.path} from {self.client_address[0]} ua={agent!r}")
        if self.path in ("/", "/second"):
            heading = "C-lern: тестовая страница" if self.path == "/" else "Вторая страница"
            body = PAGE.format(
                title=f"{heading} — fake",
                heading=heading,
                port=getattr(self.server, "server_port", "?"),
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/log?"):
            self.send_response(204)
            self.end_headers()
        else:
            self.send_error(404)

    def log_message(self, format: str, *args: object) -> None:
        pass  # every request is already logged by do_GET


class QuickHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        # HTTPServer.server_bind looks the host name up (getfqdn), which can take seconds.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class Server:
    def __init__(self, port: int) -> None:
        self.port = port
        self.httpd: ThreadingHTTPServer | None = None

    def start(self) -> None:
        self.httpd = QuickHTTPServer(("127.0.0.1", self.port), Handler)
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        log(f"serving on http://127.0.0.1:{self.port}/")

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
            log("server stopped")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"


def scenario(modes: set[str], server: Server, step: float) -> int:
    """Runs the chosen behaviour. Returns the exit status, or -1 to wait for the stop."""
    # Lines the window must ignore: plain text, a JSON array, an unknown field.
    emit_line("fake-supervisor: this line is not JSON")
    emit_line("[1, 2, 3]")
    emit_line(json.dumps({"version": 1, "phase": "starting", "future_field": True}))

    emit("starting", message="Готовим базу данных…")
    if not wait(step):
        return 0
    if "failed" in modes:
        emit(
            "failed",
            message="Не удалось запустить базу данных: порт 54330 занят другой программой.",
            detail=(
                'postgres: could not bind IPv4 address "127.0.0.1": Address already in use\n'
                "pg_ctl: could not start server (simulated by fake-supervisor.py)"
            ),
        )
        log("failed on purpose; exiting with status 1")
        return 1
    emit("starting", message="Запускаем сервер…")
    if not wait(step):
        return 0
    server.start()
    emit("running", url=server.url, sandbox="starting", message="Песочница запускается…")

    if "crash" in modes:
        if not wait(3):
            return 0
        log("Traceback (most recent call last):")
        log('  File "fake-supervisor.py", line 1, in <module>')
        log("RuntimeError: simulated crash of the supervisor")
        sys.stderr.flush()
        os._exit(3)

    if not wait(2.5):
        return 0
    if "sandbox-failed" in modes:
        emit(
            "running",
            url=server.url,
            sandbox="failed",
            message="Песочница не запустилась: код пока не проверяется.",
            detail="colima start clern: exit status 1 (simulated by fake-supervisor.py)",
        )
    else:
        emit("running", url=server.url, sandbox="ready", message="C-lern работает.")

    if "server-restart" in modes or "server-down" in modes:
        if not wait(3):
            return 0
        server.stop()
        if "server-down" in modes:
            log("the server stays down")
            return -1
        if not wait(5):
            return 0
        server.start()
    return -1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mode", default=os.environ.get("FAKE_SUPERVISOR_MODE", "ok"))
    parser.add_argument("--port", type=int, default=0, help="0: any free port")
    parser.add_argument(
        "--shutdown-delay",
        type=float,
        default=1.0,
        help="seconds the shutdown takes, like a real one would",
    )
    # Accepted for parity with the real command line.
    parser.add_argument("command", nargs="*")
    parser.add_argument("--watch-stdin", action="store_true")
    args = parser.parse_args()

    modes = {mode.strip() for mode in args.mode.split(",") if mode.strip()}
    unknown = modes - MODES
    if unknown:
        parser.error(f"unknown mode(s): {', '.join(sorted(unknown))}")

    def on_signal(number: int, _frame: object) -> None:
        global stop_reason
        stop_reason = signal.Signals(number).name
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    def watch_stdin() -> None:
        global stop_reason
        while os.read(sys.stdin.fileno(), 65536):
            pass
        stop_reason = "end of standard input"
        stop.set()

    threading.Thread(target=watch_stdin, daemon=True).start()
    log(f"started: modes={','.join(sorted(modes))} cwd={os.getcwd()} PATH={os.environ.get('PATH')}")

    server = Server(args.port)
    status = scenario(modes, server, step=6.0 if "slow" in modes else 0.8)
    if status >= 0 and not stop.is_set():
        log(f"exit {status}")
        return status
    stop.wait()

    log(f"stopping: {stop_reason}")
    emit("stopping", url=None, message="C-lern останавливается…")
    server.stop()
    time.sleep(args.shutdown_delay)
    emit("stopped")
    log("exit 0")
    return 0


if __name__ == "__main__":
    sys.exit(main())
