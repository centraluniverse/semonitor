import io
import logging
import os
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


def run_mode(*, following: bool = False) -> se.env.RunMode:
    return se.env.RunMode(
        serial_device=False,
        master_mode=False,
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


class SerialFake:
    """A serial port that reports the bytes waiting, as pyserial does."""

    name = "<serial>"

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.asked: list[Any] = []

    @property
    def in_waiting(self) -> int:
        return len(self.data)

    def read(self, length: int) -> bytes:
        self.asked.append(length)
        (head, self.data) = (self.data[:length], self.data[length:])
        return head


def read_all(reader: se.msg.MsgReader) -> list[tuple[bytes, bool]]:
    """Read the messages to the end of the input, as the caller does."""
    results = []
    while True:
        result = reader.read_msg()
        results.append(result)
        if result[1]:
            return results


def new_reader(
    infile: Any,
    recfile: Any = None,
    *,
    state: dict[Any, Any] | None = None,
    following: bool = False,
) -> se.msg.MsgReader:
    if state is None:
        state = {}
    return se.msg.MsgReader(
        infile, recfile, run_mode(following=following), state
    )


MAGIC = se.msg.magic
GOOD = frame(1, b"\x01\x02\x03")
EMPTY = frame(2)

# the inputs the reader is read from: a file, and a serial port that reports
# the bytes waiting, so both ways of reading a chunk are used
SOURCES = [
    pytest.param(make_file, id="file"),
    pytest.param(SerialFake, id="serial"),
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


# --- the parts of a frame ----------------------------------------------------


@pytest.mark.parametrize(
    ("msg", "offset"),
    [
        pytest.param(MAGIC + bytes(12), None, id="first-byte"),
        pytest.param(b"\x00" + MAGIC + bytes(11), 1, id="second-byte"),
        pytest.param(bytes(14) + MAGIC[:2], 14, id="cut-off"),
        pytest.param(bytes(15) + MAGIC[:1], None, id="cut-off-too-short"),
    ],
)
def test_the_offset_of_a_magic_number(msg: bytes, offset: int | None) -> None:
    assert se.msg.magic_offset(msg) == offset


# --- reading messages --------------------------------------------------------


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_reads_each_frame_after_a_magic_number(source: Any) -> None:
    reader = new_reader(source(MAGIC + GOOD + MAGIC + EMPTY))

    # the second frame follows the first in its telegram, the magic number of
    # the next telegram is found, and the end of the input ends the reading
    assert read_all(reader) == [(GOOD, False), (EMPTY, False), (b"", True)]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_discards_the_bytes_before_the_first_magic_number(
    caplog: pytest.LogCaptureFixture, source: Any
) -> None:
    log_all(caplog, DATA_LEVEL)
    reader = new_reader(source(b"junk" + MAGIC + GOOD))

    assert read_all(reader) == [(GOOD, False), (b"", True)]

    assert "Discarding 4 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )


# Two acknowledgments as the inverter sends them, one after the other with
# no magic number between them (from a recording, 20220725.rec).
ACK_PAIR = bytes.fromhex(
    "0000ffff6705feffffffba4c12738000b5610000ffff680bba4c1273feffffff9a0321f5"
)
ACK_FIRST, ACK_SECOND = ACK_PAIR[:18], ACK_PAIR[18:]


# A frame from a recording (20220725.rec) with 224 bytes of data, of which
# the magic number is part of the data.
MAGIC_IN_DATA = bytes.fromhex(
    "e0001fff7303ba4c1273feffffff00050003ba4c12731c0018813b6376000000b34b"
    "0000ffffa0b12a000000ba4c0000000000001000ba4c9273b40018813b63904f0000"
    "00000000e06ae7410000ffff00000000cdbb68430000000030074842ffff7fffffff"
    "7fffffff7fffffff7fff0844c24ba96b873fc8601234ffff7fff0100000012345679"
    "dc1e9d3bf83f293fffff7fffffff7fff0000000000000000ba4c12730000807f0000"
    "807f7d4dcbf010888401000000009bb1ba4c6a4bc04cb69503060000000001001088"
    "84010000000000000000000000000000000000000000000000000100000000000000"
    "0000ea5e"
)


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_keeps_a_frame_whose_data_has_the_magic_number(
    source: Any,
) -> None:
    reader = new_reader(source(MAGIC + MAGIC_IN_DATA + MAGIC + EMPTY))

    # the frame is delimited by its length, not by the magic number in its data
    assert read_all(reader) == [
        (MAGIC_IN_DATA, False),
        (EMPTY, False),
        (b"", True),
    ]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_discards_the_bytes_after_a_frame_that_are_not_a_frame(
    caplog: pytest.LogCaptureFixture, source: Any
) -> None:
    log_all(caplog, DATA_LEVEL)
    junk = b"\x55\xaa\x01"
    reader = new_reader(source(MAGIC + MAGIC_IN_DATA + junk + MAGIC + EMPTY))

    assert read_all(reader) == [
        (MAGIC_IN_DATA, False),
        (EMPTY, False),
        (b"", True),
    ]
    assert "Discarding 3 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_returns_the_frame_that_follows_without_a_magic_number(
    source: Any,
) -> None:
    reader = new_reader(source(MAGIC + ACK_PAIR + MAGIC + EMPTY))

    assert read_all(reader) == [
        (ACK_FIRST, False),
        (ACK_SECOND, False),
        (EMPTY, False),
        (b"", True),
    ]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_keeps_the_bytes_after_a_message_that_are_not_a_frame(
    caplog: pytest.LogCaptureFixture, source: Any
) -> None:
    log_all(caplog, DATA_LEVEL)
    reader = new_reader(source(MAGIC + GOOD + b"\xaa\xbb"))

    assert read_all(reader) == [(GOOD, False), (b"", True)]

    # the bytes are not a frame: they are discarded
    assert "Discarding 2 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )
    # and validate_msg discards the extra bytes of a frame that has them
    assert se.msg.parse_msg(GOOD + b"\xaa\xbb") == (
        1,
        SRC,
        DST,
        FUNCTION,
        b"\x01\x02\x03",
    )


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_without_any_magic_number_returns_nothing(
    caplog: pytest.LogCaptureFixture, source: Any
) -> None:
    log_all(caplog, DATA_LEVEL)

    assert read_all(new_reader(source(b"abc"))) == [(b"", True)]

    assert "Discarding 3 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_uses_the_length_in_the_header(source: Any) -> None:
    reader = new_reader(source(MAGIC + GOOD + MAGIC + EMPTY))

    assert read_all(reader) == [(GOOD, False), (EMPTY, False), (b"", True)]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_returns_what_is_left_of_a_truncated_message(
    source: Any,
) -> None:
    reader = new_reader(source(MAGIC + GOOD[:-3]))

    assert read_all(reader) == [(GOOD[:-3], False), (b"", True)]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_rejects_a_bad_inverse_length(
    caplog: pytest.LogCaptureFixture, source: Any
) -> None:
    log_all(caplog, logging.ERROR)
    damaged = corrupt(GOOD, 2, 0x01)
    reader = new_reader(source(MAGIC + damaged + MAGIC + EMPTY))

    assert read_all(reader) == [(b"", False), (EMPTY, False), (b"", True)]
    (logged,) = messages(caplog, logging.ERROR)
    assert logged == inverse_mismatch(damaged)


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_resyncs_on_the_magic_number_after_a_damaged_frame(
    source: Any,
) -> None:
    # the damaged header is rejected, and the rest of its frame is skipped
    reader = new_reader(source(MAGIC + corrupt(GOOD, 2, 0x01) + MAGIC + EMPTY))

    assert read_all(reader) == [(b"", False), (EMPTY, False), (b"", True)]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_finds_the_frame_after_a_frame_that_lost_a_byte(
    source: Any,
) -> None:
    # the length of the damaged frame is still read, so its end is taken from
    # the length, and the magic number of the next frame is found after it
    reader = new_reader(source(MAGIC + GOOD[:17] + GOOD[18:] + MAGIC + EMPTY))

    results = read_all(reader)

    assert EMPTY in [msg for msg, _ in results]


@pytest.mark.parametrize("cut", [1, 3, 5])
def test_a_fragment_before_a_magic_number_loses_no_frame(
    caplog: pytest.LogCaptureFixture, cut: int
) -> None:
    # the header read swallows the magic number after the fragment, so the
    # header is pushed back, and the magic number is found again
    log_all(caplog, logging.ERROR)
    reader = new_reader(make_file(MAGIC + GOOD[:cut] + MAGIC + EMPTY))

    results = read_all(reader)

    assert EMPTY in [msg for msg, _ in results]
    # a data stream error, not a program error: logged at DATA, not an error
    assert not messages(caplog, logging.ERROR)


@pytest.mark.parametrize("cut", [1, 3, 5])
def test_a_fragment_before_a_magic_number_is_logged_as_data(
    caplog: pytest.LogCaptureFixture, cut: int
) -> None:
    log_all(caplog, DATA_LEVEL)
    reader = new_reader(make_file(MAGIC + GOOD[:cut] + MAGIC + EMPTY))

    read_all(reader)

    assert f"Discarding {cut} bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_does_not_take_a_frame_without_the_magic_number(
    source: Any,
) -> None:
    reader = new_reader(source(corrupt(MAGIC, 0, 0x01) + GOOD + MAGIC + EMPTY))

    assert read_all(reader) == [(EMPTY, False), (b"", True)]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_skips_a_repeated_magic_number_silently(
    caplog: pytest.LogCaptureFixture, source: Any
) -> None:
    log_all(caplog, DATA_LEVEL)
    reader = new_reader(source(MAGIC + MAGIC + GOOD + MAGIC + EMPTY))

    assert read_all(reader) == [(GOOD, False), (EMPTY, False), (b"", True)]
    # a repeated magic number is no data, and it is in every telegram
    assert not messages(caplog, DATA_LEVEL)


