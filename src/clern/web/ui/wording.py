"""Everything the interface says, in Russian: verdicts, task types, rules, sanitizer
findings, refusals. The services return facts and codes; this module turns them into words.

Plain strings only: templates escape them like any other text.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

from clern.db.models import RATING_COMMENT_LIMIT
from clern.judge.checkers import CheckerSpec, MismatchUnit
from clern.judge.result import SanitizerKind
from clern.judge.rules import (
    GROUPS,
    ItemKind,
    RuleKind,
    Rules,
    UnknownRuleItemError,
    Violation,
)
from clern.judge.rules import parse_rule_item as _parse_rule_item
from clern.sandbox.models import RunStatus
from clern.services.errors import (
    Conflict,
    InputTooLarge,
    InvalidInput,
    NotFound,
    QueueFull,
    ServiceError,
)
from clern.services.progress import MASTERY_PERCENT
from clern.web.ui.present import NBSP, count, integer, lines_text, plural, size
from clern.web.ui.present import day as day_text

# --------------------------------------------------------------------------------------
# Tasks
# --------------------------------------------------------------------------------------

TASK_TYPES: Final = {
    "program": "Программа",
    "function": "Функция",
    "fix": "Исправить ошибку",
    "fill": "Заполнить пропуски",
    "parsons": "Собрать из строк",
    "predict": "Что выведет программа",
    "choice": "Один ответ",
    "multi": "Несколько ответов",
    "match": "Сопоставление",
    "short": "Короткий ответ",
}

TASK_INSTRUCTIONS: Final = {
    "program": "Напишите программу целиком: она читает ввод и печатает ответ.",
    "function": "Напишите только функцию: main уже есть, она вызовет вашу функцию на тестах.",
    "fix": "В программе есть ошибка. Найдите и исправьте её.",
    "fill": "Допишите программу в редакторе: пропуски отмечены комментарием /* ваш код */.",
    "parsons": "Соберите программу из строк в правильном порядке. Лишние строки не берите.",
    "predict": "Прочитайте программу и ответьте, что она выведет.",
    "choice": "Выберите один правильный вариант.",
    "multi": "Отметьте все правильные варианты — их может быть несколько.",
    "match": "Подберите к каждому элементу слева подходящее описание.",
    "short": "Введите короткий ответ.",
}

TASK_STATUSES: Final = {
    "untouched": "Не начата",
    "attempted": "Есть попытки",
    "solved": "Решена",
}

FIRST_TRY: Final = "с первой попытки"
"""Beside the status of a task solved on its first judged attempt."""

SUBMISSION_KINDS: Final = {
    "submit": "Проверка",
    "run": "Запуск",
    "answer": "Ответ",
}

SUBMISSION_STATUSES: Final = {
    "queued": "В очереди",
    "running": "Проверяется",
    "done": "Готово",
    "error": "Сбой",
}


def difficulty(level: int) -> str:
    return f"Сложность {level} из 5"


# --------------------------------------------------------------------------------------
# Ratings and lessons
# --------------------------------------------------------------------------------------

FELT_DIFFICULTY: Final = {
    "easy": "легко",
    "normal": "нормально",
    "hard": "сложно",
}

FELT_USEFULNESS: Final = {
    "low": "мало пользы",
    "normal": "нормально",
    "high": "полезно",
}

COMMENT_LIMIT: Final = RATING_COMMENT_LIMIT
"""Characters in a rating's comment."""

LESSON_STATES: Final = {
    "closed": "закрыт",
    "current": "текущий",
    "started": "начат",
    "fresh": "не начат",
    "empty": "без задач",
}

# --------------------------------------------------------------------------------------
# The menu and the first page
# --------------------------------------------------------------------------------------

NAV_TODAY: Final = "Сегодня"
NAV_LESSONS: Final = "Уроки"
NAV_STATS: Final = "Профиль"
NAV_SETTINGS: Final = "Настройки"

# The valley behind the pages (the World section of app.css): its name on the first page.
WORLD_PLACE: Final = "Долина Арок"

