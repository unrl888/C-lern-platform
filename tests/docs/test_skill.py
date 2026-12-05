"""The clern-lesson skill must keep up with the commands and files it names.

The skill is followed by a Claude Code session that has not seen this code: a renamed
flag or a moved document would send it down a wrong path without any error here.
"""

import re
import shlex
from pathlib import Path

import pytest
import yaml

from clern.content.__main__ import _parse_args as parse_content_args
from clern.judge.__main__ import _parse_args as parse_judge_args

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO_ROOT / ".claude" / "skills" / "clern-lesson"
SKILL_FILES = sorted(SKILL_DIR.glob("*.md"))

_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_COMMAND = re.compile(r"uv run python -m (clern\.content|clern\.judge) ([^`\n#]*)")
_PLACEHOLDER = re.compile(r"<[^>]*>")
_PATH = re.compile(r"`((?:docs|\.claude)/[\w./-]+|PLAN\.md)`")


def skill_text() -> str:
    return (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")


def test_front_matter() -> None:
    match = _FRONT_MATTER.match(skill_text())
    assert match, "SKILL.md must start with YAML front matter between --- lines"
    meta = yaml.safe_load(match[1])
    assert meta["name"] == SKILL_DIR.name
    assert isinstance(meta["description"], str)
    assert 0 < len(meta["description"]) <= 1024
    assert "$ARGUMENTS" in skill_text()


def commands() -> list[tuple[str, str, str]]:
    found = []
    for path in SKILL_FILES:
        text = path.read_text(encoding="utf-8")
        for module, args in _COMMAND.findall(text):
            found.append((path.name, module, args.strip()))
    return found


def test_the_skill_names_both_tools() -> None:
    assert {module for _, module, _ in commands()} == {"clern.content", "clern.judge"}


@pytest.mark.parametrize(("file", "module", "args"), commands())
def test_every_command_parses(file: str, module: str, args: str) -> None:
    argv = shlex.split(_PLACEHOLDER.sub("x", args))
    parse = parse_content_args if module == "clern.content" else parse_judge_args
    try:
        parse(argv)
    except SystemExit as error:
        pytest.fail(f"{file}: `python -m {module} {args}` is rejected (exit {error.code})")


def test_every_named_file_exists() -> None:
    for path in SKILL_FILES:
        for name in _PATH.findall(path.read_text(encoding="utf-8")):
            assert (REPO_ROOT / name).exists(), f"{path.name} names {name}, which is missing"
