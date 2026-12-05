"""Course content in the database: importing a course from disk and reading tasks back.

`import_course` validates and stores a course (`python -m clern.content import` is its
command line); `load_task_version` turns a stored `TaskVersion` back into the task model
and its reference data. `clern.content.transcript` turns lecture subtitles into plain
text for authors (`python -m clern.content transcript`).
"""

from clern.content.importer import (
    EVENT_KIND,
    SelectionError,
    TaskValidator,
    import_course,
    select_tasks,
)
from clern.content.report import (
    CODE_DATABASE_ERROR,
    CODE_INVALID_REFERENCE,
    CODE_JUDGE_ERROR,
    CODE_UNSTORABLE_TEXT,
    ImportReport,
    TaskOutcome,
    TaskProblem,
    TaskResult,
)
from clern.content.spec import HASH_FORMAT, content_hash, task_spec
from clern.content.stored import (
    StoredTask,
    StoredTaskError,
    course_for_judging,
    load_task_version,
)

__all__ = [
    "CODE_DATABASE_ERROR",
    "CODE_INVALID_REFERENCE",
    "CODE_JUDGE_ERROR",
    "CODE_UNSTORABLE_TEXT",
    "EVENT_KIND",
    "HASH_FORMAT",
    "ImportReport",
    "SelectionError",
    "StoredTask",
    "StoredTaskError",
    "TaskOutcome",
    "TaskProblem",
    "TaskResult",
    "TaskValidator",
    "content_hash",
    "course_for_judging",
    "import_course",
    "load_task_version",
    "select_tasks",
    "task_spec",
]
