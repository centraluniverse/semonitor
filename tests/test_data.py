import io
import json
import math
import struct
import time
import types
from typing import TYPE_CHECKING, Any

import pytest

import se.commands
import se.data
import se.datadevices
import se.dataparams
import se.logutils
import se.msg

from .conftest import GOLDEN_DIR

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


# --- constants and tables ----------------------------------------------------

# Input for the tests: a timestamp, 1970-01-02 01:01:01 UTC, which is
# 86400 + 3600 + 60 + 1 seconds. Every part of it is non-zero, so a part that
# is dropped or scaled wrongly shows. The tests run in UTC. The STAMP_* values
# are how it is expected to be formatted.
STAMP = 90061
STAMP_DATE = "1970-01-02"
STAMP_TIME = "01:01:01"
STAMP_ASC = "Fri Jan  2 01:01:01 1970"
# Input: a device ID with the extra bit (0x00800000) set, and its parsed form.
RAW_ID = 0x7F904920
PARSED_ID = "7F104920"
# Input: the "not populated" float, which some fields turn into a nan.
FLOAT_NAN = struct.pack("<L", 0xFF7FFFFF)

# The mode to read a recording like a serial device without a master does.
LISTENER = types.SimpleNamespace(
    serial_device=True, master_mode=False, following=False
)

# Function codes whose messages carry no arguments.
NO_ARGUMENT_FUNCTIONS = [
    se.commands.PROT_RESP_ACK,
    se.commands.PROT_RESP_NACK,
    se.commands.PROT_CMD_MISC_GET_VER,
    se.commands.PROT_CMD_MISC_GET_TYPE,
    se.commands.PROT_CMD_SERVER_GET_GMT,
    se.commands.PROT_CMD_SERVER_GET_NAME,
    se.commands.PROT_CMD_POLESTAR_GET_STATUS,
    se.commands.PROT_CMD_POLESTAR_MASTER_GRANT,
    se.commands.PROT_RESP_POLESTAR_MASTER_GRANT_ACK,
]

# (function, payload, what the payload is decoded to)
DECODED_FUNCTIONS = {
    "get-single-param": (
        se.commands.PROT_CMD_PARAMS_GET_SINGLE,
        struct.pack("<H", 0x1234),
        {"param": 0x1234},
    ),
    "upgrade-start": (
        se.commands.PROT_CMD_UPGRADE_START,
        struct.pack("<H", 0xBEEF),
        {"param": 0xBEEF},
    ),
    "get-type-response": (
        se.commands.PROT_RESP_MISC_GET_TYPE,
        struct.pack("<H", 0x0042),
        {"param": 0x0042},
    ),
    "reset": (
        se.commands.PROT_CMD_MISC_RESET,
        struct.pack("<LH", 0xDEADBEEF, 3),
        {"value": 0xDEADBEEF, "type": 3},
    ),
    "single-param-response": (
        se.commands.PROT_RESP_PARAMS_SINGLE,
        struct.pack("<LH", 0x01020304, 0x0A0B),
        {"value": 0x01020304, "type": 0x0A0B},
    ),
    "version-response": (
        se.commands.PROT_RESP_MISC_GET_VER,
        struct.pack("<HHxx", 3, 14),
        {"version": "0003.0014"},
    ),
    "set-single-param": (
        se.commands.PROT_CMD_PARAMS_SET_SINGLE,
        struct.pack("<HL", 0x0102, 0x0A0B0C0D),
        {"param": 0x0102, "value": 0x0A0B0C0D},
    ),
    "upgrade-write": (
        se.commands.PROT_CMD_UPGRADE_WRITE,
        struct.pack("<LL", 0x100, 4) + b"\x01\x02\x03\x04",
        {"offset": 0x100, "length": 4, "data": b"\x01\x02\x03\x04"},
    ),
    "upgrade-write-without-data": (
        se.commands.PROT_CMD_UPGRADE_WRITE,
        struct.pack("<LL", 0, 0),
        {"offset": 0, "length": 0, "data": b""},
    ),
    "upgrade-size-response": (
        se.commands.PROT_RESP_UPGRADE_SIZE,
        struct.pack("<L", 0x00ABCDEF),
        {"param": 0x00ABCDEF},
    ),
    "time-response": (
        se.commands.PROT_RESP_SERVER_GMT,
        struct.pack("<Ll", STAMP, -3600),
        {"time": STAMP, "tz": -3600},
    ),
    "status-response": (
        se.commands.PROT_RESP_POLESTAR_GET_STATUS,
        b"",
        {"status": 0},
    ),
    "energy-statistics": (
        se.commands.PROT_RESP_POLESTAR_GET_ENERGY_STATISTICS_STATUS,
        struct.pack("<ffffL", 1.5, 2.5, 3.5, 4.5, STAMP) + b"\x00\x00",
        {
            "Eday": 1.5,
            "Emon": 2.5,
            "Eyear": 3.5,
            "Etot": 4.5,
            "Time1": STAMP_ASC,
        },
    ),
}


# --- helpers -----------------------------------------------------------------


def read_frames(sample: str) -> list[tuple[int, bytes]]:
    frames = []
    with (GOLDEN_DIR / "rec" / f"{sample}.rec").open("rb") as rec:
        reader = se.msg.MsgReader(rec, None, LISTENER, {})  # type: ignore[arg-type]  # a test double
        while True:
            msg, eof = reader.read_msg()
            if msg:
                function, data = se.msg.parse_msg(msg)[3:]
                if function:
                    frames.append((function, data))
            if eof:
                return frames


def frames_of(sample: str, function: int) -> list[bytes]:
    return [data for func, data in read_frames(sample) if func == function]


def pack_fields(fmt: str, values: dict[int, Any]) -> bytes:
    return struct.pack(
        fmt,
        *(
            values.get(i, 0.0 if code == "f" else 0)
            for i, code in enumerate(fmt[1:])
        ),
    )


def device(se_type: int, se_id: int, payload: bytes) -> bytes:
    return struct.pack("<HLH", se_type, se_id, len(payload)) + payload


def packed_optimizer_bits(vpan: int, vopt: int, imod: int) -> bytes:
    return bytes(
        [
            vpan & 0xFF,
            (vpan >> 8) | ((vopt & 0x3F) << 2),
            (vopt >> 6) | ((imod & 0xF) << 4),
            imod >> 4,
        ]
    )


# The payload of a 0x0080 or 0x0082 optimizer.
def new_optimizer_payload(uptime: int, extra: bytes) -> bytes:
    # The panel voltage is 0x155 / 8 = 42.625 V, the optimizer voltage is
    # 0x2AA / 8 = 85.25 V and the panel current is 0x333 / 160 = 5.11875 A.
    return (
        struct.pack("<LH", STAMP, uptime)
        + packed_optimizer_bits(0x155, 0x2AA, 0x333)
        + extra
    )


def inverter_values() -> dict[int, float]:
    return {
        0: STAMP,
        1: 1000,
        2: 300,
        3: 41.5,
        4: 2500.0,
        5: 12.5,
        6: 230.25,
        7: 1.75,
        8: 50.0,
        11: 380.5,
        13: 123456.0,
        16: 0.875,
        18: 5000.0,
        23: 400.5,
    }


EXPECTED_INVERTER = {
    "Date": STAMP_DATE,
    "Time": STAMP_TIME,
    "ID": PARSED_ID,
    "Uptime": 1000,
    "Interval": 300,
    "Temp": 41.5,
    "Eday": 2500.0,
    "Eac": 12.5,
    "Vac": 230.25,
    "Iac": 1.75,
    "Freq": 50.0,
    "Vdc": 380.5,
    "Etot": 123456.0,
    "CosPhi": 0.875,
    "Pmax": 5000.0,
    "Pac": 400.5,
}