# frames from a recording of an inverter, 20230621.rec: the first is preceded
# by a doubled magic number, the second follows the first without one
REAL_FIRST = bytes.fromhex("0000ffff5e01feffffffba4c127380009532")
REAL_SECOND = bytes.fromhex("0000ffff0200ba4c1273feffffff9a031bf7")


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_takes_the_frames_of_a_doubled_magic_number(
    source: Any,
) -> None:
    reader = new_reader(source(MAGIC + MAGIC + REAL_FIRST + REAL_SECOND))

    assert read_all(reader) == [
        (REAL_FIRST, False),
        (REAL_SECOND, False),
        (b"", True),
    ]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_pushes_back_the_bytes_after_a_frame_that_are_not_a_frame(
    source: Any,
) -> None:
    reader = new_reader(source(MAGIC + GOOD + bytes(20) + MAGIC + EMPTY))

    assert read_all(reader) == [(GOOD, False), (EMPTY, False), (b"", True)]


@pytest.mark.parametrize("source", SOURCES)
def test_a_rejected_first_frame_is_an_empty_message_once_then_the_next(
    source: Any,
) -> None:
    # the empty message lets a caller that waits for a response go on, once
    reader = new_reader(source(MAGIC + corrupt(GOOD, 2, 0x01) + MAGIC + EMPTY))

    assert reader.read_msg() == (b"", False)
    assert reader.read_msg() == (EMPTY, False)
    assert reader.read_msg() == (b"", True)


