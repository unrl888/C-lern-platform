"""Rebuild the sanitizer fixtures: run every case of solution.c in the sandbox.

    uv run python tests/judge/pipeline/fixtures/sanitizers/regenerate.py

Writes `<case>.stderr` (the raw stderr) for every case and `runs.json` (status, exit
code, signal and stdout of each run). Needs Docker and the sandbox image; the parser
tests read the files without Docker. Run it again when the image's gcc or the sanitizer
options in `clern.sandbox.presets` change.
"""

import asyncio
import json
import re
import sys
from pathlib import Path

from clern.judge.pipeline import JudgeSettings, debug_limits
from clern.sandbox import DockerSandbox
from clern.sandbox.models import Build, Job, TestCase
from clern.sandbox.presets import SANITIZER_RUN_ENV, sanitize_flags
from clern.tasks.models import TaskLimits

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "solution.c"


def case_names() -> list[str]:
    return re.findall(r'\{"([a-z0-9_]+)", [a-z0-9_]+\}', SOURCE.read_text(encoding="utf-8"))


async def main() -> int:
    names = case_names()
    job = Job(
        files={"solution.c": SOURCE.read_text(encoding="utf-8")},
        build=Build(sources=["solution.c"], flags=sanitize_flags("-std=c99")),
        tests=[TestCase(id=name, args=[name], stdin=b"5\n") for name in names],
        limits=debug_limits(TaskLimits(), 64 * 1024, JudgeSettings()),
        run_env=dict(SANITIZER_RUN_ENV),
    )
    report = await DockerSandbox().run(job)
    if report.error or report.compile is None or not report.compile.ok:
        print(report.model_dump_json(indent=2)[:4000], file=sys.stderr)
        return 1
    runs: dict[str, dict[str, object]] = {}
    for result in report.tests:
        (HERE / f"{result.id}.stderr").write_bytes(result.stderr)
        runs[result.id] = {
            "status": result.status.value,
            "exit_code": result.exit_code,
            "signal": result.signal,
            "stdout": result.stdout.decode("utf-8", errors="replace"),
        }
    (HERE / "runs.json").write_text(json.dumps(runs, indent=2) + "\n", encoding="utf-8")
    print(f"{len(runs)} cases written to {HERE}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
