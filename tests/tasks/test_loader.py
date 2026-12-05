import textwrap
from pathlib import Path

import pytest

from clern.tasks import ContentError, ContentProblem, Course, load_course
from clern.tasks.models import INPUT_LIMIT, SOURCE_LIMIT, FunctionTask, ProgramTask

HELLO_C = '#include <stdio.h>\n\nint main(void)\n{\n    printf("hi\\n");\n    return 0;\n}\n'

TWICE_HARNESS = 'int twice(int x);\n#include "solution.c"\nint main(void) { return 0; }\n'

LESSON = "lessons/01-basics"
TASK = f"{LESSON}/tasks/01-hello"

MINIMAL = {
    "course.yaml": "title: Тестовый курс\n",
    f"{LESSON}/lesson.yaml": """
        title: Основы
        introduces:
          concepts: [output, loops]
          constructs: [loop, comparison, inc_dec]
          headers: [stdio.h]
          functions: [printf]
    """,
    f"{TASK}/task.yaml": """
        title: Привет
        type: program
        difficulty: 1
        concepts: [output]
        tests:
          - stdin: ""
    """,
    f"{TASK}/statement.md": "Выведите hi.\n",
    f"{TASK}/solution.c": HELLO_C,
}


class Tree:
    """A course directory under tmp_path, starting from a minimal valid course."""

    def __init__(self, root: Path) -> None:
        self.root = root
        for name, content in MINIMAL.items():
            self.write(name, content)

    def path(self, name: str) -> Path:
        return self.root / name

    def write(self, name: str, content: str | bytes) -> None:
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(textwrap.dedent(content).lstrip("\n"))

    def remove(self, name: str) -> None:
        self.path(name).unlink()

    def task(self, task_yaml: str, files: dict[str, str | bytes], where: str = TASK) -> None:
        """Replace the task directory `where` with a new task."""
        directory = self.path(where)
        if directory.exists():
            for child in sorted(directory.rglob("*"), reverse=True):
                child.rmdir() if child.is_dir() else child.unlink()
        self.write(f"{where}/task.yaml", task_yaml)
        self.write(f"{where}/statement.md", "Условие.\n")
        for name, content in files.items():
            self.write(f"{where}/{name}", content)

    def load(self) -> Course:
        return load_course(self.root)

    def problems(self) -> tuple[ContentProblem, ...]:
        with pytest.raises(ContentError) as caught:
            load_course(self.root)
        return caught.value.problems

    def problem(self, name: str) -> ContentProblem:
        """The single problem reported for file `name`."""
        problems = self.problems()
        found = [p for p in problems if p.path == self.path(name)]
        assert len(found) == 1, "\n".join(map(str, problems))
        return found[0]


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    return Tree(tmp_path / "course")


# --------------------------------------------------------------------------------------
# Valid trees
# --------------------------------------------------------------------------------------