def test_read_msg_on_a_pipe_reads_the_telegram_and_then_the_end() -> None:
    write_fd: int | None
    read_fd, write_fd = os.pipe()
    infile = os.fdopen(read_fd, "rb", buffering=0)
    try:
        os.write(write_fd, MAGIC + REAL_FIRST + REAL_SECOND)
        os.close(write_fd)
        write_fd = None
        results = read_all(new_reader(infile))
    finally:
        infile.close()
        if write_fd is not None:
            os.close(write_fd)

    assert results == [(REAL_FIRST, False), (REAL_SECOND, False), (b"", True)]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_pushes_back_a_frame_with_a_bad_checksum_after_a_frame(
    caplog: pytest.LogCaptureFixture, source: Any
) -> None:
    log_all(caplog, DATA_LEVEL)
    # a bad checksum, so the frame is pushed back
    broken = corrupt(GOOD, -1, 0x03)
    reader = new_reader(source(MAGIC + GOOD + broken + MAGIC + EMPTY))

    assert read_all(reader) == [(GOOD, False), (EMPTY, False), (b"", True)]
    assert "Discarding 21 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_reads_the_bytes_pushed_back_before_a_following_frame(
    source: Any,
) -> None:
    # A damaged frame whose data holds a frame. The bytes after that frame in
    # the data are pushed back, and a frame may follow them without a magic.
    inner = MAGIC + GOOD + b"\x00" * 4
    damaged = corrupt(frame(1, inner), -1, 0x03)
    reader = new_reader(source(MAGIC + damaged + MAGIC + EMPTY))

    assert read_all(reader) == [
        (damaged, False),
        (GOOD, False),
        (EMPTY, False),
        (b"", True),
    ]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_reports_the_end_of_a_file_inside_the_header(
    caplog: pytest.LogCaptureFixture, source: Any
) -> None:
    log_all(caplog, DATA_LEVEL)
    reader = new_reader(source(MAGIC + GOOD[:6]))

    assert read_all(reader) == [(b"", True)]

    assert "Discarding 6 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_records_everything_it_reads(source: Any) -> None:
    stream = MAGIC + GOOD + MAGIC + EMPTY
    recfile = io.BytesIO()

    read_all(new_reader(source(stream), recfile))

    assert recfile.getvalue() == stream


