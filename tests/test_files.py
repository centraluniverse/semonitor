import contextlib
import io
import logging
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import serial

from se import files

if TYPE_CHECKING:
    from collections.abc import Callable


LOGGER = "se.files"


@pytest.fixture
def messages(caplog: pytest.LogCaptureFixture) -> Callable[..., Any]:
    caplog.set_level(logging.INFO, logger=LOGGER)

    def logged() -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.name == LOGGER
        ]

    return logged


# --- open_in_file -------------------------------------------------------------


def test_open_in_file_stdin_gives_the_binary_stdin_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin = io.TextIOWrapper(io.BytesIO(b"\x12\x34\x56\x79"))
    monkeypatch.setattr(sys, "stdin", stdin)

    with files.open_in_file("stdin") as in_file:
        assert in_file is stdin.buffer
        assert in_file.read() == b"\x12\x34\x56\x79"


def test_open_in_file_opens_a_path_for_binary_reading(workdir: Path) -> None:
    path = workdir / "in.rec"
    path.write_bytes(b"\x00\xff\x7f")

    with files.open_in_file(str(path)) as in_file:
        assert in_file.mode == "rb"
        assert in_file.name == str(path)
        assert in_file.read() == b"\x00\xff\x7f"


def test_open_in_file_only_treats_the_exact_word_stdin_specially(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"other")))
    (workdir / "stdin.rec").write_bytes(b"data")

    with files.open_in_file("stdin.rec") as in_file:
        assert in_file.read() == b"data"


def test_open_in_file_missing_file_raises() -> None:
    missing = "does-not-exist.rec"

    with pytest.raises(FileNotFoundError), files.open_in_file(missing):
        pass


# --- open_serial --------------------------------------------------------------


def test_open_serial_passes_device_and_baud_rate_to_pyserial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    port = object()

    def fake_serial(*args: str, **kwargs: Any) -> object:
        calls.append((args, kwargs))
        return port

    monkeypatch.setattr(serial, "Serial", fake_serial)

    assert files.open_serial("/dev/ttyUSB0", 115200) is port
    assert calls == [(("/dev/ttyUSB0",), {"baudrate": 115200})]


# --- close_data ---------------------------------------------------------------


def test_close_data_closes_the_file_and_logs_its_name(
    workdir: Path, messages: Callable[..., Any]
) -> None:
    path = workdir / "in.rec"
    path.write_bytes(b"")

    with path.open("rb") as data_file:
        files.close_data(data_file)

        assert data_file.closed
    assert messages() == [f"closing {path}"]


def test_close_data_flushes_a_written_file(workdir: Path) -> None:
    path = workdir / "data.bin"

    with path.open("wb") as data_file:
        data_file.write(b"buffered")
        files.close_data(data_file)

    assert path.read_bytes() == b"buffered"


# --- open_out_file ------------------------------------------------------------


@pytest.mark.parametrize("name", [None, ""])
def test_open_out_file_without_a_name_opens_nothing(
    name: str | None, workdir: Path
) -> None:
    out_file = files.open_out_file(name)
    try:
        assert out_file is None
    finally:
        if out_file is not None:
            out_file.close()
    assert list(workdir.iterdir()) == []


@pytest.mark.parametrize("mode", ["wb", "ab"])
def test_open_out_file_creates_the_file_in_the_given_mode(
    mode: str, workdir: Path
) -> None:
    with files.open_out_file("out.json", mode) as out_file:
        assert out_file.mode == ("xb" if mode == "wb" else mode)
        assert out_file.name == "out.json"
        out_file.write(b"{}")

    assert (workdir / "out.json").read_bytes() == b"{}"


def test_open_out_file_defaults_to_write_mode() -> None:
    with files.open_out_file("out.json") as out_file:
        assert out_file.mode == "xb"


def test_open_out_file_write_mode_never_overwrites_an_existing_file(
    workdir: Path,
) -> None:
    (workdir / "out.json").write_bytes(b"old content")

    with files.open_out_file("out.json", "wb") as out_file:
        assert out_file.name == "out.1.json"
        out_file.write(b"new")

    assert (workdir / "out.json").read_bytes() == b"old content"
    assert (workdir / "out.1.json").read_bytes() == b"new"
    assert sorted(path.name for path in workdir.iterdir()) == [
        "out.1.json",
        "out.json",
    ]


