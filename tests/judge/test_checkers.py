import pytest
from pydantic import ValidationError

from clern.judge.checkers import (
    FRAGMENT_LIMIT,
    CheckerSpec,
    CheckOutcome,
    CheckResult,
    Mismatch,
    MismatchUnit,
    check_output,
)
from clern.judge.verdicts import Verdict

EXACT = CheckerSpec(type="exact")
LINES = CheckerSpec(type="lines")
TOKENS = CheckerSpec(type="tokens")


def floats(eps: float = 1e-6) -> CheckerSpec:
    return CheckerSpec(type="float", eps=eps)


def outcome(spec: CheckerSpec, expected: bytes, actual: bytes) -> CheckOutcome:
    return check_output(spec, expected, actual).outcome


def mismatch(spec: CheckerSpec, expected: bytes, actual: bytes) -> Mismatch:
    result = check_output(spec, expected, actual)
    assert result.mismatch is not None
    return result.mismatch


# --------------------------------------------------------------------------------------
# CheckerSpec
# --------------------------------------------------------------------------------------


class TestSpec:
    def test_default_is_lines(self) -> None:
        assert CheckerSpec().type == "lines"
        assert CheckerSpec().eps == 1e-6

    def test_bare_string(self) -> None:
        assert CheckerSpec.model_validate("tokens") == TOKENS

    def test_mapping(self) -> None:
        spec = CheckerSpec.model_validate({"type": "float", "eps": 1e-4})
        assert spec.type == "float"
        assert spec.eps == 1e-4

    def test_eps_as_yaml_string(self) -> None:
        # PyYAML reads `1e-4` (no dot) as a string.
        assert CheckerSpec.model_validate({"type": "float", "eps": "1e-4"}).eps == 1e-4

    def test_unknown_type(self) -> None:
        with pytest.raises(ValidationError, match="'exact', 'lines', 'tokens' or 'float'"):
            CheckerSpec.model_validate("words")

    def test_unknown_key(self) -> None:
        with pytest.raises(ValidationError, match="Extra inputs"):
            CheckerSpec.model_validate({"type": "float", "epsilon": 0.1})

    def test_eps_only_for_float(self) -> None:
        with pytest.raises(ValidationError, match="only used by the float checker"):
            CheckerSpec.model_validate({"type": "tokens", "eps": 0.1})

    def test_dumped_spec_validates_again(self) -> None:
        for spec in (TOKENS, CheckerSpec(type="float", eps=0.5)):
            assert CheckerSpec.model_validate(spec.model_dump()) == spec

    @pytest.mark.parametrize("eps", [0, -1e-3, 1, 5])
    def test_eps_range(self, eps: float) -> None:
        with pytest.raises(ValidationError):
            CheckerSpec(type="float", eps=eps)


def test_verdict_of_result() -> None:
    assert CheckResult(outcome=CheckOutcome.OK).verdict is Verdict.OK
    assert check_output(LINES, b"1", b"2").verdict is Verdict.WA
    assert check_output(LINES, b"1 2", b"1  2").verdict is Verdict.PE
    assert check_output(LINES, b"1", b"1").ok


# --------------------------------------------------------------------------------------
# exact
# --------------------------------------------------------------------------------------