_SPELLED: Final = (
    "одну",
    "две",
    "три",
    "четыре",
    "пять",
    "шесть",
    "семь",
    "восемь",
    "девять",
    "десять",
)
_SPELLED_DATIVE: Final = (
    "одной",
    "двум",
    "трём",
    "четырём",
    "пяти",
    "шести",
    "семи",
    "восьми",
    "девяти",
    "десяти",
)
_ON_WEEKDAY: Final = (
    "в понедельник",
    "во вторник",
    "в среду",
    "в четверг",
    "в пятницу",
    "в субботу",
    "в воскресенье",
)


def spelled(number: int, one: str, few: str, many: str) -> str:
    """`четыре задачи`: a number up to ten in words, a larger one in digits. The words fit
    a feminine noun in the accusative: `повторить одну задачу`."""
    if 1 <= number <= len(_SPELLED):
        return f"{_SPELLED[number - 1]} {plural(number, one, few, many)}"
    return count(number, one, few, many)


def today_plan(lesson: int | None, started: bool, review: int) -> str:
    """The day's plan in a line: the lesson to go on with (its number) and today's
    review tasks."""
    again = spelled(review, "задачу", "задачи", "задач")
    if lesson is None:
        return f"Повторить {again}" if review else "На сегодня всё сделано"
    plan = f"{'Закончить' if started else 'Начать'} урок {lesson}"
    return f"{plan} и{NBSP}повторить {again}" if review else plan


def today_details(left: int | None, started: bool, topics_due: int) -> str:
    """Under the plan: tasks of the lesson not solved yet (None without a lesson to go on
    with) and the topics today's review covers."""
    parts = []
    if left is not None:
        tasks = count(left, "задача", "задачи", "задач")
        verb = plural(left, "осталась", "осталось", "осталось")
        parts.append(f"В уроке {verb} {tasks}." if started else f"В уроке {tasks}.")
    else:
        parts.append("Все уроки закрыты.")
    if topics_due:
        noun = plural(topics_due, "теме", "темам", "темам")
        which = plural(topics_due, "которую", "которые", "которые")
        number = (
            _SPELLED_DATIVE[topics_due - 1]
            if topics_due <= len(_SPELLED_DATIVE)
            else integer(topics_due)
        )
        parts.append(f"Повторение — по {number} {noun}, {which} пора освежить.")
    elif left is None:
        parts.append("Повторять сегодня нечего.")
    return " ".join(parts)


def topics_to_refresh(number: int) -> str:
    """The heading of today's review: `Три темы пора освежить`."""
    if not number:
        return "Сегодня повторять нечего"
    return f"{spelled(number, 'тему', 'темы', 'тем')} пора освежить".capitalize()


def on_day(day: date, today: date) -> str:
    """`завтра`, `во вторник`, `14 декабря`: a day ahead, as a schedule names it."""
    ahead = (day - today).days
    if ahead == 1:
        return "завтра"
    if 1 < ahead < 7:
        return _ON_WEEKDAY[day.weekday()]
    return day_text(day, today)


def coming_days(today: date, upcoming: Sequence[tuple[date, int]], shown: int = 3) -> str:
    """The nearest days of the review schedule, each with the topics that return on it:
    `завтра 2 темы, во вторник 2, в среду 1`. Empty when nothing is scheduled."""
    parts = []
    for index, (day, number) in enumerate(upcoming[:shown]):
        amount = topics(number) if index == 0 else integer(number)
        parts.append(f"{on_day(day, today)} {amount}")
    return ", ".join(parts)


# --------------------------------------------------------------------------------------
# Review
# --------------------------------------------------------------------------------------

NAV_REVIEW: Final = "Повторение"

REVIEW_LEAD: Final = (
    "Решённые темы возвращаются через 1, 3, 7, 16 и 35 дней — так они не забываются."
)

WEEKDAYS: Final = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")

REVIEW_NOTICE: Final = (
    "Это повторение. Решите задачу заново, не открывая прошлые решения и подсказки:"
    " засчитывается только первая попытка."
)

REVIEW_HIDDEN: Final = (
    "Пока задача на повторении, прошлые попытки и разбор скрыты, чтобы не подсказывать."
    " Они вернутся после проверки вашего ответа."
)