# The recordings.


@pytest.mark.parametrize(
    "function",
    [
        pytest.param(se.commands.PROT_CMD_POLESTAR_MASTER_GRANT, id="grant"),
        pytest.param(
            se.commands.PROT_RESP_POLESTAR_MASTER_GRANT_ACK, id="grant-ack"
        ),
    ],
)
def test_recorded_master_traffic_has_nothing_to_decode(
    sample: str, function: int
) -> None:
    payloads = frames_of(sample, function)

    assert {se.data.parse_data(function, data) for data in payloads} <= {""}


def test_recorded_acknowledgments_have_nothing_to_decode(sample: str) -> None:
    payloads = frames_of(sample, se.commands.PROT_RESP_ACK)

    assert payloads
    assert {
        se.data.parse_data(se.commands.PROT_RESP_ACK, p) for p in payloads
    } == {""}


@pytest.mark.parametrize(
    ("recording", "stamp", "tz_offset"),
    [
        ("7f104920", 1451651889, -28800),
        ("d-tamm-2", 1471466027, 7200),
        ("jbuehl-20171119000004", 1511095440, -28800),
        ("oliv3r", 1518991101, 3600),
    ],
)
def test_recorded_time_reply_is_the_time_and_the_offset(
    recording: str, stamp: int, tz_offset: int
) -> None:
    payload = frames_of(recording, se.commands.PROT_RESP_SERVER_GMT)[0]

    assert se.data.parse_data(se.commands.PROT_RESP_SERVER_GMT, payload) == {
        "time": stamp,
        "tz": tz_offset,
    }
    assert se.data.format_time(stamp, tz_offset) == payload


# The functions without a parser.


