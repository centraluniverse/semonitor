import io
import logging
import os
import struct
import time
import types
from typing import TYPE_CHECKING, Any

import pytest

import se.commands
import se.data
import se.dataparams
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
    repair: tuple[Any, ...] = (),
    following: bool = False,
) -> se.msg.MsgReader:
    if state is None:
        state = {}
    return se.msg.MsgReader(
        infile, recfile, run_mode(following=following), state, repair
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


# --- repairing the checksum --------------------------------------------------

# the checksum repairs, the data level is tested on its own
CRC_ONLY = ("crc",)


# Frames of no data from a recording, whose checksum has one bit wrong. index
# and mask give the byte of the checksum and the bit, as passed to corrupt.
# direction is the repair: a bit received as 1 is cleared, and a bit received
# as 0 is set.
FAMILY_FROM = 0x73124CBA
FAMILY_TO = 0xFFFFFFFE
FAMILY_FUNCTION = 0x039A
WRONG_BIT = [
    pytest.param(
        bytes.fromhex("0000ffffef01ba4c1273feffffff9a038adb"),
        -1,
        0x80,
        "1->0",
        id="hi-7",
    ),
    pytest.param(
        bytes.fromhex("0000ffff1400ba4c1273feffffff9a0351ff"),
        -1,
        0x40,
        "1->0",
        id="hi-6",
    ),
    pytest.param(
        bytes.fromhex("0000ffff4b86ba4c1273feffffff9a036afc"),
        -1,
        0x20,
        "1->0",
        id="hi-5",
    ),
    pytest.param(
        bytes.fromhex("0000ffff4803ba4c1273feffffff9a036bfa"),
        -1,
        0x10,
        "1->0",
        id="hi-4",
    ),
    pytest.param(
        bytes.fromhex("0000ffffd54aba4c1273feffffff9a03b06f"),
        -1,
        0x08,
        "1->0",
        id="hi-3",
    ),
    pytest.param(
        bytes.fromhex("0000ffffb101ba4c1273feffffff9a03bfb6"),
        -1,
        0x04,
        "1->0",
        id="hi-2",
    ),
    pytest.param(
        bytes.fromhex("0000ffff5f07ba4c1273feffffff9a03d493"),
        -1,
        0x02,
        "1->0",
        id="hi-1",
    ),
    pytest.param(
        bytes.fromhex("0000ffff18ccba4c1273feffffff9a037dbf"),
        -1,
        0x01,
        "1->0",
        id="hi-0",
    ),
    pytest.param(
        bytes.fromhex("0000ffff7febba4c1273feffffff9a03fdbf"),
        -2,
        0x10,
        "1->0",
        id="lo-4",
    ),
    pytest.param(
        bytes.fromhex("0000ffffa06eba4c1273feffffff9a037b12"),
        -1,
        0x08,
        "0->1",
        id="set-hi-3",
    ),
]
FRAMES_WITH_ONE_BIT_WRONG = [
    pytest.param(p.values[0], id=p.id) for p in WRONG_BIT
]
# A frame of the family with more than one bit wrong, not repaired.
UNREPAIRABLE = bytes.fromhex("0000ffffa200ba4c1273feffffff9a037df7")


def repaired_seq(frame_bytes: bytes) -> int:
    return int(struct.unpack_from("<H", frame_bytes, 4)[0])


def checksum_bit(index: int, mask: int) -> int:
    # the checksum is little endian, so the last byte is its high byte
    return (8 if index == -1 else 0) + mask.bit_length() - 1


@pytest.mark.parametrize("parse", [se.msg.parse_msg, se.msg.validate_msg])
@pytest.mark.parametrize(("rx", "index", "mask", "direction"), WRONG_BIT)
def test_a_checksum_with_one_bit_wrong_is_repaired(
    caplog: pytest.LogCaptureFixture,
    parse: Callable[..., Any],
    rx: bytes,
    index: int,
    mask: int,
    direction: str,
) -> None:
    seq = repaired_seq(rx)
    expected = corrupt(rx, index, mask)  # the frame as it was sent

    assert parse(rx, CRC_ONLY) == (
        seq,
        FAMILY_FROM,
        FAMILY_TO,
        FAMILY_FUNCTION,
        b"",
    )

    assert (
        se.msg.format_msg(seq, FAMILY_FROM, FAMILY_TO, FAMILY_FUNCTION)
        == expected
    )
    (logged,) = messages(caplog, logging.WARNING)
    assert logged.startswith(f"Repaired frame seq {seq} ")
    assert f"checksum bit {checksum_bit(index, mask)} {direction}, " in logged


@pytest.mark.parametrize("rx", FRAMES_WITH_ONE_BIT_WRONG)
def test_a_checksum_is_not_repaired_unless_the_repair_is_enabled(
    caplog: pytest.LogCaptureFixture, rx: bytes
) -> None:
    assert se.msg.parse_msg(rx) == NOTHING

    assert not messages(caplog, logging.WARNING)
    (logged,) = messages(caplog, logging.ERROR)
    assert logged.startswith("Checksum error.")


@pytest.mark.parametrize(
    ("checksum", "calcsum"),
    [
        pytest.param(0x1234, 0x1234, id="no-bit"),
        pytest.param(0x0003, 0x0000, id="two-bits"),
    ],
)
def test_a_checksum_without_one_bit_wrong_has_no_fault(
    checksum: int, calcsum: int
) -> None:
    assert se.msg.find_fault(checksum, calcsum, 0, len(GOOD)) is None


@pytest.mark.parametrize(
    ("checksum", "calcsum", "fault"),
    [
        pytest.param(0x0001, 0x0000, ("crc", None, 0x0001, "1->0"), id="lost"),
        pytest.param(
            0x0000, 0x8000, ("crc", None, 0x8000, "0->1"), id="gained"
        ),
    ],
)
def test_find_fault_gives_the_checksum_bit_and_its_direction(
    checksum: int, calcsum: int, fault: tuple[str, None, int, str]
) -> None:
    found = se.msg.find_fault(checksum, calcsum, 0, len(GOOD))

    assert found == se.msg.Fault(*fault)


# frames of 4095 bytes are within REPAIR_MAX_BITS, 4096 bytes are not
@pytest.mark.parametrize(
    ("data_len", "repaired"),
    [
        pytest.param(4095 - 18, True, id="at-the-limit"),
        pytest.param(4096 - 18, False, id="above"),
    ],
)
def test_a_frame_is_repaired_only_within_the_limit(
    data_len: int, *, repaired: bool
) -> None:
    rx = bytes(
        corrupt(
            se.msg.format_msg(
                1, FAMILY_FROM, FAMILY_TO, FAMILY_FUNCTION, bytes(data_len)
            ),
            -1,
            0x01,
        )
    )

    assert (se.msg.parse_msg(rx, CRC_ONLY) != NOTHING) == repaired


@pytest.mark.parametrize(
    "flips",
    [
        pytest.param([(-1, 0x03)], id="two-bits-high"),
        pytest.param([(-2, 0x81)], id="two-bits-low"),
        pytest.param([(-1, 0x01), (-2, 0x01)], id="one-bit-in-each-byte"),
    ],
)
def test_a_checksum_with_more_than_one_bit_wrong_is_not_repaired(
    caplog: pytest.LogCaptureFixture, flips: list[tuple[int, int]]
) -> None:
    rx = bytes(se.msg.format_msg(1, FAMILY_FROM, FAMILY_TO, FAMILY_FUNCTION))
    for index, mask in flips:
        rx = corrupt(rx, index, mask)

    assert se.msg.parse_msg(rx, CRC_ONLY) == NOTHING

    assert not messages(caplog, logging.WARNING)


def test_a_frame_with_unexplained_bits_is_not_repaired(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert se.msg.parse_msg(UNREPAIRABLE, CRC_ONLY) == NOTHING

    assert not messages(caplog, logging.WARNING)
    (logged,) = messages(caplog, logging.ERROR)
    assert logged.startswith("Checksum error.")


@pytest.mark.parametrize(
    ("msg", "index", "mask"),
    [
        pytest.param(GOOD, 17, 0x04, id="data"),
        pytest.param(GOOD, 4, 0x04, id="sequence"),
        pytest.param(GOOD, 8, 0x04, id="source"),
    ],
)
def test_a_damaged_frame_other_than_its_checksum_is_not_repaired(
    caplog: pytest.LogCaptureFixture, msg: bytes, index: int, mask: int
) -> None:
    rx = corrupt(msg, index, mask)

    assert se.msg.parse_msg(rx, CRC_ONLY) == NOTHING

    assert not messages(caplog, logging.WARNING)


@pytest.mark.parametrize("rx", FRAMES_WITH_ONE_BIT_WRONG[:1])
def test_a_checksum_is_not_repaired_when_the_message_is_longer(
    caplog: pytest.LogCaptureFixture, rx: bytes
) -> None:
    longer = rx + b"\x00"

    assert se.msg.parse_msg(longer, CRC_ONLY) == NOTHING

    assert not messages(caplog, logging.WARNING)


def test_payload_bit_flips_are_never_repaired() -> None:
    msg = frame(1, bytes(range(1, 65)))
    payload = [(16 + i // 8, 1 << i % 8) for i in range(8 * 64)]
    checksum = [(-2, 1 << k) for k in range(8)] + [
        (-1, 1 << k) for k in range(8)
    ]
    # every single payload bit, pairs of them, and a payload bit with a CRC bit
    flips = [[flip] for flip in payload]
    flips += [
        [payload[i], payload[j]]
        for i in range(len(payload))
        for j in (i + 1, i + 2, i + 3, i + 97)
        if j < len(payload)
    ]
    flips += [[flip, bit] for flip in payload for bit in checksum]

    for flip in flips:
        rx = msg
        for index, mask in flip:
            rx = corrupt(rx, index, mask)
        assert se.msg.validate_msg(rx, CRC_ONLY) == NOTHING


# --- repairing a bit of the header or data -----------------------------------

# A bit of the sequence, addresses, function or data. The data level implies
# the checksum level, so it is tested on its own too.
DATA_ONLY = ("data",)
DATA_FRAMES = [
    pytest.param(frame(1, bytes(range(64))), id="data"),
    pytest.param(frame(3), id="no-data"),
]


def inverter_frame(pmax: float, vac: float = 230.0) -> bytes:
    """Return a performance data frame with one inverter of these values."""
    values = [0 if c == "L" else 0.0 for c in se.dataparams.INV_IN_FMT[1:]]
    # values in range of the other fields, by index in INV_IN_FMT
    for index, value in {2: 300, 6: vac, 7: 5.0, 8: 50.0, 11: 350.0}.items():
        values[index] = value
    values[18] = pmax  # Pmax
    dev = struct.pack(se.dataparams.INV_IN_FMT, *values)
    data = (
        struct.pack("<HLH", se.data.DEVICE_INVERTER, 0x73124CBA, len(dev)) + dev
    )
    return frame(1, data, function=se.commands.PROT_CMD_SERVER_POST_DATA)


IN_RANGE = inverter_frame(5000.0)
OUT_OF_RANGE = inverter_frame(6.9513e34)


@pytest.mark.parametrize("index", [-2, -1])
def test_a_repaired_checksum_with_values_out_of_range_is_rejected(
    caplog: pytest.LogCaptureFixture, index: int
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    for bit in range(8):
        rx = corrupt(OUT_OF_RANGE, index, 1 << bit)
        assert se.msg.parse_msg(rx, CRC_ONLY) == NOTHING
    assert "Repaired frame has values out of range" in caplog.text


@pytest.mark.parametrize("levels", [CRC_ONLY, DATA_ONLY])
def test_a_repaired_frame_with_values_in_range_is_accepted(
    levels: tuple[str],
) -> None:
    rx = corrupt(IN_RANGE, -1, 0x01)

    assert se.msg.parse_msg(rx, levels) == se.msg.validate_msg(IN_RANGE)


def test_a_repaired_data_bit_with_values_out_of_range_is_rejected() -> None:
    for index, mask in covered_bits(OUT_OF_RANGE):
        rx = corrupt(OUT_OF_RANGE, index, mask)
        assert se.msg.parse_msg(rx, DATA_ONLY) == NOTHING


OUT_OF_RANGE_ERROR = (
    "Repaired frame has values out of range: "
    "inverter 73124CBA Vac=9000.0, inverter 73124CBA Pmax=20000.0"
)


@pytest.mark.parametrize(
    ("index", "levels"), [(-1, ("crc",)), (0, ("length",))]
)
def test_all_the_values_out_of_range_of_a_repaired_frame_are_logged(
    caplog: pytest.LogCaptureFixture, index: int, levels: tuple[str]
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    rx = corrupt(inverter_frame(20000.0, vac=9000.0), index, 0x01)

    assert se.msg.parse_msg(rx, levels) == NOTHING

    assert messages(caplog, logging.ERROR) == [OUT_OF_RANGE_ERROR]


def test_a_repair_with_values_out_of_range_is_counted_as_such() -> None:
    se.msg.TALLY.take_summary()

    se.msg.parse_msg(corrupt(OUT_OF_RANGE, -1, 0x01), CRC_ONLY)

    assert se.msg.TALLY.take_summary() == (
        logging.ERROR,
        (
            "1 messages rejected (0 look repairable with -R crc, 0 with -R data, "
            "0 with -R length), 0 repaired at level crc, 0 at level data, "
            "0 at level length, 1 with values out of range"
        ),
    )


def test_a_data_frame_that_does_not_decode_is_rejected_when_repaired(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    data = (
        struct.pack("<HLH", se.data.DEVICE_INVERTER, 0x73124CBA, 500) + b"\x00"
    )
    msg = frame(1, data, function=se.commands.PROT_CMD_SERVER_POST_DATA)

    assert se.msg.parse_msg(corrupt(msg, -1, 0x01), CRC_ONLY) == NOTHING
    assert messages(caplog, logging.ERROR) == [
        "Repaired frame has values out of range: frame - data=undecodable"
    ]


def covered_bits(msg: bytes) -> list[tuple[int, int]]:
    """Return the bits of the sequence, addresses, function and data of msg."""
    return [
        (index, 1 << bit)
        for index in range(4, len(msg) - 2)
        for bit in range(8)
    ]


@pytest.mark.parametrize("levels", [se.msg.REPAIR_LEVELS, DATA_ONLY])
@pytest.mark.parametrize("msg", DATA_FRAMES)
def test_a_bit_of_the_header_or_data_is_repaired(
    caplog: pytest.LogCaptureFixture, msg: bytes, levels: tuple[Any, ...]
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    expected = se.msg.validate_msg(msg)
    assert expected != NOTHING

    for index, mask in covered_bits(msg):
        caplog.clear()
        rx = corrupt(msg, index, mask)

        assert se.msg.parse_msg(rx, levels) == expected
        (logged,) = messages(caplog, logging.WARNING)
        assert f"frame byte {index} bit {mask.bit_length() - 1}," in logged


@pytest.mark.parametrize("levels", [CRC_ONLY, DATA_ONLY])
@pytest.mark.parametrize("msg", DATA_FRAMES)
def test_a_checksum_bit_is_repaired_by_the_data_level_too(
    msg: bytes, levels: tuple[str]
) -> None:
    expected = se.msg.validate_msg(msg)

    for index in (-2, -1):
        for bit in range(8):
            rx = corrupt(msg, index, 1 << bit)
            assert se.msg.parse_msg(rx, levels) == expected


@pytest.mark.parametrize("levels", [CRC_ONLY, ()])
@pytest.mark.parametrize("msg", DATA_FRAMES)
def test_a_bit_of_the_header_or_data_is_not_repaired_without_its_level(
    msg: bytes, levels: tuple[Any, ...]
) -> None:
    for index, mask in covered_bits(msg):
        assert se.msg.parse_msg(corrupt(msg, index, mask), levels) == NOTHING


def test_a_pair_of_bits_of_the_header_or_data_is_not_repaired(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    msg = frame(1, bytes(range(4)))
    bits = covered_bits(msg)

    for pos, (index, mask) in enumerate(bits):
        for other, other_mask in bits[pos + 1 :]:
            rx = corrupt(corrupt(msg, index, mask), other, other_mask)
            assert se.msg.parse_msg(rx, se.msg.REPAIR_LEVELS) == NOTHING

    assert not messages(caplog, logging.WARNING)


@pytest.mark.parametrize("stride", [1, 8, 63])
def test_a_pair_of_bits_of_a_long_frame_is_not_repaired(
    caplog: pytest.LogCaptureFixture, stride: int
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    msg = frame(1, bytes(range(64)))
    bits = covered_bits(msg)

    for pos in range(len(bits) - stride):
        (index, mask) = bits[pos]
        (other, other_mask) = bits[pos + stride]
        rx = corrupt(corrupt(msg, index, mask), other, other_mask)
        assert se.msg.parse_msg(rx, se.msg.REPAIR_LEVELS) == NOTHING

    assert not messages(caplog, logging.WARNING)


@pytest.mark.parametrize(
    ("data_len", "repaired"),
    [
        pytest.param(4077, True, id="at-the-limit"),
        pytest.param(4078, False, id="above"),
    ],
)
def test_a_data_frame_is_repaired_only_within_the_limit(
    data_len: int, *, repaired: bool
) -> None:
    rx = corrupt(frame(1, bytes(data_len)), 20, 0x01)

    assert (se.msg.parse_msg(rx, se.msg.REPAIR_LEVELS) != NOTHING) == repaired


def test_a_frame_with_trailing_bytes_is_not_repaired_in_its_data() -> None:
    rx = corrupt(frame(1, bytes(range(4))), 20, 0x01) + b"\x00"

    assert se.msg.parse_msg(rx, se.msg.REPAIR_LEVELS) == NOTHING


@pytest.mark.parametrize("msg", DATA_FRAMES)
def test_a_length_field_is_repaired_only_with_the_length_level(
    msg: bytes,
) -> None:
    expected = se.msg.parse_msg(msg)
    for index in range(4):
        for bit in range(8):
            rx = corrupt(msg, index, 1 << bit)
            assert se.msg.parse_msg(rx, se.msg.REPAIR_LEVELS) == expected
            assert se.msg.parse_msg(rx, DATA_ONLY) == NOTHING
            assert se.msg.parse_msg(rx, CRC_ONLY) == NOTHING


# --- saying when a frame looks repairable ------------------------------------


def test_a_checksum_bit_that_looks_repairable_is_named_with_its_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    rx = corrupt(GOOD, -1, 0x80)
    direction = "1->0" if rx[-1] & 0x80 else "0->1"

    assert se.msg.parse_msg(rx) == NOTHING

    (logged,) = messages(caplog, logging.ERROR)
    assert logged.startswith("Checksum error.")
    assert logged.endswith(
        f", looks repairable with -R crc: checksum bit 15 {direction}"
    )


@pytest.mark.parametrize("levels", [(), CRC_ONLY])
def test_a_covered_bit_that_looks_repairable_is_named_with_the_data_level(
    caplog: pytest.LogCaptureFixture, levels: tuple[Any, ...]
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")

    assert se.msg.parse_msg(corrupt(GOOD, 17, 0x04), levels) == NOTHING

    (logged,) = messages(caplog, logging.ERROR)
    assert logged.endswith(
        ", looks repairable with -R data: frame byte 17 bit 2"
    )


@pytest.mark.parametrize(
    "rx",
    [
        pytest.param(corrupt(corrupt(GOOD, 17, 1), 18, 1), id="two-bits"),
        pytest.param(corrupt(GOOD, 17, 4) + b"\x00", id="trailing-byte"),
        pytest.param(
            corrupt(frame(1, bytes(4078)), 20, 1), id="over-the-limit"
        ),
    ],
)
def test_a_frame_that_is_not_repairable_has_no_hint(
    caplog: pytest.LogCaptureFixture, rx: bytes
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")

    assert se.msg.parse_msg(rx, se.msg.REPAIR_LEVELS) == NOTHING

    assert not [m for m in messages(caplog, logging.ERROR) if "looks" in m]


def test_a_repairable_frame_is_repaired_without_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")

    assert se.msg.parse_msg(
        corrupt(GOOD, 17, 0x04), DATA_ONLY
    ) == se.msg.parse_msg(GOOD)

    assert not messages(caplog, logging.ERROR)
    (logged,) = messages(caplog, logging.WARNING)
    assert "frame byte 17 bit 2, checksum" in logged


# --- the parts of a frame ----------------------------------------------------


@pytest.mark.parametrize("length", [se.msg.frame_length, se.msg.framed_length])
@pytest.mark.parametrize("size", [0, 15, 17])
def test_a_frame_cut_short_has_no_length(
    length: Callable[..., Any], size: int
) -> None:
    assert length(GOOD[:size]) is None


def test_the_shortest_frame_is_framed_with_one_bit_wrong() -> None:
    assert se.msg.framed_length(corrupt(EMPTY, -1, 0x01)) == len(EMPTY)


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


def test_each_byte_of_the_crc_input_has_its_byte_in_the_frame() -> None:
    # big endian in the CRC input and little endian in the frame, then the data
    assert [se.msg.crc_frame_byte(index) for index in range(14)] == [
        *(5, 4),
        *(9, 8, 7, 6),
        *(13, 12, 11, 10),
        *(15, 14),
        *(16, 17),
    ]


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
    assert se.msg.TALLY.take_summary()[1].startswith("1 messages rejected")  # type: ignore[index]  # fails if there is no summary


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
def test_a_magic_number_in_the_data_of_a_damaged_frame_does_not_end_it(
    source: Any,
) -> None:
    # the data holds a magic number and a frame; the checksum has one bit
    # wrong, so the frame is kept whole and not split at the magic number
    data = bytes(range(20)) + MAGIC + bytes(range(20))
    damaged = corrupt(frame(3, data), -1, 0x01)
    reader = new_reader(source(MAGIC + damaged + MAGIC + EMPTY))

    assert read_all(reader) == [(damaged, False), (EMPTY, False), (b"", True)]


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

    # the bytes are not a frame: they are discarded, and counted as rejected
    assert "Discarding 2 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )
    assert se.msg.TALLY.take_summary()[1].startswith("1 messages rejected")  # type: ignore[index]  # fails if there is no summary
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
def test_read_msg_rejects_a_bad_inverse_length_that_looks_repairable(
    caplog: pytest.LogCaptureFixture, source: Any
) -> None:
    log_all(caplog, logging.ERROR)
    damaged = corrupt(GOOD, 2, 0x01)
    reader = new_reader(source(MAGIC + damaged + MAGIC + EMPTY))

    assert read_all(reader) == [(b"", False), (EMPTY, False), (b"", True)]
    (logged,) = messages(caplog, logging.ERROR)
    assert logged == (
        inverse_mismatch(damaged)
        + ", looks repairable with -R length: length 3"
    )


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


def test_a_bit_repaired_frame_with_a_magic_in_its_data_keeps_the_next_frame() -> (
    None
):
    # one bit wrong in a frame whose data holds a frame: it is explained by
    # its checksum, so the frame that follows needs no magic number and is
    # kept, and the frame in the data is not taken from the pushed back bytes
    inner = frame(7, b"\x0a")
    damaged = corrupt(frame(1, MAGIC + inner), -1, 0x01)
    follower = frame(3, b"\x09")
    infile = make_file(MAGIC + damaged + follower + MAGIC + EMPTY)

    results = read_all(new_reader(infile))

    assert [msg for msg, _ in results[:2]] == [damaged, follower]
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
    assert se.msg.TALLY.take_summary()[1].startswith("1 messages rejected")  # type: ignore[index]  # fails if there is no summary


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
    assert not se.msg.TALLY.take_summary()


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


def frame_ending_in_a_magic_prefix() -> bytes:
    """
    Return a frame whose checksum is one bit wrong, and ends in 0x12.

    The last byte of the frame is the high byte of the checksum, so the
    checksum is the calculated one with bit 0 flipped, and its high byte is
    0x12, the start of the magic number.
    """
    for seq in range(1, 0x10000):
        good = frame(seq)
        (checksum,) = struct.unpack("<H", good[-2:])
        if checksum >> 8 == 0x12:
            return good[:-2] + struct.pack("<H", checksum ^ 0x0001)
    msg = "no frame ends in 0x12"
    raise AssertionError(msg)


def test_a_frame_explained_by_a_bit_that_ends_in_a_magic_prefix_is_not_framed() -> (
    None
):
    # the frame may be cut short by the next magic number, so it is pushed
    # back, and the magic number is found, instead of the next frame following
    bad = frame_ending_in_a_magic_prefix()
    assert se.msg.frame_length(bad) is None
    assert se.msg.framed_length(bad) is None
    reader = new_reader(make_file(MAGIC + bad + MAGIC + EMPTY))

    assert read_all(reader) == [(bad, False), (EMPTY, False), (b"", True)]


@pytest.mark.parametrize("source", SOURCES)
def test_read_msg_pushes_back_a_frame_with_a_bad_checksum_after_a_frame(
    caplog: pytest.LogCaptureFixture, source: Any
) -> None:
    log_all(caplog, DATA_LEVEL)
    # two bits wrong: not explained by one bit, so the frame is pushed back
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

LENGTH_ONLY_REPAIR = ("length",)


def feed_in_pieces(
    stream: bytes, size: int, repair: tuple[Any, ...]
) -> list[bytes]:
    """Return the frames of the stream, fed size bytes at a time."""
    framer = se.msg.Framer(repair)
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
        (),
        id="clean-telegram",
    ),
    pytest.param(
        MAGIC + MAGIC_IN_DATA + MAGIC + EMPTY,
        [MAGIC_IN_DATA, EMPTY],
        (),
        id="magic-in-data",
    ),
    pytest.param(
        MAGIC + ACK_PAIR + MAGIC + EMPTY,
        [ACK_FIRST, ACK_SECOND, EMPTY],
        (),
        id="frame-without-magic",
    ),
    pytest.param(b"junk" + MAGIC + GOOD, [GOOD], (), id="junk-before-magic"),
    pytest.param(
        MAGIC + MAGIC + GOOD + MAGIC + EMPTY,
        [GOOD, EMPTY],
        (),
        id="repeated-magic",
    ),
    pytest.param(
        MAGIC + GOOD[:17] + GOOD[18:] + MAGIC + EMPTY,
        [LOST_BYTE, EMPTY],
        (),
        id="lost-byte",
    ),
    pytest.param(
        MAGIC + corrupt(GOOD, -1, 0x03) + MAGIC + GOOD,
        [corrupt(GOOD, -1, 0x03), GOOD],
        (),
        id="bad-checksum",
    ),
    pytest.param(
        MAGIC + corrupt(GOOD, 0, 0x01) + MAGIC + EMPTY,
        [GOOD, EMPTY],
        LENGTH_ONLY_REPAIR,
        id="damaged-length",
    ),
    pytest.param(
        MAGIC + GOOD + corrupt(GOOD, 0, 0x01) + MAGIC + EMPTY,
        [GOOD, GOOD, EMPTY],
        LENGTH_ONLY_REPAIR,
        id="damaged-length-after-usable-frame",
    ),
    pytest.param(
        MAGIC + GOOD[:-3],
        [GOOD[:-3]],
        (),
        id="truncated-first-frame",
    ),
    pytest.param(
        MAGIC + GOOD + GOOD[:-3],
        [GOOD],
        (),
        id="truncated-last-frame",
    ),
]


@pytest.mark.parametrize(("stream", "expected", "repair"), FRAMER_STREAMS)
def test_the_framer_gives_the_same_frames_however_the_bytes_arrive(
    caplog: pytest.LogCaptureFixture,
    stream: bytes,
    expected: list[bytes],
    repair: tuple[Any, ...],
) -> None:
    log_all(caplog, DATA_LEVEL)
    runs = []
    for size in (len(stream), 1, 7):
        caplog.clear()
        se.msg.TALLY.take_summary()
        frames = feed_in_pieces(stream, size, repair)
        runs.append(
            (
                frames,
                messages(caplog, DATA_LEVEL),
                se.msg.TALLY.take_summary(),
            )
        )

    whole, *pieces = runs
    assert whole[0] == expected
    assert pieces == [whole, whole]


def test_a_damaged_length_waits_for_the_longest_candidate_length_when_it_can() -> (
    None
):
    rx = corrupt(GOOD, 0, 0x01)  # the longest length is 21, the frame's own
    framer = se.msg.Framer(LENGTH_ONLY_REPAIR)
    framer.feed(MAGIC + rx[:-1])

    assert framer.next_frame() is None
    assert framer.optional

    framer.feed(rx[-1:])

    assert framer.next_frame() == GOOD
    assert not framer.optional


def test_a_damaged_length_decides_with_the_bytes_there_when_starved() -> None:
    rx = corrupt(GOOD, 0, 0x01)
    framer = se.msg.Framer(LENGTH_ONLY_REPAIR)
    framer.feed(MAGIC + rx[:-1])
    assert framer.next_frame() is None
    assert framer.optional

    # the last byte did not arrive: the frame is rejected, not repaired
    assert framer.next_frame(starved=True) == b""
    assert not framer.optional
    framer.feed(MAGIC + EMPTY)
    assert framer.next_frame() == EMPTY


def test_a_damaged_length_decides_with_the_bytes_there_at_the_end() -> None:
    rx = corrupt(GOOD, 0, 0x01)
    framer = se.msg.Framer(LENGTH_ONLY_REPAIR)
    framer.feed(MAGIC + rx[:-1])
    assert framer.next_frame() is None
    assert framer.optional

    # at the end of the input the bytes there are used, and it is rejected
    assert framer.next_frame(eof=True) == b""
    assert framer.next_frame(eof=True) is None
    assert not framer.optional


@pytest.mark.parametrize(
    "stream",
    [
        pytest.param(b"junk", id="no-magic-number"),
        pytest.param(MAGIC + GOOD[:10], id="header-cut-short"),
        pytest.param(MAGIC + GOOD[:17], id="body-not-yet-read"),
        pytest.param(MAGIC + GOOD + GOOD[:10], id="next-frame-not-yet-read"),
    ],
)
def test_the_framer_is_not_optional_while_it_waits_for_needed_bytes(
    stream: bytes,
) -> None:
    framer = se.msg.Framer(LENGTH_ONLY_REPAIR)
    framer.feed(stream)

    frames = [framer.next_frame(), framer.next_frame()]

    assert frames in ([None, None], [GOOD, None])
    assert not framer.optional


def test_at_the_end_of_the_input_what_is_left_is_discarded_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)
    se.msg.TALLY.take_summary()
    framer = se.msg.Framer()
    framer.feed(b"junk")

    assert framer.next_frame(eof=True) is None
    assert framer.next_frame(eof=True) is None

    assert messages(caplog, DATA_LEVEL) == [
        "Discarding 4 bytes before the magic number",
        *se.logutils.format_data(b"junk"),
    ]
    assert se.msg.TALLY.take_summary()[1].startswith("1 messages rejected")  # type: ignore[index]  # fails if there is no summary


def test_a_long_run_of_junk_gives_the_same_frames_fed_at_once_or_a_byte_at_a_time(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)
    se.msg.TALLY.take_summary()
    stream = bytes(5000) + MAGIC + GOOD + MAGIC + EMPTY

    caplog.clear()
    whole = feed_in_pieces(stream, len(stream), ())
    whole_log = messages(caplog, DATA_LEVEL)
    caplog.clear()
    one_at_a_time = feed_in_pieces(stream, 1, ())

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


def test_junk_longer_than_a_block_is_discarded_in_blocks_and_counted_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(se.msg, "JUNK_BLOCK", 64)
    log_all(caplog, DATA_LEVEL)
    se.msg.TALLY.take_summary()
    stream = bytes(150) + MAGIC + GOOD

    caplog.clear()
    whole = feed_in_pieces(stream, len(stream), ())
    whole_log = messages(caplog, DATA_LEVEL)
    whole_summary = se.msg.TALLY.take_summary()
    caplog.clear()
    one_at_a_time = feed_in_pieces(stream, 1, ())

    assert whole == [GOOD]
    assert one_at_a_time == whole
    assert messages(caplog, DATA_LEVEL) == whole_log
    assert [line for line in whole_log if line.startswith("Discarding")] == [
        "Discarding 64 bytes before the magic number",
        "Discarding 64 bytes before the magic number",
        "Discarding 22 bytes before the magic number",
    ]
    assert whole_summary[1].startswith("1 messages rejected")  # type: ignore[index]  # fails if there is no summary
    assert se.msg.TALLY.take_summary()[1].startswith("1 messages rejected")  # type: ignore[index]  # fails if there is no summary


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
    assert feed_in_pieces(GOOD + MAGIC + EMPTY, 7, ()) == [EMPTY]


def test_the_bytes_of_a_frame_that_was_returned_are_not_counted_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # the frame is returned to be rejected, and counted by the caller, so the
    # discard of its bytes at the end of the input is not counted again
    log_all(caplog, DATA_LEVEL)
    se.msg.TALLY.take_summary()
    framer = se.msg.Framer()
    framer.feed(MAGIC + corrupt(GOOD, -1, 0x03))

    assert framer.next_frame() == corrupt(GOOD, -1, 0x03)
    assert framer.next_frame(eof=True) is None

    assert "Discarding 21 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )
    assert se.msg.TALLY.take_summary() is None


# A frame of 64 bytes, which the framer returns to be rejected.
TWO_BITS_WRONG = corrupt(frame(1, bytes(46)), -1, 0x03)


@pytest.mark.parametrize(
    ("stream", "rejected"),
    [
        pytest.param(
            b"x" + MAGIC + GOOD + b"x" + MAGIC + EMPTY, 2, id="single-bytes"
        ),
        pytest.param(
            bytes(70) + MAGIC + GOOD + b"x" + MAGIC + EMPTY,
            2,
            id="longer-than-a-block",
        ),
        pytest.param(
            MAGIC + TWO_BITS_WRONG + bytes(100) + MAGIC + EMPTY,
            1,
            id="after-a-frame-counted-by-the-caller",
        ),
        pytest.param(
            MAGIC + TWO_BITS_WRONG + b"x" + MAGIC + EMPTY,
            1,
            id="a-byte-after-a-frame-of-a-block",
        ),
        pytest.param(
            MAGIC + TWO_BITS_WRONG + MAGIC + EMPTY,
            0,
            id="only-a-frame-counted-by-the-caller",
        ),
    ],
)
@pytest.mark.parametrize("block", [64, 40])
def test_each_run_of_junk_is_counted_once(
    monkeypatch: pytest.MonkeyPatch, stream: bytes, rejected: int, block: int
) -> None:
    monkeypatch.setattr(se.msg, "JUNK_BLOCK", block)

    feed_in_pieces(stream, len(stream), ())

    assert se.msg.TALLY.rejected == rejected


# --- repairing a damaged length ----------------------------------------------

LENGTH_ONLY = ("length",)
LENGTH_CRC = ("length", "crc")
LENGTH_DATA = ("length", "data")
DATA_FRAME = frame(1, bytes(range(64)))
# the frames to damage: a recorded frame, and frames built from its fields
LENGTH_FRAMES = [
    pytest.param(GOOD, id="data"),
    pytest.param(DATA_FRAME, id="long-data"),
    pytest.param(REAL_FIRST, id="recorded"),
]
SINGLE_FLIPS = [
    pytest.param([(index, 1 << bit)], id=f"byte{index}-bit{bit}")
    for index in range(4)
    for bit in range(8)
]
SEVERAL_FLIPS = [
    pytest.param([(0, 0x03)], id="low-2-bits"),
    pytest.param([(0, 0xFF)], id="low-byte"),
    pytest.param([(1, 0x80), (0, 0x01)], id="high-and-low"),
    pytest.param([(2, 0x0F)], id="inverse-low-4-bits"),
    pytest.param([(2, 0xFF), (3, 0xFF)], id="inverse-all-bits"),
]


def damage(msg: bytes, flips: list[tuple[int, int]]) -> bytes:
    for index, mask in flips:
        msg = corrupt(msg, index, mask)
    return msg


def read_repaired(
    infile: io.BytesIO, levels: tuple[Any, ...] = ()
) -> list[tuple[bytes, bool]]:
    return read_all(new_reader(infile, repair=levels))


def ambiguous_frame() -> bytes:
    """
    Return a frame whose length and inverse length both fit its checksum.

    The header gives the length 3, and the inverse of the length 7. The frame
    of 3 bytes is a prefix of the frame of 7, with its checksum in the middle.
    """
    tail = struct.pack(">HLLH", 1, SRC, DST, FUNCTION)
    head = b"\x01\x02\x03"
    mid = head + struct.pack("<H", se.msg.calc_crc(tail + head)) + b"\x09\x09"
    checksum = struct.pack("<H", se.msg.calc_crc(tail + mid))
    header = struct.pack(
        "<HHHLLH", 3, ~len(mid) & 0xFFFF, 1, SRC, DST, FUNCTION
    )
    return header + mid + checksum


@pytest.mark.parametrize("msg", LENGTH_FRAMES)
@pytest.mark.parametrize("flips", SINGLE_FLIPS + SEVERAL_FLIPS)
def test_a_damaged_length_is_repaired(
    caplog: pytest.LogCaptureFixture, msg: bytes, flips: list[tuple[int, int]]
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    rx = damage(msg, flips)

    results = read_repaired(make_file(MAGIC + rx + MAGIC + EMPTY), LENGTH_ONLY)

    assert results == [(msg, False), (EMPTY, False), (b"", True)]
    (logged,) = messages(caplog, logging.WARNING)
    assert logged.startswith("Repaired frame seq ")
    assert "length to 0x" in logged


def test_a_damaged_length_with_values_out_of_range_is_rejected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    rx = corrupt(OUT_OF_RANGE, 0, 0x01)

    results = read_repaired(make_file(MAGIC + rx + MAGIC + EMPTY), LENGTH_ONLY)

    assert results == [(b"", False), (EMPTY, False), (b"", True)]
    assert "Repaired frame has values out of range" in caplog.text


@pytest.mark.parametrize("msg", LENGTH_FRAMES)
def test_both_lengths_wrong_is_not_repaired(
    caplog: pytest.LogCaptureFixture, msg: bytes
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    rx = damage(msg, [(0, 0x01), (2, 0x02)])

    assert read_repaired(make_file(MAGIC + rx), LENGTH_ONLY) == [
        (b"", False),
        (b"", True),
    ]

    assert not messages(caplog, logging.WARNING)
    (logged,) = messages(caplog, logging.ERROR)
    assert logged == inverse_mismatch(rx)


def test_both_lengths_wrong_in_a_message_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    rx = damage(GOOD, [(0, 0x01), (2, 0x02)])

    assert se.msg.parse_msg(rx, LENGTH_ONLY) == NOTHING

    assert messages(caplog, logging.ERROR) == [inverse_mismatch(rx)]


def test_a_damaged_length_is_repaired_only_if_the_message_ends_with_it() -> (
    None
):
    rx = corrupt(GOOD, 0, 0x01)

    assert se.msg.parse_msg(rx, LENGTH_ONLY) == se.msg.parse_msg(GOOD)
    assert se.msg.parse_msg(rx + b"\x00", LENGTH_ONLY) == NOTHING


def test_the_repair_of_a_length_is_logged_with_what_was_received(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    rx = corrupt(frame(0xFFFE, b"\x01\x02\x03"), 0, 0x01)

    se.msg.parse_msg(rx, LENGTH_ONLY)

    assert messages(caplog, logging.WARNING) == [
        (
            "Repaired frame seq 65534 length to 0x0003, received as 0x0002 "
            "and inverse 0xfffc"
        )
    ]


@pytest.mark.parametrize(
    ("msg", "levels", "usable"),
    [
        pytest.param(GOOD, (), True, id="valid"),
        pytest.param(GOOD[:-1], (), False, id="cut-short"),
        pytest.param(GOOD + b"\x00", (), False, id="extra-byte"),
        pytest.param(corrupt(GOOD, 0, 0x01), LENGTH_ONLY, False, id="length"),
        pytest.param(corrupt(GOOD, -1, 0x01), (), False, id="crc-off"),
        pytest.param(corrupt(GOOD, -1, 0x01), CRC_ONLY, True, id="crc-on"),
        pytest.param(corrupt(GOOD, 17, 0x04), CRC_ONLY, False, id="data-off"),
        pytest.param(corrupt(GOOD, 17, 0x04), DATA_ONLY, True, id="data-on"),
        pytest.param(
            corrupt(IN_RANGE, -1, 0x01), CRC_ONLY, True, id="in-range"
        ),
        pytest.param(
            corrupt(OUT_OF_RANGE, -1, 0x01), CRC_ONLY, False, id="out-of-range"
        ),
    ],
)
def test_a_frame_is_usable_when_it_is_accepted(
    msg: bytes, levels: tuple[Any, ...], *, usable: bool
) -> None:
    assert se.msg.usable_frame(msg, levels) == usable


def test_a_length_with_a_data_bit_wrong_looks_repairable_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    rx = damage(DATA_FRAME, [(0, 0x01), (20, 0x04)])

    assert read_repaired(make_file(MAGIC + rx), LENGTH_ONLY) == [
        (b"", False),
        (b"", True),
    ]

    (logged,) = messages(caplog, logging.ERROR)
    assert logged.endswith(
        ", looks repairable with -R length and -R data: length 64, "
        "frame byte 20 bit 2"
    )


def test_a_length_with_a_data_bit_wrong_is_repaired_with_the_data_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    rx = damage(DATA_FRAME, [(0, 0x01), (20, 0x04)])

    results = read_repaired(make_file(MAGIC + rx + MAGIC + EMPTY), LENGTH_DATA)

    assert results == [(DATA_FRAME, False), (EMPTY, False), (b"", True)]
    logged = messages(caplog, logging.WARNING)
    assert len(logged) == 2
    assert "frame byte 20 bit 2" in logged[0]
    assert logged[1].startswith("Repaired frame seq 1 length to 0x0040")


def test_a_length_with_a_checksum_bit_wrong_is_repaired_with_the_crc_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    rx = damage(GOOD, [(0, 0x01), (-1, 0x80)])

    results = read_repaired(make_file(MAGIC + rx + MAGIC + EMPTY), LENGTH_CRC)

    assert results == [(GOOD, False), (EMPTY, False), (b"", True)]
    assert len(messages(caplog, logging.WARNING)) == 2


def test_a_length_with_a_checksum_bit_wrong_looks_repairable_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    rx = damage(GOOD, [(0, 0x01), (-1, 0x80)])

    assert read_repaired(make_file(MAGIC + rx), LENGTH_ONLY) == [
        (b"", False),
        (b"", True),
    ]

    (logged,) = messages(caplog, logging.ERROR)
    assert "and -R crc: length 3, checksum bit 15 0->1" in logged


def test_a_damaged_length_is_not_repaired_when_the_repair_is_not_enabled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    rx = corrupt(GOOD, 0, 0x01)

    assert read_repaired(make_file(MAGIC + rx)) == [(b"", False), (b"", True)]

    (logged,) = messages(caplog, logging.ERROR)
    assert logged == (
        inverse_mismatch(rx) + ", looks repairable with -R length: length 3"
    )


@pytest.mark.parametrize("levels", [(), CRC_ONLY, DATA_ONLY])
def test_a_damaged_length_is_not_repaired_without_the_length_level(
    caplog: pytest.LogCaptureFixture, levels: tuple[Any, ...]
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    rx = corrupt(GOOD, 0, 0x01)

    assert read_repaired(make_file(MAGIC + rx), levels) == [
        (b"", False),
        (b"", True),
    ]

    assert not messages(caplog, logging.WARNING)


@pytest.mark.parametrize("gap", [b"", MAGIC], ids=["no-magic", "magic"])
def test_the_bytes_after_a_repaired_frame_are_read_as_the_next_frame(
    gap: bytes,
) -> None:
    rx = corrupt(GOOD, 0, 0x01)

    results = read_repaired(make_file(MAGIC + rx + gap + EMPTY), LENGTH_ONLY)

    assert results == [(GOOD, False), (EMPTY, False), (b"", True)]


@pytest.mark.parametrize(
    ("data_len", "repaired"),
    [
        pytest.param(4077, True, id="at-the-limit"),
        pytest.param(4078, False, id="above"),
    ],
)
def test_a_damaged_length_is_repaired_only_within_the_limit(
    caplog: pytest.LogCaptureFixture, data_len: int, *, repaired: bool
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    msg = frame(1, bytes(data_len))
    # the wrong length is above the limit, so only the true one is tried
    rx = corrupt(msg, 1, 0x10)

    result = read_repaired(make_file(MAGIC + rx), LENGTH_ONLY)[0]

    assert (result == (msg, False)) == repaired
    assert bool(messages(caplog, logging.WARNING)) == repaired


def test_an_ambiguous_length_is_not_repaired(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="se.msg")
    rx = ambiguous_frame()

    assert read_repaired(make_file(MAGIC + rx), LENGTH_DATA) == [
        (b"", False),
        (b"", True),
    ]

    assert not messages(caplog, logging.WARNING)
    (logged,) = messages(caplog, logging.ERROR)
    assert logged.endswith(", ambiguous length, not repaired")


def test_a_frame_cut_short_at_the_end_of_the_input_is_not_repaired() -> None:
    rx = corrupt(GOOD, 0, 0x01)

    results = read_repaired(make_file(MAGIC + rx[:20]), LENGTH_ONLY)

    assert results == [(b"", False), (b"", True)]


def test_a_damaged_length_waits_for_no_bytes_that_are_not_waiting() -> None:
    # the longest length is 21, and only 4 bytes after the header have arrived
    rx = corrupt(GOOD, 0, 0x01)
    serial = SerialFake(MAGIC + rx[:20])

    assert read_all(new_reader(serial, repair=LENGTH_ONLY)) == [
        (b"", False),
        (b"", True),
    ]
    # the first read takes what is waiting, and the last one finds no more
    assert serial.asked == [len(MAGIC + rx[:20]), 1]


def test_a_damaged_length_reads_the_bytes_that_are_waiting() -> None:
    rx = corrupt(GOOD, 0, 0x01)
    serial = SerialFake(MAGIC + rx + b"next")

    results = read_all(new_reader(serial, repair=LENGTH_ONLY))

    assert results == [(GOOD, False), (b"", True)]
    assert serial.asked[0] == len(MAGIC + rx + b"next")


def test_a_header_with_a_damaged_length_is_optional_to_complete() -> None:
    # the header is all there is, and the line can stay quiet after it
    framer = se.msg.Framer(LENGTH_ONLY)
    framer.feed(MAGIC + corrupt(GOOD, 0, 0x01)[:16])

    assert framer.next_frame() is None
    assert framer.optional
    assert framer.next_frame(starved=True) == b""


def test_a_later_frame_with_a_damaged_length_is_given_up_when_starved() -> None:
    framer = se.msg.Framer(LENGTH_ONLY)
    framer.feed(MAGIC + GOOD + corrupt(GOOD, 0, 0x01)[:16])

    assert framer.next_frame() == GOOD
    assert framer.next_frame() is None
    assert framer.optional
    assert framer.next_frame(starved=True) is None
    assert not framer.optional


@pytest.mark.parametrize("telegram", [b"", GOOD], ids=["first", "later"])
@pytest.mark.parametrize("bit", range(32))
def test_a_damaged_length_is_repaired_when_the_line_is_quiet_after_it(
    telegram: bytes, bit: int
) -> None:
    # half of these lengths are longer than the frame, so the bytes that they
    # ask for never come
    rx = corrupt(GOOD, bit // 8, 1 << (bit % 8))
    serial = SerialFake(MAGIC + telegram + rx)

    results = read_all(new_reader(serial, repair=LENGTH_ONLY))

    assert b"".join(msg for (msg, _eof) in results) == telegram + GOOD


class ArrivingSerial(SerialFake):
    """A serial port at a baud rate, the rest arriving after a quiet poll."""

    baudrate = 115200

    def __init__(self, data: bytes, later: bytes) -> None:
        super().__init__(data)
        self.later = later
        self.quiet = 0

    @property
    def in_waiting(self) -> int:
        if not self.data:
            self.quiet += 1
            if self.quiet == 2:  # the line was quiet once before the rest
                (self.data, self.later) = (self.later, b"")
        return len(self.data)


def test_a_damaged_length_waits_for_the_bytes_while_the_line_is_busy() -> None:
    # the last byte of the frame arrives after the first bytes are read
    rx = corrupt(GOOD, 0, 0x01)
    serial = ArrivingSerial(MAGIC + rx[:20], rx[20:])

    results = read_all(new_reader(serial, repair=LENGTH_ONLY))

    assert results == [(GOOD, False), (b"", True)]


def test_a_damaged_length_in_a_later_frame_waits_while_the_line_is_busy() -> (
    None
):
    rx = corrupt(GOOD, 0, 0x01)
    serial = ArrivingSerial(MAGIC + GOOD + rx[:20], rx[20:])

    results = read_all(new_reader(serial, repair=LENGTH_ONLY))

    assert results == [(GOOD, False), (GOOD, False), (b"", True)]


# a later frame of a telegram, repaired only when the first frame was usable


def test_a_damaged_length_in_a_later_frame_is_repaired(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    rx = corrupt(GOOD, 0, 0x01)

    results = read_repaired(
        make_file(MAGIC + GOOD + rx + MAGIC + EMPTY), LENGTH_ONLY
    )

    assert results == [
        (GOOD, False),
        (GOOD, False),
        (EMPTY, False),
        (b"", True),
    ]
    (logged,) = messages(caplog, logging.WARNING)
    assert logged.startswith("Repaired frame seq 1 length to 0x0003")


def test_a_damaged_length_is_repaired_after_a_repaired_frame() -> None:
    rx = corrupt(GOOD, 0, 0x01)

    results = read_repaired(make_file(MAGIC + rx + rx), LENGTH_ONLY)

    assert results == [(GOOD, False), (GOOD, False), (b"", True)]


def test_a_later_frame_is_repaired_at_the_end_of_the_input() -> None:
    # the length received is longer than the bytes that are left
    rx = corrupt(GOOD, 0, 0x04)

    results = read_repaired(make_file(MAGIC + GOOD + rx), LENGTH_ONLY)

    assert results == [(GOOD, False), (GOOD, False), (b"", True)]


def test_a_damaged_length_in_a_later_frame_looks_repairable_and_is_discarded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)
    rx = corrupt(GOOD, 0, 0x01)
    se.msg.TALLY.take_summary()

    results = read_repaired(make_file(MAGIC + GOOD + rx + MAGIC + EMPTY), ())

    assert results == [(GOOD, False), (EMPTY, False), (b"", True)]
    (logged,) = messages(caplog, logging.ERROR)
    assert logged == (
        inverse_mismatch(rx) + ", looks repairable with -R length: length 3"
    )
    assert "Discarding 21 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )
    assert se.msg.TALLY.take_summary() == (
        logging.ERROR,
        (
            "1 messages rejected (0 look repairable with -R crc, 0 with -R "
            "data, 1 with -R length), 0 repaired at level crc, 0 at level "
            "data, 0 at level length, 0 with values out of range"
        ),
    )


@pytest.mark.parametrize(
    ("levels", "repaired"),
    [
        pytest.param(LENGTH_ONLY, False, id="first-frame-not-usable"),
        pytest.param(LENGTH_CRC, True, id="first-frame-usable"),
    ],
)
def test_a_later_frame_is_repaired_only_after_a_usable_first_frame(
    caplog: pytest.LogCaptureFixture, levels: tuple[Any, ...], *, repaired: bool
) -> None:
    caplog.set_level(logging.WARNING, logger="se.msg")
    # the first frame has one checksum bit wrong, usable only at level crc
    first = damage(GOOD, [(-1, 0x80)])
    rx = corrupt(GOOD, 0, 0x01)

    results = read_repaired(
        make_file(MAGIC + first + rx + MAGIC + EMPTY), levels
    )

    assert results[0] == (first, False)
    if repaired:
        assert results[1:] == [(GOOD, False), (EMPTY, False), (b"", True)]
    else:
        assert results[1:] == [(EMPTY, False), (b"", True)]
    assert bool(messages(caplog, logging.WARNING)) == repaired


def test_a_broken_first_frame_is_followed_by_no_repair_hint(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)
    first = damage(GOOD, [(-1, 0x80), (-2, 0x01)])  # two checksum bits wrong
    rx = corrupt(GOOD, 0, 0x01)

    results = read_repaired(
        make_file(MAGIC + first + rx + MAGIC + EMPTY), LENGTH_ONLY
    )

    assert results[1:] == [(EMPTY, False), (b"", True)]
    assert "looks repairable" not in caplog.text
    assert not messages(caplog, logging.WARNING)
    assert "Discarding 42 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )


def test_a_later_frame_that_is_not_explained_is_discarded_without_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_all(caplog, DATA_LEVEL)
    junk = damage(GOOD, [(0, 0x01), (2, 0x02)])  # both lengths wrong

    results = read_repaired(
        make_file(MAGIC + GOOD + junk + MAGIC + EMPTY), LENGTH_ONLY
    )

    assert results == [(GOOD, False), (EMPTY, False), (b"", True)]
    assert not messages(caplog, logging.ERROR)
    assert "Discarding 21 bytes before the magic number" in messages(
        caplog, DATA_LEVEL
    )


def test_the_tally_counts_the_length_repairs_and_looks() -> None:
    se.msg.TALLY.take_summary()
    rx = corrupt(GOOD, 0, 0x01)

    read_repaired(make_file(MAGIC + rx), LENGTH_ONLY)
    read_repaired(make_file(MAGIC + rx))

    assert se.msg.TALLY.take_summary() == (
        logging.ERROR,
        (
            "1 messages rejected (0 look repairable with -R crc, 0 with -R "
            "data, 1 with -R length), 0 repaired at level crc, 0 at level "
            "data, 1 at level length, 0 with values out of range"
        ),
    )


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


# --- counting the messages rejected and repaired -----------------------------


def test_the_tally_counts_rejected_and_repaired_messages() -> None:
    data_flip = corrupt(GOOD, 17, 0x04)

    se.msg.parse_msg(data_flip)
    se.msg.parse_msg(corrupt(GOOD, -1, 0x80))
    se.msg.parse_msg(data_flip, DATA_ONLY)

    expected = (
        "2 messages rejected (1 look repairable with -R crc, 1 with -R data, "
        "0 with -R length), 0 repaired at level crc, 1 at level data, "
        "0 at level length, 0 with values out of range"
    )
    assert se.msg.TALLY.take_summary() == (logging.ERROR, expected)


def test_the_tally_counts_every_message() -> None:
    for _ in range(2):
        se.msg.parse_msg(corrupt(GOOD, -1, 0x80))
        se.msg.parse_msg(corrupt(GOOD, -1, 0x80), CRC_ONLY)
        se.msg.parse_msg(corrupt(OUT_OF_RANGE, -1, 0x01), CRC_ONLY)

    assert se.msg.TALLY.take_summary() == (
        logging.ERROR,
        (
            "4 messages rejected (2 look repairable with -R crc, 0 with -R "
            "data, 0 with -R length), 2 repaired at level crc, 0 at level "
            "data, 0 at level length, 2 with values out of range"
        ),
    )


def test_junk_after_a_frame_with_values_out_of_range_is_counted() -> None:
    # the length received is longer, so the next telegram is read with the
    # frame, but none of it is part of the message that was rejected
    rx = corrupt(OUT_OF_RANGE, 1, 0x01)
    stream = MAGIC + rx + MAGIC + EMPTY + b"junk" + MAGIC + GOOD

    results = read_repaired(make_file(stream), LENGTH_ONLY)

    assert results == [(b"", False), (EMPTY, False), (GOOD, False), (b"", True)]
    assert se.msg.TALLY.rejected == 2


def test_a_summary_of_repairs_only_is_a_warning() -> None:
    se.msg.TALLY.take_summary()

    se.msg.parse_msg(corrupt(GOOD, -1, 0x80), CRC_ONLY)

    expected = (
        "0 messages rejected (0 look repairable with -R crc, 0 with -R data, "
        "0 with -R length), 1 repaired at level crc, 0 at level data, "
        "0 at level length, 0 with values out of range"
    )
    assert se.msg.TALLY.take_summary() == (logging.WARNING, expected)


def test_a_valid_frame_is_not_counted() -> None:
    se.msg.TALLY.take_summary()

    se.msg.parse_msg(GOOD)

    assert se.msg.TALLY.take_summary() is None