REVIEW_RULES: Final = (
    "Повторяются темы курса: циклы, функции, указатели и всё, что отмечено у задач."
    " Тема попадает в расписание, когда вы впервые решаете задачу с ней, а повторить её —"
    " значит снова решить одну из уже решённых задач с этой темой.",
    "Каждое удачное повторение отодвигает следующее: через 1, 3, 7, 16 и 35 дней."
    " Если тема встречается в новых задачах и вы решаете их сразу и без подсказок,"
    " повторение откладывается само.",
    "Засчитывается первая попытка за подход: попытки по той же задаче в следующие 6 часов"
    " уже не считаются. Ошибка компиляции — не попытка.",
    "Если перед попыткой открывались подсказки или решение, повторение не засчитывается.",
    "Ошибка в уже решённой задаче возвращает её темы на следующий день и на ступень назад.",
    "День начинается в 4 часа утра: то, что решено ночью, относится к вечеру.",
)


def topics(number: int) -> str:
    return count(number, "тема", "темы", "тем")


def in_days(days: int) -> str:
    """`завтра`, `через 3 дня`, `через 16 дней`."""
    if days <= 1:
        return "завтра"
    return f"через {count(days, 'день', 'дня', 'дней')}"


def days_ago(days: int) -> str:
    """`сегодня`, `вчера`, `3 дня назад`."""
    if days <= 0:
        return "сегодня"
    if days == 1:
        return "вчера"
    return f"{count(days, 'день', 'дня', 'дней')} назад"


def review_upcoming(tomorrow: int, week: int) -> str:
    """The near future of the schedule, in one sentence."""
    if not week:
        return "В ближайшие 7 дней повторять нечего."
    if not tomorrow:
        return f"Завтра повторять нечего, в ближайшие 7 дней — {topics(week)}."
    return f"Завтра к повторению {topics(tomorrow)}, в ближайшие 7 дней — {topics(week)}."


def review_note(outcome: str, days: int, solved: bool) -> str:
    """The line under a result: what the attempt did to the review schedule."""
    if outcome == "promoted":
        return f"Повторение засчитано: в следующий раз тема вернётся не раньше чем {in_days(days)}."
    if solved:
        return (
            "Решено, но перед этим открывались подсказки или решение — повторение не"
            f" засчитано: тема вернётся {in_days(days)}."
        )
    return f"Повторение не засчитано: тема вернётся {in_days(days)}."


# --------------------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------------------

STATS_NOTE: Final = (
    "Попытка — это проверка решения или ответ на вопрос; запуски и ошибки компиляции"
    " попытками не считаются. День начинается в 4 часа утра."
)


LESSON_CLOSED_AT: Final = f"закрыт, когда решено {MASTERY_PERCENT}{NBSP}% задач"


def felt_tally(easy: int, normal: int, hard: int) -> list[str]:
    """How the rated tasks felt, one part per answer given: `легко 2`, `сложно 1`."""
    return [
        f"{FELT_DIFFICULTY[key]}{NBSP}{number}"
        for key, number in (("easy", easy), ("normal", normal), ("hard", hard))
        if number
    ]


def streak(days: int) -> str:
    if not days:
        return "серии сейчас нет"
    return f"{count(days, 'день', 'дня', 'дней')} подряд"


def checker(spec: CheckerSpec) -> str:
    match spec.type:
        case "exact":
            return "Вывод должен совпасть с ожидаемым в точности, вплоть до пробелов."
        case "lines":
            return (
                "Вывод сравнивается построчно; пробелы в конце строк и пустые строки"
                " в конце не важны."
            )
        case "tokens":
            return (
                "Сравниваются слова и числа по порядку; сколько между ними пробелов"
                " и переводов строк, не важно."
            )
        case "float":
            eps = f"{spec.eps:g}".replace(".", ",")
            return f"Сравниваются слова и числа по порядку; дробные числа — с точностью до {eps}."


# --------------------------------------------------------------------------------------
# Verdicts
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Words:
    title: str
    explanation: str