@pytest.mark.parametrize(
    ("sample", "function", "message"),
    [
        (
            "7f104920",
            se.commands.PROT_CMD_MISC_PAYLOAD_ENC,
            "No parser for PROT_CMD_MISC_PAYLOAD_ENC (0x003d)",
        ),
        (
            "7f104920",
            se.commands.PROT_CMD_SERVER_GET_PRIVKEY,
            "No parser for PROT_CMD_SERVER_GET_PRIVKEY (0x0503)",
        ),
        (
            "Geoff99.190801.1135.test",
            0x03C2,
            "No parser for unknown function (0x03c2)",
        ),
    ],
)
def test_recorded_functions_without_parser_are_hex_dumps(
    sample: str, function: int, message: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    payload = frames_of(sample, function)[0]
    assert payload

    parsed = se.data.parse_data(function, payload)

    assert parsed == payload.hex()
    assert message in caplog.messages


def test_a_named_function_without_parser_is_logged_by_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    function = se.commands.PROT_CMD_MISC_GET_MAX_PACKET_SIZE
    assert function not in se.data.DATA_PARSERS
    assert function not in se.data.NO_ARGUMENTS

    se.data.parse_data(function, b"\x01")

    assert caplog.messages == [
        "No parser for PROT_CMD_MISC_GET_MAX_PACKET_SIZE (0x0039)"
    ]


def test_every_function_without_parser_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")

    for function in (0x7FFF, 0x7FFE, 0x7FFF):
        se.data.parse_data(function, b"")

    assert caplog.messages == [
        "No parser for unknown function (0x7fff)",
        "No parser for unknown function (0x7ffe)",
        "No parser for unknown function (0x7fff)",
    ]


@pytest.mark.parametrize(
    ("function", "payload", "name"),
    [
        pytest.param(
            function,
            payload,
            se.commands.code2function[function],
            id=se.commands.code2function[function],
        )
        for function, payload, _ in DECODED_FUNCTIONS.values()
    ],
)
def test_a_parsed_function_is_logged_by_name_at_debug(
    function: int, payload: bytes, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")

    se.data.parse_data(function, payload)

    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("DEBUG", f"Parsed {name} (0x{function:04x})")
    ]


def test_a_function_without_arguments_is_logged_as_parsed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")

    se.data.parse_data(se.commands.PROT_RESP_ACK, b"")

    assert caplog.messages == ["Parsed PROT_RESP_ACK (0x0080)"]


def test_a_parsed_function_is_not_logged_at_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")

    se.data.parse_data(se.commands.PROT_RESP_ACK, b"")

    assert caplog.messages == []


def test_a_function_that_fails_to_parse_is_not_logged_as_parsed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")

    with pytest.raises(struct.error):
        se.data.parse_data(se.commands.PROT_RESP_SERVER_GMT, b"\x01")

    assert caplog.messages == []


def test_recorded_posts_are_written_as_the_golden_json(
    sample: str, golden: Callable[..., Any]
) -> None:
    out = io.BytesIO()

    for function, data in read_frames(sample):
        if function == se.commands.PROT_CMD_SERVER_POST_DATA and data:
            se.data.write_data(se.data.parse_data(function, data), out)

    assert out.getvalue() == golden("json", sample).read_bytes()


# The functions without arguments.


def test_functions_without_argument_decode_to_nothing() -> None:
    for function in NO_ARGUMENT_FUNCTIONS:
        assert se.data.parse_data(function, b"") == ""


@pytest.mark.parametrize("function", NO_ARGUMENT_FUNCTIONS)
def test_functions_without_argument_hex_dump_a_payload_anyway(
    function: int,
) -> None:
    assert se.data.parse_data(function, b"\x0a\xff") == "0aff"


# The functions with a simple payload.


@pytest.mark.parametrize(
    ("function", "payload", "expected"),
    DECODED_FUNCTIONS.values(),
    ids=DECODED_FUNCTIONS.keys(),
)
def test_parse_data_decodes_the_payload(
    function: int, payload: bytes, expected: dict[str, Any]
) -> None:
    assert se.data.parse_data(function, payload) == expected


def test_parse_data_of_a_post_is_the_parsed_devices() -> None:
    payload = device(
        0x0010, RAW_ID, pack_fields(se.dataparams.INV_IN_FMT, inverter_values())
    )

    parsed = se.data.parse_data(se.commands.PROT_CMD_SERVER_POST_DATA, payload)

    assert parsed == se.data.parse_device_data(payload)
    assert parsed["inverters"][PARSED_ID] == EXPECTED_INVERTER


def test_parse_data_of_an_unknown_function_without_payload_is_empty(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")

    assert se.data.parse_data(0x7FFF, b"") == ""
    assert "No parser for unknown function (0x7fff)" in caplog.messages


def test_parse_data_logs_what_it_decodes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)

    se.data.parse_data(
        se.commands.PROT_CMD_UPGRADE_WRITE,
        struct.pack("<LL", 0x100, 0x20),
    )
    se.data.parse_data(
        se.commands.PROT_RESP_SERVER_GMT, struct.pack("<Ll", STAMP, 7200)
    )

    assert "offset:   00000100" in caplog.messages
    assert "length:   00000020" in caplog.messages
    assert "time:      Fri Jan  2 01:01:01 1970" in caplog.messages
    assert "tz:        UTC+2" in caplog.messages


def test_status_is_logged_as_a_hex_dump(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)

    parsed = se.data.parse_status(bytes(range(18)))

    assert parsed == {"status": 0}
    assert caplog.messages == [
        "data:       00 01 02 03 04 05 06 07 08 09 0a 0b 0c 0d 0e 0f",
        "data:       10 11",
    ]


# The functions that format a payload.


def test_format_param_packs_a_little_endian_short() -> None:
    assert se.data.format_param(0x1234) == b"\x34\x12"


def test_format_long_packs_a_little_endian_long() -> None:
    assert se.data.format_long(0x01020304) == b"\x04\x03\x02\x01"


def test_format_time_packs_the_time_and_a_signed_offset() -> None:
    assert se.data.format_time(STAMP, -3600) == struct.pack("<Ll", STAMP, -3600)


@pytest.mark.parametrize("tz_offset", [-7200, 0, 3600])
def test_format_time_is_what_parse_time_decodes(tz_offset: int) -> None:
    packed = se.data.format_time(STAMP, tz_offset)

    assert se.data.parse_time(packed) == {"time": STAMP, "tz": tz_offset}


def test_format_param_value_is_what_parse_param_value_decodes() -> None:
    packed = se.data.format_param_value(0x0102, 0x0A0B0C0D)

    assert packed == b"\x02\x01\x0d\x0c\x0b\x0a"
    assert se.data.parse_param_value(packed) == {
        "param": 0x0102,
        "value": 0x0A0B0C0D,
    }


def test_format_param_is_what_parse_param_decodes() -> None:
    assert se.data.parse_param(se.data.format_param(0xABCD)) == {
        "param": 0xABCD
    }


def test_format_long_is_what_parse_long_decodes() -> None:
    assert se.data.parse_long(se.data.format_long(0xABCDEF01)) == {
        "param": 0xABCDEF01
    }


def test_format_value_type_is_what_parse_value_type_decodes() -> None:
    packed = se.data.format_value_type(0x1234, 0x0002)

    assert se.data.parse_value_type(packed) == {"value": 0x1234, "type": 0x0002}


# The devices of a PROT_CMD_SERVER_POST_DATA.


def test_post_data_without_devices_has_only_the_empty_groups() -> None:
    assert se.data.parse_device_data(b"") == {
        "inverters": {},
        "optimizers": {},
        "events": {},
    }


def test_single_phase_inverter() -> None:
    data = pack_fields(se.dataparams.INV_IN_FMT, inverter_values())

    parsed = se.data.parse_device_data(device(0x0010, RAW_ID, data))

    assert parsed == {
        "inverters": {PARSED_ID: EXPECTED_INVERTER},
        "optimizers": {},
        "events": {},
    }


def test_single_phase_inverter_ignores_trailing_bytes() -> None:
    data = pack_fields(se.dataparams.INV_IN_FMT, inverter_values()) + (
        b"\xaa" * 6
    )

    parsed = se.data.parse_device_data(device(0x0010, RAW_ID, data))

    assert parsed["inverters"] == {PARSED_ID: EXPECTED_INVERTER}


def test_single_phase_inverter_with_unpopulated_pmax_has_a_nan_pmax() -> None:
    values = inverter_values()
    # An unpopulated float is the lowest float, which is not what it means.
    values[18] = struct.unpack("<f", FLOAT_NAN)[0]
    assert values[18] < -3e38

    parsed = se.data.parse_device_data(
        device(0x0010, RAW_ID, pack_fields(se.dataparams.INV_IN_FMT, values))
    )

    inverter = parsed["inverters"][PARSED_ID]
    pmax = inverter.pop("Pmax")
    assert math.isnan(pmax)
    assert inverter == {
        key: value for key, value in EXPECTED_INVERTER.items() if key != "Pmax"
    }


def test_three_phase_inverter() -> None:
    values = {
        0: STAMP,
        1: 2000,
        2: 900,
        3: 35.5,
        4: 8000.0,
        5: 250.0,
        6: 231.0,
        7: 232.0,
        8: 233.0,
        9: 3.5,
        10: 3.25,
        11: 3.0,
        12: 50.0,
        13: 50.25,
        14: 49.75,
        17: 700.5,
        19: 654321.0,
        20: 0.5,
        24: 0.5,
        25: 0.75,
        26: 1.0,
        27: 4,
        28: 2.0e6,
        29: 100.0,
        30: 6.5,
    }
    data = pack_fields(se.dataparams.INV_3PH_IN_FMT, values)

    parsed = se.data.parse_device_data(device(0x0011, RAW_ID, data))

    expected: dict[str, Any] = dict.fromkeys(se.dataparams.INV_3PH_ITEMS[3:], 0)
    expected |= {
        "Date": STAMP_DATE,
        "Time": STAMP_TIME,
        "ID": PARSED_ID,
        "Uptime": 2000,
        "Interval": 900,
        "Temp": 35.5,
        "Eday": 8000.0,
        "Eac": 250.0,
        "Vac1": 231.0,
        "Vac2": 232.0,
        "Vac3": 233.0,
        "Iac1": 3.5,
        "Iac2": 3.25,
        "Iac3": 3.0,
        "Freq1": 50.0,
        "Freq2": 50.25,
        "Freq3": 49.75,
        "Vdc": 700.5,
        "Etot": 654321.0,
        "Idc": 0,
        "Irdc": 0.5,
        "CosPhi1": 0.5,
        "CosPhi2": 0.75,
        "CosPhi3": 1.0,
        "mode": 4,
        "GndFrR": 2.0e6,
        "data29": 100.0,
        "IoutDC": 6.5,
    }
    assert parsed["inverters"] == {PARSED_ID: expected}


def test_three_phase_inverter_keeps_the_raw_unpopulated_integers() -> None:
    values = dict.fromkeys((15, 16, 18, 31), 0xFF7FFFFF)
    data = pack_fields(se.dataparams.INV_3PH_IN_FMT, values)

    parsed = se.data.parse_device_data(device(0x0011, RAW_ID, data))

    inverter = parsed["inverters"][PARSED_ID]
    assert inverter["EdayDC"] == 0xFF7FFFFF
    assert inverter["Edc"] == 0xFF7FFFFF
    assert inverter["Idc"] == 0xFF7FFFFF
    assert inverter["data31"] == 0xFF7FFFFF


def test_optimizer() -> None:
    values = {
        0: STAMP,
        1: RAW_ID,
        3: 4321,
        4: 38.5,
        5: 40.25,
        6: 5.5,
        7: 125.0,
        8: 33.0,
    }
    data = pack_fields(se.dataparams.OPT_IN_FMT, values)

    parsed = se.data.parse_device_data(device(0x0000, 0x00800ABC, data))

    assert parsed["optimizers"] == {
        "ABC": {
            "Date": STAMP_DATE,
            "Time": STAMP_TIME,
            "ID": "ABC",
            "Inverter": PARSED_ID,
            "Uptime": 4321,
            "Vmod": 38.5,
            "Vopt": 40.25,
            "Imod": 5.5,
            "Eday": 125.0,
            "Temp": 33.0,
        }
    }


def test_new_format_optimizer() -> None:
    # Energy of the day is 0x0110 / 4 and the temperature -10 * 2.
    extra = bytes([0x10, 0x01, 0xF6])
    data = new_optimizer_payload(258, extra)

    parsed = se.data.parse_device_data(device(0x0080, 0x0A00DEF0, data))

    optimizer = parsed["optimizers"].pop("A00DEF0")
    assert parsed["optimizers"] == {}
    imod = optimizer.pop("Imod")
    assert imod == pytest.approx(5.11875)
    assert optimizer == {
        "Date": STAMP_DATE,
        "Time": STAMP_TIME,
        "ID": "A00DEF0",
        "Inverter": 0,
        "Uptime": 258,
        "Vmod": 42.625,
        "Vopt": 85.25,
        "Eday": 68.0,
        "Temp": -20.0,
    }


def test_s440_optimizer() -> None:
    data = new_optimizer_payload(258, b"\xaa" * 5)

    parsed = se.data.parse_device_data(device(0x0082, 0x0A00DEF0, data))

    optimizer = parsed["optimizers"].pop("A00DEF0")
    assert parsed["optimizers"] == {}
    imod = optimizer.pop("Imod")
    assert imod == pytest.approx(5.11875)
    assert optimizer == {
        "Date": STAMP_DATE,
        "Time": STAMP_TIME,
        "ID": "A00DEF0",
        "Inverter": 0,
        "Uptime": 258,
        "Vmod": 42.625,
        "Vopt": 85.25,
        "Eday": 0,
        "Temp": 0,
    }


def test_wake_event_has_an_end_time() -> None:
    # A type 0 event has the time it started and the time it ended.
    values = {0: STAMP, 1: 0, 2: STAMP + 60, 3: STAMP + 120, 4: 0}

    parsed = se.data.parse_device_data(
        device(0x0300, RAW_ID, pack_fields(se.dataparams.EVENT_IN_FMT, values))
    )

    assert parsed["events"] == {
        PARSED_ID: {
            "Date": STAMP_DATE,
            "Time": STAMP_TIME,
            "ID": PARSED_ID,
            "Type": 0,
            "Event1": "Fri Jan  2 01:02:01 1970",
            "Event2": "Fri Jan  2 01:03:01 1970",
            "Event3": 0,
        }
    }


def test_sleep_event_has_a_time_zone_offset_and_an_end_time() -> None:
    # A type 1 event has a (signed) offset where a type 0 has its end time.
    values = {0: STAMP, 1: 1, 2: STAMP + 60, 3: -3600, 4: STAMP + 120}

    parsed = se.data.parse_device_data(
        device(0x0300, RAW_ID, pack_fields(se.dataparams.EVENT_IN_FMT, values))
    )

    assert parsed["events"] == {
        PARSED_ID: {
            "Date": STAMP_DATE,
            "Time": STAMP_TIME,
            "ID": PARSED_ID,
            "Type": 1,
            "Event1": "Fri Jan  2 01:02:01 1970",
            "Event2": -3600,
            "Event3": "Fri Jan  2 01:03:01 1970",
        }
    }


def test_event_ignores_trailing_bytes() -> None:
    values = {0: STAMP, 1: 0, 2: STAMP, 3: STAMP, 4: 0}
    data = pack_fields(se.dataparams.EVENT_IN_FMT, values) + (b"\x00" * 4)

    parsed = se.data.parse_device_data(device(0x0300, RAW_ID, data))

    assert list(parsed["events"]) == [PARSED_ID]


def test_unknown_device_is_parsed_by_the_device_parser() -> None:
    data = struct.pack("<L", STAMP) + b"\xde\xad\xbe\xef"

    parsed = se.data.parse_device_data(device(0x7777, RAW_ID, data))

    assert parsed["inverters"] == parsed["optimizers"] == parsed["events"] == {}
    record = parsed["Unknown_device_0x7777"][PARSED_ID]
    assert record["seType"] == "0x7777"
    assert record["seId"] == PARSED_ID
    assert record["Date"] == STAMP_DATE
    assert record["Time"] == STAMP_TIME
    assert record["Undeciphered_data"] == "de ad be ef"


def test_post_data_with_several_devices_is_all_parsed() -> None:
    inverter = pack_fields(se.dataparams.INV_IN_FMT, inverter_values())
    optimizers = [
        pack_fields(se.dataparams.OPT_IN_FMT, {0: STAMP, 3: uptime})
        for uptime in (1, 2)
    ]
    data = (
        device(0x0000, 0x00800001, optimizers[0])
        + device(0x7777, 0x00000009, struct.pack("<L", STAMP))
        + device(0x0010, RAW_ID, inverter)
        + device(0x0000, 0x00800002, optimizers[1])
    )

    parsed = se.data.parse_device_data(data)

    assert list(parsed["optimizers"]) == ["1", "2"]
    assert [o["Uptime"] for o in parsed["optimizers"].values()] == [1, 2]
    assert list(parsed["inverters"]) == [PARSED_ID]
    assert list(parsed["Unknown_device_0x7777"]) == ["9"]
    assert parsed["events"] == {}


def test_devices_are_logged_with_their_items(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)
    data = pack_fields(se.dataparams.INV_IN_FMT, inverter_values())

    se.data.parse_device_data(device(0x0010, RAW_ID, data))

    assert f"inverter:      {PARSED_ID} type: 0010 len: 0068" in caplog.messages
    assert "    Pac : 400.5" in caplog.messages


def test_log_device_logs_a_header_and_every_item(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)

    se.data.log_device("thing:", 0x10, "ABC", 4, {"one": 1, "two": "2"})

    assert caplog.messages == [
        "thing: ABC type: 0010 len: 0004",
        "    one : 1",
        "    two : 2",
    ]


# The helpers.


@pytest.mark.parametrize(
    ("se_id", "expected"),
    [
        (0x7F904920, "7F104920"),
        (0x7F104920, "7F104920"),
        (0x00800ABC, "ABC"),
        (0xFFFFFFFF, "FF7FFFFF"),
        (0, "0"),
        (0x1A2B3C, "1A2B3C"),
    ],
)
def test_parse_id_clears_the_extra_bit_and_uses_capitals(
    se_id: int, expected: str
) -> None:
    assert se.data.parse_id(se_id) == expected


def test_date_and_time_stamps_are_in_local_time() -> None:
    assert se.data.format_date_stamp(STAMP) == STAMP_DATE
    assert se.data.format_time_stamp(STAMP) == STAMP_TIME


def test_date_and_time_stamps_follow_the_time_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "CET-1")
    time.tzset()

    assert se.data.format_date_stamp(STAMP) == STAMP_DATE
    assert se.data.format_time_stamp(STAMP) == "02:01:01"


