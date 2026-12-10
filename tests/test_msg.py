import io
import logging
import struct
import time
import types
from typing import TYPE_CHECKING, Any

import pytest

import se.env
import se.logutils
import se.msg
from tests.conftest import is_whole

if TYPE_CHECKING:
    from collections.abc import Callable


SRC = 0xFFFFFFFE
DST = 0x7F104920
FUNCTION = 0x0501
NOTHING = (0, 0, 0, 0, b"")

DATA_LEVEL = se.logutils.LOG_LEVEL_DATA
RAW_LEVEL = se.logutils.LOG_LEVEL_RAW


def make_file(data: bytes = b"") -> io.BytesIO:
    file = io.BytesIO(data)
    file.name = "<test>"
    return file


def frame(seq: int = 1, data: bytes = b"", function: int = FUNCTION) -> bytes:
    return bytes(se.msg.format_msg(seq, SRC, DST, function, data))


def corrupt(msg: bytearray | bytes, index: int, mask: int) -> bytes:
    broken = bytearray(msg)
    broken[index] ^= mask
    return bytes(broken)


def too_big(msg: bytes) -> str:
    (data_len,) = struct.unpack("<H", msg[:2])
    return (
        f"Data length {data_len} is too big for a message of {len(msg)} bytes"
    )


def inverse_mismatch(msg: bytes) -> str:
    (data_len, inverse) = struct.unpack("<HH", msg[:4])
    return (
        f"Data length 0x{data_len:04x} doesn't match inverse length "
        f"0x{inverse:04x}, expected 0x{~data_len & 0xFFFF:04x}"
    )


def run_mode(
    *, passive: bool, serial_type: str | None = None, following: bool = False
) -> se.env.RunMode:
    return se.env.RunMode(
        serial_device=True,
        serial_type=serial_type,
        passive_mode=passive,
        master_mode=not passive,
        following=following,
    )