def test_open_out_file_write_mode_skips_taken_numbered_names(
    workdir: Path,
) -> None:
    for name in ("out.json", "out.1.json", "out.2.json"):
        (workdir / name).write_bytes(b"old")

    with files.open_out_file("out.json", "wb") as out_file:
        assert out_file.name == "out.3.json"
        out_file.write(b"new")

    assert (workdir / "out.3.json").read_bytes() == b"new"
    for name in ("out.json", "out.1.json", "out.2.json"):
        assert (workdir / name).read_bytes() == b"old"


def test_open_out_file_write_mode_keeps_the_directory_when_renaming(
    workdir: Path,
) -> None:
    (workdir / "sub").mkdir()
    (workdir / "sub" / "out.rec").write_bytes(b"old")

    with files.open_out_file("sub/out.rec", "wb") as out_file:
        assert out_file.name == "sub/out.1.rec"

    assert (workdir / "sub" / "out.rec").read_bytes() == b"old"
    assert (workdir / "sub" / "out.1.rec").exists()


def test_open_out_file_write_mode_creates_missing_directories(
    workdir: Path,
) -> None:
    with files.open_out_file("a/b/out.json", "wb") as out_file:
        assert out_file.name == "a/b/out.json"

    assert (workdir / "a" / "b" / "out.json").exists()


def test_open_out_file_append_mode_extends_the_same_file(workdir: Path) -> None:
    (workdir / "out.json").write_bytes(b"old")

    with files.open_out_file("out.json", "ab") as out_file:
        out_file.write(b"+new")

    assert (workdir / "out.json").read_bytes() == b"old+new"
    assert [path.name for path in workdir.iterdir()] == ["out.json"]


def test_open_out_file_append_mode_creates_a_missing_file(
    workdir: Path,
) -> None:
    files.open_out_file("out.json", "ab").close()

    assert (workdir / "out.json").read_bytes() == b""


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    # Pin the clock used for __date__, but still run the real strftime on it so
    # the format string itself is exercised.
    real_strftime = time.strftime
    current = {"now": (2026, 1, 2, 12, 34, 56)}

    def strftime(fmt: str, *_: Any) -> str:
        return real_strftime(fmt, (*current["now"], 0, 1, -1))

    monkeypatch.setattr(time, "strftime", strftime)

    def set_now(
        year: int,
        month: int,
        day: int,
        hour: int = 12,
        minute: int = 34,
        second: int = 56,
    ) -> None:
        current["now"] = (year, month, day, hour, minute, second)

    return set_now


@pytest.mark.usefixtures("today")
def test_open_out_file_date_token_is_replaced_by_the_date(
    workdir: Path,
) -> None:
    with files.open_out_file("out.__date__.json") as out_file:
        assert out_file.name == "out.20260102.json"
        out_file.write(b"{}")

    assert [path.name for path in workdir.iterdir()] == ["out.20260102.json"]
    assert (workdir / "out.20260102.json").read_bytes() == b"{}"


def test_open_out_file_date_is_zero_padded(today: Callable[..., Any]) -> None:
    today(2026, 3, 4)

    with files.open_out_file("out.__date__.json") as out_file:
        assert out_file.name == "out.20260304.json"


@pytest.mark.usefixtures("today")
def test_open_out_file_without_date_token_keeps_the_name() -> None:
    with files.open_out_file("out.json") as out_file:
        assert out_file.name == "out.json"


@pytest.mark.usefixtures("today")
def test_open_out_file_every_date_token_is_replaced(workdir: Path) -> None:
    with files.open_out_file("__date__/out.__date__.json") as out_file:
        assert out_file.name == "20260102/out.20260102.json"

    assert (workdir / "20260102" / "out.20260102.json").exists()


@pytest.mark.usefixtures("today")
def test_open_out_file_date_token_works_in_the_directory_name(
    workdir: Path,
) -> None:
    with files.open_out_file("data/__date__/out.rec") as out_file:
        assert out_file.name == "data/20260102/out.rec"

    assert (workdir / "data" / "20260102" / "out.rec").exists()