VERDICTS: Final = {
    "OK": Words("Решение принято", "Все тесты пройдены, правила задачи соблюдены."),
    "WA": Words(
        "Неверный ответ", "Программа отработала без сбоев, но напечатала не то, что ожидалось."
    ),
    "PE": Words(
        "Ошибка формата вывода",
        "Числа и слова верные, но пробелы или переводы строк расставлены не так.",
    ),
    "CE": Words(
        "Ошибка компиляции",
        "Компилятор не смог собрать программу — его сообщения ниже подскажут, где ошибка.",
    ),
    "RE": Words(
        "Ошибка во время выполнения",
        "Программа аварийно завершилась или main вернула не 0.",
    ),
    "TL": Words(
        "Превышено время",
        "Программа работала дольше, чем разрешено: возможно, цикл никогда не заканчивается"
        " или алгоритм слишком медленный.",
    ),
    "ML": Words(
        "Превышена память",
        "Программа заняла больше памяти, чем разрешено.",
    ),
    "OL": Words(
        "Слишком большой вывод",
        "Программа напечатала слишком много — часто это вывод внутри бесконечного цикла.",
    ),
    "RV": Words(
        "Нарушены правила задачи",
        "Код использует то, что задача запрещает, или не использует то, что она требует.",
    ),
    "SAN": Words(
        "Ошибка памяти или неопределённое поведение",
        "Проверка поймала опасную операцию — например, выход за границу массива или"
        " переполнение. Даже если вывод верный, такой код может сломаться в любой момент.",
    ),
    "IE": Words(
        "Сбой платформы",
        "Проверка не удалась по вине платформы, а не вашего кода. Отправьте решение ещё раз.",
    ),
}

ANSWER_VERDICTS: Final = {
    "OK": Words("Верно", "Это правильный ответ."),
    "WA": Words("Неверно", "Попробуйте ещё раз — подсказки могут помочь."),
    "PE": Words(
        "Почти верно",
        "Значения правильные, но пробелы или переводы строк отличаются от настоящего вывода.",
    ),
}

TEST_VERDICTS: Final = {
    "OK": "пройден",
    "WA": "неверный ответ",
    "PE": "ошибка формата",
    "CE": "не собрано",
    "RE": "ошибка выполнения",
    "TL": "превышено время",
    "ML": "превышена память",
    "OL": "слишком большой вывод",
    "RV": "нарушены правила",
    "SAN": "ошибка памяти / UB",
    "IE": "сбой платформы",
}


def verdict(code: str | None, *, answer: bool = False) -> Words:
    table = ANSWER_VERDICTS if answer else VERDICTS
    if code is None:
        return Words("Нет вердикта", "")
    return table.get(code) or VERDICTS.get(code) or Words(code, "")


PHASES: Final = {
    "debug": "отладочная сборка (с санитайзерами)",
    "release": "замерная сборка (-O2)",
}


# --------------------------------------------------------------------------------------
# Runs
# --------------------------------------------------------------------------------------

SIGNALS: Final = {
    4: "SIGILL — недопустимая инструкция",
    6: "SIGABRT — аварийное завершение (abort или assert)",
    7: "SIGBUS — ошибка обращения к памяти",
    8: "SIGFPE — арифметическая ошибка, например деление на ноль",
    9: "SIGKILL — процесс принудительно остановлен",
    11: "SIGSEGV — обращение к недоступной памяти",
    13: "SIGPIPE — запись в закрытый канал",
    15: "SIGTERM — процесс остановлен",
}


def signal(number: int | None) -> str:
    if number is None:
        return "неизвестный сигнал"
    return SIGNALS.get(number, f"сигнал {number}")


def run_status(status: RunStatus | None, exit_code: int | None, signal_number: int | None) -> str:
    """How a run ended, in one sentence."""
    match status:
        case RunStatus.EXITED:
            if exit_code == 0:
                return "Программа завершилась нормально (код возврата 0)."
            return (
                f"Программа завершилась с кодом {exit_code}. Проверка считает ошибкой"
                " любой код, кроме 0: main должна возвращать 0."
            )
        case RunStatus.SIGNALED:
            return f"Программа аварийно остановлена: {signal(signal_number)}."
        case RunStatus.TIME_LIMIT:
            return "Программа остановлена: превышено время."
        case RunStatus.MEMORY_LIMIT:
            return "Программа остановлена: превышена память."
        case RunStatus.OUTPUT_LIMIT:
            return "Программа остановлена: она напечатала слишком много."
        case None:
            return "Программа не запускалась."


# --------------------------------------------------------------------------------------
# Sanitizers
# --------------------------------------------------------------------------------------