def test_format_date_time_is_asctime_of_local_time() -> None:
    assert se.data.format_date_time(STAMP) == STAMP_ASC
    assert se.data.format_date_time(0) == "Thu Jan  1 00:00:00 1970"


@pytest.mark.parametrize("stamp", ["text", 2**70])
def test_format_date_time_of_an_invalid_stamp_is_invalid(
    stamp: int | str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")

    assert se.data.format_date_time(stamp) == "invalid"  # type: ignore[arg-type]  # a wrong type is the test
    assert caplog.messages[0].startswith(f"Invalid timestamp: {stamp} ")


def test_format_date_time_of_an_out_of_range_stamp_is_the_hex_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    def out_of_range(_timestamp: int) -> None:
        msg = "year out of range"
        raise ValueError(msg)

    monkeypatch.setattr(time, "localtime", out_of_range)

    assert se.data.format_date_time(0x12345678) == "78563412"


def test_dev_data_dict_of_an_invalid_stamp_has_invalid_date_and_time(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")

    parsed = se.data.dev_data_dict(
        "ABC", ["Date", "Time", "ID", "One"], [2**70, 5]
    )

    assert parsed == {
        "Date": "invalid",
        "Time": "invalid",
        "ID": "ABC",
        "One": 5,
    }
    assert caplog.messages[0].startswith(f"Invalid timestamp: {2**70} ")


# Writing the data.


def test_write_data_writes_sorted_json_lines_as_bytes() -> None:
    out = io.BytesIO()

    se.data.write_data({"b": [1, 2], "a": {"y": 1.5, "x": "text"}}, out)
    se.data.write_data({"c": None}, out)

    assert out.getvalue() == (
        b'{"a": {"x": "text", "y": 1.5}, "b": [1, 2]}\n{"c": null}\n'
    )


def test_write_data_writes_non_ascii_as_escapes_that_latin_1_can_hold() -> None:
    out = io.BytesIO()

    se.data.write_data({"name": "\u00e9\u20ac"}, out)

    assert out.getvalue() == b'{"name": "\\u00e9\\u20ac"}\n'
    assert json.loads(out.getvalue()) == {"name": "\u00e9\u20ac"}


# The target: a NaN (a value that is not reported) is written as JSON null, as
# NaN is not valid JSON. Later NO_VALUE replaces the NaN inside; the output
# stays null. Until then the NaN is written as is.
# strict: an unexpected pass means the target is reached; drop the marker.
@pytest.mark.xfail(reason="json.dumps writes NaN as is", strict=True)
def test_write_data_writes_nan_as_null() -> None:
    out = io.BytesIO()

    se.data.write_data(
        {"a": math.nan, "b": [1.5, math.nan], "c": {"d": math.nan}}, out
    )

    assert b"NaN" not in out.getvalue()
    assert json.loads(out.getvalue()) == {
        "a": None,
        "b": [1.5, None],
        "c": {"d": None},
    }


def test_write_data_flushes_the_file() -> None:
    raw = io.BytesIO()
    buffered = io.BufferedWriter(raw, buffer_size=io.DEFAULT_BUFFER_SIZE)

    se.data.write_data({"a": 1}, buffered)

    assert raw.getvalue() == b'{"a": 1}\n'


def test_write_data_counts_the_messages_it_writes() -> None:
    before = se.data.OutSeq.out

    se.data.write_data({"a": 1}, io.BytesIO())
    se.data.write_data({"a": 2}, io.BytesIO())

    assert se.data.OutSeq.out == before + 2


def test_write_data_logs_the_message(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)

    se.data.write_data({"a": 1}, io.BytesIO())

    assert caplog.messages == ['{"a": 1}']


def test_write_data_without_a_file_writes_nothing() -> None:
    before = se.data.OutSeq.out

    assert se.data.write_data({"a": 1}, None) is None  # type: ignore[func-returns-value]  # the test is that it is None

    assert se.data.OutSeq.out == before


def test_write_data_writes_what_parse_data_decoded() -> None:
    out = io.BytesIO()
    data = pack_fields(se.dataparams.INV_IN_FMT, inverter_values())
    parsed = se.data.parse_data(
        se.commands.PROT_CMD_SERVER_POST_DATA, device(0x0010, RAW_ID, data)
    )

    se.data.write_data(parsed, out)

    assert json.loads(out.getvalue())["inverters"] == {
        PARSED_ID: EXPECTED_INVERTER
    }


# The messages logged while decoding a single value.


def test_parse_param_logs_the_param_in_lower_case_hex(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)

    se.data.parse_param(struct.pack("<H", 0xABCD))

    assert caplog.messages == ["param:     abcd"]


def test_parse_long_logs_the_param_in_lower_case_hex(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)

    se.data.parse_long(struct.pack("<L", 0xABCDEF01))

    assert caplog.messages == ["param:     abcdef01"]


def test_parse_version_logs_the_version(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)

    se.data.parse_version(struct.pack("<HHxx", 3, 14))

    assert caplog.messages == ["version:    0003.0014"]


def test_parse_value_type_logs_the_value_and_the_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)

    se.data.parse_value_type(struct.pack("<LH", 0x0A0B0C0D, 0x0ABC))

    assert caplog.messages == ["value:     0a0b0c0d", "type:      0abc"]


def test_parse_param_value_logs_the_param_and_the_value(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)

    se.data.parse_param_value(struct.pack("<HL", 0xABCD, 0x0A0B0C0D))

    assert caplog.messages == ["param:     abcd", "value:     0a0b0c0d"]


# The fields are unsigned: the values above the signed range must survive.


def test_format_value_type_packs_a_long_then_a_short() -> None:
    assert se.data.format_value_type(0x00000002, 0x1234) == (
        b"\x02\x00\x00\x00\x34\x12"
    )


def test_format_value_type_packs_the_full_unsigned_range() -> None:
    assert se.data.format_value_type(0xFFFFFFFF, 0xFFFF) == b"\xff" * 6


def test_format_param_value_packs_the_full_unsigned_range() -> None:
    assert se.data.format_param_value(0xFFFF, 0xFFFFFFFF) == b"\xff" * 6


def test_parse_param_value_reads_the_full_unsigned_range() -> None:
    assert se.data.parse_param_value(b"\xff" * 6) == {
        "param": 0xFFFF,
        "value": 0xFFFFFFFF,
    }


def test_parse_version_reads_the_full_unsigned_range() -> None:
    assert se.data.parse_version(struct.pack("<HH", 0xFFFF, 1)) == {
        "version": "65535.0001"
    }


def test_parse_offset_length_reads_the_full_unsigned_range() -> None:
    parsed = se.data.parse_offset_length(
        struct.pack("<LL", 0x80000000, 0xFFFFFFFF)
    )

    assert parsed == {"offset": 0x80000000, "length": 0xFFFFFFFF, "data": b""}


def test_parse_energy_stats_reads_the_time_unsigned() -> None:
    data = struct.pack("<ffffL", 1.5, 2.5, 3.5, 4.5, 0x80000000)

    parsed = se.data.parse_energy_stats(data)

    assert parsed["Time1"] == "Tue Jan 19 03:14:08 2038"


def test_parse_time_reads_the_time_unsigned() -> None:
    assert se.data.parse_time(struct.pack("<Ll", 0x80000000, 0)) == {
        "time": 0x80000000,
        "tz": 0,
    }


def test_format_time_packs_the_time_unsigned() -> None:
    assert se.data.format_time(0x80000000, 0) == (
        b"\x00\x00\x00\x80\x00\x00\x00\x00"
    )


@pytest.mark.parametrize(
    ("se_type", "header"),
    [
        (0x0000, "optimizer:      ABC type: 0000"),
        (0x0080, "optimizer:      A00DEF0 type: 0080"),
        (0x0082, "optimizer:      A00DEF0 type: 0082"),
        (0x0011, "inverter:      7F104920 type: 0011"),
        (0x0300, "event:          7F104920 type: 0300"),
    ],
)
def test_device_is_logged_with_its_header_and_length(
    caplog: pytest.LogCaptureFixture, se_type: int, header: str
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)
    payloads = {
        0x0000: pack_fields(se.dataparams.OPT_IN_FMT, {0: STAMP}),
        0x0080: new_optimizer_payload(258, bytes([0x10, 0x01, 0xF6])),
        0x0082: new_optimizer_payload(258, b"\xaa" * 5),
        0x0011: pack_fields(se.dataparams.INV_3PH_IN_FMT, {0: STAMP}),
        0x0300: pack_fields(se.dataparams.EVENT_IN_FMT, {0: STAMP}),
    }
    ids = {0x0000: 0x00800ABC, 0x0080: 0x0A00DEF0, 0x0082: 0x0A00DEF0}
    payload = payloads[se_type]

    se.data.parse_device_data(
        device(se_type, ids.get(se_type, RAW_ID), payload)
    )

    assert f"{header} len: {len(payload):04x}" in caplog.messages


def test_unknown_device_is_logged_with_its_header_and_length(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)
    data = struct.pack("<L", STAMP) + b"\xde\xad\xbe\xef"

    se.data.parse_device_data(device(0x7777, RAW_ID, data))

    assert "Unknown_device_0x7777:  7F104920 type: 7777 len: 0008" in (
        caplog.messages
    )


def test_unknown_device_type_is_read_unsigned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(se.logutils.LOG_LEVEL_DATA)

    se.data.parse_device_data(device(0xFFFF, RAW_ID, struct.pack("<L", STAMP)))

    expected = f"explore_{0xFFFF:#06x}:  7F104920 type: ffff len: 0004"
    assert expected in caplog.messages


def test_pmax_of_exactly_minus_3e38_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        se.data,
        "parse_inverter_data",
        lambda _se_id, _items, _data: {"Pmax": -3 * 10**38},
    )

    parsed = se.data.parse_device_data(device(0x0010, RAW_ID, b""))

    assert parsed["inverters"][PARSED_ID]["Pmax"] == -3 * 10**38


