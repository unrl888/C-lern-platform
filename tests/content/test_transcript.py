"""`clern.content.transcript` and `python -m clern.content transcript`, on small samples."""

import io
import textwrap
from pathlib import Path

import pytest

from clern.content.__main__ import run
from clern.content.transcript import (
    TranscriptError,
    clock,
    parse_cues,
    render,
    transcript,
)


def write(directory: Path, name: str, text: str | bytes) -> Path:
    path = directory / name
    if isinstance(text, str):
        text = textwrap.dedent(text).lstrip("\n").encode()
    path.write_bytes(text)
    return path


async def run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = await run(argv, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


SRT = """
    1
    00:00:01,000 --> 00:00:03,500
    <i>Сегодня</i> мы начинаем
    новую тему.

    2
    00:00:03,500 --> 00:00:06,000 X1:100 X2:500 Y1:10 Y2:50
    {\\an8}Это <font color="#ffff00">массивы</font>: если a < b, то

    3
    00:01:02,000 --> 00:01:04,000
    [музыка]

    4
    00:01:04,000 --> 00:01:07,250
    первый элемент &mdash; a[0].
    """

AUTO_VTT = """
    WEBVTT
    Kind: captions
    Language: ru

    00:00:00.000 --> 00:00:02.310 align:start position:0%

    сегодня<00:00:00.320><c> мы</c><00:00:00.560><c> поговорим</c>

    00:00:02.310 --> 00:00:02.320 align:start position:0%
    сегодня мы поговорим


    00:00:02.320 --> 00:00:05.150 align:start position:0%
    сегодня мы поговорим
    о<00:00:02.800><c> массивах</c><00:00:03.200><c> в</c><00:00:03.700><c> си</c>

    00:00:05.150 --> 00:00:05.160 align:start position:0%
    о массивах в си


    00:00:05.160 --> 00:00:08.000 align:start position:0%
    о массивах в си
    массив<00:00:05.500><c> это</c><00:00:05.900><c> набор</c><00:00:06.200><c> элементов</c>
    """


class TestFormats:
    def test_srt(self, tmp_path: Path) -> None:
        path = write(tmp_path, "04.srt", SRT)
        assert transcript([path]) == (
            "[00:01] Сегодня мы начинаем новую тему. Это массивы: если a < b, то\n"
            "\n"
            "[01:04] первый элемент — a[0].\n"
        )

    def test_vtt_header_notes_styles_identifiers_and_tags(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "04.vtt",
            """
            WEBVTT - лекция 4
            Kind: captions

            STYLE
            ::cue { color: yellow }

            NOTE это комментарий,
            а не текст лекции

            intro
            00:05.000 --> 00:07.000 line:0 position:20%
            <v Лектор>Индексы начинаются</v> с <b>нуля</b>.

            00:00:07.000 --> 00:00:09.000
            <c.yellow>Запомните это</c> &amp; не путайте &lt;=.
            """,
        )
        assert transcript([path]) == (
            "[00:05] Индексы начинаются с нуля. Запомните это & не путайте <=.\n"
        )

    def test_rolling_auto_captions_keep_each_word_once(self, tmp_path: Path) -> None:
        path = write(tmp_path, "04.vtt", AUTO_VTT)
        assert transcript([path]) == (
            "[00:00] сегодня мы поговорим о массивах в си массив это набор элементов\n"
        )

    def test_growing_cues_keep_each_word_once(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "04.srt",
            """
            1
            00:00:00,000 --> 00:00:01,000
            массив

            2
            00:00:01,000 --> 00:00:02,000
            массив хранит

            3
            00:00:02,000 --> 00:00:03,000
            массив хранит несколько значений

            4
            00:00:03,000 --> 00:00:04,000
            хранит несколько значений одного типа
            """,
        )
        assert transcript([path]) == "[00:00] массив хранит несколько значений одного типа\n"

    def test_a_short_overlap_is_not_a_repetition(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "04.srt",
            """
            1
            00:00:00,000 --> 00:00:01,000
            мы объявили массив из пяти

            2
            00:00:01,000 --> 00:00:02,000
            из пяти элементов
            """,
        )
        assert transcript([path]) == "[00:00] мы объявили массив из пяти из пяти элементов\n"

    def test_byte_order_mark_and_crlf(self, tmp_path: Path) -> None:
        srt = (
            "1\r\n00:00:01,000 --> 00:00:02,000\r\nПривет\r\n\r\n"
            "2\r\n00:00:02,000 --> 00:00:03,000\r\nмир\r\n"
        )
        path = write(tmp_path, "04.SRT", b"\xef\xbb\xbf" + srt.encode())
        assert transcript([path]) == "[00:01] Привет мир\n"

    def test_utf16_with_byte_order_mark(self, tmp_path: Path) -> None:
        path = write(
            tmp_path, "04.srt", "1\n00:00:01,000 --> 00:00:02,000\nПривет\n".encode("utf-16")
        )
        assert transcript([path]) == "[00:01] Привет\n"

    def test_plain_text_keeps_its_paragraphs(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "04.txt",
            """
            Первый абзац,
            в две строки.

            Второй абзац: a < b <i>не тег</i>.
            """,
        )
        assert transcript([path]) == (
            "Первый абзац, в две строки.\n\nВторой абзац: a < b <i>не тег</i>.\n"
        )

    def test_plain_text_with_time_lines(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "04.txt",
            """
            0:00
            сегодня массивы
            0:30
            индексы с нуля
            1:15
            выход за границу
            1:02:03 через час
            """,
        )
        assert transcript([path]) == (
            "[00:00] сегодня массивы индексы с нуля\n"
            "\n"
            "[01:15] выход за границу\n"
            "\n"
            "[1:02:03] через час\n"
        )

    def test_output_reads_back_to_itself(self, tmp_path: Path) -> None:
        words = " ".join(f"слово{index}" for index in range(40))
        source = write(tmp_path, "04.vtt", AUTO_VTT + f"\n00:01:30.000 --> 00:01:31.000\n{words}\n")
        first = transcript([source])
        again = write(tmp_path, "again.txt", first.encode())
        assert transcript([again]) == first


class TestParagraphs:
    def test_a_mark_at_the_first_cue_of_every_minute(self) -> None:
        text = "".join(
            f"{index}\n00:{minute:02}:{second:02},000 --> 00:{minute:02}:{second:02},900\n"
            f"слово{index}\n\n"
            for index, (minute, second) in enumerate([(0, 5), (0, 50), (1, 0), (1, 59), (3, 7)])
        )
        assert render(parse_cues(text, "srt"), "srt") == (
            "[00:05] слово0 слово1\n\n[01:00] слово2 слово3\n\n[03:07] слово4\n\n"
        )

    def test_long_paragraphs_are_wrapped(self) -> None:
        text = "1\n00:00:00,000 --> 00:00:59,000\n" + "длинное " * 40 + "\n"
        lines = render(parse_cues(text, "srt"), "srt").splitlines()
        assert len(lines) > 1
        assert all(len(line) <= 100 for line in lines)

    def test_clock(self) -> None:
        assert [clock(s) for s in (0, 59.9, 61, 3599, 3600, 3725)] == [
            "[00:00]",
            "[00:59]",
            "[01:01]",
            "[59:59]",
            "[1:00:00]",
            "[1:02:05]",
        ]


class TestFiles:
    def test_several_files_are_joined_in_order_with_headers(self, tmp_path: Path) -> None:
        first = write(tmp_path, "04-1.srt", "1\n00:00:01,000 --> 00:00:02,000\nчасть один\n")
        second = write(tmp_path, "04-2.txt", "часть два\n")
        assert transcript([first, second]) == (
            "=== 04-1.srt ===\n\n[00:01] часть один\n\n=== 04-2.txt ===\n\nчасть два\n"
        )

    @pytest.mark.parametrize(
        ("name", "content", "message"),
        [
            ("04.ass", b"Dialogue: x", "unsupported file type '.ass'; expected .srt, .vtt, .txt"),
            ("04", b"text", "unsupported file type '(none)'"),
            ("04.srt", b"\xff\xfe\xfa", "not valid UTF-8"),
            ("04.srt", b"1\n00:00:01,000 --> 00:00:02,000\n[music]\n", "no text found"),
        ],
    )
    def test_problems(self, tmp_path: Path, name: str, content: bytes, message: str) -> None:
        path = write(tmp_path, name, content)
        if content.startswith(b"\xff\xfe"):
            path.write_bytes(b"1\n" + content)  # not a UTF-16 byte order mark at the start
        with pytest.raises(TranscriptError, match=f"^{path}: .*") as caught:
            transcript([path])
        assert message in str(caught.value)

    def test_a_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(TranscriptError, match="cannot read"):
            transcript([tmp_path / "missing.srt"])


@pytest.mark.asyncio(loop_scope="session")
class TestCommand:
    async def test_to_stdout(self, tmp_path: Path) -> None:
        path = write(tmp_path, "04.vtt", AUTO_VTT)
        code, out, err = await run_cli(["transcript", str(path)])
        assert (code, err) == (0, "")
        assert out == transcript([path])

    async def test_to_a_file(self, tmp_path: Path) -> None:
        path = write(tmp_path, "04.vtt", AUTO_VTT)
        output = tmp_path / "transcripts" / "04.txt"
        code, out, err = await run_cli(["transcript", str(path), "-o", str(output)])
        assert (code, err) == (0, "")
        assert output.read_text(encoding="utf-8") == transcript([path])
        assert out == f"{output}: 11 words, 1 time marks, 1 file(s)\n"

    async def test_the_count_leaves_out_the_file_headers(self, tmp_path: Path) -> None:
        first = write(tmp_path, "04-1.srt", "1\n00:00:01,000 --> 00:00:02,000\nчасть один\n")
        second = write(tmp_path, "04-2.txt", "часть два\n")
        output = tmp_path / "04.txt"
        code, out, _ = await run_cli(["transcript", str(first), str(second), "-o", str(output)])
        assert code == 0
        assert out == f"{output}: 4 words, 1 time marks, 2 file(s)\n"

    async def test_an_unknown_extension(self, tmp_path: Path) -> None:
        path = write(tmp_path, "04.sub", b"{0}{25}text")
        output = tmp_path / "04.txt"
        code, out, err = await run_cli(["transcript", str(path), "-o", str(output)])
        assert (code, out) == (2, "")
        assert err == f"error: {path}: unsupported file type '.sub'; expected .srt, .vtt, .txt\n"
        assert not output.exists()

    async def test_the_output_cannot_be_an_input(self, tmp_path: Path) -> None:
        path = write(tmp_path, "04.txt", "текст\n")
        code, _, err = await run_cli(["transcript", str(path), "-o", str(path)])
        assert code == 2
        assert "is one of the input files" in err
        assert path.read_text(encoding="utf-8") == "текст\n"