SANITIZER_KINDS: Final = {
    SanitizerKind.HEAP_BUFFER_OVERFLOW: Words(
        "Выход за границу динамической памяти",
        "Код читает или пишет за пределами блока, выделенного malloc/calloc.",
    ),
    SanitizerKind.STACK_BUFFER_OVERFLOW: Words(
        "Выход за границу локального массива",
        "Индекс вышел за пределы массива, объявленного внутри функции.",
    ),
    SanitizerKind.GLOBAL_BUFFER_OVERFLOW: Words(
        "Выход за границу глобального массива",
        "Индекс вышел за пределы массива, объявленного вне функций.",
    ),
    SanitizerKind.USE_AFTER_FREE: Words(
        "Обращение к освобождённой памяти",
        "Память уже отдана через free, а код продолжает ею пользоваться.",
    ),
    SanitizerKind.USE_AFTER_SCOPE: Words(
        "Обращение к переменной после конца её блока",
        "Указатель ведёт на локальную переменную, блок которой уже закончился.",
    ),
    SanitizerKind.DOUBLE_FREE: Words(
        "Повторное освобождение памяти",
        "free вызвана дважды для одного и того же блока.",
    ),
    SanitizerKind.BAD_FREE: Words(
        "Освобождение не той памяти",
        "free получила указатель, который не был выдан malloc/calloc/realloc.",
    ),
    SanitizerKind.MEMORY_LEAK: Words(
        "Утечка памяти",
        "Память, выделенная malloc/calloc, не освобождена через free до конца программы.",
    ),
    SanitizerKind.NULL_DEREFERENCE: Words(
        "Обращение по нулевому указателю",
        "Код разыменовал указатель, равный NULL.",
    ),
    SanitizerKind.SEGFAULT: Words(
        "Обращение к недоступной памяти",
        "Программа обратилась к адресу, который ей не принадлежит (segmentation fault).",
    ),
    SanitizerKind.STACK_OVERFLOW: Words(
        "Переполнение стека",
        "Слишком глубокая цепочка вызовов — чаще всего рекурсия без выхода.",
    ),
    SanitizerKind.INTEGER_OVERFLOW: Words(
        "Переполнение целого числа",
        "Результат арифметики не помещается в тип — для int это неопределённое поведение.",
    ),
    SanitizerKind.DIVISION_BY_ZERO: Words(
        "Деление на ноль",
        "Делитель в / или % оказался равен нулю.",
    ),
    SanitizerKind.INVALID_SHIFT: Words(
        "Недопустимый сдвиг",
        "Сдвиг на отрицательное число бит, на ширину типа и больше, или сдвиг"
        " отрицательного числа.",
    ),
    SanitizerKind.INDEX_OUT_OF_BOUNDS: Words(
        "Индекс за границей массива",
        "Индекс меньше нуля или не меньше размера массива.",
    ),
    SanitizerKind.OTHER: Words(
        "Другая ошибка",
        "Санитайзер нашёл ошибку другого рода — подробности в его отчёте.",
    ),
}


def sanitizer_place(file: str | None, line: int | None, function: str | None) -> str:
    parts: list[str] = []
    if line is not None:
        parts.append(f"строка {line}")
    if function:
        parts.append(f"функция {function}")
    if file and file != "solution.c":
        parts.append(f"файл {file}")
    return ", ".join(parts) if parts else "место не определено"


# --------------------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------------------

CONSTRUCTS: Final = {
    "if": "if",
    "switch": "switch",
    "ternary": "тернарный оператор ?:",
    "for": "цикл for",
    "while": "цикл while",
    "do_while": "цикл do-while",
    "goto": "goto",
    "label": "метки (для goto)",
    "break": "break",
    "continue": "continue",
    "subscript": "обращение по индексу [ ]",
    "deref": "разыменование указателя *",
    "address_of": "взятие адреса &",
    "member": "доступ к полю через точку",
    "arrow": "доступ к полю через ->",
    "cast": "приведение типа",
    "sizeof": "sizeof",
    "indirect_call": "вызов через указатель на функцию",
    "compound_literal": "составные литералы",
    "string_literal": "строковые литералы",
    "char_literal": "символьные литералы",
    "float_literal": "дробные константы",
    "function_def": "определения функций",
    "global_var": "глобальные переменные",
    "static_var": "статические переменные",
    "array_decl": "объявления массивов",
    "pointer_decl": "объявления указателей",
    "function_pointer_decl": "указатели на функции",
    "vla": "массивы переменной длины",
    "struct_decl": "struct",
    "union_decl": "union",
    "enum_decl": "enum",
    "typedef": "typedef",
    "macro_def": "#define",
    "computed_include": "#include с макросом",
}

