from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from clern.judge.checkers import CheckerSpec
from clern.judge.gating import Allowed
from clern.judge.rules import Rules
from clern.tasks.course import Course, Introduces, Lesson
from clern.tasks.models import (
    HARNESS_FILE,
    SOLUTION_FILE,
    ChoiceTask,
    CodeTaskBase,
    FillTask,
    FixTask,
    FunctionTask,
    MatchTask,
    MultiTask,
    ParsonsTask,
    PredictTask,
    ProgramTask,
    ShortTask,
    Task,
    TaskTest,
    blank_problems,
    normalize_answer,
)

PROGRAM = '#include <stdio.h>\n\nint main(void)\n{\n    printf("hi\\n");\n    return 0;\n}\n'
HARNESS = (
    "#include <stdio.h>\n\nint twice(int x);\n\n"
    '#include "solution.c"\n\nint main(void)\n{\n    printf("%d\\n", twice(2));\n'
    "    return 0;\n}\n"
)
TWICE = "int twice(int x)\n{\n    return 2 * x;\n}\n"


def common(**fields: Any) -> dict[str, Any]:
    return {
        "id": "t",
        "title": "Задача",
        "difficulty": 1,
        "concepts": ["output"],
        "statement": "Условие.",
        **fields,
    }


def code(**fields: Any) -> dict[str, Any]:
    return common(**{"tests": [{"stdin": ""}], **fields})


def errors(model: type[Any], data: dict[str, Any]) -> str:
    with pytest.raises(ValidationError) as caught:
        model.model_validate(data)
    return str(caught.value)


# --------------------------------------------------------------------------------------
# Common fields
# --------------------------------------------------------------------------------------


class TestCommonFields:
    def test_union_dispatches_on_type(self) -> None:
        adapter: TypeAdapter[Task] = TypeAdapter(Task)
        task = adapter.validate_python(code(type="program", solution=PROGRAM))
        assert isinstance(task, ProgramTask)

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            (10, "got the number 10: quote the value"),
            (1.5, "got the number 1.5"),
            (False, "got the boolean false"),
        ],
    )
    def test_yaml_scalars_are_not_strings(self, value: object, message: str) -> None:
        assert message in errors(ShortTask, common(type="short", accept=[value]))

    @pytest.mark.parametrize("title", ["", "  ", "two\nlines", " padded"])
    def test_bad_titles(self, title: str) -> None:
        errors(ShortTask, common(type="short", title=title, accept=["x"]))

    def test_difficulty_range(self) -> None:
        assert "less than or equal to 5" in errors(
            ShortTask, common(type="short", difficulty=6, accept=["x"])
        )

    @pytest.mark.parametrize("concept", ["циклы", "for-loop", "integer_division", "c99"])
    def test_concept_tags(self, concept: str) -> None:
        ShortTask.model_validate(common(type="short", concepts=[concept], accept=["x"]))

    @pytest.mark.parametrize("concept", ["For loop", "Loops", "-x", "a--b", ""])
    def test_bad_concept_tags(self, concept: str) -> None:
        errors(ShortTask, common(type="short", concepts=[concept], accept=["x"]))

    def test_at_least_one_concept(self) -> None:
        errors(ShortTask, common(type="short", concepts=[], accept=["x"]))

    def test_unknown_key(self) -> None:
        assert "Extra inputs" in errors(ShortTask, common(type="short", accept=["x"], hint="h"))


class TestTaskTest:
    def test_inline_stdin_becomes_input(self) -> None:
        assert TaskTest(stdin="1 2\n").input == b"1 2\n"
        assert TaskTest().input == b""

    def test_not_both(self) -> None:
        assert "not both" in errors(TaskTest, {"stdin": "1", "stdin_file": "tests/a.in"})

    @pytest.mark.parametrize("path", ["a.in", "tests/../a.in", "tests/sub/a.in", "/tests/a.in"])
    def test_stdin_file_path(self, path: str) -> None:
        assert "directly in tests/" in errors(TaskTest, {"stdin_file": path})

    def test_binary_input_survives_json(self) -> None:
        test = TaskTest(stdin_file="tests/a.in", input=b"\xff\x00\n")
        assert TaskTest.model_validate_json(test.model_dump_json()) == test

    def test_no_nul_in_args(self) -> None:
        assert "NUL" in errors(TaskTest, {"args": ["a\0b"]})

    def test_unique_names(self) -> None:
        tests = [{"name": "a", "stdin": "1"}, {"name": "a", "stdin": "2"}]
        assert "duplicate test name" in errors(
            ProgramTask, code(type="program", solution=PROGRAM, tests=tests)
        )

    def test_at_least_one_test(self) -> None:
        errors(ProgramTask, common(type="program", solution=PROGRAM, tests=[]))


