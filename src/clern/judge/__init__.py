"""Judging on the host: verdicts, output checkers, task rules and concept gating.

Pure logic: nothing here runs code, touches Docker or the database. Source analysis
arrives from the sandbox as `clern.sandbox.models.SourceFacts`.
"""

from clern.judge.checkers import (
    CheckerSpec,
    CheckOutcome,
    CheckResult,
    Mismatch,
    MismatchUnit,
    check_output,
)
from clern.judge.gating import (
    ALWAYS_ALLOWED,
    Allowed,
    GatingFinding,
    GatingKind,
    check_gating,
)
from clern.judge.rules import (
    GROUPS,
    ItemKind,
    Occurrences,
    RuleItem,
    RuleKind,
    Rules,
    UnknownRuleItemError,
    Violation,
    check_rules,
    is_valid_rule_item,
    item_occurrences,
    parse_rule_item,
    recursive_functions,
    validate_rule_item,
)
from clern.judge.verdicts import Verdict

__all__ = [
    "ALWAYS_ALLOWED",
    "GROUPS",
    "Allowed",
    "CheckOutcome",
    "CheckResult",
    "CheckerSpec",
    "GatingFinding",
    "GatingKind",
    "ItemKind",
    "Mismatch",
    "MismatchUnit",
    "Occurrences",
    "RuleItem",
    "RuleKind",
    "Rules",
    "UnknownRuleItemError",
    "Verdict",
    "Violation",
    "check_gating",
    "check_output",
    "check_rules",
    "is_valid_rule_item",
    "item_occurrences",
    "parse_rule_item",
    "recursive_functions",
    "validate_rule_item",
]