RULE_GROUPS: Final = {
    "loop": "циклы (for, while, do-while)",
    "branch": "ветвления (if, switch, ?:)",
    "array": "массивы",
    "pointer": "указатели",
    "bitwise": "побитовые операции",
    "logical": "логические операторы (&&, ||, !)",
    "comparison": "сравнения (<, >, ==, …)",
    "inc_dec": "++ и --",
    "compound_assign": "составное присваивание (+=, -= и т. п.)",
}
assert set(RULE_GROUPS) == set(GROUPS)

OPERATORS: Final = {"neg": "унарный минус", "pos": "унарный плюс"}

TYPES: Final = {
    "long_long": "long long",
    "long_double": "long double",
    "bool": "bool (_Bool)",
    "complex": "_Complex",
}
"""Built-in types whose rule name is not their C spelling."""


def rule_item(item: str) -> str:
    """A rule item (`loop`, `call:strlen`, `op:%`, ...) in words."""
    try:
        parsed = _parse_rule_item(item)
    except UnknownRuleItemError:
        return item
    match parsed.kind:
        case ItemKind.CONSTRUCT:
            if item.startswith("op:"):
                op = item[3:]
                return OPERATORS.get(op, f"оператор {op}")
            return CONSTRUCTS.get(item, item)
        case ItemKind.GROUP:
            return RULE_GROUPS.get(item, item)
        case ItemKind.DERIVED:
            return "рекурсия" if item == "recursion" else "собственные функции (кроме main)"
        case ItemKind.CALL:
            return f"вызов {parsed.name}()"
        case ItemKind.INCLUDE:
            return f"#include <{parsed.name}>"
        case ItemKind.FUNCTION:
            return f"функция {parsed.name}()"
        case ItemKind.TYPE:
            return f"тип {TYPES.get(parsed.name, parsed.name)}"


def rule(kind: RuleKind, item: str, bound: int | None = None) -> str:
    """A restriction of the task, as shown before solving."""
    name = rule_item(item)
    match kind:
        case RuleKind.FORBID:
            return f"Нельзя: {name}."
        case RuleKind.REQUIRE:
            return f"Обязательно: {name}."
        case RuleKind.MAX_COUNT:
            return f"Не больше {bound}: {name}."


def rules(restrictions: Rules) -> list[str]:
    """Every restriction of a task, one sentence each."""
    shown = [rule(RuleKind.FORBID, item) for item in restrictions.forbid]
    shown += [rule(RuleKind.REQUIRE, item) for item in restrictions.require]
    shown += [
        rule(RuleKind.MAX_COUNT, item, bound) for item, bound in restrictions.max_count.items()
    ]
    return shown


def _found(count_: int, lines: Sequence[int]) -> str:
    where = f" — {lines_text(lines)}" if lines else ""
    return f"в вашем коде найдено {count_}{where}"


def violation(found: Violation) -> str:
    """A broken rule, in one sentence."""
    name = rule_item(found.item)
    match found.kind:
        case RuleKind.FORBID:
            return f"Задача запрещает: {name}; {_found(found.count, found.lines)}."
        case RuleKind.REQUIRE:
            return f"Задача требует: {name}; в вашем коде этого нет."
        case RuleKind.MAX_COUNT:
            return (
                f"Задача разрешает не больше {found.bound}: {name};"
                f" {_found(found.count, found.lines)}."
            )


# --------------------------------------------------------------------------------------
# Output comparison
# --------------------------------------------------------------------------------------


def mismatch_place(unit: MismatchUnit, index: int) -> str:
    match unit:
        case MismatchUnit.LINE:
            return f"в строке {index}"
        case MismatchUnit.TOKEN:
            return f"в слове (числе) № {index}"
        case MismatchUnit.BYTE:
            return f"в символе № {index}"


# --------------------------------------------------------------------------------------
# Refusals
# --------------------------------------------------------------------------------------

FIELDS: Final = {
    "source": "Код",
    "stdin": "Ввод",
    "text": "Ответ",
    "output": "Ответ",
    "comment": "Комментарий",
}