# --------------------------------------------------------------------------------------
# Code tasks
# --------------------------------------------------------------------------------------


class TestCodeTaskInterface:
    def test_program(self) -> None:
        task = ProgramTask.model_validate(code(solution=PROGRAM, template="int main(void)\n"))
        assert task.reference_source == PROGRAM
        assert task.reference_files() == {SOLUTION_FILE: PROGRAM}
        assert task.build_sources == [SOLUTION_FILE]
        assert task.analysis_file == SOLUTION_FILE
        assert task.starter == "int main(void)\n"
        assert task.effective_rules() == Rules()
        assert task.checker == CheckerSpec()

    def test_program_without_template_starts_empty(self) -> None:
        assert ProgramTask.model_validate(code(solution=PROGRAM)).starter == ""

    def test_function(self) -> None:
        task = FunctionTask.model_validate(
            code(function="twice", solution=TWICE, harness=HARNESS, rules={"forbid": ["loop"]})
        )
        assert task.build_sources == [HARNESS_FILE]
        assert task.analysis_file == SOLUTION_FILE
        assert task.job_files("int twice(int x) { return x + x; }") == {
            SOLUTION_FILE: "int twice(int x) { return x + x; }",
            HARNESS_FILE: HARNESS,
        }
        assert task.effective_rules() == Rules(forbid=["loop"], require=["function:twice"])

    def test_fix(self) -> None:
        broken = PROGRAM.replace("return 0", "return 1")
        task = FixTask.model_validate(code(solution=PROGRAM, template=broken))
        assert task.reference_source == PROGRAM
        assert task.starter == broken

    def test_fill(self) -> None:
        task = FillTask.model_validate(
            code(template="int x = {{1}};\nint y = x {{2}};\n", blanks=["40", "+ 2"])
        )
        assert task.reference_source == "int x = 40;\nint y = x + 2;\n"
        assert task.fill(["1", "* 3"]) == "int x = 1;\nint y = x * 3;\n"
        # The learner gets the program with a comment where each blank is.
        assert task.starter == "int x = /* ваш код */;\nint y = x /* ваш код */;\n"
        assert task.reference_files() == {SOLUTION_FILE: task.reference_source}
        with pytest.raises(ValueError, match="expected 2 fillings"):
            task.fill(["1"])

    def test_parsons(self) -> None:
        source = "int main(void)\n{\n\n    return 0;   \n}\n"
        task = ParsonsTask.model_validate(code(solution=source, distractors=["return 1;"]))
        assert task.blocks == ["int main(void)", "{", "    return 0;", "}"]
        assert task.assemble(task.blocks) == "int main(void)\n{\n    return 0;\n}\n"
        assert task.reference_source == source
        assert task.starter == ""

    @pytest.mark.parametrize(
        "model",
        [ProgramTask, FunctionTask, FixTask, FillTask, ParsonsTask],
    )
    def test_all_code_tasks_share_the_interface(self, model: type[CodeTaskBase]) -> None:
        assert issubclass(model, CodeTaskBase)
        for name in ("reference_source", "starter", "build_sources", "analysis_file"):
            assert isinstance(getattr(model, name), property), name


class TestFunctionTask:
    def test_main_is_not_a_task_function(self) -> None:
        assert "cannot be main" in errors(
            FunctionTask, code(function="main", solution=PROGRAM, harness=HARNESS)
        )

    def test_solution_must_define_the_function(self) -> None:
        assert "does not define the function 'twice'" in errors(
            FunctionTask, code(function="twice", solution="int other(void);\n", harness=HARNESS)
        )

    def test_solution_must_not_define_main(self) -> None:
        assert "must not define main" in errors(
            FunctionTask,
            code(
                function="twice", solution=TWICE + "int main(void) { return 0; }\n", harness=HARNESS
            ),
        )

    def test_harness_must_include_solution(self) -> None:
        harness = HARNESS.replace('#include "solution.c"', "")
        assert '#include "solution.c" exactly once' in errors(
            FunctionTask, code(function="twice", solution=TWICE, harness=harness)
        )

    def test_harness_declares_prototype_before_include(self) -> None:
        harness = HARNESS.replace("int twice(int x);\n", "")
        assert "must declare twice() before" in errors(
            FunctionTask, code(function="twice", solution=TWICE, harness=harness)
        )

    def test_harness_defines_main(self) -> None:
        harness = 'int twice(int x);\n#include "solution.c"\n'
        assert "must define int main" in errors(
            FunctionTask, code(function="twice", solution=TWICE, harness=harness)
        )