@pytest.mark.parametrize("pmax", [-1.0, -2000.0])
def test_single_phase_inverter_keeps_a_negative_pmax_that_is_not_the_sentinel(
    pmax: float,
) -> None:
    values = inverter_values()
    values[18] = pmax

    parsed = se.data.parse_device_data(
        device(0x0010, RAW_ID, pack_fields(se.dataparams.INV_IN_FMT, values))
    )

    assert parsed["inverters"][PARSED_ID]["Pmax"] == pmax


def test_new_format_optimizer_reads_the_temperature_from_one_byte() -> None:
    extra = bytes([0x10, 0x01, 0xF6, 0xAA])

    parsed = se.data.parse_device_data(
        device(0x0080, 0x0A00DEF0, new_optimizer_payload(258, extra))
    )

    assert parsed["optimizers"]["A00DEF0"]["Temp"] == -20.0


def test_s440_optimizer_reads_the_current_from_both_nibbles() -> None:
    data = struct.pack("<LH", STAMP, 258) + packed_optimizer_bits(
        0x155, 0x2AA, 0x5A7
    )

    parsed = se.data.parse_device_data(
        device(0x0082, 0x0A00DEF0, data + b"\xaa" * 5)
    )

    imod = parsed["optimizers"]["A00DEF0"]["Imod"]
    assert imod == pytest.approx(0x5A7 * 0.00625)