INVALID_INPUT: Final = {
    "wrong_input_shape": "Форма отправлена не полностью. Обновите страницу и попробуйте снова.",
    "nul_character": "В тексте есть нулевой символ (\\0) — уберите его.",
    "invalid_unicode": "В тексте есть недопустимые символы.",
    "empty_order": "Сначала соберите программу: перенесите строки в список «Ваша программа».",
    "repeated_block": "Одна и та же строка добавлена дважды.",
    "unknown_block": "Набор строк устарел. Обновите страницу.",
    "not_a_code_task": "Эта задача решается ответом, а не кодом.",
    "not_a_question": "Эта задача решается кодом, а не ответом.",
    "malformed_answer": "Ответ не подходит к этому вопросу. Обновите страницу и ответьте снова.",
    "no_solution": "У этого задания нет эталонного решения.",
    "empty_rating": "Выберите сложность или пользу — или напишите комментарий.",
}

CONFLICTS: Final = {
    "task_archived": "Задача в архиве: её можно смотреть, но не решать.",
    "no_current_version": "У задачи нет действующей версии — её нужно импортировать заново.",
    "not_attempted": "Оценить задачу можно после первой попытки или после просмотра решения.",
}

NOT_FOUND: Final = {
    "course": "Такого курса нет.",
    "task": "Такой задачи нет.",
    "submission": "Такой попытки нет.",
}


def refusal(error: ServiceError) -> str:
    """Why a service refused, for the user."""
    params = error.params
    if isinstance(error, NotFound):
        return NOT_FOUND.get(str(params.get("what")), "Ничего не найдено.")
    if isinstance(error, QueueFull):
        limit = int(params.get("limit", 0))
        return (
            f"Очередь проверки заполнена: уже ждут {count(limit, 'посылка', 'посылки', 'посылок')}."
            " Дождитесь результатов и отправьте снова."
        )
    if isinstance(error, InputTooLarge):
        what = FIELDS.get(str(params.get("what")), "Текст")
        if params.get("what") == "comment":
            # Counted in characters, not bytes.
            return (
                f"{what} слишком длинный:"
                f" {count(int(params.get('size', 0)), 'символ', 'символа', 'символов')}"
                f" при пределе {integer(int(params.get('limit', 0)))}."
            )
        return (
            f"{what} слишком большой: {size(int(params.get('size', 0)))}"
            f" при пределе {size(int(params.get('limit', 0)))}."
        )
    if isinstance(error, InvalidInput):
        return INVALID_INPUT.get(error.code, "Сервер не принял эти данные.")
    if isinstance(error, Conflict):
        return CONFLICTS.get(error.code, "Сейчас это действие недоступно.")
    return "Сервер отказался выполнить действие."


# Refusals of the pages themselves, before any service is called.
FORM_ERRORS: Final = {
    "too_large": "Запрос слишком большой: не больше {limit}.",
    "unsupported_media_type": "Форма отправлена в неожиданном формате.",
    "malformed": "Форма повреждена. Обновите страницу и попробуйте снова.",
    "choose_option": "Выберите вариант ответа.",
    "choose_some": "Отметьте хотя бы один вариант.",
    "match_all": "Подберите пару к каждому элементу.",
    "empty_answer": "Введите ответ.",
    "answer_too_long": "Ответ слишком длинный.",
}

# Why a photo behind the pages could not be added, chosen, blurred or deleted
# (`clern.web.ui.backdrops.Refusal`, and the upload's form errors).
BACKDROP_ERRORS: Final = {
    "empty": "Выберите файл с фото.",
    "too_large": "Фото больше {limit}: выберите файл поменьше.",
    "not_image": "Это не картинка. Подойдут фото в формате PNG, JPEG или WebP.",
    "damaged": "Не получилось прочитать картинку: похоже, файл повреждён.",
    "too_many_pixels": "В картинке слишком много точек: подойдёт фото до 60 мегапикселей.",
    "missing": "Этого фото уже нет в папке. Страница обновлена.",
    "no_photo": "Размытие бывает только у фото, а за страницами сейчас долина.",
    "bad_level": "Размытие — число от 0 до {max_level}.",
    "no_name": "Не нашлось свободного имени для файла: в папке слишком много похожих.",
    "malformed": "Не получилось принять файл. Попробуйте ещё раз.",
}

HTTP_ERRORS: Final = {
    404: Words("Страница не найдена", "По этому адресу ничего нет."),
    405: Words("Так нельзя", "Этот адрес не принимает такой запрос."),
}