class TestFixTask:
    def test_template_must_differ(self) -> None:
        same = PROGRAM.replace("    ", "\t") + "\n\n"
        assert "same as solution.c" in errors(FixTask, code(solution=PROGRAM, template=same))


class TestFillBlanks:
    def test_valid(self) -> None:
        assert blank_problems("a {{2}} b {{1}}", 2) == []

    def test_no_blanks(self) -> None:
        assert blank_problems("int x;", 1) == ["contains no blanks; mark them {{1}}, {{2}}, ..."]

    def test_out_of_range_and_missing(self) -> None:
        assert blank_problems("{{1}} {{3}}", 2) == [
            "blank {{3}} has no filling: blanks has 2 entries",
            "blank {{2}} is missing, but blanks has 2 entries",
        ]

    def test_used_twice(self) -> None:
        assert blank_problems("{{1}} {{1}}", 1) == ["blank {{1}} is used more than once"]

    @pytest.mark.parametrize("marker", ["{{0}}", "{{01}}"])
    def test_numbering(self, marker: str) -> None:
        assert "numbered from 1" in blank_problems(f"{{{{1}}}} {marker}", 1)[0]

    def test_nested_initializers_are_not_blanks(self) -> None:
        assert blank_problems("int a[1][2] = {{1, 2}}; int b = {{1}};", 1) == []

    def test_model_reports_on_template(self) -> None:
        with pytest.raises(ValidationError) as caught:
            FillTask.model_validate(code(template="x = {{1}} + {{2}};", blanks=["1"]))
        (error,) = caught.value.errors()
        assert error["loc"] == ("template",)

    def test_filling_is_one_line(self) -> None:
        errors(FillTask, code(template="x = {{1}};", blanks=["1\n2"]))


class TestParsons:
    def test_distractor_must_not_be_a_real_line(self) -> None:
        assert "also a line of solution.c" in errors(
            ParsonsTask, code(solution=PROGRAM, distractors=["return 0;"])
        )

    def test_needs_two_lines(self) -> None:
        assert "at least two" in errors(ParsonsTask, code(solution="int main(void) {}\n\n"))

    def test_duplicate_distractors(self) -> None:
        assert "duplicate distractor" in errors(
            ParsonsTask, code(solution=PROGRAM, distractors=["x++;", "x++;"])
        )


# --------------------------------------------------------------------------------------
# Questions
# --------------------------------------------------------------------------------------


class TestPredict:
    def test_interface(self) -> None:
        task = PredictTask.model_validate(common(code=PROGRAM, stdin="5\n", distractors=["hi!"]))
        assert task.input == b"5\n"
        assert task.multiple_choice
        assert task.reference_files() == {SOLUTION_FILE: PROGRAM}
        assert task.build_sources == [SOLUTION_FILE]
        assert task.analysis_file == SOLUTION_FILE

    def test_free_form_by_default(self) -> None:
        task = PredictTask.model_validate(common(code=PROGRAM))
        assert not task.multiple_choice
        assert task.input == b""

    def test_no_tests_or_rules(self) -> None:
        errors(PredictTask, common(code=PROGRAM, tests=[{"stdin": ""}]))
        errors(PredictTask, common(code=PROGRAM, rules={"forbid": ["if"]}))


class TestChoice:
    def test_exactly_one_correct(self) -> None:
        options = [{"text": "a", "correct": True}, {"text": "b", "correct": True}]
        assert "exactly one option must be correct, found 2" in errors(
            ChoiceTask, common(options=options)
        )
        assert "found 0" in errors(ChoiceTask, common(options=[{"text": "a"}, {"text": "b"}]))

    def test_at_least_two_options(self) -> None:
        errors(ChoiceTask, common(options=[{"text": "a", "correct": True}]))

    def test_multi_needs_one_correct(self) -> None:
        assert "at least one" in errors(MultiTask, common(options=[{"text": "a"}, {"text": "b"}]))
        both = [{"text": "a", "correct": True}, {"text": "b", "correct": True}]
        MultiTask.model_validate(common(options=both))

    def test_option_texts_unique(self) -> None:
        options = [{"text": "a", "correct": True}, {"text": "a "}]
        assert "duplicate option" in errors(ChoiceTask, common(options=options))