@pytest.mark.usefixtures("today")
def test_open_out_file_existing_dated_file_gets_a_counter(
    workdir: Path,
) -> None:
    (workdir / "out.20260102.json").write_bytes(b"old")

    with files.open_out_file("out.__date__.json") as out_file:
        assert out_file.name == "out.20260102.1.json"
        out_file.write(b"new")

    assert (workdir / "out.20260102.json").read_bytes() == b"old"
    assert (workdir / "out.20260102.1.json").read_bytes() == b"new"


@pytest.mark.usefixtures("today")
def test_open_out_file_dated_file_counts_up_on_every_run() -> None:
    names = []
    for _ in range(4):
        with files.open_out_file("out.__date__.json") as out_file:
            names.append(out_file.name)

    assert names == [
        "out.20260102.json",
        "out.20260102.1.json",
        "out.20260102.2.json",
        "out.20260102.3.json",
    ]


def test_open_out_file_a_new_day_starts_again_without_a_counter(
    today: Callable[..., Any], workdir: Path
) -> None:
    files.open_out_file("out.__date__.json").close()
    files.open_out_file("out.__date__.json").close()
    today(2026, 1, 3)

    with files.open_out_file("out.__date__.json") as out_file:
        assert out_file.name == "out.20260103.json"

    assert sorted(path.name for path in workdir.iterdir()) == [
        "out.20260102.1.json",
        "out.20260102.json",
        "out.20260103.json",
    ]


@pytest.mark.usefixtures("today")
def test_open_out_file_dated_append_mode_extends_the_dated_file(
    workdir: Path,
) -> None:
    (workdir / "out.20260102.json").write_bytes(b"old")

    with files.open_out_file("out.__date__.json", "ab") as out_file:
        assert out_file.name == "out.20260102.json"
        out_file.write(b"+new")

    assert (workdir / "out.20260102.json").read_bytes() == b"old+new"
    assert [path.name for path in workdir.iterdir()] == ["out.20260102.json"]


@pytest.mark.usefixtures("today")
def test_open_out_file_dated_append_mode_creates_a_missing_file(
    workdir: Path,
) -> None:
    files.open_out_file("out.__date__.json", "ab").close()

    assert (workdir / "out.20260102.json").read_bytes() == b""


@pytest.mark.usefixtures("today")
def test_open_out_file_date_and_time_tokens_together_give_both(
    workdir: Path,
) -> None:
    with files.open_out_file("out.__date____time__.json") as out_file:
        assert out_file.name == "out.20260102123456.json"
        out_file.write(b"{}")

    assert [path.name for path in workdir.iterdir()] == [
        "out.20260102123456.json"
    ]


def test_open_out_file_time_is_zero_padded_and_24_hour(
    today: Callable[..., Any],
) -> None:
    today(2026, 3, 4, 5, 6, 7)

    with files.open_out_file("out.__time__.json") as out_file:
        assert out_file.name == "out.050607.json"

    today(2026, 3, 4, 17, 6, 7)

    with files.open_out_file("out.__time__.json") as out_file:
        assert out_file.name == "out.170607.json"


@pytest.mark.usefixtures("today")
def test_open_out_file_time_token_is_replaced_by_the_time_only(
    workdir: Path,
) -> None:
    with files.open_out_file("out.__time__.json") as out_file:
        assert out_file.name == "out.123456.json"

    assert (workdir / "out.123456.json").exists()


def test_open_out_file_date_and_time_are_made_of_digits_only() -> None:
    with files.open_out_file("out.__date____time__.json") as out_file:
        name = out_file.name

    assert re.fullmatch(r"out\.\d{14}\.json", name)


@pytest.mark.usefixtures("today")
def test_open_out_file_date_and_time_tokens_do_not_clash() -> None:
    with files.open_out_file("__date__/out.__time__.json") as out_file:
        assert out_file.name == "20260102/out.123456.json"