class TestExact:
    def test_equal(self) -> None:
        assert check_output(EXACT, b"Hello\n", b"Hello\n") == CheckResult(outcome=CheckOutcome.OK)

    def test_both_empty(self) -> None:
        assert outcome(EXACT, b"", b"") is CheckOutcome.OK

    def test_wrong_byte(self) -> None:
        result = check_output(EXACT, b"Hello, World!\nbye\n", b"Hello, world!\nbye\n")
        assert result.outcome is CheckOutcome.WRONG_ANSWER
        assert result.mismatch == Mismatch(
            unit=MismatchUnit.BYTE, index=8, expected="World!\n", actual="world!\n"
        )

    def test_missing_final_newline_is_presentation_error(self) -> None:
        result = check_output(EXACT, b"42\n", b"42")
        assert result.outcome is CheckOutcome.PRESENTATION_ERROR
        assert result.mismatch == Mismatch(
            unit=MismatchUnit.BYTE, index=3, expected="\n", actual=None
        )

    def test_extra_output(self) -> None:
        result = check_output(EXACT, b"1\n", b"1\n2\n")
        assert result.outcome is CheckOutcome.WRONG_ANSWER
        assert result.mismatch == Mismatch(
            unit=MismatchUnit.BYTE, index=3, expected=None, actual="2\n"
        )

    def test_crlf_is_not_normalised(self) -> None:
        result = check_output(EXACT, b"1\n2\n", b"1\r\n2\r\n")
        assert result.outcome is CheckOutcome.PRESENTATION_ERROR
        assert result.mismatch is not None
        assert (result.mismatch.index, result.mismatch.actual) == (2, "\r\n")

    def test_empty_expected(self) -> None:
        assert mismatch(EXACT, b"", b"x") == Mismatch(
            unit=MismatchUnit.BYTE, index=1, expected=None, actual="x"
        )

    def test_empty_actual(self) -> None:
        assert mismatch(EXACT, b"x", b"") == Mismatch(
            unit=MismatchUnit.BYTE, index=1, expected="x", actual=None
        )

    def test_multibyte_character_shown_whole(self) -> None:
        # "а" is d0 b0, "б" is d0 b1: the second byte differs.
        found = mismatch(EXACT, "дана\n".encode(), "даба\n".encode())
        assert found.index == 6
        assert (found.expected, found.actual) == ("на\n", "ба\n")

    def test_invalid_utf8_different_bytes_are_wrong(self) -> None:
        result = check_output(EXACT, b"\xff\n", b"\xfe\n")
        assert result.outcome is CheckOutcome.WRONG_ANSWER
        assert result.mismatch is not None
        assert result.mismatch.expected == "�\n"

    def test_invalid_utf8_equal_bytes(self) -> None:
        assert outcome(EXACT, b"\xff\xfe", b"\xff\xfe") is CheckOutcome.OK

    def test_long_outputs(self) -> None:
        expected = b"x" * 3_000_000 + b"a"
        actual = b"x" * 3_000_000 + b"b"
        found = mismatch(EXACT, expected, actual)
        assert (found.index, found.expected, found.actual) == (3_000_001, "a", "b")

    def test_long_fragment_is_truncated(self) -> None:
        found = mismatch(EXACT, b"a" * 1000, b"b" * 1000)
        assert found.expected == "a" * FRAGMENT_LIMIT
        assert found.expected_truncated
        assert found.actual_truncated


# --------------------------------------------------------------------------------------
# lines
# --------------------------------------------------------------------------------------


