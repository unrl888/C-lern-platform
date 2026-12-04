"""Strict YAML reading: `yaml.safe_load` for data, the node tree for line numbers.

PyYAML silently keeps the last of two equal keys; a typo like a second `hints:` would
then drop content. The node tree (`yaml.compose` with the safe loader, which builds no
Python objects) is used to detect duplicate keys and to map error locations to lines.
"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

import yaml


@dataclass(frozen=True)
class YamlIssue:
    message: str
    line: int | None = None


@dataclass(frozen=True)
class YamlDocument:
    data: Any
    root: yaml.Node | None


def parse_yaml(text: str) -> tuple[YamlDocument | None, list[YamlIssue]]:
    """Parse one YAML document; on a syntax error the document is None."""
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
        data = yaml.safe_load(text)
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark or error.context_mark
        parts = [part for part in (error.context, error.problem) if part]
        message = "invalid YAML: " + ", ".join(parts) if parts else "invalid YAML"
        return None, [YamlIssue(message, mark.line + 1 if mark else None)]
    except yaml.YAMLError as error:
        return None, [YamlIssue(f"invalid YAML: {error}")]
    issues = [YamlIssue(f"duplicate key {key!r}", line) for key, line in _duplicate_keys(root)]
    return YamlDocument(data, root), issues


def _duplicate_keys(root: yaml.Node | None) -> Iterator[tuple[str, int]]:
    visited: set[int] = set()
    stack = [root] if root is not None else []
    while stack:
        node = stack.pop()
        if id(node) in visited:
            continue
        visited.add(id(node))
        if isinstance(node, yaml.MappingNode):
            seen: set[str] = set()
            for key, value in node.value:
                if isinstance(key, yaml.ScalarNode) and key.value != "<<":
                    if key.value in seen:
                        yield key.value, key.start_mark.line + 1
                    seen.add(key.value)
                stack.extend((key, value))
        elif isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)


def find_line(root: yaml.Node | None, location: Sequence[str | int]) -> int | None:
    """1-based line of the deepest node reachable along `location` (keys and indices)."""
    node = root
    line: int | None = None
    for part in location:
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if isinstance(key, yaml.ScalarNode) and key.value == str(part):
                    line = key.start_mark.line + 1
                    node = value
                    break
            else:
                return line
        elif isinstance(node, yaml.SequenceNode) and isinstance(part, int):
            if not 0 <= part < len(node.value):
                return line
            node = node.value[part]
            line = node.start_mark.line + 1
        else:
            return line
    return line
