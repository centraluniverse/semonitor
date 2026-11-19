import logging
import threading
import time
import types
from typing import TYPE_CHECKING, Any

import pytest

import se.logutils

if TYPE_CHECKING:
    from collections.abc import Iterator


LOGGER_NAME = "test_logutils.subject"
HEX_PREFIX = "data:       "


def hex_line(data: bytes | list[int]) -> str:
    return HEX_PREFIX + " ".join(f"{x:02x}" for x in data)


@pytest.fixture
def logger() -> se.logutils.SeLogger:
    return se.logutils.get_logger(LOGGER_NAME)


def test_the_custom_levels_are_named_and_below_debug() -> None:
    assert logging.getLevelName(se.logutils.LOG_LEVEL_DATA) == "DATA"
    assert logging.getLevelName(se.logutils.LOG_LEVEL_RAW) == "RAW"
    assert (
        se.logutils.LOG_LEVEL_RAW < se.logutils.LOG_LEVEL_DATA < logging.DEBUG
    )


# --- data and raw methods ----------------------------------------------------


@pytest.mark.parametrize(
    ("method", "level", "name"),
    [
        ("data", se.logutils.LOG_LEVEL_DATA, "DATA"),
        ("raw", se.logutils.LOG_LEVEL_RAW, "RAW"),
    ],
)
def test_custom_method_logs_when_its_level_is_enabled(
    caplog: pytest.LogCaptureFixture,
    logger: se.logutils.SeLogger,
    method: str,
    level: int,
    name: str,
) -> None:
    caplog.set_level(level, logger=LOGGER_NAME)

    getattr(logger, method)("hello %s %d", "world", 5)

    (record,) = caplog.records
    assert record.levelno == level
    assert record.levelname == name
    assert record.name == LOGGER_NAME
    assert record.getMessage() == "hello world 5"


@pytest.mark.parametrize(
    ("method", "level"),
    [
        ("data", se.logutils.LOG_LEVEL_DATA),
        ("raw", se.logutils.LOG_LEVEL_RAW),
    ],
)
def test_custom_method_is_silent_when_its_level_is_disabled(
    caplog: pytest.LogCaptureFixture,
    logger: se.logutils.SeLogger,
    method: str,
    level: int,
) -> None:
    caplog.set_level(level + 1, logger=LOGGER_NAME)

    getattr(logger, method)("hello")

    assert not caplog.records


def test_raw_is_enabled_by_data_but_not_the_other_way_around(
    caplog: pytest.LogCaptureFixture, logger: se.logutils.SeLogger
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA, logger=LOGGER_NAME)
    logger.raw("raw")
    logger.data("data")

    assert [r.getMessage() for r in caplog.records] == ["data"]

    caplog.clear()
    caplog.set_level(se.logutils.LOG_LEVEL_RAW, logger=LOGGER_NAME)
    logger.raw("raw")
    logger.data("data")

    assert [r.getMessage() for r in caplog.records] == ["raw", "data"]


def test_custom_methods_pass_keyword_arguments_to_the_logger(
    caplog: pytest.LogCaptureFixture, logger: se.logutils.SeLogger
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_RAW, logger=LOGGER_NAME)

    logger.data("with extra", extra={"sample": 42})

    (record,) = caplog.records
    assert record.sample == 42  # type: ignore[attr-defined]  # an extra of the record


# --- message method ----------------------------------------------------------


def test_message_logs_the_direction_sequence_and_length(
    caplog: pytest.LogCaptureFixture, logger: se.logutils.SeLogger
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)

    logger.message("-->", 12, b"\x01\x02\x03", "/dev/ttyUSB0")

    (record,) = caplog.records
    assert record.levelno == logging.DEBUG
    assert record.getMessage() == "/dev/ttyUSB0 --> message: 12 length: 3"