def test_s440_optimizer_uptime_is_unsigned() -> None:
    data = new_optimizer_payload(0xFFFF, b"\xaa" * 5)

    parsed = se.data.parse_device_data(device(0x0082, 0x0A00DEF0, data))

    assert parsed["optimizers"]["A00DEF0"]["Uptime"] == 0xFFFF


@pytest.mark.parametrize(
    ("stamp", "error_type"),
    [("text", TypeError), (2**70, OverflowError)],
)
def test_format_date_time_logs_the_reason_for_an_invalid_stamp(
    stamp: int | str, error_type: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    with pytest.raises(error_type) as raised:
        time.localtime(stamp)  # type: ignore[arg-type]  # a wrong type is the test

    assert se.data.format_date_time(stamp) == "invalid"  # type: ignore[arg-type]  # a wrong type is the test

    assert caplog.messages == [f"Invalid timestamp: {stamp} {raised.value}"]


def test_dev_data_dict_logs_the_reason_for_an_invalid_stamp(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    with pytest.raises(OverflowError) as raised:
        time.localtime(2**70)

    se.data.dev_data_dict("ABC", ["Date", "Time", "ID", "One"], [2**70, 5])

    assert caplog.messages == [f"Invalid timestamp: {2**70} {raised.value}"]


@pytest.fixture(autouse=True)
def restore_the_explorer(monkeypatch: pytest.MonkeyPatch) -> None:
    explorer = se.datadevices.ParseDeviceExplorer
    monkeypatch.setattr(
        explorer, "_item_names", list(vars(explorer)["_item_names"])
    )
    monkeypatch.setattr(
        explorer, "field_defs", list(vars(explorer)["field_defs"])
    )


# --- check_values and set_limits ---------------------------------------------

check_values = se.data.check_values
INF = math.inf
NAN = math.nan

# The target: data.py hands on NO_VALUE as is, and Pmax accepts it, not NaN.
# Until then data.py converts NO_VALUE to NaN, which Pmax accepts.
# strict: an unexpected pass means the target is reached; drop the marker.
TARGET_NO_NAN = pytest.mark.xfail(
    reason="data.py still converts NO_VALUE to NaN", strict=True
)


def devices(kind: str, field: str, value: float) -> dict[str, Any]:
    """Return the decoded devices with one device of kind, holding the value."""
    dev = {field: value}
    if kind == "inverter3":
        # 3 phase inverters are told apart by their Vac1 item
        return {"inverters": {"1": {"Vac1": 230.0, field: value}}}
    if kind == "optimizer":
        return {"optimizers": {"1": dev}}
    return {"inverters": {"1": dev}}


def entry(watts: float, opt_watts: float | None = None) -> tuple[Any, ...]:
    """Return a rated power entry, as validated_rated_power makes them."""
    return (watts, opt_watts)


def checked(
    msg_data: dict[str, Any], rated: dict[Any, Any] | None = None
) -> tuple[Any, ...]:
    """Return check_values of msg_data, with the limits set for rated."""
    se.data.set_limits(rated)
    return check_values(msg_data)


def severities(
    msg_data: dict[str, Any], rated: dict[Any, Any] | None = None
) -> list[str]:
    """Return the severity of each failure, in order."""
    errors, warnings = checked(msg_data, rated)
    return ["error"] * len(errors) + ["warning"] * len(warnings)


def edge_cases() -> Iterator[pytest.ParameterSet]:
    for kind, rules in se.dataparams.LIMITS.items():
        for field, rule in rules.items():
            if rule.warn_lo is None and rule.warn_hi is None:
                for value in (rule.lo, rule.hi):
                    yield pytest.param(
                        kind, field, value, None, id=f"{kind}-{field}-{value}"
                    )
            for value in (rule.lo - 1, rule.hi + 1):
                if math.isinf(value):
                    continue
                yield pytest.param(
                    kind, field, value, "error", id=f"{kind}-{field}-{value}"
                )


@pytest.mark.parametrize(
    ("kind", "field", "value", "severity"), list(edge_cases())
)
def test_each_limit_accepts_its_bounds_and_flags_the_values_past_them(
    kind: str, field: str, value: float, severity: str | None
) -> None:
    expected = [severity] if severity else []

    assert severities(devices(kind, field, value)) == expected


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    [
        pytest.param("inverter", "Vdc", se.dataparams.NO_VALUE, id="float-vdc"),
        pytest.param(
            "inverter3", "Vdc", se.dataparams.NO_VALUE, id="float-vdc-3ph"
        ),
        pytest.param(
            "inverter3",
            "CosPhi1",
            se.dataparams.NO_VALUE,
            id="float-power-factor",
        ),
        pytest.param(
            "inverter",
            "Pmax",
            se.dataparams.NO_VALUE,
            id="float-pmax",
            marks=TARGET_NO_NAN,
        ),
    ],
)
def test_no_value_is_accepted(kind: str, field: str, value: float) -> None:
    assert check_values(devices(kind, field, value)) == ([], [])


def test_no_value_is_minus_float32_max() -> None:
    assert se.dataparams.NO_VALUE == -3.4028234663852886e38
    assert math.isfinite(se.dataparams.NO_VALUE)
    bits = struct.unpack("<I", struct.pack("<f", se.dataparams.NO_VALUE))[0]
    assert bits == 0xFF7FFFFF


@pytest.mark.parametrize("value", [NAN, INF, -INF])
def test_nan_and_inf_are_rejected_where_no_value_is_not_defined(
    value: float,
) -> None:
    assert severities(devices("inverter", "Vac", value)) == ["error"]


@TARGET_NO_NAN
def test_nan_is_rejected_in_a_field_that_accepts_no_value() -> None:
    assert severities(devices("inverter", "Pmax", NAN)) == ["error"]


@pytest.mark.parametrize("value", [INF, -INF])
def test_inf_is_rejected_in_a_field_that_accepts_no_value(value: float) -> None:
    assert severities(devices("inverter", "Pmax", value)) == ["error"]


def test_no_value_is_rejected_in_a_field_without_it() -> None:
    msg_data = devices("inverter", "Freq", se.dataparams.NO_VALUE)

    assert severities(msg_data) == ["error"]


@pytest.mark.parametrize(
    ("kind", "field", "value", "severity"),
    [
        ("inverter", "Freq", 50.0, None),
        ("inverter3", "Freq2", 60.0, None),
        ("inverter", "Freq", 40.0, None),
        ("inverter", "Freq", 70.0, None),
        ("inverter", "Freq", 39.9, "warning"),
        ("inverter3", "Freq3", 70.1, "warning"),
        ("inverter", "Freq", 0, "warning"),
        ("inverter", "Freq", 110, "warning"),
        ("inverter", "Freq", 111, "error"),
        ("inverter", "Freq", -1, "error"),
    ],
)
def test_frequency_warns_outside_40_to_70_and_errors_outside_0_to_110(
    kind: str, field: str, value: float, severity: str | None
) -> None:
    expected = [severity] if severity else []

    assert severities(devices(kind, field, value)) == expected


@pytest.mark.parametrize(
    ("kind", "field", "value", "severity"),
    [
        ("inverter", "Pac", 14_000.0, None),
        ("inverter", "Pac", -14_000.0, None),
        ("inverter", "Pac", 14_001.0, "error"),
        pytest.param(
            "inverter",
            "Pmax",
            se.dataparams.NO_VALUE,
            None,
            marks=TARGET_NO_NAN,
        ),
        ("inverter", "Pmax", 14_001.0, "error"),
        ("inverter", "Pavg", 14_001.0, "error"),
        ("inverter3", "Pavg", 132_000.0, None),
        ("inverter3", "Pavg", -132_000.0, None),
        ("inverter3", "Pavg", 132_001.0, "error"),
        ("inverter3", "Sac", 132_001.0, "error"),
    ],
)
def test_power_limits_apply_by_kind(
    kind: str, field: str, value: float, severity: str | None
) -> None:
    expected = [severity] if severity else []

    assert severities(devices(kind, field, value)) == expected


@pytest.mark.parametrize(
    ("kind", "field"),
    [("inverter", "CosPhi"), ("inverter3", "CosPhi2")],
)
@pytest.mark.parametrize(
    ("value", "severity"),
    [
        (-1.0, None),
        (1.0000001192092896, None),  # a float32 1.0 that is one step over
        (se.dataparams.NO_VALUE, None),
        (1.001, "error"),
        (-1.001, "error"),
    ],
)
def test_the_power_factor_is_limited_to_1(
    kind: str, field: str, value: float, severity: str | None
) -> None:
    expected = [severity] if severity else []

    assert severities(devices(kind, field, value)) == expected


def test_a_typical_recorded_set_of_devices_passes() -> None:
    typical = {
        "inverters": {
            "73124CBA": {
                "Date": "2026-01-01",
                "Time": "12:00:00",
                "ID": "73124CBA",
                "Uptime": 123456,
                "Interval": 300,
                "Temp": 35.5,
                "Eday": 4000.0,
                "Eac": 100.0,
                "Vac": 230.0,
                "Iac": 4.5,
                "Freq": 50.0,
                "Vdc": 350.0,
                "Etot": 100000.0,
                "Pmax": 5000.0,
                "Pac": 1000.0,
            },
        },
        "optimizers": {
            "0A": {
                "Vmod": 38.0,
                "Vopt": 37.0,
                "Imod": 8.5,
                "Eday": 120.0,
                "Temp": 40.0,
                "Uptime": 1000,
                "Inverter": "73124CBA",
            },
        },
        "events": {"5": {"Type": 118, "Event1": 0}},
    }

    assert check_values(typical) == ([], [])


def test_a_failure_names_the_kind_device_field_and_value() -> None:
    result = check_values(devices("inverter", "Pmax", 6.9513e34))

    assert result == (["inverter 1 Pmax=6.9513e+34"], [])


def test_the_limits_depend_on_the_presence_of_vac1() -> None:
    three_phase = {"inverters": {"1": {"Vac1": 230.0, "Pavg": 60000.0}}}
    one_phase = {"inverters": {"1": {"Pavg": 60000.0}}}

    assert check_values(three_phase) == ([], [])
    assert check_values(one_phase) == (["inverter 1 Pavg=60000.0"], [])


@pytest.mark.parametrize(
    ("kind", "items"),
    [
        ("inverter", se.dataparams.INV_ITEMS),
        ("inverter3", se.dataparams.INV_3PH_ITEMS),
        ("optimizer", se.dataparams.OPT_ITEMS),
    ],
)
def test_every_limit_is_of_a_decoded_or_derived_field(
    kind: str, items: list[str]
) -> None:
    assert set(se.dataparams.LIMITS[kind]) <= set(items) | {"Pavg", "Sac"}


# --- derived values ----------------------------------------------------------


def test_no_average_power_is_derived_for_an_interval_of_0() -> None:
    dev = {"Interval": 0, "Eac": 100.0}

    assert check_values({"inverters": {"1": dev}}) == ([], [])


def test_an_average_power_out_of_range_names_the_derived_field() -> None:
    dev = {"Interval": 300, "Eac": 1200.0}  # 14.4 kW on a 1-phase inverter

    assert check_values({"inverters": {"1": dev}}) == (
        ["inverter 1 Pavg=14400.0"],
        [],
    )


THREE_PHASES = {"Vac1": 230.0, "Vac2": 231.0, "Vac3": 232.0}


def test_the_apparent_power_is_the_sum_over_the_phases() -> None:
    # a rated power of 1000 W gives an Sac limit of 1100 VA
    dev = THREE_PHASES | {"Iac1": 1.0, "Iac2": 2.0, "Iac3": 3.0}

    assert checked({"inverters": {"1": dev}}, {None: entry(1000.0)}) == (
        [f"inverter3 1 Sac={230.0 + 462.0 + 696.0}"],
        [],
    )


@pytest.mark.parametrize(
    "dev",
    [
        {"Vac": 230.0, "Iac": 5.0},
        THREE_PHASES | {"Iac1": 10.0, "Iac2": 10.0},
    ],
    ids=["1-phase", "missing-phase"],
)
def test_no_apparent_power_is_derived_without_three_phases(
    dev: dict[str, float],
) -> None:
    # with three phases, the Sac would be well over its limit of 1100 VA
    assert checked({"inverters": {"1": dev}}, {None: entry(1000.0)}) == ([], [])


def test_an_apparent_power_out_of_range_names_the_derived_field() -> None:
    # each phase is inside its own limit, the sum is not
    dev = {"Vac1": 300.0, "Vac2": 300.0, "Vac3": 300.0}
    dev |= {"Iac1": 150.0, "Iac2": 150.0, "Iac3": 150.0}

    assert check_values({"inverters": {"1": dev}}) == (
        ["inverter3 1 Sac=135000.0"],
        [],
    )


def test_every_recorded_post_passes_the_absolute_limits(sample: str) -> None:
    posts = [
        data
        for function, data in read_frames(sample)
        if function == se.commands.PROT_CMD_SERVER_POST_DATA and data
    ]

    assert posts
    for data in posts:
        msg_data = se.data.parse_data(
            se.commands.PROT_CMD_SERVER_POST_DATA, data
        )
        assert check_values(msg_data) == ([], [])


def test_each_device_is_judged_on_its_own() -> None:
    msg_data = {
        "inverters": {
            "1": {"Vac1": 230.0, "Freq1": 50.0},
            "2": {"Vac1": 230.0, "Freq1": 75.0},
            "3": {"Pmax": 5000.0},
        }
    }

    assert check_values(msg_data) == ([], ["inverter3 2 Freq1=75.0"])


def test_events_and_other_devices_are_not_checked() -> None:
    msg_data = {
        "events": {"1": {"Type": 999, "Event1": -5}},
        "other": {"Anything": NAN},
    }

    assert check_values(msg_data) == ([], [])


def test_no_devices_pass() -> None:
    assert check_values({"inverters": {}, "optimizers": {}}) == ([], [])


# --- rated power -------------------------------------------------------

RATED = 5000.0  # W, the rated AC power of one inverter


@pytest.mark.parametrize(
    ("kind", "field", "value", "expected"),
    [
        ("inverter", "Pac", 5500.0, []),
        ("inverter", "Pac", -5500.0, []),
        ("inverter", "Pac", 5500.5, ["error"]),
        ("inverter", "Pac", -5500.5, ["error"]),
        ("inverter", "Pmax", 5500.0, []),
        ("inverter", "Pmax", 5501.0, ["error"]),
        ("inverter", "Pavg", 5500.0, []),
        ("inverter", "Pavg", 5500.5, ["error"]),
        ("inverter3", "Pavg", 5500.0, []),
        ("inverter3", "Pavg", -5500.5, ["error"]),
        ("inverter3", "Pavg", 5500.5, ["error"]),
        ("inverter3", "Sac", 5500.0, []),
        ("inverter3", "Sac", 5500.5, ["error"]),
        ("inverter", "Eday", 132000.0, []),
        ("inverter", "Eday", 132001.0, ["error"]),
        ("inverter3", "Eday", 132001.0, ["error"]),
        ("inverter", "Vac", 290.0, []),
        ("inverter", "Vdc", 530.0, []),
        ("inverter", "Freq", 50.0, []),
    ],
)
def test_rated_power_scales_the_power_and_eday(
    kind: str, field: str, value: float, expected: list[str]
) -> None:
    msg_data = devices(kind, field, value)

    assert severities(msg_data, {None: entry(RATED)}) == expected


def test_rated_iac_of_1_phase_is_scaled_at_the_lowest_grid_voltage() -> None:
    edge = se.data.RATED_FACTOR * RATED / se.data.GRID_VMIN_1P
    msg_data = devices("inverter", "Iac", edge)

    assert checked(msg_data, {None: entry(RATED)}) == ([], [])
    assert severities(
        devices("inverter", "Iac", edge + 0.01), {None: entry(RATED)}
    ) == ["error"]


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    [
        ("inverter3", "Iac1", 150.0),  # would fail a 1-phase scaled limit
        ("inverter3", "Iac3", 160.0),
        ("optimizer", "Eday", 15000.0),
        ("optimizer", "Imod", 20.0),
    ],
)
def test_rated_power_does_not_scale_3_phase_iac_or_optimizers(
    kind: str, field: str, value: float
) -> None:
    msg_data = devices(kind, field, value)

    assert checked(msg_data, {None: entry(RATED)}) == ([], [])


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    [
        ("inverter", "Pac", 14000.0),
        ("inverter3", "Pavg", 132000.0),
        ("inverter3", "Sac", 132000.0),
        ("inverter3", "Eday", 3_200_000.0),
    ],
)
def test_a_rated_power_never_loosens_the_absolute_limit(
    kind: str, field: str, value: float
) -> None:
    msg_data = devices(kind, field, value)

    assert checked(msg_data, {None: entry(200_000.0)}) == ([], [])
    assert severities(
        devices(kind, field, value * 1.001), {None: entry(200_000.0)}
    ) == ["error"]