@pytest.mark.usefixtures("today")
def test_open_out_file_existing_date_and_time_file_gets_a_counter(
    workdir: Path,
) -> None:
    (workdir / "out.20260102123456.json").write_bytes(b"old")

    with files.open_out_file("out.__date____time__.json") as out_file:
        assert out_file.name == "out.20260102123456.1.json"
        out_file.write(b"new")

    assert (workdir / "out.20260102123456.json").read_bytes() == b"old"
    assert (workdir / "out.20260102123456.1.json").read_bytes() == b"new"


def test_open_out_file_another_second_is_another_file_without_counter(
    today: Callable[..., Any],
) -> None:
    files.open_out_file("out.__date____time__.json").close()
    today(2026, 1, 2, 12, 34, 57)

    with files.open_out_file("out.__date____time__.json") as out_file:
        assert out_file.name == "out.20260102123457.json"


@pytest.mark.usefixtures("today")
def test_open_out_file_date_and_time_append_mode_extends_the_same_file(
    workdir: Path,
) -> None:
    (workdir / "out.20260102123456.json").write_bytes(b"old")

    with files.open_out_file("out.__date____time__.json", "ab") as out_file:
        assert out_file.name == "out.20260102123456.json"
        out_file.write(b"+new")

    assert (workdir / "out.20260102123456.json").read_bytes() == b"old+new"


def test_open_out_file_the_date_comes_from_the_current_time() -> None:
    before = time.strftime("%Y%m%d")
    with files.open_out_file("out.__date__.json") as out_file:
        name = out_file.name
    after = time.strftime("%Y%m%d")

    # tolerate the clock ticking over midnight during the test
    assert name in (f"out.{before}.json", f"out.{after}.json")


@pytest.mark.parametrize("mode", ["wb", "ab"])
def test_open_out_file_creates_missing_parent_directories(
    mode: str, workdir: Path
) -> None:
    with files.open_out_file("a/b/out.json", mode) as out_file:
        assert out_file.name == "a/b/out.json"
        out_file.write(b"{}")

    assert (workdir / "a" / "b" / "out.json").read_bytes() == b"{}"


def test_open_out_file_existing_parent_directories_are_reused(
    workdir: Path,
) -> None:
    (workdir / "a").mkdir()
    (workdir / "a" / "keep.txt").write_bytes(b"keep")

    files.open_out_file("a/out.json").close()

    assert (workdir / "a" / "keep.txt").read_bytes() == b"keep"
    assert (workdir / "a" / "out.json").exists()


def test_open_out_file_parent_that_is_a_file_raises(workdir: Path) -> None:
    (workdir / "a").write_bytes(b"not a directory")

    with pytest.raises(FileExistsError), files.open_out_file("a/out.json"):
        pytest.fail("open_out_file should not return a file")

    assert [path.name for path in workdir.iterdir()] == ["a"]


def test_open_out_file_write_mode_fills_no_gaps(workdir: Path) -> None:
    for name in ("out.json", "out.2.json"):
        (workdir / name).write_bytes(b"")

    with files.open_out_file("out.json", "wb") as out_file:
        assert out_file.name == "out.1.json"


def test_open_out_file_write_mode_handles_names_without_an_extension(
    workdir: Path,
) -> None:
    (workdir / "out").write_bytes(b"")

    with files.open_out_file("out", "wb") as out_file:
        assert out_file.name == "out.1"


def test_open_out_file_write_mode_only_splits_the_last_extension(
    workdir: Path,
) -> None:
    (workdir / "out.tar.gz").write_bytes(b"")

    with files.open_out_file("out.tar.gz", "wb") as out_file:
        assert out_file.name == "out.tar.1.gz"


def test_open_out_file_write_mode_treats_a_directory_as_taken(
    workdir: Path,
) -> None:
    (workdir / "out.json").mkdir()

    with files.open_out_file("out.json", "wb") as out_file:
        assert out_file.name == "out.1.json"
    assert (workdir / "out.json").is_dir()


def test_open_out_file_write_mode_skips_a_directory_at_a_numbered_name(
    workdir: Path,
) -> None:
    (workdir / "out.json").write_bytes(b"")
    (workdir / "out.1.json").mkdir()

    with files.open_out_file("out.json", "wb") as out_file:
        assert out_file.name == "out.2.json"