def test_message_end_point_is_optional(
    caplog: pytest.LogCaptureFixture, logger: se.logutils.SeLogger
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)

    logger.message("<--", 1, bytearray(b"ab"))

    assert [r.getMessage() for r in caplog.records] == [
        " <-- message: 1 length: 2"
    ]


@pytest.mark.parametrize("level", [logging.INFO, logging.WARNING])
def test_message_is_silent_when_debug_is_not_enabled(
    caplog: pytest.LogCaptureFixture, logger: se.logutils.SeLogger, level: int
) -> None:
    caplog.set_level(level, logger=LOGGER_NAME)

    logger.message("-->", 1, b"abc", "x")

    assert not caplog.records


def test_message_does_not_dump_the_data_below_raw_level(
    caplog: pytest.LogCaptureFixture, logger: se.logutils.SeLogger
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA, logger=LOGGER_NAME)

    logger.message("-->", 1, bytes(40), "x")

    assert [r.levelno for r in caplog.records] == [logging.DEBUG]


@pytest.mark.parametrize("size", [0, 1, 16, 17, 40])
def test_message_dumps_the_data_at_raw_level(
    caplog: pytest.LogCaptureFixture, logger: se.logutils.SeLogger, size: int
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_RAW, logger=LOGGER_NAME)
    data = bytes(range(size))

    logger.message("-->", 3, data, "x")

    header, *dump = caplog.records
    assert header.levelno == logging.DEBUG
    assert header.getMessage() == f"x --> message: 3 length: {size}"
    assert {r.levelno for r in dump} <= {se.logutils.LOG_LEVEL_RAW}
    assert [r.getMessage() for r in dump] == list(se.logutils.format_data(data))


@pytest.mark.parametrize("size", [1, 16])
def test_message_raw_lines_have_no_arguments(
    caplog: pytest.LogCaptureFixture, logger: se.logutils.SeLogger, size: int
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_RAW, logger=LOGGER_NAME)

    logger.message("-->", 3, bytes(size), "x")

    raw = [r for r in caplog.records if r.levelno == se.logutils.LOG_LEVEL_RAW]
    assert [r.args for r in raw] == [()] * len(raw)
    assert len(raw) == len(list(se.logutils.format_data(bytes(size))))


# --- hex dump ----------------------------------------------------------------


def test_format_data_of_nothing_has_no_lines() -> None:
    assert list(se.logutils.format_data(b"")) == []


@pytest.mark.parametrize(
    ("data", "lines"),
    [
        (b"\x00", ["00"]),
        (b"\x12\x34\xab\xff", ["12 34 ab ff"]),
        (bytes(range(16)), ["00 01 02 03 04 05 06 07 08 09 0a 0b 0c 0d 0e 0f"]),
        (
            bytes(range(16, 33)),
            [
                "10 11 12 13 14 15 16 17 18 19 1a 1b 1c 1d 1e 1f",
                "20",
            ],
        ),
    ],
)
def test_format_data_dumps_16_bytes_per_line(
    data: bytes, lines: list[str]
) -> None:
    assert list(se.logutils.format_data(data)) == [
        HEX_PREFIX + x for x in lines
    ]


@pytest.mark.parametrize("kind", [bytes, bytearray, list, tuple])
def test_format_data_takes_any_sequence_of_ints(kind: Any) -> None:
    assert list(se.logutils.format_data(kind([1, 171]))) == [hex_line([1, 171])]


# --- consecutive duplicates --------------------------------------------------


class Lines(logging.Handler):
    """Collect what its filters let through, as the message that is shown."""

    def __init__(self) -> None:
        super().__init__(logging.NOTSET)
        self.lines: list[Any] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def shown(logger: se.logutils.SeLogger) -> Iterator[list[Any]]:
    handler = Lines()
    handler.addFilter(se.logutils.ConsecutiveDuplicateFilter())
    logger.addHandler(handler)
    logger.setLevel(se.logutils.LOG_LEVEL_RAW)
    yield handler.lines
    logger.removeHandler(handler)
    logger.setLevel(logging.NOTSET)


