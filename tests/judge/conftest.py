from collections.abc import Callable, Iterable, Mapping

import pytest

from clern.sandbox.models import FunctionFacts, SourceFacts

FactsBuilder = Callable[..., SourceFacts]


def _build_facts(
    constructs: Mapping[str, Iterable[int]] | None = None,
    calls: Mapping[str, Iterable[int]] | None = None,
    includes: Iterable[str] = (),
    functions: Iterable[tuple[str, int, Iterable[str]]] = (),
    types: Mapping[str, Iterable[int]] | None = None,
) -> SourceFacts:
    """SourceFacts from compact literals; functions are (name, line, calls)."""
    return SourceFacts(
        constructs={name: sorted(lines) for name, lines in (constructs or {}).items()},
        types={name: sorted(lines) for name, lines in (types or {}).items()},
        calls={name: sorted(lines) for name, lines in (calls or {}).items()},
        includes=list(includes),
        functions=[
            FunctionFacts(name=name, line=line, calls=sorted(set(called)))
            for name, line, called in functions
        ],
    )


@pytest.fixture
def make_facts() -> FactsBuilder:
    return _build_facts