def test_open_out_file_write_mode_retries_after_a_race(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # another start creates out.json between the check and the exclusive create
    real_open = Path.open
    raced: list[Any] = []

    def racing_open(
        self: Path, mode: str = "r", *args: Any, **kwargs: Any
    ) -> Any:
        if mode == "xb" and not raced:
            raced.append(self)
            self.write_bytes(b"other start")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", racing_open)

    with files.open_out_file("out.json", "wb") as out_file:
        assert out_file.name == "out.1.json"
        out_file.write(b"new")

    assert (workdir / "out.json").read_bytes() == b"other start"
    assert (workdir / "out.1.json").read_bytes() == b"new"


# --- close_out_files ----------------------------------------------------------


@pytest.mark.parametrize("with_rec", [False, True], ids=["no-rec", "rec"])
@pytest.mark.parametrize("with_out", [False, True], ids=["no-out", "out"])
def test_close_out_files_closes_and_logs_only_the_given_files(
    *,
    with_rec: bool,
    with_out: bool,
    workdir: Path,
    messages: Callable[..., Any],
) -> None:
    expected = []
    if with_rec:
        expected.append(f"closing {workdir / 'rec.bin'}")
    if with_out:
        expected.append(f"closing {workdir / 'out.json'}")

    with contextlib.ExitStack() as stack:
        rec_file = (
            stack.enter_context((workdir / "rec.bin").open("wb"))
            if with_rec
            else None
        )
        out_file = (
            stack.enter_context((workdir / "out.json").open("wb"))
            if with_out
            else None
        )

        files.close_out_files(rec_file, out_file, None)

        assert rec_file is None or rec_file.closed
        assert out_file is None or out_file.closed
    assert messages() == expected


def test_close_out_files_flushes_buffered_data(workdir: Path) -> None:
    with (workdir / "out.json").open("wb") as out_file:
        out_file.write(b"buffered")
        files.close_out_files(None, out_file, None)

    assert (workdir / "out.json").read_bytes() == b"buffered"


def test_close_out_files_round_trips_with_open_out_file() -> None:
    with (
        files.open_out_file("rec.bin") as rec_file,
        files.open_out_file("out.json") as out_file,
    ):
        rec_file.write(b"rec")
        out_file.write(b"out")
        files.close_out_files(rec_file, out_file, None)

    assert Path("rec.bin").read_bytes() == b"rec"
    assert Path("out.json").read_bytes() == b"out"


# --- reject_name --------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "rejects"),
    [
        ("data.rec", "data.rej.rec"),
        ("out.txt", "out.rej.txt"),
        ("name", "name.rej"),
        ("dir.v1/data.rec", "dir.v1/data.rej.rec"),
        (".hidden", ".hidden.rej"),
        (None, None),
        ("/dev/null", None),  # a device, not a file: nothing is rejected to it
    ],
)
def test_reject_name_puts_rej_before_the_suffix(
    name: str | None, rejects: str | None
) -> None:
    assert files.reject_name(name) == rejects


def test_close_out_files_closes_the_reject_file(
    workdir: Path, messages: Callable[..., Any]
) -> None:
    with (workdir / "data.rej.rec").open("wb") as rej_file:
        files.close_out_files(None, None, rej_file)

        assert rej_file.closed
    assert messages() == [f"closing {workdir / 'data.rej.rec'}"]


# --- read_available and is_ready ----------------------------------------------


class ReadOnly:
    """A data source with only read, as a pipe or stdin may be."""

    name = "<read-only>"

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.asked: list[Any] = []

    def read(self, size: int) -> bytes:
        self.asked.append(size)
        (head, self.data) = (self.data[:size], self.data[size:])
        return head


class Waiting(ReadOnly):
    """A serial-like source that reports the bytes waiting, as pyserial does."""

    @property
    def in_waiting(self) -> int:
        return len(self.data)


def test_read_available_reads_up_to_size_from_a_buffered_file() -> None:
    data_file = io.BufferedReader(io.BytesIO(b"abcdef"))

    assert files.read_available(data_file, 4) == b"abcd"
    assert files.read_available(data_file, 4) == b"ef"