def test_a_repeated_message_is_logged_once(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    for _ in range(5):
        logger.info("same")

    assert shown == ["same"]


def test_the_message_that_ends_a_run_tells_how_often_it_was_repeated(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    for _ in range(4):
        logger.info("same")
    logger.info("other")

    assert shown == [
        "same",
        "Previous message occurred 4 times in total, 3 not shown\nother",
    ]


def test_a_message_without_repeat_is_not_annotated(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    logger.info("same")
    logger.info("other")

    assert shown == ["same", "other"]


def test_the_count_starts_again_after_it_was_reported(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    for message in ("a", "a", "a", "b", "b", "c"):
        logger.info(message)

    assert shown == [
        "a",
        "Previous message occurred 3 times in total, 2 not shown\nb",
        "Previous message occurred 2 times in total, 1 not shown\nc",
    ]


def test_a_message_that_comes_back_later_is_logged_again(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    logger.info("same")
    for _ in range(100):
        logger.info("other")
    logger.info("same")

    assert shown == [
        "same",
        "other",
        "Previous message occurred 100 times in total, 99 not shown\nsame",
    ]


def test_messages_are_compared_with_their_arguments(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    for number in (1, 1, 2, 2, 1):
        logger.info("value %d", number)

    assert shown == [
        "value 1",
        "Previous message occurred 2 times in total, 1 not shown\nvalue 2",
        "Previous message occurred 2 times in total, 1 not shown\nvalue 1",
    ]


def test_the_same_message_at_another_level_is_not_a_repeat(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    logger.info("same")
    logger.warning("same")
    logger.info("same")

    assert shown == ["same", "same", "same"]


def test_the_same_message_of_another_logger_is_not_a_repeat(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    other = logging.getLogger(f"{LOGGER_NAME}.other")

    logger.info("same")
    other.info("same")

    assert shown == ["same", "same"]


@pytest.mark.parametrize("method", ["data", "raw"])
def test_the_lines_of_a_hex_dump_are_never_collapsed(
    logger: se.logutils.SeLogger, shown: list[Any], method: str
) -> None:
    for _ in range(3):
        getattr(logger, method)(hex_line(bytes(16)))

    assert shown == [hex_line(bytes(16))] * 3


def test_a_hex_dump_line_ends_a_run_of_messages(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    logger.info("same")
    logger.data(hex_line(bytes(2)))
    logger.info("same")

    assert shown == ["same", hex_line(bytes(2)), "same"]


def test_the_lowest_level_that_is_collapsed_can_be_changed(
    logger: se.logutils.SeLogger,
) -> None:
    handler = Lines()
    handler.addFilter(
        se.logutils.ConsecutiveDuplicateFilter(min_level=logging.WARNING)
    )
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        for level in (
            logging.INFO,
            logging.INFO,
            logging.WARNING,
            logging.WARNING,
        ):
            logger.log(level, "same")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(logging.NOTSET)

    assert handler.lines == ["same", "same", "same"]


def test_a_message_with_a_percent_sign_survives_the_annotation(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    logger.info("same")
    logger.info("same")
    logger.info("100%% of %s", "all")

    assert shown == [
        "same",
        "Previous message occurred 2 times in total, 1 not shown\n100% of all",
    ]


def test_the_filter_can_be_used_from_many_threads(
    logger: se.logutils.SeLogger, shown: list[Any]
) -> None:
    barrier = threading.Barrier(4)

    def log_same() -> None:
        barrier.wait()
        for _ in range(250):
            logger.info("same")

    threads = [threading.Thread(target=log_same) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    logger.info("end")

    assert shown == [
        "same",
        "Previous message occurred 1000 times in total, 999 not shown\nend",
    ]


# --- state -------------------------------------------------------------------


def test_set_state_stores_the_time_and_the_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: 1234.5)
    state: dict[str, Any] = {}

    se.logutils.set_state(state, "readLength", 20)

    assert state == {"readLength": [1234.5, 20]}


def test_set_state_replaces_the_previous_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    times = iter([1.0, 2.0, 3.0])
    monkeypatch.setattr(time, "time", lambda: next(times))
    state: dict[str, Any] = {}

    se.logutils.set_state(state, "a", "first")
    se.logutils.set_state(state, "b", "other")
    se.logutils.set_state(state, "a", "second")

    assert state == {"a": [3.0, "second"], "b": [2.0, "other"]}


def test_set_state_uses_the_current_time() -> None:
    state: dict[str, Any] = {}
    before = time.time()

    se.logutils.set_state(state, "x", None)

    stamp, value = state["x"]
    assert before <= stamp <= time.time()
    assert value is None


# --- dumping the state -------------------------------------------------------


def info_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "se.logutils"]


def test_dump_state_logs_the_state_variables(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="se.logutils")
    # The tests run in UTC, see the utc fixture in conftest.py.
    state = {"readLength": [0, 20], "lastByteRead": [3661, "79"]}

    se.logutils.dump_state(state)

    messages = info_messages(caplog)
    assert messages[0] == "state:"
    assert messages[1:3] == [
        "      00:00:00 readLength: 20",
        "      01:01:01 lastByteRead: 79",
    ]


def test_dump_state_without_state_variables_logs_the_threads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="se.logutils")

    se.logutils.dump_state({})

    messages = info_messages(caplog)
    assert messages[0] == "state:"
    assert f"ThreadID: {threading.get_ident()}" in messages


def test_dump_state_logs_the_stack_trace_of_the_calling_thread(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="se.logutils")

    se.logutils.dump_state({})

    messages = info_messages(caplog)
    me = messages.index(f"ThreadID: {threading.get_ident()}")
    stack = messages[me + 1 :]
    frame_line = next(
        i
        for i, m in enumerate(stack)
        if m.endswith(
            "test_dump_state_logs_the_stack_trace_of_the_calling_thread"
        )
    )
    assert f'File: "{__file__}", line ' in stack[frame_line]
    # The source line of the frame follows it, indented.
    assert stack[frame_line + 1] == "            se.logutils.dump_state({})"


def test_dump_state_logs_the_stack_trace_of_other_threads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="se.logutils")
    started = threading.Event()
    release = threading.Event()

    def blocked_in_this_function() -> None:
        started.set()
        release.wait(timeout=10)

    thread = threading.Thread(target=blocked_in_this_function)
    thread.start()
    try:
        assert started.wait(timeout=10)
        se.logutils.dump_state({})
    finally:
        release.set()
        thread.join()

    messages = info_messages(caplog)
    assert f"ThreadID: {thread.ident}" in messages
    assert f"ThreadID: {threading.get_ident()}" in messages
    other = messages[messages.index(f"ThreadID: {thread.ident}") :]
    assert any(m.endswith("in blocked_in_this_function") for m in other)


def test_dump_state_skips_the_source_of_frames_that_have_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="se.logutils")
    # Code compiled from a string has a file name but no source to show.
    code = compile("dump({})", "<no-source>", "exec")
    function = types.FunctionType(code, {"dump": se.logutils.dump_state})

    function()

    messages = info_messages(caplog)
    frame_line = next(i for i, m in enumerate(messages) if "<no-source>" in m)
    assert messages[frame_line].endswith("line 1, in <module>")
    assert messages[frame_line + 1].lstrip().startswith("File:")


def test_raw_passes_keyword_arguments_to_the_logger(
    caplog: pytest.LogCaptureFixture, logger: se.logutils.SeLogger
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_RAW, logger=LOGGER_NAME)

    logger.raw("with extra", extra={"sample": 42})

    (record,) = caplog.records
    assert record.sample == 42  # type: ignore[attr-defined]  # an extra of the record