class TestMatch:
    def test_valid(self) -> None:
        pairs = [{"left": "a", "right": "1"}, {"left": "b", "right": "2"}]
        task = MatchTask.model_validate(common(pairs=pairs, extra_right=["3"]))
        assert len(task.pairs) == 2

    def test_right_items_unique_including_extra(self) -> None:
        pairs = [{"left": "a", "right": "1"}, {"left": "b", "right": "2"}]
        assert "duplicate right item" in errors(MatchTask, common(pairs=pairs, extra_right=["2"]))

    def test_left_items_unique(self) -> None:
        pairs = [{"left": "a", "right": "1"}, {"left": "a", "right": "2"}]
        assert "duplicate left item" in errors(MatchTask, common(pairs=pairs))


class TestShort:
    def test_normalisation(self) -> None:
        assert normalize_answer("  Hello \t  World \n", case_sensitive=False) == "hello world"
        assert normalize_answer(" A  b ", case_sensitive=True) == "A b"

    def test_is_correct(self) -> None:
        task = ShortTask.model_validate(common(accept=["рекурсия", "Рекурсивный вызов"]))
        assert task.is_correct("  РЕКУРСИЯ ")
        assert task.is_correct("рекурсивный   вызов")
        assert not task.is_correct("цикл")

    def test_case_sensitive(self) -> None:
        task = ShortTask.model_validate(common(accept=["NULL"], case_sensitive=True))
        assert task.is_correct(" NULL ")
        assert not task.is_correct("null")

    def test_duplicates_after_normalisation(self) -> None:
        assert "duplicate accepted answer" in errors(ShortTask, common(accept=["Да", "да"]))
        ShortTask.model_validate(common(accept=["Да", "да"], case_sensitive=True))


# --------------------------------------------------------------------------------------
# Lessons and courses
# --------------------------------------------------------------------------------------


class TestIntroduces:
    def test_allowed(self) -> None:
        introduces = Introduces(
            constructs=["loop", "recursion"], headers=["stdio.h"], functions=["printf"]
        )
        assert introduces.allowed() == Allowed.build(["loop", "recursion"], ["stdio.h"], ["printf"])

    def test_allowed_types(self) -> None:
        introduces = Introduces(types=["double", "long_long", "size_t"])
        assert introduces.allowed() == Allowed.build(types=["double", "long_long", "size_t"])

    @pytest.mark.parametrize(
        ("name", "message"),
        [
            ("long long", "is not a type name such as 'double'"),
            ("unsigned_int", "named by its parts"),
            ("_Bool", "named 'bool'"),
        ],
    )
    def test_type_names(self, name: str, message: str) -> None:
        assert message in errors(Introduces, {"types": [name]})

    def test_duplicate_types(self) -> None:
        assert "lists 'char' twice" in errors(Introduces, {"types": ["char", "char"]})

    @pytest.mark.parametrize(
        ("item", "target"),
        [("call:printf", "functions"), ("include:stdio.h", "headers"), ("type:double", "types")],
    )
    def test_parametrised_items_belong_elsewhere(self, item: str, target: str) -> None:
        assert f"introduces.{target}" in errors(Introduces, {"constructs": [item]})

    def test_unknown_construct(self) -> None:
        assert "did you mean 'while'" in errors(Introduces, {"constructs": ["whiel"]})

    def test_duplicates(self) -> None:
        assert "lists 'if' twice" in errors(Introduces, {"constructs": ["if", "if"]})

    def test_header_and_function_format(self) -> None:
        errors(Introduces, {"headers": ["<stdio.h>"]})
        errors(Introduces, {"functions": ["print f"]})


class TestCourse:
    def make(self) -> Course:
        first = Lesson(
            id="one",
            title="Один",
            introduces=Introduces(concepts=["a"], constructs=["if"], headers=["stdio.h"]),
        )
        second = Lesson(id="two", title="Два", introduces=Introduces(concepts=["b"]))
        return Course(id="c", title="Курс", lessons=[first, second])

    def test_allowed_is_cumulative(self) -> None:
        course = self.make()
        assert course.allowed_for("one") == Allowed.build(["if"], ["stdio.h"])
        assert course.allowed_for("two") == Allowed.build(["if"], ["stdio.h"])
        assert course.concepts_for("one") == {"a"}
        assert course.concepts_for("two") == {"a", "b"}

    def test_unknown_lesson(self) -> None:
        course = self.make()
        with pytest.raises(KeyError):
            course.allowed_for("three")
        with pytest.raises(KeyError):
            course.concepts_for("three")
        with pytest.raises(KeyError):
            course.lesson("three")

    def test_std(self) -> None:
        assert Course(id="c", title="Курс").std_flag == "-std=c99"
        errors(Course, {"id": "c", "title": "Курс", "std": "gnu99"})