class TestLines:
    def test_trailing_whitespace_ignored(self) -> None:
        assert outcome(LINES, b"1 2\n3\n", b"1 2   \n3\t\n") is CheckOutcome.OK

    def test_trailing_blank_lines_ignored(self) -> None:
        assert outcome(LINES, b"1\n2\n", b"1\n2\n\n\n  \n") is CheckOutcome.OK
        assert outcome(LINES, b"1\n2\n\n", b"1\n2") is CheckOutcome.OK

    def test_crlf(self) -> None:
        assert outcome(LINES, b"1\n2\n", b"1\r\n2\r\n") is CheckOutcome.OK
        assert outcome(LINES, b"1\r\n2\r\n", b"1\n2") is CheckOutcome.OK

    def test_empty_outputs(self) -> None:
        assert outcome(LINES, b"", b"") is CheckOutcome.OK
        assert outcome(LINES, b"", b"\n\n") is CheckOutcome.OK

    def test_wrong_line(self) -> None:
        result = check_output(LINES, b"1\n2\n3\n", b"1\n5\n3\n")
        assert result.outcome is CheckOutcome.WRONG_ANSWER
        assert result.mismatch == Mismatch(
            unit=MismatchUnit.LINE, index=2, expected="2", actual="5"
        )

    def test_missing_output(self) -> None:
        result = check_output(LINES, b"1\n2\n", b"1\n")
        assert result.outcome is CheckOutcome.WRONG_ANSWER
        assert result.mismatch == Mismatch(
            unit=MismatchUnit.LINE, index=2, expected="2", actual=None
        )

    def test_no_output_at_all(self) -> None:
        assert mismatch(LINES, b"42\n", b"") == Mismatch(
            unit=MismatchUnit.LINE, index=1, expected="42", actual=None
        )

    def test_extra_output(self) -> None:
        assert mismatch(LINES, b"1\n", b"1\n2\n") == Mismatch(
            unit=MismatchUnit.LINE, index=2, expected=None, actual="2"
        )

    def test_tokens_on_one_line_instead_of_two_is_presentation_error(self) -> None:
        result = check_output(LINES, b"1\n2\n", b"1 2\n")
        assert result.outcome is CheckOutcome.PRESENTATION_ERROR
        assert result.mismatch == Mismatch(
            unit=MismatchUnit.LINE, index=1, expected="1", actual="1 2"
        )

    def test_leading_or_inner_spaces_are_presentation_error(self) -> None:
        assert outcome(LINES, b"1 2\n", b" 1 2\n") is CheckOutcome.PRESENTATION_ERROR
        assert outcome(LINES, b"1 2\n", b"1  2\n") is CheckOutcome.PRESENTATION_ERROR

    def test_blank_line_in_the_middle_is_presentation_error(self) -> None:
        result = check_output(LINES, b"a\nb\n", b"a\n\nb\n")
        assert result.outcome is CheckOutcome.PRESENTATION_ERROR
        assert result.mismatch is not None
        assert (result.mismatch.index, result.mismatch.expected, result.mismatch.actual) == (
            2,
            "b",
            "",
        )

    def test_invalid_utf8_is_replaced(self) -> None:
        found = mismatch(LINES, b"ok\n", b"\xc3\x28\n")
        assert found.actual == "�("

    def test_long_line_truncated(self) -> None:
        found = mismatch(LINES, b"short\n", b"y" * 500 + b"\n")
        assert found.actual == "y" * FRAGMENT_LIMIT
        assert found.actual_truncated
        assert not found.expected_truncated


# --------------------------------------------------------------------------------------
# tokens
# --------------------------------------------------------------------------------------


class TestTokens:
    def test_any_whitespace_separates(self) -> None:
        assert outcome(TOKENS, b"1 2\n3\n", b"  1\t\t2 3") is CheckOutcome.OK
        assert outcome(TOKENS, b"1\r\n2", b"1 2") is CheckOutcome.OK
        assert outcome(TOKENS, b"1\v2\f3", b"1 2 3") is CheckOutcome.OK

    def test_non_ascii_whitespace_is_part_of_a_token(self) -> None:
        assert outcome(TOKENS, b"1 2", "1 2".encode()) is CheckOutcome.WRONG_ANSWER

    def test_wrong_token(self) -> None:
        assert mismatch(TOKENS, b"1 2 3", b"1 2 4") == Mismatch(
            unit=MismatchUnit.TOKEN, index=3, expected="3", actual="4"
        )

    def test_missing_token(self) -> None:
        assert mismatch(TOKENS, b"1 2", b"1") == Mismatch(
            unit=MismatchUnit.TOKEN, index=2, expected="2", actual=None
        )

    def test_extra_token(self) -> None:
        assert mismatch(TOKENS, b"1", b"1 2") == Mismatch(
            unit=MismatchUnit.TOKEN, index=2, expected=None, actual="2"
        )

    def test_never_presentation_error(self) -> None:
        assert outcome(TOKENS, b"1 2", b"12") is CheckOutcome.WRONG_ANSWER

    def test_empty_outputs(self) -> None:
        assert outcome(TOKENS, b"", b" \n ") is CheckOutcome.OK
        assert outcome(TOKENS, b"", b"x") is CheckOutcome.WRONG_ANSWER

    def test_numbers_compared_as_text(self) -> None:
        assert outcome(TOKENS, b"2.0", b"2.00") is CheckOutcome.WRONG_ANSWER


# --------------------------------------------------------------------------------------
# float
# --------------------------------------------------------------------------------------