def reference_crc(data: bytearray | bytes) -> int:
    crc = 0x5A5A
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def messages(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def log_all(caplog: pytest.LogCaptureFixture, level: int = RAW_LEVEL) -> None:
    caplog.set_level(level, logger="se.msg")


def read_all(
    infile: io.BytesIO, recfile: io.BytesIO | None, mode: se.env.RunMode
) -> list[tuple[bytes, bool]]:
    reader = se.msg.MsgReader(infile, recfile, mode, {})
    results = []
    eof = False
    while not eof:
        result = reader.read_msg()
        results.append(result)
        eof = result[1]
    return results


MAGIC = se.msg.magic
GOOD = frame(1, b"\x01\x02\x03")
EMPTY = frame(2)

SCANNING_MODES = [
    pytest.param(run_mode(passive=True), id="passive"),
    pytest.param(run_mode(passive=False, serial_type="4"), id="rs485-active"),
    pytest.param(run_mode(passive=True, serial_type="4"), id="rs485-passive"),
]
HEADER_MODES = [
    pytest.param(run_mode(passive=False, serial_type="2"), id="active-rs232"),
]


# --- CRC and formatting ------------------------------------------------------


def test_crc_of_nothing_is_the_initial_value() -> None:
    assert se.msg.calc_crc(b"") == 0x5A5A


@pytest.mark.parametrize(
    "data",
    [b"\x00", b"\xff", b"123456789", bytes(range(256)), bytearray(b"abc")],
)
def test_crc_matches_the_bitwise_definition(data: bytearray | bytes) -> None:
    assert se.msg.calc_crc(data) == reference_crc(data)


@pytest.mark.parametrize("data", [b"", b"\x01", b"hello world", bytes(300)])
def test_format_msg_layout(data: bytes) -> None:
    msg = se.msg.format_msg(0x1234, SRC, DST, FUNCTION, data)

    header = struct.pack(
        "<HHHLLH", len(data), ~len(data) & 0xFFFF, 0x1234, SRC, DST, FUNCTION
    )
    crc = reference_crc(struct.pack(">HLLH", 0x1234, SRC, DST, FUNCTION) + data)
    assert isinstance(msg, bytearray)
    assert msg == header + data + struct.pack("<H", crc)


def test_format_msg_takes_bytearray_data() -> None:
    msg = se.msg.format_msg(7, SRC, DST, FUNCTION, bytearray(b"ab"))  # type: ignore[arg-type]  # any bytes will do

    assert msg == se.msg.format_msg(7, SRC, DST, FUNCTION, b"ab")


def test_format_msg_logs_the_header(caplog: pytest.LogCaptureFixture) -> None:
    log_all(caplog, DATA_LEVEL)

    se.msg.format_msg(0x1234, SRC, DST, FUNCTION, b"ab")

    assert messages(caplog, DATA_LEVEL) == [
        "dataLen:    0002",
        f"dataLenInv: {0xFFFD:04x}",
        "sequence:   1234",
        f"source:     {SRC:08x}",
        f"dest:       {DST:08x}",
        "function:   0501",
    ]


# --- parsing and validating --------------------------------------------------


@pytest.mark.parametrize("data", [b"", b"\x01", b"x" * 100])
@pytest.mark.parametrize("parse", [se.msg.parse_msg, se.msg.validate_msg])
def test_valid_message_is_parsed(
    parse: Callable[..., Any], data: bytes
) -> None:
    msg = frame(4660, data, function=0x0080)

    assert parse(msg) == (4660, SRC, DST, 0x0080, data)


def test_message_as_bytearray_is_parsed() -> None:
    msg = se.msg.format_msg(5, SRC, DST, FUNCTION, b"\x09")

    assert se.msg.parse_msg(msg) == (5, SRC, DST, FUNCTION, b"\x09")  # type: ignore[arg-type]  # any bytes will do


def test_parse_msg_throws_out_a_message_that_is_too_short(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)

    assert se.msg.parse_msg(EMPTY[:-1]) == NOTHING

    assert messages(caplog, DATA_LEVEL) == [
        "Threw out a message that was too short"
    ]
    assert not messages(caplog, logging.ERROR)


@pytest.mark.parametrize("length", [0, 1, 17])
def test_validate_msg_rejects_a_message_that_is_too_short(
    caplog: pytest.LogCaptureFixture, length: int
) -> None:
    log_all(caplog, DATA_LEVEL)
    msg = EMPTY[:length]

    assert se.msg.validate_msg(msg) == NOTHING

    needed = se.msg.MSG_HDR_LEN + se.msg.CHECKSUM_LEN
    too_short = f"Message of {length} bytes is too short, at least {needed}"
    assert messages(caplog, logging.ERROR) == [f"{too_short} bytes needed"]
    assert messages(caplog, DATA_LEVEL) == list(se.logutils.format_data(msg))


@pytest.mark.parametrize(
    ("msg", "error"),
    [
        pytest.param(GOOD[:-1], too_big(GOOD[:-1]), id="too-big"),
        pytest.param(
            corrupt(GOOD, 0, 0x10),
            inverse_mismatch(corrupt(GOOD, 0, 0x10)),
            id="length-byte-only",
        ),
        pytest.param(
            corrupt(GOOD, 2, 0x01),
            inverse_mismatch(corrupt(GOOD, 2, 0x01)),
            id="inverse-low-byte",
        ),
        pytest.param(
            corrupt(GOOD, 3, 0x80),
            inverse_mismatch(corrupt(GOOD, 3, 0x80)),
            id="inverse-high-byte",
        ),
        pytest.param(
            corrupt(GOOD, -1, 0x01), "Checksum error.", id="checksum-low-byte"
        ),
        pytest.param(
            corrupt(GOOD, -2, 0x80), "Checksum error.", id="checksum-high-byte"
        ),
        pytest.param(
            corrupt(GOOD, 17, 0x04), "Checksum error.", id="corrupt-data"
        ),
        pytest.param(
            corrupt(GOOD, 4, 0x04), "Checksum error.", id="corrupt-sequence"
        ),
        pytest.param(
            corrupt(GOOD, 8, 0x04), "Checksum error.", id="corrupt-source"
        ),
        pytest.param(
            corrupt(GOOD, 14, 0x04), "Checksum error.", id="corrupt-function"
        ),
    ],
)
@pytest.mark.parametrize("parse", [se.msg.parse_msg, se.msg.validate_msg])
def test_broken_message_is_rejected_and_dumped(
    caplog: pytest.LogCaptureFixture,
    parse: Callable[..., Any],
    msg: bytes,
    error: str,
) -> None:
    log_all(caplog, DATA_LEVEL)

    assert parse(msg) == NOTHING

    (logged,) = messages(caplog, logging.ERROR)
    assert logged.startswith(error)
    dump = list(se.logutils.format_data(msg))
    assert messages(caplog, DATA_LEVEL)[-len(dump) :] == dump


def test_extra_bytes_after_the_message_are_discarded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)

    result = se.msg.parse_msg(GOOD + b"\xaa\xbb")

    assert result == (1, SRC, DST, FUNCTION, b"\x01\x02\x03")
    logged = messages(caplog, DATA_LEVEL)
    assert "Discarding 2 extra bytes" in logged
    assert logged[-1] == "data:       aa bb"
    assert not messages(caplog, logging.ERROR)