class Buffered(ReadOnly):
    """A buffered pipe, where read waits for all the bytes it is asked for."""

    read1 = ReadOnly.read

    def read(self, _size: Any) -> None:  # type: ignore[override]  # it only raises
        msg = "read waits for bytes that have not arrived"
        raise AssertionError(msg)


def test_read_available_does_not_wait_for_the_size_on_a_buffered_pipe() -> None:
    assert files.read_available(Buffered(b"ab"), 4) == b"ab"  # type: ignore[arg-type]  # a test double


def test_read_available_returns_bytes_from_a_buffered_file() -> None:
    data_file = io.BytesIO(b"xy")

    assert type(files.read_available(data_file, 8)) is bytes


def test_read_available_reads_only_the_bytes_waiting_when_it_reports_them() -> (
    None
):
    data_file = Waiting(b"abc")  # three bytes waiting, the rest not arrived

    assert files.read_available(data_file, 10) == b"abc"  # type: ignore[arg-type]  # a test double
    assert data_file.asked == [3]


def test_read_available_caps_the_bytes_waiting_at_size() -> None:
    data_file = Waiting(b"abcdef")

    assert files.read_available(data_file, 2) == b"ab"  # type: ignore[arg-type]  # a test double
    assert data_file.asked == [2]


def test_read_available_asks_for_one_byte_when_none_are_waiting() -> None:
    # the read must not ask for the size, which would wait for all of it
    data_file = Waiting(b"")

    assert files.read_available(data_file, 10) == b""  # type: ignore[arg-type]  # a test double
    assert data_file.asked == [1]


def test_read_available_reads_the_size_from_a_source_that_only_reads() -> None:
    data_file = ReadOnly(b"abcdef")

    assert files.read_available(data_file, 4) == b"abcd"  # type: ignore[arg-type]  # a test double
    assert data_file.asked == [4]


def test_read_available_gives_empty_bytes_at_the_end_of_the_source() -> None:
    assert files.read_available(io.BytesIO(), 4) == b""
    assert files.read_available(ReadOnly(b""), 4) == b""  # type: ignore[arg-type]  # a test double
    assert files.read_available(Waiting(b""), 4) == b""  # type: ignore[arg-type]  # a test double


def test_is_ready_is_true_for_a_buffered_file_and_a_read_only_source() -> None:
    assert files.is_ready(io.BytesIO(b""))
    assert files.is_ready(ReadOnly(b""))  # type: ignore[arg-type]  # a test double


def test_is_ready_follows_the_bytes_waiting_of_a_serial_like_source() -> None:
    data_file = Waiting(b"a")

    assert files.is_ready(data_file)  # type: ignore[arg-type]  # a test double
    data_file.data = b""
    assert not files.is_ready(data_file)  # type: ignore[arg-type]  # a test double


class Arriving(Waiting):
    """A serial port at a baud rate, where bytes arrive after some polls."""

    baudrate = 115200

    def __init__(self, data: bytes, polls: int) -> None:
        super().__init__(b"")
        self.later = data
        self.polls = polls

    @property
    def in_waiting(self) -> int:
        if self.polls == 0:
            (self.data, self.later) = (self.data + self.later, b"")
        self.polls -= 1
        return len(self.data)


def test_is_ready_waits_the_character_times_for_a_byte_to_arrive() -> None:
    data_file = Arriving(b"a", polls=2)

    assert files.is_ready(data_file, 1000)  # type: ignore[arg-type]  # a test double


def test_is_ready_is_false_when_the_line_stays_quiet() -> None:
    data_file = Arriving(b"", polls=0)
    start = time.monotonic()

    assert not files.is_ready(data_file, 3.5)  # type: ignore[arg-type]  # a test double
    assert time.monotonic() - start >= 3.5 * files.BITS_PER_CHAR / 115200


def test_is_ready_does_not_wait_without_character_times_or_a_baud_rate() -> (
    None
):
    assert not files.is_ready(Arriving(b"a", polls=1))  # type: ignore[arg-type]  # a test double
    assert not files.is_ready(Waiting(b""), 1000)  # type: ignore[arg-type]  # a test double