class TestValid:
    def test_minimal(self, tree: Tree) -> None:
        course = tree.load()
        assert course.id == "course"
        assert course.title == "Тестовый курс"
        assert course.source_dir == tree.root
        (lesson,) = course.lessons
        assert lesson.id == "basics"
        (task,) = lesson.tasks
        assert isinstance(task, ProgramTask)
        assert task.id == "hello"
        assert task.solution == HELLO_C
        assert task.statement == "Выведите hi.\n"
        assert task.source_dir == tree.path(TASK)

    def test_ids_can_be_overridden(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", "id: greeting\n" + text)
        assert tree.load().lessons[0].tasks[0].id == "greeting"

    def test_order_by_number(self, tree: Tree) -> None:
        hello = tree.path(f"{TASK}/task.yaml").read_text()
        for name in ("10-ten", "2-two", "03-three"):
            tree.write(f"{LESSON}/tasks/{name}/task.yaml", hello)
            tree.write(f"{LESSON}/tasks/{name}/statement.md", "x\n")
            tree.write(f"{LESSON}/tasks/{name}/solution.c", HELLO_C)
        ids = [task.id for task in tree.load().lessons[0].tasks]
        assert ids == ["hello", "two", "three", "ten"]

    def test_hidden_files_are_ignored(self, tree: Tree) -> None:
        tree.write(".DS_Store", b"\0")
        tree.write(f"{TASK}/.DS_Store", b"\0")
        tree.load()

    def test_crlf_and_bom_are_normalised(self, tree: Tree) -> None:
        tree.write(f"{TASK}/solution.c", b"\xef\xbb\xbfint main(void)\r\n{\r\n}\r\n")
        task = tree.load().lessons[0].tasks[0]
        assert isinstance(task, ProgramTask)
        assert task.solution == "int main(void)\n{\n}\n"

    def test_stdin_file_is_loaded(self, tree: Tree) -> None:
        tree.task(
            """
            title: Привет
            type: program
            difficulty: 1
            concepts: [output]
            tests:
              - stdin_file: tests/big.in
              - stdin: "1 2\\n"
            """,
            {"solution.c": HELLO_C, "tests/big.in": b"\x00\x01 binary is fine\n"},
        )
        task = tree.load().lessons[0].tasks[0]
        assert isinstance(task, ProgramTask)
        assert [t.input for t in task.tests] == [b"\x00\x01 binary is fine\n", b"1 2\n"]

    def test_course_defaults(self, tree: Tree) -> None:
        tree.write(
            "course.yaml",
            """
            title: Курс
            limits: {cpu_time_ms: 2000}
            checker: {type: float, eps: 0.01}
            """,
        )
        tree.task(
            """
            title: Привет
            type: program
            difficulty: 1
            concepts: [output]
            limits: {memory_mb: 128}
            tests: [{stdin: ""}]
            """,
            {"solution.c": HELLO_C},
        )
        tree.task(
            """
            title: Второй
            type: program
            difficulty: 1
            concepts: [output]
            limits: {cpu_time_ms: 500}
            checker: exact
            tests: [{stdin: ""}]
            """,
            {"solution.c": HELLO_C},
            where=f"{LESSON}/tasks/02-second",
        )
        first, second = tree.load().lessons[0].tasks
        assert isinstance(first, ProgramTask)
        assert isinstance(second, ProgramTask)
        assert (first.limits.cpu_time_ms, first.limits.memory_mb) == (2000, 128)
        assert (first.checker.type, first.checker.eps) == ("float", 0.01)
        assert (second.limits.cpu_time_ms, second.limits.memory_mb) == (500, 64)
        assert second.checker.type == "exact"

    def test_concepts_of_earlier_lessons_are_allowed(self, tree: Tree) -> None:
        tree.write("lessons/02-more/lesson.yaml", "title: Ещё\n")
        tree.task(
            """
            title: Повтор
            type: short
            difficulty: 1
            concepts: [loops]
            accept: ["x"]
            """,
            {},
            where="lessons/02-more/tasks/01-again",
        )
        assert [lesson.id for lesson in tree.load().lessons] == ["basics", "more"]


# --------------------------------------------------------------------------------------
# Structure
# --------------------------------------------------------------------------------------


class TestStructure:
    def test_course_directory_missing(self, tmp_path: Path) -> None:
        with pytest.raises(ContentError) as caught:
            load_course(tmp_path / "nowhere")
        (problem,) = caught.value.problems
        assert problem.message == "course directory does not exist"

    def test_missing_course_yaml(self, tree: Tree) -> None:
        tree.remove("course.yaml")
        assert tree.problem("course.yaml").message == "missing file"

    def test_missing_lessons_directory(self, tmp_path: Path) -> None:
        (tmp_path / "course.yaml").write_text("title: Курс\n")
        with pytest.raises(ContentError) as caught:
            load_course(tmp_path)
        (problem,) = caught.value.problems
        assert (problem.path, problem.message) == (tmp_path / "lessons", "missing directory")

    def test_no_lessons(self, tmp_path: Path) -> None:
        (tmp_path / "course.yaml").write_text("title: Курс\n")
        (tmp_path / "lessons").mkdir()
        with pytest.raises(ContentError, match="the course has no lessons"):
            load_course(tmp_path)

    def test_no_tasks(self, tree: Tree) -> None:
        tree.write("lessons/02-empty/lesson.yaml", "title: Пусто\n")
        tree.path("lessons/02-empty/tasks").mkdir()
        assert tree.problem("lessons/02-empty/tasks").message == "the lesson has no tasks"

    def test_missing_lesson_yaml(self, tree: Tree) -> None:
        tree.remove(f"{LESSON}/lesson.yaml")
        assert tree.problem(f"{LESSON}/lesson.yaml").message == "missing file"

    def test_missing_task_yaml(self, tree: Tree) -> None:
        tree.remove(f"{TASK}/task.yaml")
        assert tree.problem(f"{TASK}/task.yaml").message == "missing file"

    def test_missing_statement(self, tree: Tree) -> None:
        tree.remove(f"{TASK}/statement.md")
        # Reported once, as a missing file, not again as a missing key.
        assert len(tree.problems()) == 1
        assert tree.problem(f"{TASK}/statement.md").message == "missing file"

    def test_missing_type_specific_file(self, tree: Tree) -> None:
        tree.remove(f"{TASK}/solution.c")
        assert len(tree.problems()) == 1
        assert tree.problem(f"{TASK}/solution.c").message == "missing file"

    def test_unexpected_file_in_task(self, tree: Tree) -> None:
        tree.write(f"{TASK}/notes.txt", "x")
        message = tree.problem(f"{TASK}/notes.txt").message
        assert message.startswith("unexpected file; a 'program' task directory may contain:")
        assert "solution.c, statement.md, task.yaml, template.c, tests/, wrong/" in message

    def test_file_of_another_type_is_unexpected(self, tree: Tree) -> None:
        tree.write(f"{TASK}/harness.c", HELLO_C)
        assert tree.problem(f"{TASK}/harness.c").message.startswith("unexpected file")

    def test_question_has_no_solution_or_tests(self, tree: Tree) -> None:
        tree.task(
            """
            title: Вопрос
            type: short
            difficulty: 1
            concepts: [output]
            accept: ["x"]
            """,
            {"solution.c": HELLO_C, "tests/a.in": "1"},
        )
        problems = {p.path: p.message for p in tree.problems()}
        assert problems[tree.path(f"{TASK}/solution.c")].startswith("unexpected file; a 'short'")
        assert problems[tree.path(f"{TASK}/tests")].startswith("unexpected directory")

    def test_unexpected_files_in_course_and_lesson(self, tree: Tree) -> None:
        tree.write("README.md", "x")
        tree.write(f"{LESSON}/README.md", "x")
        tree.write("lessons/stray.txt", "x")
        assert "a course directory may contain only" in tree.problem("README.md").message
        assert "a lesson directory may contain only" in tree.problem(f"{LESSON}/README.md").message
        assert "may contain only lesson directories" in tree.problem("lessons/stray.txt").message

    def test_private_sources_and_notes_are_not_read(self, tree: Tree) -> None:
        tree.write("sources/04-arrays.vtt", b"\xff not even UTF-8")
        tree.write("sources/transcripts/04.txt", "x")
        tree.write(f"{LESSON}/notes.md", b"\xff not even UTF-8")
        tree.load()

    def test_only_a_sources_directory_and_a_notes_file_are_private(self, tree: Tree) -> None:
        tree.write("sources", "a file, not a directory")
        tree.write(f"{LESSON}/notes.md/draft.md", "a directory, not a file")
        assert "a course directory may contain only" in tree.problem("sources").message
        message = tree.problem(f"{LESSON}/notes.md").message
        assert message.startswith("unexpected directory; a lesson directory may contain only")

    def test_directory_name_without_number(self, tree: Tree) -> None:
        tree.write("lessons/basics/lesson.yaml", "title: x\n")
        assert "must look like '01-some-id'" in tree.problem("lessons/basics").message

    def test_directory_name_with_uppercase(self, tree: Tree) -> None:
        tree.write(f"{LESSON}/tasks/02-Hello/task.yaml", "title: x\n")
        assert "must look like" in tree.problem(f"{LESSON}/tasks/02-Hello").message

    def test_duplicate_order_number(self, tree: Tree) -> None:
        tree.write("lessons/01-other/lesson.yaml", "title: Другой\n")
        tree.task(
            'title: x\ntype: short\ndifficulty: 1\nconcepts: [output]\naccept: ["x"]\n',
            {},
            where="lessons/01-other/tasks/01-q",
        )
        problem = tree.problem("lessons/01-other")
        assert problem.message == "order number 01 is also used by 01-basics/"

    def test_duplicate_lesson_ids(self, tree: Tree) -> None:
        tree.write("lessons/02-basics/lesson.yaml", "title: Снова\n")
        tree.task(
            'title: x\ntype: short\ndifficulty: 1\nconcepts: [output]\naccept: ["x"]\n',
            {},
            where="lessons/02-basics/tasks/01-q",
        )
        problem = tree.problem("lessons/02-basics/lesson.yaml")
        assert (problem.key, problem.message) == (
            "id",
            "duplicate lesson id 'basics', also used by 01-basics/",
        )

    def test_duplicate_task_ids(self, tree: Tree) -> None:
        tree.task(
            'id: hello\ntitle: x\ntype: short\ndifficulty: 1\nconcepts: [output]\naccept: ["x"]\n',
            {},
            where=f"{LESSON}/tasks/02-again",
        )
        problem = tree.problem(f"{LESSON}/tasks/02-again/task.yaml")
        assert problem.message == "duplicate task id 'hello', also used by 01-hello/"


# --------------------------------------------------------------------------------------
# YAML and schema
# --------------------------------------------------------------------------------------


class TestYaml:
    def test_syntax_error(self, tree: Tree) -> None:
        tree.write("course.yaml", "title: Курс: с двоеточием\n")
        problem = tree.problem("course.yaml")
        assert problem.message.startswith("invalid YAML: mapping values are not allowed")
        assert problem.line == 1

    def test_not_a_mapping(self, tree: Tree) -> None:
        tree.write("course.yaml", "- title: Курс\n")
        assert tree.problem("course.yaml").message == (
            "expected a mapping of keys at the top level, found list"
        )

    def test_empty_file(self, tree: Tree) -> None:
        tree.write(f"{LESSON}/lesson.yaml", "")
        assert "found an empty file" in tree.problem(f"{LESSON}/lesson.yaml").message

    def test_duplicate_keys(self, tree: Tree) -> None:
        tree.write(
            f"{TASK}/task.yaml",
            """
            title: Привет
            type: program
            difficulty: 1
            concepts: [output]
            tests: [{stdin: ""}]
            hints: [один]
            hints: [два]
            """,
        )
        problem = tree.problem(f"{TASK}/task.yaml")
        assert (problem.message, problem.line) == ("duplicate key 'hints'", 7)

    def test_invalid_utf8(self, tree: Tree) -> None:
        tree.write(f"{TASK}/statement.md", b"ok \xff\n")
        assert tree.problem(f"{TASK}/statement.md").message == "file is not valid UTF-8 (byte 3)"


class TestSchema:
    def test_schema_error_has_key_and_line(self, tree: Tree) -> None:
        tree.write(
            f"{TASK}/task.yaml",
            """
            title: Привет
            type: program
            difficulty: 7
            concepts: [output]
            tests: [{stdin: ""}]
            """,
        )
        problem = tree.problem(f"{TASK}/task.yaml")
        assert (problem.key, problem.line) == ("difficulty", 3)
        assert "less than or equal to 5" in problem.message

    def test_unknown_key_with_suggestion(self, tree: Tree) -> None:
        tree.write(
            f"{TASK}/task.yaml",
            """
            title: Привет
            type: program
            dificulty: 1
            concepts: [output]
            tests: [{stdin: ""}]
            """,
        )
        problems = {p.key: (p.message, p.line) for p in tree.problems()}
        assert problems == {
            "dificulty": ("unknown key; did you mean 'difficulty'?", 3),
            "difficulty": ("missing required key", None),
        }

    def test_nested_unknown_key(self, tree: Tree) -> None:
        tree.write(
            f"{TASK}/task.yaml",
            """
            title: Привет
            type: program
            difficulty: 1
            concepts: [output]
            tests:
              - stdin: ""
                visble: true
            """,
        )
        problem = tree.problem(f"{TASK}/task.yaml")
        assert (problem.key, problem.message, problem.line) == (
            "tests[0].visble",
            "unknown key; did you mean 'visible'?",
            7,
        )

    def test_key_of_another_task_type(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text + "blanks: [x]\n")
        problem = tree.problem(f"{TASK}/task.yaml")
        assert (problem.key, problem.message) == (
            "blanks",
            "unknown key: it is not used by 'program' tasks",
        )

    def test_file_contents_cannot_be_inlined(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text + "solution: int main;\n")
        problem = tree.problem(f"{TASK}/task.yaml")
        assert (problem.key, problem.message) == (
            "solution",
            "unknown key (its content comes from a file)",
        )

    def test_test_input_cannot_be_given_directly(self, tree: Tree) -> None:
        tree.write(
            f"{TASK}/task.yaml",
            'title: x\ntype: program\ndifficulty: 1\nconcepts: [output]\ntests: [{input: "1"}]\n',
        )
        problem = tree.problem(f"{TASK}/task.yaml")
        assert (problem.key, problem.message) == (
            "tests[0].input",
            "unknown key; use stdin or stdin_file",
        )

    def test_unknown_task_type(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text.replace("type: program", "type: programm"))
        problem = tree.problem(f"{TASK}/task.yaml")
        assert problem.key == "type"
        assert problem.message.startswith("unknown task type 'programm'; expected one of: program,")

    def test_missing_task_type(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text.replace("type: program\n", ""))
        problem = tree.problem(f"{TASK}/task.yaml")
        assert (problem.key, problem.message) == ("type", "missing required key")

    def test_number_where_a_string_is_expected(self, tree: Tree) -> None:
        tree.task("title: x\ntype: short\ndifficulty: 1\nconcepts: [output]\naccept: [010]\n", {})
        problem = tree.problem(f"{TASK}/task.yaml")
        assert problem.key == "accept[0]"
        assert problem.message == "expected a string, got the number 8: quote the value in YAML"

    def test_unknown_rule_item(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text + "rules:\n  forbid: [if, loops]\n")
        problem = tree.problem(f"{TASK}/task.yaml")
        assert (problem.key, problem.line) == ("rules.forbid[1]", 8)
        assert problem.message == "unknown rule item 'loops'; did you mean 'loop'?"

    def test_unknown_max_count_item(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text + "rules:\n  max_count: {whlie: 1}\n")
        problem = tree.problem(f"{TASK}/task.yaml")
        assert problem.key == "rules.max_count.whlie"
        assert "did you mean 'while'" in problem.message

    def test_introduces_unknown_construct(self, tree: Tree) -> None:
        tree.write(
            f"{LESSON}/lesson.yaml",
            "title: Основы\nintroduces:\n  concepts: [output]\n  constructs: [fro]\n",
        )
        problem = tree.problem(f"{LESSON}/lesson.yaml")
        assert (problem.key, problem.line) == ("introduces.constructs[0]", 4)
        assert "did you mean 'for'" in problem.message

    def test_introduces_call_item(self, tree: Tree) -> None:
        tree.write(
            f"{LESSON}/lesson.yaml",
            "title: Основы\nintroduces:\n  concepts: [output]\n  constructs: [call:printf]\n",
        )
        problem = tree.problem(f"{LESSON}/lesson.yaml")
        assert "list it in introduces.functions" in problem.message

    def test_introduces_type_item(self, tree: Tree) -> None:
        tree.write(
            f"{LESSON}/lesson.yaml",
            "title: Основы\nintroduces:\n  concepts: [output]\n  constructs: [type:double]\n",
        )
        problem = tree.problem(f"{LESSON}/lesson.yaml")
        assert "list it in introduces.types" in problem.message

    def test_introduces_unknown_type(self, tree: Tree) -> None:
        tree.write(
            f"{LESSON}/lesson.yaml",
            "title: Основы\nintroduces:\n  concepts: [output]\n  types: [char, unsigned_long]\n",
        )
        problem = tree.problem(f"{LESSON}/lesson.yaml")
        assert (problem.key, problem.line) == ("introduces.types[1]", 4)
        assert "'unsigned long long' is 'type:unsigned' and 'type:long_long'" in problem.message

    def test_message_format(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text.replace("difficulty: 1", "difficulty: 0"))
        with pytest.raises(ContentError) as caught:
            tree.load()
        expected = f"{tree.path(TASK + '/task.yaml')}:3: difficulty: "
        assert str(caught.value).splitlines() == [
            "1 problem in course content",
            f"  {expected}Input should be greater than or equal to 1",
        ]


# --------------------------------------------------------------------------------------
# Files of code tasks
# --------------------------------------------------------------------------------------


class TestFiles:
    def test_oversized_source(self, tree: Tree) -> None:
        tree.write(f"{TASK}/solution.c", "/*" + "x" * SOURCE_LIMIT + "*/\n")
        message = tree.problem(f"{TASK}/solution.c").message
        assert (
            message == f"file is too large: {SOURCE_LIMIT + 5} bytes, the limit is {SOURCE_LIMIT}"
        )

    def test_oversized_input(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text + "  - stdin_file: tests/big.in\n")
        tree.write(f"{TASK}/tests/big.in", b"1" * (INPUT_LIMIT + 1))
        assert "file is too large" in tree.problem(f"{TASK}/tests/big.in").message

    def test_oversized_inline_input(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        big = "1" * (INPUT_LIMIT - 100)
        tree.write(f"{TASK}/task.yaml", text + f"  - stdin: '{big}{big}'\n")
        # The YAML file itself is over the limit.
        assert "file is too large" in tree.problem(f"{TASK}/task.yaml").message

    def test_missing_stdin_file(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text + "  - stdin_file: tests/none.in\n")
        problem = tree.problem(f"{TASK}/task.yaml")
        assert (problem.key, problem.message, problem.line) == (
            "tests[1].stdin_file",
            "file 'tests/none.in' does not exist",
            7,
        )

    def test_stdin_file_outside_tests(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text + "  - stdin_file: ../secret.in\n")
        problem = tree.problem(f"{TASK}/task.yaml")
        assert problem.key == "tests[1].stdin_file"
        assert "must be a file directly in tests/" in problem.message

    def test_unreferenced_test_input(self, tree: Tree) -> None:
        tree.write(f"{TASK}/tests/orphan.in", "1\n")
        assert tree.problem(f"{TASK}/tests/orphan.in").message == (
            "unexpected file: no test refers to it with stdin_file"
        )

    def test_wrong_solutions(self, tree: Tree) -> None:
        tree.write(f"{TASK}/wrong/off-by-one.c", HELLO_C.replace("hi", "ho"))
        task = tree.load().lessons[0].tasks[0]
        assert isinstance(task, ProgramTask)
        assert task.wrong == {"off-by-one.c": HELLO_C.replace("hi", "ho")}

    def test_wrong_solutions_must_be_c_files(self, tree: Tree) -> None:
        tree.write(f"{TASK}/wrong/notes.txt", "x")
        assert "may contain only .c files" in tree.problem(f"{TASK}/wrong/notes.txt").message

    def test_empty_wrong_solution(self, tree: Tree) -> None:
        tree.write(f"{TASK}/wrong/empty.c", "\n")
        problem = tree.problem(f"{TASK}/wrong/empty.c")
        assert problem.message == "file is empty"

    def test_empty_source_reported_on_the_file(self, tree: Tree) -> None:
        tree.write(f"{TASK}/solution.c", "  \n")
        assert tree.problem(f"{TASK}/solution.c").message == "file is empty"

    def test_broken_blanks_reported_on_the_template(self, tree: Tree) -> None:
        tree.task(
            """
            title: Пропуски
            type: fill
            difficulty: 1
            concepts: [output]
            blanks: ["1", "2"]
            tests: [{stdin: ""}]
            """,
            {"template.c": "int main(void) { return {{1}} + {{3}}; }\n"},
        )
        problem = tree.problem(f"{TASK}/template.c")
        assert problem.message == (
            "blank {{3}} has no filling: blanks has 2 entries; "
            "blank {{2}} is missing, but blanks has 2 entries"
        )

    def test_fix_template_must_differ(self, tree: Tree) -> None:
        tree.task(
            """
            title: Ошибка
            type: fix
            difficulty: 1
            concepts: [output]
            tests: [{stdin: ""}]
            """,
            {"template.c": HELLO_C, "solution.c": HELLO_C},
        )
        assert "same as solution.c" in tree.problem(f"{TASK}/template.c").message

    def test_function_harness_problems_reported_on_the_harness(self, tree: Tree) -> None:
        tree.write(
            f"{LESSON}/lesson.yaml",
            "title: Основы\nintroduces:\n  concepts: [output]\n  constructs: [user_function]\n",
        )
        tree.task(
            """
            title: Функция
            type: function
            function: twice
            difficulty: 1
            concepts: [output]
            tests: [{stdin: ""}]
            """,
            {
                "solution.c": "int twice(int x) { return 2 * x; }\n",
                "harness.c": "int twice(int x);\nint main(void) { return twice(0); }\n",
            },
        )
        problem = tree.problem(f"{TASK}/harness.c")
        assert problem.message == 'must contain #include "solution.c" exactly once'


# --------------------------------------------------------------------------------------
# Lesson context
# --------------------------------------------------------------------------------------


class TestContext:
    def test_concept_not_introduced(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text.replace("[output]", "[output, loop]"))
        problem = tree.problem(f"{TASK}/task.yaml")
        assert (problem.key, problem.line) == ("concepts[1]", 4)
        assert problem.message == (
            "concept 'loop' is not introduced by this lesson or an earlier one;"
            " did you mean 'loops'?"
        )

    def test_concept_introduced_by_a_later_lesson(self, tree: Tree) -> None:
        tree.write(
            "lessons/02-later/lesson.yaml", "title: Позже\nintroduces:\n  concepts: [recursion]\n"
        )
        tree.task(
            'title: x\ntype: short\ndifficulty: 1\nconcepts: [recursion]\naccept: ["x"]\n',
            {},
            where="lessons/02-later/tasks/01-ok",
        )
        tree.task(
            'title: x\ntype: short\ndifficulty: 1\nconcepts: [recursion]\naccept: ["x"]\n',
            {},
            where=f"{LESSON}/tasks/02-early",
        )
        problem = tree.problem(f"{LESSON}/tasks/02-early/task.yaml")
        assert "'recursion' is not introduced" in problem.message

    def test_required_item_not_introduced(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text + "rules:\n  require: [loop, recursion, call:puts]\n")
        problems = [(p.key, p.message) for p in tree.problems()]
        assert problems == [
            (
                "rules.require[1]",
                "requires 'recursion', which is not introduced by this lesson or an earlier one",
            ),
            (
                "rules.require[2]",
                "requires 'call:puts', which is not introduced by this lesson or an earlier one",
            ),
        ]

    def test_required_type_not_introduced(self, tree: Tree) -> None:
        text = tree.path(f"{TASK}/task.yaml").read_text()
        tree.write(f"{TASK}/task.yaml", text + "rules:\n  require: [type:int, type:double]\n")
        problems = [(p.key, p.message) for p in tree.problems()]
        assert problems == [
            (
                "rules.require[1]",
                "requires 'type:double', which is not introduced by this lesson or an earlier one",
            )
        ]
        lesson = tree.path(f"{LESSON}/lesson.yaml").read_text()
        tree.write(f"{LESSON}/lesson.yaml", lesson + "  types: [double]\n")
        assert tree.load().lessons[0].introduces.types == ["double"]

    def test_function_task_needs_user_functions(self, tree: Tree) -> None:
        tree.task(
            """
            title: Функция
            type: function
            function: twice
            difficulty: 1
            concepts: [output]
            tests: [{stdin: ""}]
            """,
            {
                "solution.c": "int twice(int x) { return 2 * x; }\n",
                "harness.c": TWICE_HARNESS,
            },
        )
        problem = tree.problem(f"{TASK}/task.yaml")
        assert problem.key == "type"
        assert "needs 'user_function'" in problem.message

    def test_function_task_with_user_functions(self, tree: Tree) -> None:
        tree.write(
            f"{LESSON}/lesson.yaml",
            "title: Основы\nintroduces:\n  concepts: [output]\n  constructs: [user_function]\n",
        )
        tree.task(
            """
            title: Функция
            type: function
            function: twice
            difficulty: 1
            concepts: [output]
            tests: [{stdin: ""}]
            """,
            {
                "solution.c": "int twice(int x) { return 2 * x; }\n",
                "harness.c": TWICE_HARNESS,
            },
        )
        assert isinstance(tree.load().lessons[0].tasks[0], FunctionTask)

    def test_broken_lesson_does_not_flood_later_lessons(self, tree: Tree) -> None:
        tree.write(f"{LESSON}/lesson.yaml", "title: [broken\n")
        tree.write("lessons/02-next/lesson.yaml", "title: Дальше\n")
        tree.task(
            'title: x\ntype: short\ndifficulty: 1\nconcepts: [output]\naccept: ["x"]\n',
            {},
            where="lessons/02-next/tasks/01-q",
        )
        problems = tree.problems()
        assert [p.path for p in problems] == [tree.path(f"{LESSON}/lesson.yaml")]

    def test_lesson_with_schema_error_still_provides_its_concepts(self, tree: Tree) -> None:
        text = tree.path(f"{LESSON}/lesson.yaml").read_text()
        tree.write(f"{LESSON}/lesson.yaml", text + "sumary: опечатка\n")
        problems = tree.problems()
        assert [(p.path, p.key) for p in problems] == [
            (tree.path(f"{LESSON}/lesson.yaml"), "sumary")
        ]


# --------------------------------------------------------------------------------------
# Everything at once
# --------------------------------------------------------------------------------------


def test_all_problems_are_reported_together(tree: Tree) -> None:
    tree.write("course.yaml", "title: Курс\nstd: c98\n")
    tree.write(f"{LESSON}/lesson.yaml", "title: Основы\nintroduces:\n  concepts: [output]\n")
    tree.write(
        f"{TASK}/task.yaml",
        """
        title: Привет
        type: program
        difficulty: 9
        concepts: [output, arrays]
        rules: {forbid: [loops]}
        tests:
          - stdin_file: tests/missing.in
        """,
    )
    tree.remove(f"{TASK}/statement.md")
    tree.write(f"{TASK}/tests/orphan.in", "1\n")
    tree.write(f"{LESSON}/tasks/02-q/task.yaml", "title: Вопрос\ntype: choice\n")

    problems = tree.problems()
    found = {(p.path.relative_to(tree.root).as_posix(), p.key) for p in problems}
    assert found == {
        ("course.yaml", "std"),
        (f"{TASK}/statement.md", None),
        (f"{TASK}/task.yaml", "difficulty"),
        (f"{TASK}/task.yaml", "concepts[1]"),
        (f"{TASK}/task.yaml", "rules.forbid[0]"),
        (f"{TASK}/task.yaml", "tests[0].stdin_file"),
        (f"{TASK}/tests/orphan.in", None),
        (f"{LESSON}/tasks/02-q/statement.md", None),
        (f"{LESSON}/tasks/02-q/task.yaml", "difficulty"),
        (f"{LESSON}/tasks/02-q/task.yaml", "concepts"),
        (f"{LESSON}/tasks/02-q/task.yaml", "options"),
    }
    assert len(problems) == len(found)