def test_extra_bytes_are_dumped_in_lines_of_16(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)
    extra = bytes(range(20))

    assert se.msg.parse_msg(EMPTY + extra) == (2, SRC, DST, FUNCTION, b"")

    assert "Discarding 20 extra bytes" in messages(caplog, DATA_LEVEL)
    assert messages(caplog, DATA_LEVEL)[-2:] == [
        "data:       " + " ".join(f"{x:02x}" for x in range(16)),
        "data:       10 11 12 13",
    ]


def test_message_without_extra_bytes_does_not_log_any(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)

    se.msg.parse_msg(GOOD)

    assert not [m for m in messages(caplog, DATA_LEVEL) if "extra" in m]


def test_checksum_error_reports_the_calculated_sum_as_expected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)
    (msg_seq, from_addr, to_addr, function, data) = se.msg.parse_msg(GOOD)
    calculated = se.msg.calc_crc(
        struct.pack(">HLLH", msg_seq, from_addr, to_addr, function) + data
    )
    received = calculated ^ 0x0101

    se.msg.parse_msg(GOOD[:-2] + struct.pack("<H", received))

    (logged,) = messages(caplog, logging.ERROR)
    sums = f"Expected 0x{calculated:04x}, got 0x{received:04x}"
    assert logged == f"Checksum error. {sums}"


# --- reading messages --------------------------------------------------------


@pytest.mark.parametrize("mode", SCANNING_MODES)
def test_read_msg_scans_for_the_magic_number(mode: se.env.RunMode) -> None:
    infile = make_file(MAGIC + GOOD + MAGIC + EMPTY)
    reader = se.msg.MsgReader(infile, None, mode, {})

    results = [reader.read_msg() for _ in range(4)]

    # The first magic number has nothing in front of it, and the last message
    # is ended by the end of the file.
    assert results == [(b"", False), (GOOD, False), (EMPTY, True), (b"", True)]


@pytest.mark.parametrize("mode", SCANNING_MODES)
def test_read_msg_keeps_garbage_in_front_of_a_message(
    mode: se.env.RunMode,
) -> None:
    reader = se.msg.MsgReader(make_file(b"junk" + MAGIC + GOOD), None, mode, {})

    assert reader.read_msg() == (b"junk", False)
    assert reader.read_msg() == (GOOD, True)


@pytest.mark.parametrize("mode", SCANNING_MODES)
def test_read_msg_without_any_magic_number_returns_the_rest(
    mode: se.env.RunMode,
) -> None:
    reader = se.msg.MsgReader(make_file(b"abc"), None, mode, {})

    assert reader.read_msg() == (b"abc", True)


@pytest.mark.parametrize("mode", HEADER_MODES)
def test_read_msg_uses_the_length_in_the_header(mode: se.env.RunMode) -> None:
    infile = make_file(MAGIC + GOOD + MAGIC + EMPTY)
    reader = se.msg.MsgReader(infile, None, mode, {})

    results = [reader.read_msg() for _ in range(3)]

    assert results == [(GOOD, False), (EMPTY, False), (b"", True)]


@pytest.mark.parametrize("mode", HEADER_MODES)
def test_read_msg_leaves_the_bytes_after_a_message_unread(
    mode: se.env.RunMode,
) -> None:
    infile = make_file(MAGIC + GOOD + b"rest")
    reader = se.msg.MsgReader(infile, None, mode, {})

    assert reader.read_msg() == (GOOD, False)
    assert infile.read() == b"rest"


@pytest.mark.parametrize("mode", HEADER_MODES)
def test_read_msg_returns_what_is_left_of_a_truncated_message(
    mode: se.env.RunMode,
) -> None:
    reader = se.msg.MsgReader(make_file(MAGIC + GOOD[:-3]), None, mode, {})

    assert reader.read_msg() == (GOOD[:-3], False)
    assert reader.read_msg() == (b"", True)