def test_read_msg_counts_the_messages_it_reads() -> None:
    reader = new_reader(make_file(MAGIC + GOOD))
    before = se.msg.MsgSeq.data_in

    reader.read_msg()
    reader.read_msg()

    assert se.msg.MsgSeq.data_in == before + 2


def test_read_msg_keeps_track_of_its_state() -> None:
    state: dict[str, Any] = {}

    read_all(new_reader(make_file(MAGIC + GOOD), state=state))

    assert state["lastByteRead"][1] == f"{GOOD[-1]:02x}"


def test_read_msg_logs_the_message_but_not_empty_ones(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog)
    reader = new_reader(make_file(MAGIC + GOOD))

    reader.read_msg()
    seq = se.msg.MsgSeq.data_in
    length = len(MAGIC + GOOD)
    assert messages(caplog, logging.DEBUG) == [
        f"<test> --> message: {seq} length: {length}"
    ]
    assert messages(caplog, RAW_LEVEL) == list(
        se.logutils.format_data(MAGIC + GOOD)
    )

    caplog.clear()
    assert reader.read_msg() == (b"", True)
    assert not messages(caplog, logging.DEBUG)


# --- the framer, without files -----------------------------------------------


def feed_in_pieces(stream: bytes, size: int) -> list[bytes]:
    """Return the frames of the stream, fed size bytes at a time."""
    framer = se.msg.Framer()
    frames = []
    for start in range(0, len(stream), size):
        framer.feed(stream[start : start + size])
        while (frame_read := framer.next_frame()) is not None:
            frames.append(frame_read)
    while (frame_read := framer.next_frame(eof=True)) is not None:
        frames.append(frame_read)
    return frames