def two_inverters(
    pac: float = 6000.0,
) -> dict[str, dict[str, dict[str, float]]]:
    dev = {"Pac": pac}
    return {"inverters": {"73124CBA": dict(dev), "7F104920": dict(dev)}}


@pytest.mark.parametrize(
    ("rated", "errors"),
    [
        ({"73124CBA": entry(5000.0)}, ["73124CBA"]),
        ({None: entry(5000.0)}, ["73124CBA", "7F104920"]),
        ({"73124CBA": entry(5000.0), None: entry(8000.0)}, ["73124CBA"]),
        ({"7F104920": entry(5000.0), None: entry(8000.0)}, ["7F104920"]),
        ({"7F104920": entry(8000.0)}, []),
        ({}, []),
        (None, []),
    ],
    ids=[
        "own-id-only",
        "default-for-all",
        "own-id-beats-default",
        "default-for-other",
        "own-id-loosens-nothing",
        "empty",
        "none",
    ],
)
def test_rated_power_is_picked_per_inverter_with_a_default(
    rated: dict[Any, Any] | None, errors: list[str]
) -> None:
    found = checked(two_inverters(), rated)

    assert found == ([f"inverter {i} Pac=6000.0" for i in errors], [])


def test_no_rated_power_is_the_same_as_the_absolute_limits() -> None:
    msg_data = two_inverters(pac=6000.0) | {
        "optimizers": {"0A": {"Vmod": 38.0}}
    }
    absolute = check_values(msg_data)

    assert checked(msg_data, None) == absolute
    assert checked(msg_data, {}) == absolute