@pytest.mark.parametrize("mode", HEADER_MODES)
def test_read_msg_reports_the_end_of_a_file_inside_the_header(
    mode: se.env.RunMode,
) -> None:
    reader = se.msg.MsgReader(make_file(MAGIC + GOOD[:6]), None, mode, {})

    assert reader.read_msg() == (b"", True)


@pytest.mark.parametrize("mode", SCANNING_MODES + HEADER_MODES)
def test_read_msg_records_everything_it_reads(mode: se.env.RunMode) -> None:
    stream = MAGIC + GOOD + MAGIC + EMPTY
    infile = make_file(stream)
    recfile = io.BytesIO()

    read_all(infile, recfile, mode)

    assert recfile.getvalue() == stream


@pytest.mark.parametrize("mode", SCANNING_MODES + HEADER_MODES)
def test_read_msg_counts_the_messages_it_reads(mode: se.env.RunMode) -> None:
    reader = se.msg.MsgReader(make_file(MAGIC + GOOD), None, mode, {})
    before = se.msg.MsgSeq.data_in

    reader.read_msg()
    reader.read_msg()

    assert se.msg.MsgSeq.data_in == before + 2


@pytest.mark.parametrize(
    ("mode", "length"),
    [
        pytest.param(SCANNING_MODES[0].values[0], None, id="scanning"),
        pytest.param(HEADER_MODES[0].values[0], 5, id="header"),
    ],
)
def test_read_msg_keeps_track_of_its_state(
    mode: se.env.RunMode, length: int
) -> None:
    state: dict[str, Any] = {}

    se.msg.MsgReader(make_file(MAGIC + GOOD), None, mode, state).read_msg()

    assert state["passiveMode"][1] is mode.passive_mode
    assert state["serialType"][1] == mode.serial_type
    assert state.get("readLength", (None, None))[1] == length
    assert state["lastByteRead"][1] == f"{GOOD[-1]:02x}"


@pytest.mark.parametrize("mode", SCANNING_MODES + HEADER_MODES)
def test_read_msg_logs_the_message_but_not_empty_ones(
    caplog: pytest.LogCaptureFixture, mode: se.env.RunMode
) -> None:
    log_all(caplog)
    reader = se.msg.MsgReader(make_file(MAGIC + GOOD), None, mode, {})

    reader.read_msg()  # zero length for scanning
    if mode.passive_mode or mode.serial_type == "4":
        assert not caplog.records
        reader.read_msg()

    seq = se.msg.MsgSeq.data_in
    length = len(MAGIC + GOOD)
    assert messages(caplog, logging.DEBUG) == [
        f"<test> --> message: {seq} length: {length}"
    ]
    assert messages(caplog, RAW_LEVEL) == list(
        se.logutils.format_data(MAGIC + GOOD)
    )


# --- reading recordings ------------------------------------------------------


def test_read_msg_splits_a_recording_at_the_magic_numbers(
    golden: Callable[..., Any], sample: str
) -> None:
    data = golden("rec", sample).read_bytes()
    recfile = io.BytesIO()

    results = read_all(
        make_file(data), recfile, run_mode(passive=True, serial_type="4")
    )

    msgs, eofs = zip(*results, strict=True)
    assert list(msgs) == data.split(MAGIC)
    assert list(eofs) == ([False] * (len(results) - 1)) + [True]
    assert recfile.getvalue() == data


def test_recorded_messages_are_accepted_only_when_whole(
    golden: Callable[..., Any], sample: str
) -> None:
    data = golden("rec", sample).read_bytes()
    results = read_all(make_file(data), None, run_mode(passive=True))

    # The recording starts with a magic number, and the prefix may end inside
    # the last message.
    whole = [result[0] for result in results[1:-1]]

    assert whole
    for msg in whole:
        assert (se.msg.validate_msg(msg) != NOTHING) == is_whole(msg)


# --- reading bytes -----------------------------------------------------------


def test_read_bytes_reads_and_records(caplog: pytest.LogCaptureFixture) -> None:
    infile = make_file(b"abcdef")
    recfile = io.BytesIO()
    state: dict[str, Any] = {}

    data = se.msg.read_bytes(infile, recfile, 4, run_mode(passive=True), state)

    assert data == b"abcd"
    assert recfile.getvalue() == b"abcd"
    assert infile.read() == b"ef"
    assert state["readLength"][1] == 4
    assert state["lastByteRead"][1] == "64"
    assert not caplog.records