LOST_BYTE = GOOD[:17] + GOOD[18:] + MAGIC[:1]
FRAMER_STREAMS = [
    pytest.param(
        MAGIC + GOOD + EMPTY + MAGIC + frame(3, b"\x09"),
        [GOOD, EMPTY, frame(3, b"\x09")],
        id="clean-telegram",
    ),
    pytest.param(
        MAGIC + MAGIC_IN_DATA + MAGIC + EMPTY,
        [MAGIC_IN_DATA, EMPTY],
        id="magic-in-data",
    ),
    pytest.param(
        MAGIC + ACK_PAIR + MAGIC + EMPTY,
        [ACK_FIRST, ACK_SECOND, EMPTY],
        id="frame-without-magic",
    ),
    pytest.param(b"junk" + MAGIC + GOOD, [GOOD], id="junk-before-magic"),
    pytest.param(
        MAGIC + MAGIC + GOOD + MAGIC + EMPTY,
        [GOOD, EMPTY],
        id="repeated-magic",
    ),
    pytest.param(
        MAGIC + GOOD[:17] + GOOD[18:] + MAGIC + EMPTY,
        [LOST_BYTE, EMPTY],
        id="lost-byte",
    ),
    pytest.param(
        MAGIC + corrupt(GOOD, -1, 0x03) + MAGIC + GOOD,
        [corrupt(GOOD, -1, 0x03), GOOD],
        id="bad-checksum",
    ),
    pytest.param(
        MAGIC + corrupt(GOOD, 0, 0x01) + MAGIC + EMPTY,
        [b"", EMPTY],
        id="damaged-length",
    ),
    pytest.param(
        MAGIC + GOOD + corrupt(GOOD, 0, 0x01) + MAGIC + EMPTY,
        [GOOD, EMPTY],
        id="damaged-length-after-a-frame",
    ),
    pytest.param(
        MAGIC + GOOD[:-3],
        [GOOD[:-3]],
        id="truncated-first-frame",
    ),
    pytest.param(
        MAGIC + GOOD + GOOD[:-3],
        [GOOD],
        id="truncated-last-frame",
    ),
]


@pytest.mark.parametrize(("stream", "expected"), FRAMER_STREAMS)
def test_the_framer_gives_the_same_frames_however_the_bytes_arrive(
    caplog: pytest.LogCaptureFixture, stream: bytes, expected: list[bytes]
) -> None:
    log_all(caplog, DATA_LEVEL)
    runs = []
    for size in (len(stream), 1, 7):
        caplog.clear()
        frames = feed_in_pieces(stream, size)
        runs.append((frames, messages(caplog, DATA_LEVEL)))

    whole, *pieces = runs
    assert whole[0] == expected
    assert pieces == [whole, whole]


def test_at_the_end_of_the_input_what_is_left_is_discarded_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)
    framer = se.msg.Framer()
    framer.feed(b"junk")

    assert framer.next_frame(eof=True) is None
    assert framer.next_frame(eof=True) is None

    assert messages(caplog, DATA_LEVEL) == [
        "Discarding 4 bytes before the magic number",
        *se.logutils.format_data(b"junk"),
    ]


def test_a_long_run_of_junk_gives_the_same_frames_fed_at_once_or_a_byte_at_a_time(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)
    stream = bytes(5000) + MAGIC + GOOD + MAGIC + EMPTY

    caplog.clear()
    whole = feed_in_pieces(stream, len(stream))
    whole_log = messages(caplog, DATA_LEVEL)
    caplog.clear()
    one_at_a_time = feed_in_pieces(stream, 1)

    assert whole == [GOOD, EMPTY]
    assert one_at_a_time == whole
    assert messages(caplog, DATA_LEVEL) == whole_log
    assert whole_log[0] == "Discarding 5000 bytes before the magic number"


def test_junk_without_a_magic_number_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(se.msg, "JUNK_BLOCK", 64)
    log_all(caplog, DATA_LEVEL)
    framer = se.msg.Framer()

    for _ in range(100):
        framer.feed(bytes(50))
        assert framer.next_frame() is None

    # all but the last block, and a cut off magic number, is discarded already
    discards = [m for m in messages(caplog, DATA_LEVEL) if "Discarding" in m]
    assert discards == ["Discarding 64 bytes before the magic number"] * (
        (100 * 50 - se.msg.MAGIC_LEN + 1) // 64
    )