class TestFloat:
    def test_within_tolerance(self) -> None:
        assert outcome(floats(1e-3), b"2.333333\n", b"2.333\n") is CheckOutcome.OK
        assert outcome(floats(1e-3), b"2.333333", b"2.3343") is CheckOutcome.OK

    def test_outside_tolerance(self) -> None:
        assert mismatch(floats(1e-3), b"2.333333", b"2.3") == Mismatch(
            unit=MismatchUnit.TOKEN, index=1, expected="2.333333", actual="2.3"
        )

    def test_tolerance_is_absolute_below_one(self) -> None:
        assert outcome(floats(1e-6), b"0.0000005", b"0.0000014") is CheckOutcome.OK
        assert outcome(floats(1e-6), b"0.0000005", b"0.0000016") is CheckOutcome.WRONG_ANSWER

    def test_tolerance_is_relative_above_one(self) -> None:
        assert outcome(floats(1e-6), b"1000000.5", b"1000001.4") is CheckOutcome.OK
        assert outcome(floats(1e-6), b"1000000.5", b"1000001.6") is CheckOutcome.WRONG_ANSWER

    def test_integer_expected_must_match_exactly(self) -> None:
        assert outcome(floats(0.5), b"1000000", b"1000001") is CheckOutcome.WRONG_ANSWER
        assert outcome(floats(0.5), b"3", b"3.0") is CheckOutcome.WRONG_ANSWER
        assert outcome(floats(0.5), b"-3", b"-3") is CheckOutcome.OK

    def test_integer_actual_matches_a_fractional_expected(self) -> None:
        assert outcome(floats(), b"2.000000", b"2") is CheckOutcome.OK

    def test_exponent_forms(self) -> None:
        assert outcome(floats(1e-6), b"1.5e3", b"1500.0000001") is CheckOutcome.OK
        assert outcome(floats(1e-6), b"1e5", b"100000") is CheckOutcome.OK
        assert outcome(floats(1e-6), b".5", b"0.5") is CheckOutcome.OK
        assert outcome(floats(1e-6), b"-0.0", b"0") is CheckOutcome.OK

    def test_words_must_match_exactly(self) -> None:
        assert outcome(floats(), b"area 3.14", b"area 3.1400001") is CheckOutcome.OK
        assert outcome(floats(), b"area 3.14", b"Area 3.14") is CheckOutcome.WRONG_ANSWER
        assert outcome(floats(), b"1.5", b"one") is CheckOutcome.WRONG_ANSWER

    def test_inf_and_nan_never_match_by_tolerance(self) -> None:
        assert outcome(floats(0.5), b"inf", b"inf") is CheckOutcome.OK
        assert outcome(floats(0.5), b"nan", b"nan") is CheckOutcome.OK
        assert outcome(floats(0.5), b"1.5", b"inf") is CheckOutcome.WRONG_ANSWER
        assert outcome(floats(0.5), b"1.5", b"nan") is CheckOutcome.WRONG_ANSWER
        assert outcome(floats(0.5), b"inf", b"1e999") is CheckOutcome.WRONG_ANSWER
        assert outcome(floats(0.5), b"1e999", b"1e999") is CheckOutcome.OK
        assert outcome(floats(0.5), b"1e999", b"2e999") is CheckOutcome.WRONG_ANSWER

    def test_python_only_number_syntax_is_not_a_number(self) -> None:
        assert outcome(floats(0.5), b"1.5", b"1_5") is CheckOutcome.WRONG_ANSWER
        assert outcome(floats(0.5), b"1.5", b"0x1p0") is CheckOutcome.WRONG_ANSWER

    def test_missing_and_extra_tokens(self) -> None:
        assert mismatch(floats(), b"1.5 2.5", b"1.5").actual is None
        assert mismatch(floats(), b"1.5", b"1.5 2.5").expected is None

    def test_crlf_and_layout_do_not_matter(self) -> None:
        assert outcome(floats(), b"1.5\n2.5\n", b"1.5 2.5\r\n") is CheckOutcome.OK