def test_read_bytes_works_without_a_record_file() -> None:
    infile = make_file(b"\x0a\xff")

    data = se.msg.read_bytes(infile, None, 2, run_mode(passive=True), {})

    assert data == b"\x0a\xff"


def test_read_bytes_returns_bytes_for_any_buffer() -> None:
    infile = types.SimpleNamespace(read=lambda _size: bytearray(b"xy"))

    data = se.msg.read_bytes(infile, None, 2, run_mode(passive=True), {})  # type: ignore[arg-type]  # a test double

    assert data == b"xy"
    assert type(data) is bytes


@pytest.mark.parametrize("record", [True, False])
def test_read_bytes_treats_the_end_of_file_as_empty(
    caplog: pytest.LogCaptureFixture, *, record: bool
) -> None:
    caplog.set_level(logging.INFO, logger="se.msg")
    recfile = io.BytesIO() if record else None

    data = se.msg.read_bytes(
        make_file(), recfile, 3, run_mode(passive=True), {}
    )

    assert data == b""
    assert not messages(caplog, logging.INFO)
    if recfile is not None:
        assert recfile.getvalue() == b""


def test_read_bytes_keeps_the_last_byte_read_at_the_end_of_file() -> None:
    state: dict[str, Any] = {}
    infile = make_file(b"\x12\x34")

    se.msg.read_bytes(infile, None, 2, run_mode(passive=True), state)
    data = se.msg.read_bytes(infile, None, 2, run_mode(passive=True), state)

    assert data == b""
    assert state["lastByteRead"][1] == "34"


def test_read_bytes_raises_a_read_error_instead_of_ending_the_data() -> None:
    def read(_size: int) -> None:
        msg = "disk on fire"
        raise OSError(msg)

    infile = types.SimpleNamespace(read=read)

    with pytest.raises(OSError, match="disk on fire"):
        se.msg.read_bytes(infile, None, 3, run_mode(passive=True), {})  # type: ignore[arg-type]  # a test double


def test_read_bytes_raises_a_failing_record_file_instead_of_ending_the_data() -> (
    None
):
    class Failing(io.BytesIO):
        def write(self, _data: bytes) -> None:  # type: ignore[override]  # it only raises
            msg = "no space left"
            raise OSError(msg)

    with pytest.raises(OSError, match="no space left"):
        se.msg.read_bytes(
            make_file(b"abc"), Failing(), 3, run_mode(passive=True), {}
        )


def test_read_bytes_waits_for_the_file_to_grow_when_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infile = make_file()
    recfile = io.BytesIO()
    sleeps = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:  # somebody appends to the file
            position = infile.tell()
            infile.write(b"\x01\x02")
            infile.seek(position)

    monkeypatch.setattr(time, "sleep", sleep)
    state: dict[str, Any] = {}

    data = se.msg.read_bytes(
        infile, recfile, 2, run_mode(passive=True, following=True), state
    )

    assert data == b"\x01\x02"
    assert sleeps == [se.msg.SLEEP_INTERVAL] * 3
    assert recfile.getvalue() == b"\x01\x02"
    assert state["lastByteRead"][1] == "02"


def test_read_bytes_does_not_wait_when_following_and_data_is_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def sleep(_seconds: float) -> None:
        pytest.fail("should not sleep")

    monkeypatch.setattr(time, "sleep", sleep)

    data = se.msg.read_bytes(
        make_file(b"\x05"), None, 1, run_mode(passive=True, following=True), {}
    )

    assert data == b"\x05"


def test_read_bytes_does_not_wait_when_not_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def sleep(_seconds: float) -> None:
        pytest.fail("should not sleep")

    monkeypatch.setattr(time, "sleep", sleep)

    assert (
        se.msg.read_bytes(make_file(), None, 1, run_mode(passive=True), {})
        == b""
    )


# --- sending and recording ---------------------------------------------------


@pytest.mark.parametrize("record", [True, False])
def test_send_msg_writes_the_magic_number_and_the_message(
    *, record: bool
) -> None:
    outfile = make_file()
    recfile = io.BytesIO() if record else None
    msg = se.msg.format_msg(3, SRC, DST, FUNCTION, b"\x01")

    se.msg.send_msg(outfile, msg, recfile)

    assert outfile.getvalue() == MAGIC + msg
    if recfile is not None:
        assert recfile.getvalue() == MAGIC + msg