# 440 W optimizer: Eday limit 1.1 x 440 x 24 h = 11616 Wh
OPT_RATED = 440.0


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("Eday", 11616.0, []),
        ("Eday", 11617.0, ["error"]),
        ("Imod", 22.0, []),
        ("Imod", 22.5, ["error"]),
    ],
)
def test_rated_optimizer_power_scales_the_optimizer_eday(
    field: str, value: float, expected: list[str]
) -> None:
    msg_data = devices("optimizer", field, value)

    assert severities(msg_data, {None: entry(RATED, OPT_RATED)}) == expected


def test_a_rated_optimizer_power_never_loosens_the_absolute_limit() -> None:
    msg_data = devices("optimizer", "Eday", 16_000.0)

    assert checked(msg_data, {None: entry(RATED, 5000.0)}) == ([], [])
    assert severities(
        devices("optimizer", "Eday", 16_001.0), {None: entry(RATED, 5000.0)}
    ) == ["error"]


def test_optimizers_take_the_largest_rated_optimizer_power_of_all_entries() -> (
    None
):
    rated = {"73124CBA": entry(RATED, 300.0), None: entry(RATED, 440.0)}

    assert checked(devices("optimizer", "Eday", 11616.0), rated) == ([], [])
    assert severities(devices("optimizer", "Eday", 11617.0), rated) == ["error"]


def test_a_rated_inverter_power_alone_leaves_the_optimizers_unscaled() -> None:
    msg_data = devices("optimizer", "Eday", 15000.0)

    assert checked(msg_data, {None: entry(RATED)}) == ([], [])


def test_limits_without_a_rated_power_are_the_absolute_limits() -> None:
    se.data.set_limits({})

    assert se.data.limits == {
        "inverter": {None: se.dataparams.LIMITS["inverter"]},
        "inverter3": {None: se.dataparams.LIMITS["inverter3"]},
    }
    assert se.data.optimizer_limits == se.dataparams.LIMITS["optimizer"]


def test_limits_are_set_once_for_each_inverter_with_its_own_rated_power() -> (
    None
):
    se.data.set_limits({"73124CBA": entry(5000.0), None: entry(8000.0)})
    inverter = se.data.limits["inverter"]

    assert set(inverter) == {"73124CBA", None}
    assert inverter["73124CBA"]["Pac"].hi == pytest.approx(5500.0)
    assert inverter[None]["Pac"].hi == pytest.approx(8800.0)


def test_setting_the_limits_again_replaces_them() -> None:
    se.data.set_limits({"73124CBA": entry(5000.0)})
    se.data.set_limits()

    assert set(se.data.limits["inverter"]) == {None}


def test_errors_and_warnings_are_described_apart() -> None:
    msg_data = {
        "inverters": {
            "1": {"Pac": 1e9, "Freq": 75.0, "Temp": 25.0},
            "2": {"Temp": 500.0},
        }
    }

    assert check_values(msg_data) == (
        ["inverter 1 Pac=1000000000.0", "inverter 2 Temp=500.0"],
        ["inverter 1 Freq=75.0"],
    )