def test_junk_longer_than_a_block_is_discarded_in_blocks(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(se.msg, "JUNK_BLOCK", 64)
    log_all(caplog, DATA_LEVEL)
    stream = bytes(150) + MAGIC + GOOD

    caplog.clear()
    whole = feed_in_pieces(stream, len(stream))
    whole_log = messages(caplog, DATA_LEVEL)
    caplog.clear()
    one_at_a_time = feed_in_pieces(stream, 1)

    assert whole == [GOOD]
    assert one_at_a_time == whole
    assert messages(caplog, DATA_LEVEL) == whole_log
    assert [line for line in whole_log if line.startswith("Discarding")] == [
        "Discarding 64 bytes before the magic number",
        "Discarding 64 bytes before the magic number",
        "Discarding 22 bytes before the magic number",
    ]


def test_a_magic_number_after_a_block_of_junk_is_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(se.msg, "JUNK_BLOCK", 64)
    framer = se.msg.Framer()
    framer.feed(bytes(70))
    assert framer.next_frame() is None

    framer.feed(MAGIC + GOOD)

    assert framer.next_frame() == GOOD


def test_a_later_frame_cut_off_in_its_header_does_not_delay_the_next() -> None:
    # its length is right, but its bytes are not waited for
    framer = se.msg.Framer()
    framer.feed(MAGIC + GOOD + frame(2, bytes(200))[:8] + MAGIC + EMPTY)

    assert framer.next_frame() == GOOD
    assert framer.next_frame() == EMPTY


def test_an_input_that_starts_with_a_frame_without_a_magic_number() -> None:
    # as when the reading starts halfway a telegram
    assert feed_in_pieces(GOOD + MAGIC + EMPTY, 7) == [EMPTY]


# --- reading recordings ------------------------------------------------------


def test_a_recording_is_read_whole_and_each_byte_is_recorded(
    golden: Callable[..., Any], sample: str
) -> None:
    data = golden("rec", sample).read_bytes()
    recfile = io.BytesIO()

    results = read_all(new_reader(make_file(data), recfile))

    # every byte read is recorded, and each frame is whole, or it is rejected
    assert recfile.getvalue() == data
    assert results[-1] == (b"", True)
    frames = [msg for msg, _ in results if msg]
    assert frames
    assert all(is_whole(msg) for msg in frames if validate_ok(msg))


def validate_ok(msg: bytes) -> bool:
    return se.msg.validate_msg(msg) != NOTHING


def test_recorded_messages_are_accepted_only_when_whole(
    golden: Callable[..., Any], sample: str
) -> None:
    data = golden("rec", sample).read_bytes()
    results = read_all(new_reader(make_file(data)))

    # The recording starts with a magic number, and the prefix may end inside
    # the last message.
    whole = [result[0] for result in results[:-1] if result[0]]

    assert whole
    for msg in whole:
        assert (se.msg.validate_msg(msg) != NOTHING) == is_whole(msg)


# --- reading the input -------------------------------------------------------


@pytest.mark.parametrize("record", [True, False])
def test_read_msg_treats_the_end_of_file_as_empty(
    caplog: pytest.LogCaptureFixture, *, record: bool
) -> None:
    caplog.set_level(logging.INFO, logger="se.msg")
    recfile = io.BytesIO() if record else None

    assert read_all(new_reader(make_file(), recfile)) == [(b"", True)]

    assert not messages(caplog, logging.INFO)
    if recfile is not None:
        assert recfile.getvalue() == b""


def test_read_msg_keeps_the_last_byte_read_at_the_end_of_file() -> None:
    state: dict[str, Any] = {}

    read_all(new_reader(make_file(b"\x12\x34"), state=state))

    assert state["lastByteRead"][1] == "34"


def test_read_msg_records_the_bytes_that_are_not_a_frame_once() -> None:
    state: dict[str, Any] = {}
    recfile = io.BytesIO()

    read_all(new_reader(make_file(b"abcdef"), recfile, state=state))

    assert recfile.getvalue() == b"abcdef"
    assert state["lastByteRead"][1] == "66"


def test_read_msg_returns_bytes_for_a_buffer_that_is_not_bytes() -> None:
    chunks = [bytearray(MAGIC + GOOD), b""]
    infile = types.SimpleNamespace(
        name="<test>", read=lambda _size: chunks.pop(0)
    )

    (msg, _eof) = new_reader(infile).read_msg()

    assert msg == GOOD
    assert type(msg) is bytes


def test_read_msg_raises_a_read_error_instead_of_ending_the_data() -> None:
    def read(_size: int) -> None:
        msg = "disk on fire"
        raise OSError(msg)

    infile = types.SimpleNamespace(name="<test>", read=read)

    with pytest.raises(OSError, match="disk on fire"):
        new_reader(infile).read_msg()


def test_read_msg_raises_a_failing_record_file_instead_of_ending_the_data() -> (
    None
):
    class Failing(io.BytesIO):
        def write(self, _data: bytes) -> None:  # type: ignore[override]  # it only raises
            msg = "no space left"
            raise OSError(msg)

    with pytest.raises(OSError, match="no space left"):
        new_reader(make_file(b"abc"), Failing()).read_msg()


def test_read_msg_does_not_wait_when_following_and_data_is_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def sleep(_seconds: float) -> None:
        pytest.fail("should not sleep")

    monkeypatch.setattr(time, "sleep", sleep)

    reader = new_reader(make_file(MAGIC + GOOD), following=True)

    assert reader.read_msg() == (GOOD, False)


def test_read_msg_does_not_wait_when_not_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def sleep(_seconds: float) -> None:
        pytest.fail("should not sleep")

    monkeypatch.setattr(time, "sleep", sleep)

    assert new_reader(make_file()).read_msg() == (b"", True)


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

    (msg, eof) = new_reader(outfile).read_msg()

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

    reader = new_reader(infile, following=True)

    assert reader.read_msg() == (GOOD, False)
    assert sleeps == [se.msg.SLEEP_INTERVAL]


def test_read_msg_asks_for_the_bytes_waiting_when_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serial = SerialFake(b"")

    def sleep(_seconds: float) -> None:
        serial.data = MAGIC + GOOD

    monkeypatch.setattr(time, "sleep", sleep)

    assert new_reader(serial, following=True).read_msg() == (GOOD, False)
    assert serial.asked == [1, len(MAGIC + GOOD)]


def test_read_msg_waits_for_the_body_when_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infile = make_file(MAGIC + GOOD[:16])
    sleeps = append_on_sleep(monkeypatch, infile, GOOD[16:])

    reader = new_reader(infile, following=True)

    assert reader.read_msg() == (GOOD, False)
    assert sleeps == [se.msg.SLEEP_INTERVAL]


def test_read_msg_waits_for_the_next_frame_after_junk_when_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infile = make_file(b"abc")
    sleeps = append_on_sleep(monkeypatch, infile, MAGIC + GOOD)

    reader = new_reader(infile, following=True)

    assert reader.read_msg() == (GOOD, False)
    assert sleeps == [se.msg.SLEEP_INTERVAL]


def test_read_msg_waits_for_the_next_frame_of_a_telegram_when_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infile = make_file(MAGIC + GOOD)
    sleeps = append_on_sleep(monkeypatch, infile, EMPTY)

    reader = new_reader(infile, following=True)

    # the next frame follows the first at once, so it is waited for
    assert reader.read_msg() == (GOOD, False)
    assert reader.read_msg() == (EMPTY, False)
    assert sleeps == [se.msg.SLEEP_INTERVAL]


def test_following_a_growing_file_records_each_byte_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infile = make_file(MAGIC + GOOD[:16])
    recfile = io.BytesIO()
    append_on_sleep(monkeypatch, infile, GOOD[16:])

    reader = new_reader(infile, recfile, following=True)

    assert reader.read_msg() == (GOOD, False)
    assert recfile.getvalue() == MAGIC + GOOD


# --- long messages and short messages ----------------------------------------


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_reads_a_body_longer_than_32767_bytes(source: Any) -> None:
    big = frame(5, bytes(0x9000))
    reader = new_reader(source(MAGIC + big + MAGIC + EMPTY))

    assert read_all(reader) == [(big, False), (EMPTY, False), (b"", True)]