def test_send_msg_counts_and_logs_the_messages(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, logging.DEBUG)
    outfile = make_file()
    msg = se.msg.format_msg(3, SRC, DST, FUNCTION)
    before = se.msg.MsgSeq.data_out

    se.msg.send_msg(outfile, msg, None)
    se.msg.send_msg(outfile, msg, None)

    assert se.msg.MsgSeq.data_out == before + 2
    assert messages(caplog, logging.DEBUG) == [
        f"<test> <-- message: {before + 1} length: {len(MAGIC + msg)}",
        f"<test> <-- message: {before + 2} length: {len(MAGIC + msg)}",
    ]


def test_sent_message_can_be_read_again() -> None:
    outfile = make_file()
    se.msg.send_msg(
        outfile, se.msg.format_msg(9, DST, SRC, 0x0080, b"ok"), None
    )
    outfile.seek(0)

    reader = se.msg.MsgReader(
        outfile, None, run_mode(passive=False, serial_type="2"), {}
    )
    msg, eof = reader.read_msg()

    assert not eof
    assert se.msg.parse_msg(msg) == (9, DST, SRC, 0x0080, b"ok")


def test_record_msg_appends_to_the_file() -> None:
    recfile = io.BytesIO()

    se.msg.record_msg(b"ab", recfile)
    se.msg.record_msg(b"cd", recfile)

    assert recfile.getvalue() == b"abcd"


def test_record_msg_without_a_file_does_nothing() -> None:
    assert se.msg.record_msg(b"ab", None) is None  # type: ignore[func-returns-value]  # the test is that it is None


# --- following a growing file ------------------------------------------------

ACTIVE = run_mode(passive=False, serial_type="2")
ACTIVE_FOLLOWING = run_mode(passive=False, serial_type="2", following=True)
PASSIVE = run_mode(passive=True)
PASSIVE_FOLLOWING = run_mode(passive=True, following=True)


def append_on_sleep(
    monkeypatch: pytest.MonkeyPatch, infile: io.BytesIO, data: bytes
) -> list[Any]:
    sleeps = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        position = infile.tell()
        infile.seek(0, io.SEEK_END)
        infile.write(data)
        infile.seek(position)

    monkeypatch.setattr(time, "sleep", sleep)
    return sleeps


def test_read_msg_waits_for_the_header_when_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infile = make_file()
    sleeps = append_on_sleep(monkeypatch, infile, MAGIC + GOOD)

    reader = se.msg.MsgReader(infile, None, ACTIVE_FOLLOWING, {})

    assert reader.read_msg() == (GOOD, False)
    assert sleeps == [se.msg.SLEEP_INTERVAL]


def test_read_msg_waits_for_the_body_when_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infile = make_file(MAGIC + GOOD[:16])
    sleeps = append_on_sleep(monkeypatch, infile, GOOD[16:])
    reader = se.msg.MsgReader(infile, None, ACTIVE_FOLLOWING, {})

    assert reader.read_msg() == (GOOD, False)
    assert sleeps == [se.msg.SLEEP_INTERVAL]


def test_read_msg_waits_for_the_next_byte_when_following_passively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infile = make_file(b"abc")
    sleeps = append_on_sleep(monkeypatch, infile, MAGIC)
    reader = se.msg.MsgReader(infile, None, PASSIVE_FOLLOWING, {})

    assert reader.read_msg() == (b"abc", False)
    assert sleeps == [se.msg.SLEEP_INTERVAL]


def test_read_bytes_waits_for_the_length_asked_for_when_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infile = make_file()
    append_on_sleep(monkeypatch, infile, b"\x01\x02\x03")

    data = se.msg.read_bytes(infile, None, 2, PASSIVE_FOLLOWING, {})

    assert data == b"\x01\x02"
    assert infile.read() == b"\x03"


# --- long messages and short messages ----------------------------------------


def test_read_msg_reads_a_body_longer_than_32767_bytes() -> None:
    big = frame(5, bytes(0x9000))
    infile = make_file(MAGIC + big + b"tail")
    reader = se.msg.MsgReader(infile, None, ACTIVE, {})

    assert reader.read_msg() == (big, False)
    assert infile.read() == b"tail"


def test_read_msg_logs_a_message_of_one_byte(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog)
    reader = se.msg.MsgReader(make_file(b"x" + MAGIC), None, PASSIVE, {})

    assert reader.read_msg() == (b"x", False)
    assert messages(caplog, logging.DEBUG) == [
        f"<test> --> message: {se.msg.MsgSeq.data_in} length: {len(MAGIC) + 1}"
    ]
