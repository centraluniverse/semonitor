import datetime as dt
import functools
import importlib.util
import io
import json
import logging
import struct
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import serial
import serial.tools.list_ports

import se.commands
import se.data
import se.dataparams
import se.env
import se.logutils
import se.msg

from .conftest import GOLDEN_DIR, SAMPLES, is_whole

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType


ROOT = Path(__file__).resolve().parent.parent
SEMONITOR = ROOT / "src" / "se" / "semonitor.py"

MAGIC = se.msg.magic
MASTER_ADDR = 0xFFFFFFFE
SLAVE = 0x7F000001
SLAVE_ARG = "7f000001"
DEVICE = "/dev/ttyFAKE"
FROZEN_TIME = 1_700_000_000  # 2023-11-14 22:13:20 UTC

ACK = se.commands.PROT_RESP_ACK
POST_DATA = se.commands.PROT_CMD_SERVER_POST_DATA
GET_GMT = se.commands.PROT_CMD_SERVER_GET_GMT
RESP_GMT = se.commands.PROT_RESP_SERVER_GMT
GRANT = se.commands.PROT_CMD_POLESTAR_MASTER_GRANT
GRANT_ACK = se.commands.PROT_RESP_POLESTAR_MASTER_GRANT_ACK
ENCRYPTED_DATA = 0x003D
ENCRYPTION_KEY = 0x0503
MASTER_ANSWERED_REQUESTS = (POST_DATA, GET_GMT, ENCRYPTION_KEY)

HEADER = struct.Struct("<HHHLLH")

# the recording with the end-of-day event (Type 0) of inverter 73124CBA, in
# its 7th performance data message
EOD_RECORDING = "oliv3r"
EOD_LINE = 7
# the recording with wake events (Type 1), and no end-of-day event
WAKE_RECORDING = "d-tamm-20160809"
TZ_EUROPE = "CET-1CEST,M3.5.0,M10.5.0/3"  # clocks go back on 2026-10-25


class StopLoopError(Exception):
    pass


class FakeLine:
    def __init__(self, incoming: bytes = b"", name: str = "<fake>") -> None:
        self.name = name
        self.incoming = io.BytesIO(incoming)
        self.written = bytearray()
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        return self.incoming.read(size)

    def write(self, data: bytes) -> int:
        self.written += data
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


# A serial port never returns an empty read, it waits. The data ends like a
# device that is unplugged: the read raises.
class FakeSerialLine(FakeLine):
    def read(self, size: int = -1) -> bytes:
        data = super().read(size)
        if not data:
            msg = "device reports readiness to read but returned no data"
            raise serial.SerialException(msg)
        return data


# A serial port with no more data waits, until the test releases it.
class HeldSerialLine(FakeSerialLine):
    def __init__(self, incoming: bytes = b"", name: str = "<fake>") -> None:
        super().__init__(incoming, name)
        self.at_end = threading.Event()
        self.released = threading.Event()

    def read(self, size: int = -1) -> bytes:
        if self.incoming.tell() == len(self.incoming.getvalue()):
            self.at_end.set()
            self.released.wait()
        return super().read(size)


class NamedBytesIO(io.BytesIO):
    name = "<stdin>"


class FakeTimer:
    def __init__(self, interval: int, function: Callable[..., Any]) -> None:
        self.interval = interval
        self.function = function
        self.started = False
        self.canceled = False

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.canceled = True


class FakeEvent:
    def __init__(self) -> None:
        self.flag = False
        self.waits = 0
        self.on_wait = None

    def set(self) -> None:
        self.flag = True

    def clear(self) -> None:
        self.flag = False

    def is_set(self) -> bool:
        return self.flag

    def wait(self) -> None:
        self.waits += 1
        if self.on_wait:
            self.on_wait()


class NoWaitEvent(threading.Event):
    def wait(self, *_args: Any, **_kwargs: Any) -> bool:
        return self.is_set()


def load_semonitor() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "semonitor_under_test", SEMONITOR
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_mode(**changes: Any) -> se.env.RunMode:
    mode = {
        "serial_device": False,
        "master_mode": False,
        "following": False,
    }
    return se.env.RunMode(**{**mode, **changes})


def make_args(**changes: Any) -> SimpleNamespace:
    args = {
        "xerror": False,
        "strict": False,
        "rated_power": {},
        "commands": [],
        "repair": [],
        "slaves": [],
        "nadir": None,
    }
    return SimpleNamespace(**{**args, **changes})


def rejects(files: SimpleNamespace, args: SimpleNamespace) -> io.BytesIO | None:
    """Set the limits for the rated power, as main does, return the rejects."""
    se.data.set_limits(args.rated_power)
    rejected: io.BytesIO | None = files.rejects
    return rejected


def make_files(sm: ModuleType | None = None) -> SimpleNamespace:
    rej_rec = io.BytesIO()
    return SimpleNamespace(
        line=FakeLine(),
        rec=io.BytesIO(),
        out=io.BytesIO(),
        state={},
        rej_rec=rej_rec,
        rejects=rej_rec if sm else None,
    )


# a file or stdin, read to its end on the main thread
FILE_MODE = make_mode()
# a serial device without taking part: it only listens, RS232 or RS485 alike.
# Not following: the tests that use it read to a fixed end of the data.
LISTEN_MODE = make_mode(serial_device=True)
MASTER_MODE = make_mode(serial_device=True, master_mode=True, following=True)
COMMAND_MODE = LISTEN_MODE


def frame(
    function: int,
    data: bytes = b"",
    seq: int = 7,
    source: int = SLAVE,
    dest: int = MASTER_ADDR,
) -> bytes:
    return bytes(se.msg.format_msg(seq, source, dest, function, data))


def corrupt(msg: bytes) -> bytes:
    damaged = bytearray(msg)
    damaged[-1] ^= 0xFF
    return bytes(damaged)


@functools.cache
def recorded_messages(recording: str) -> tuple[Any, ...]:
    data = (GOLDEN_DIR / "rec" / f"{recording}.rec").read_bytes()
    return tuple(data.split(MAGIC))


def fields(msg: bytes) -> tuple[int, int, int, int]:
    (_, _, seq, source, dest, function) = HEADER.unpack(msg[: HEADER.size])
    return seq, source, dest, function


def function_of(msg: bytes) -> int | None:
    if len(msg) < HEADER.size:
        return None
    return fields(msg)[3]


NACK = se.commands.PROT_RESP_NACK
ACK = se.commands.PROT_RESP_ACK


def replies(files: SimpleNamespace) -> list[int | None]:
    """Return the function of each message written to the line."""
    return [
        function_of(msg)
        for msg in bytes(files.line.written).split(MAGIC)
        if msg
    ]


def carries_data(msg: bytes) -> bool:
    return len(se.msg.parse_msg(msg)[4]) > 0


def carries_no_data(msg: bytes) -> bool:
    return not carries_data(msg)


def event_types(msg: bytes) -> set[int]:
    # the types of the events in a performance data message
    data = se.msg.parse_msg(msg)[4]
    events = se.data.parse_data(POST_DATA, data)["events"]
    return {e.get("Type") for e in events.values()}


def messages_with_event(recording: str, wanted: int) -> list[bytes]:
    return [
        msg
        for msg in recorded_messages(recording)
        if function_of(msg) == POST_DATA
        and carries_data(msg)
        and wanted in event_types(msg)
    ]


# A reply has the sequence number of its request, and the addresses swapped.
def answers(request: bytes, reply: bytes) -> bool:
    if len(reply) < HEADER.size:
        return False
    (seq, source, dest, _) = fields(request)
    (reply_seq, reply_source, reply_dest, _) = fields(reply)
    return (reply_seq, reply_source, reply_dest) == (seq, dest, source)


def _index_of(
    recording: str, function: int, want: Callable[..., Any]
) -> int | None:
    messages = recorded_messages(recording)
    for index, msg in enumerate(messages[:-1]):
        if function_of(msg) != function or not want(msg):
            continue
        if function in MASTER_ANSWERED_REQUESTS and not answers(
            msg, messages[index + 1]
        ):
            continue
        return index
    return None


# The first message of a function that passes want, and the message after it:
# the reply, for the requests that the master answers.
def recorded_exchange(
    recording: str, function: int, want: Callable[..., Any] = lambda _msg: True
) -> tuple[bytes, bytes]:
    index = _index_of(recording, function, want)
    if index is None:
        msg = f"{function:#06x} is not in {recording}"
        raise LookupError(msg)
    messages = recorded_messages(recording)
    return messages[index], messages[index + 1]


def first_exchanges(
    function: int, want: Callable[..., Any] = lambda _msg: True
) -> list[tuple[str, bytes, bytes]]:
    return [
        (recording, *recorded_exchange(recording, function, want))
        for recording in SAMPLES
        if _index_of(recording, function, want) is not None
    ]


# The recording is only part of the arguments when the test needs it.
def cases(
    label: str,
    found: list[tuple[str, bytes, bytes]],
    *,
    keep_recording: bool = False,
) -> list[pytest.ParameterSet]:
    skip = 0 if keep_recording else 1
    return [
        pytest.param(*case[skip:], id=f"{label}-{case[0]}") for case in found
    ]


# A TZ string for an offset in seconds east of UTC.
def posix_zone(offset: int) -> str:
    sign = "-" if offset >= 0 else "+"
    hours, rest = divmod(abs(offset), 3600)
    return f"UTC{sign}{hours}:{rest // 60:02d}"


def first_json_line(golden: Callable[..., Path], recording: str) -> bytes:
    path = golden("json", recording)
    return path.read_bytes().splitlines(keepends=True)[0]


def fake_time(
    now: float = FROZEN_TIME, sleep: Callable[..., Any] | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        time=lambda: now,
        localtime=lambda: time.localtime(now),
        gmtime=lambda: time.gmtime(now),
        mktime=time.mktime,
        strptime=time.strptime,
        sleep=sleep or (lambda _seconds: None),
    )


def set_zone(monkeypatch: pytest.MonkeyPatch, zone: str) -> None:
    monkeypatch.setenv("TZ", zone)
    time.tzset()


# The UNIX epoch of a local date and time, given as year, month, day, hour
# and minute.
def local_epoch(*local_time: int) -> float:
    return time.mktime((*local_time, 0, 0, 0, -1))  # type: ignore[arg-type]  # nine items in all


# The local date and time of a UNIX epoch, as year, month, day, hour, minute.
def local_date_time(epoch: float) -> tuple[int, int, int, int, int]:
    return time.localtime(epoch)[:5]


def fake_bus(
    sm: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    bus = SimpleNamespace(timers=[], event=FakeEvent())

    def make_timer(interval: int, function: Callable[..., Any]) -> FakeTimer:
        timer = FakeTimer(interval, function)
        bus.timers.append(timer)
        return timer

    monkeypatch.setattr(threading, "Timer", make_timer)
    monkeypatch.setattr(sm, "master_event", bus.event)
    return bus


def process(
    sm: ModuleType,
    msg: bytes,
    files: SimpleNamespace,
    mode: se.env.RunMode = MASTER_MODE,
    **changes: Any,
) -> None:
    args = make_args(**changes)
    sm.process_msg(
        msg,
        args,
        mode,
        files.state,
        sm.Files(files.line, files.out, files.rec, rejects(files, args)),
    )


def read(
    sm: ModuleType,
    files: SimpleNamespace,
    mode: se.env.RunMode = FILE_MODE,
    **changes: Any,
) -> None:
    args = make_args(**changes)
    sm.read_data(
        args,
        mode,
        files.state,
        sm.Files(files.line, files.out, files.rec, rejects(files, args)),
    )


def install_serial(
    monkeypatch: pytest.MonkeyPatch, line: FakeSerialLine | HeldSerialLine
) -> list[Any]:
    opened = []

    def open_port(name: str, baudrate: int) -> FakeSerialLine | HeldSerialLine:
        opened.append((name, baudrate))
        return line

    monkeypatch.setattr(serial, "Serial", open_port)
    monkeypatch.setattr(
        serial.tools.list_ports,
        "comports",
        lambda: [(DEVICE, "fake port", "n/a")],
    )
    return opened


def patch_threads(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    threads = SimpleNamespace(real=[], stubbed=[])

    class SelectiveThread(threading.Thread):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.spec = kwargs

        def start(self) -> None:
            if self.name == "master thread":
                threads.stubbed.append(self)
            else:
                threads.real.append(self)
                super().start()

    monkeypatch.setattr(threading, "Thread", SelectiveThread)
    return threads


def join_threads(threads: SimpleNamespace) -> None:
    for thread in threads.real:
        thread.join(timeout=5)
        assert not thread.is_alive()


def join_on_sleep(
    monkeypatch: pytest.MonkeyPatch, threads: SimpleNamespace
) -> None:
    # the read thread ends with its line, so the program ends as it waits

    def sleep(_seconds: int) -> None:
        join_threads(threads)

    monkeypatch.setattr(time, "sleep", sleep)


def interrupt_on_sleep(
    monkeypatch: pytest.MonkeyPatch,
    threads: SimpleNamespace,
    *held: HeldSerialLine,
) -> None:

    def sleep(_seconds: int) -> None:
        for line in held:  # release only once all the data is read
            assert line.at_end.wait(timeout=60)
            line.released.set()
        join_threads(threads)
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", sleep)


@pytest.fixture
def sm() -> ModuleType:
    return load_semonitor()


@pytest.fixture
def files(sm: ModuleType) -> SimpleNamespace:
    return make_files(sm)


# --- -n argument -------------------------------------------------------------


@pytest.fixture
def get_nadir(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:

    def run(value: str) -> dt.time | str:
        monkeypatch.setattr(sys, "argv", ["semonitor.py", "-n", value])
        nadir: dt.time | str = se.env.get_args()[0].nadir
        return nadir

    return run


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("default", dt.time(1, 40)),
        ("DEFAULT", dt.time(1, 40)),
        ("0:00", dt.time(0, 0)),
        ("04:05", dt.time(4, 5)),
        ("23:59", dt.time(23, 59)),
        ("event", se.env.NADIR_EVENT),
        ("EVENT", se.env.NADIR_EVENT),
    ],
)
def test_nadir_accepts_a_time_default_or_event(
    get_nadir: Callable[..., Any], value: str, expected: dt.time | str
) -> None:
    assert get_nadir(value) == expected


@pytest.mark.parametrize("value", ["25:00", "1:60", "1:40am", "reset", ""])
def test_nadir_rejects_other_values(
    get_nadir: Callable[..., Any],
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    with pytest.raises(SystemExit) as exit_:
        get_nadir(value)

    assert exit_.value.code == 2
    assert "Invalid nadir" in capsys.readouterr().err


def test_nadir_needs_a_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["semonitor.py", "-n"])

    with pytest.raises(SystemExit) as exit_:
        se.env.get_args()

    assert exit_.value.code == 2


def test_nadir_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["semonitor.py"])

    assert se.env.get_args()[0].nadir is None


# --- terminate ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "level", "msg"),
    [(0, logging.INFO, "all done"), (3, logging.ERROR, "it broke")],
)
def test_terminate_exits_and_logs_the_reason(
    sm: ModuleType,
    caplog: pytest.LogCaptureFixture,
    code: int,
    level: int,
    msg: str,
) -> None:
    with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as exit_:
        sm.terminate(code, msg)

    assert exit_.value.code == code
    assert caplog.record_tuples == [("semonitor_under_test", level, msg)]


def test_terminate_defaults_to_success(sm: ModuleType) -> None:
    with pytest.raises(SystemExit) as exit_:
        sm.terminate()

    assert exit_.value.code == 0


# --- process_msg --------------------------------------------------------------


# Synthetic: no recording has a message that is too short, or function 0.
# The damaged message is a real one with its checksum spoiled.
@pytest.mark.parametrize(
    "msg",
    [
        pytest.param(b"too short", id="too-short"),
        pytest.param(frame(0, b"\x01" * 20), id="function-0"),
        *[
            pytest.param(corrupt(req), id=f"bad-checksum-{recording}")
            for recording, req, _ in first_exchanges(POST_DATA)
        ],
    ],
)
def test_message_without_function_is_ignored(
    sm: ModuleType,
    files: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    msg: bytes,
) -> None:
    with caplog.at_level(se.logutils.LOG_LEVEL_DATA):
        process(sm, msg, files)

    assert "Ignoring this message" in caplog.text
    assert not files.line.written
    assert not files.out.getvalue()


@pytest.mark.parametrize(
    ("recording", "req", "_reply"),
    cases(
        "performance-data",
        first_exchanges(POST_DATA, carries_data),
        keep_recording=True,
    ),
)
def test_performance_data_is_written_as_json(
    sm: ModuleType,
    files: SimpleNamespace,
    golden: Callable[..., Any],
    recording: str,
    req: bytes,
    _reply: bytes,
) -> None:
    process(sm, req, files, FILE_MODE)

    assert files.out.getvalue() == first_json_line(golden, recording)


@pytest.mark.parametrize(
    ("req", "_reply"),
    cases("no-performance-data", first_exchanges(POST_DATA, carries_no_data)),
)
def test_no_performance_data_means_nothing_is_written(
    sm: ModuleType, files: SimpleNamespace, req: bytes, _reply: bytes
) -> None:
    process(sm, req, files, FILE_MODE)

    assert not files.out.getvalue()


@pytest.mark.parametrize(
    ("req", "ack"),
    cases("post-data", first_exchanges(POST_DATA))
    + cases("encryption-key", first_exchanges(ENCRYPTION_KEY)),
)
def test_data_and_keys_are_acknowledged(
    sm: ModuleType, files: SimpleNamespace, req: bytes, ack: bytes
) -> None:
    process(sm, req, files)

    assert bytes(files.line.written) == MAGIC + ack
    assert files.rec.getvalue() == MAGIC + ack


@pytest.mark.parametrize(
    ("req", "reply"),
    cases("time-request", first_exchanges(GET_GMT)),
)
def test_time_request_is_answered_like_the_real_master_did(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    req: bytes,
    reply: bytes,
) -> None:
    (stamp, offset) = struct.unpack("<Ll", reply[HEADER.size :][:8])
    set_zone(monkeypatch, posix_zone(offset))
    monkeypatch.setattr(sm, "time", fake_time(stamp))

    process(sm, req, files)

    assert bytes(files.line.written) == MAGIC + reply
    assert files.rec.getvalue() == MAGIC + reply


# Synthetic: FROZEN_TIME is 22:13 UTC, so zones far enough ahead of UTC
# are on the next date.
@pytest.mark.parametrize(
    ("zone", "offset"),
    [
        pytest.param("UTC0", 0, id="utc"),
        pytest.param("EST5", -5 * 3600, id="behind-utc"),
        pytest.param("CET-1", 3600, id="ahead-of-utc"),
        pytest.param(
            "EET-2",
            2 * 3600,
            id="ahead-of-utc-past-midnight",
        ),
        pytest.param(
            "IST-5:30",
            (5 * 3600) + (30 * 60),
            id="half-hour-zone",
        ),
    ],
)
def test_time_reply_has_the_offset_of_the_zone(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    zone: str,
    offset: int,
) -> None:
    set_zone(monkeypatch, zone)
    monkeypatch.setattr(sm, "time", fake_time(FROZEN_TIME))

    process(sm, frame(GET_GMT, seq=5), files)

    reply = frame(
        RESP_GMT,
        struct.pack("<Ll", FROZEN_TIME, offset),
        seq=5,
        source=MASTER_ADDR,
        dest=SLAVE,
    )
    assert bytes(files.line.written) == MAGIC + reply


# --- process_msg: repair ----------------------------------------------------

# A frame of no data whose checksum has one bit wrong: bit 7 of the high byte
# was received as 1, the crc level clears it again.
CRC_HI_WRONG = bytes.fromhex("0000ffffef01ba4c1273feffffff9a038adb")


def test_a_frame_with_a_wrong_crc_bit_is_ignored_unless_repaired(
    sm: ModuleType, files: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(se.logutils.LOG_LEVEL_DATA):
        process(sm, CRC_HI_WRONG, files, FILE_MODE)

    assert "Checksum error" in caplog.text
    assert "Ignoring this message" in caplog.text
    assert "Repaired frame" not in caplog.text


def test_a_repaired_frame_is_processed_as_a_message(
    sm: ModuleType, files: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(se.logutils.LOG_LEVEL_DATA):
        process(sm, CRC_HI_WRONG, files, FILE_MODE, repair=["crc"])

    assert "Repaired frame seq 495 " in caplog.text
    assert "Ignoring this message" not in caplog.text


# --- process_msg: inverter time ---------------------------------------------

# the recording with the performance data of an inverter, see the test below
INVERTER_RECORDING = "oliv3r"


def inverter_time(stamp: str) -> dict[str, dict[str, dict[str, str]]]:
    (date, clock) = stamp.split(" ")
    return {
        "inverters": {"73124CBA": {"Date": date, "Time": clock}},
        "optimizers": {},
    }


@pytest.mark.parametrize(
    ("ahead", "word"),
    [
        pytest.param(301, "ahead of", id="ahead"),
        pytest.param(-301, "behind", id="behind"),
    ],
)
def test_time_request_warns_when_the_clock_is_out_of_sync(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ahead: int,
    word: str,
) -> None:
    stamp = "2026-11-23 12:00:00"
    now = time.mktime((2026, 11, 23, 12, 0, 0, 0, 0, -1)) + ahead
    monkeypatch.setattr(sm, "time", fake_time(now))
    sm.get_inverter_time(inverter_time(stamp))

    with caplog.at_level(logging.WARNING):
        process(sm, frame(GET_GMT, seq=5), files)

    assert caplog.record_tuples == [
        (
            "semonitor_under_test",
            logging.WARNING,
            f"our clock is 301 seconds {word} the inverter's, check the system time",
        )
    ]
    # the time is still answered
    assert bytes(files.line.written).startswith(MAGIC)


@pytest.mark.parametrize("ahead", [300, -300])
def test_time_request_does_not_warn_within_the_tolerance(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ahead: int,
) -> None:
    stamp = "2026-11-23 12:00:00"
    now = time.mktime((2026, 11, 23, 12, 0, 0, 0, 0, -1)) + ahead
    monkeypatch.setattr(sm, "time", fake_time(now))
    sm.get_inverter_time(inverter_time(stamp))

    with caplog.at_level(logging.WARNING):
        process(sm, frame(GET_GMT, seq=5), files)

    assert not caplog.records


def test_time_request_does_not_warn_before_the_inverter_time_is_known(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sm, "time", fake_time(FROZEN_TIME))

    with caplog.at_level(logging.WARNING):
        process(sm, frame(GET_GMT, seq=5), files)

    assert not caplog.records


def test_invalid_inverter_time_is_not_compared(
    sm: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sm, "time", fake_time(FROZEN_TIME))
    sm.get_inverter_time(
        {
            "inverters": {"73124CBA": {"Date": "invalid", "Time": "invalid"}},
            "optimizers": {},
        }
    )

    assert sm.inverter_skew["seconds"] is None
    with caplog.at_level(logging.WARNING):
        sm.check_time_skew()

    assert not caplog.records


def has_inverter_time(msg: bytes) -> bool:
    data = se.data.parse_data(POST_DATA, se.msg.parse_msg(msg)[4])
    return any(
        rec.get("Date") != "invalid" for rec in data["inverters"].values()
    )


def test_performance_data_of_the_inverter_sets_the_time_it_is_checked_against(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    req = next(
        msg
        for msg in recorded_messages(INVERTER_RECORDING)
        if function_of(msg) == POST_DATA
        and carries_data(msg)
        and has_inverter_time(msg)
    )
    monkeypatch.setattr(sm, "time", fake_time(FROZEN_TIME))

    with caplog.at_level(logging.WARNING):
        process(sm, req, files)
        process(sm, frame(GET_GMT, seq=5), files)

    skew = sm.inverter_skew["seconds"]
    assert skew is not None
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.WARNING,
            f"our clock is {abs(int(skew))} seconds ahead of the inverter's, check the system time",
        )
    ]


@pytest.mark.parametrize(
    ("req", "_reply"),
    cases("master-grant-ack", first_exchanges(GRANT_ACK)),
)
def test_master_grant_ack_releases_the_bus(
    sm: ModuleType, files: SimpleNamespace, req: bytes, _reply: bytes
) -> None:
    process(sm, req, files)

    assert sm.master_event.is_set()
    assert files.state["masterEvent"][1] is True
    assert not files.line.written


def test_master_grant_ack_with_data_releases_the_bus(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    process(sm, frame(GRANT_ACK, b"\x01\x02"), files)

    assert sm.master_event.is_set()


@pytest.mark.parametrize(
    ("req", "_reply"),
    cases("post-data", first_exchanges(POST_DATA))
    + cases("time-request", first_exchanges(GET_GMT))
    + cases("encryption-key", first_exchanges(ENCRYPTION_KEY))
    + cases("master-grant-ack", first_exchanges(GRANT_ACK)),
)
def test_file_mode_never_replies(
    sm: ModuleType, files: SimpleNamespace, req: bytes, _reply: bytes
) -> None:
    process(sm, req, files, FILE_MODE)

    assert not files.line.written
    assert not files.rec.getvalue()
    assert not sm.master_event.is_set()


@pytest.mark.parametrize(
    ("req", "_reply"),
    cases("encrypted-data", first_exchanges(ENCRYPTED_DATA))
    + cases("master-grant", first_exchanges(GRANT))
    + cases("acknowledgment", first_exchanges(ACK)),
)
def test_other_functions_are_not_answered(
    sm: ModuleType, files: SimpleNamespace, req: bytes, _reply: bytes
) -> None:
    process(sm, req, files)

    assert not files.line.written
    assert not sm.master_event.is_set()


# --- process_msg: values out of range -----------------------------------------

INVERTER_ID = 0x73124CBA
# the values of an inverter, by index in INV_IN_FMT (see dataparams)
INVERTER_VALUES = {2: 300, 3: 25.0, 4: 100.0, 6: 230.0, 7: 5.0, 8: 50.0}
INVERTER_VALUES |= {11: 350.0, 18: 5000.0, 23: 1000.0}


def inverter_record(
    changes: dict[int, Any] | None = None, inv_id: int = INVERTER_ID
) -> bytes:
    values = [0 if c == "L" else 0.0 for c in se.dataparams.INV_IN_FMT[1:]]
    for index, value in {**INVERTER_VALUES, **(changes or {})}.items():
        values[index] = value
    dev = struct.pack(se.dataparams.INV_IN_FMT, *values)
    return struct.pack("<HLH", se.data.DEVICE_INVERTER, inv_id, len(dev)) + dev


def inverter_post(changes: dict[int, Any] | None = None) -> bytes:
    return frame(
        se.commands.PROT_CMD_SERVER_POST_DATA, inverter_record(changes)
    )


# optimizers: the timestamp starts the body, Vmod is the first float after it
STAMP = 1451651868
GOOD_OPT = 0x00000A01  # parsed as "A01"
BAD_OPT = 0x00000A02  # parsed as "A02"


def optimizer_record(opt_id: int, vmod: float = 38.0) -> bytes:
    body = struct.pack(
        se.dataparams.OPT_IN_FMT,
        STAMP,
        0x73124CBA,
        0,
        1000,
        vmod,
        37.0,
        8.5,
        120.0,
        40.0,
    )
    return struct.pack("<HLH", 0x0000, opt_id, len(body)) + body


def opt_frame(*records: bytes) -> bytes:
    return frame(se.commands.PROT_CMD_SERVER_POST_DATA, b"".join(records))


def test_values_out_of_range_are_logged_as_an_error_and_passed_on(
    sm: ModuleType, files: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    msg = inverter_post({18: 6.9513e34})

    with caplog.at_level(logging.ERROR):  # the default level shows it
        process(sm, msg, files)

    (record,) = caplog.records
    assert record.levelno == logging.ERROR
    assert "Values out of range: inverter 73124CBA Pmax=6.9513" in caplog.text
    assert msg.hex() in caplog.text
    assert b"73124CBA" in files.out.getvalue()
    assert files.line.written  # the ack, in master mode


def test_strict_discards_values_out_of_range(
    sm: ModuleType, files: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    msg = inverter_post({18: 6.9513e34})

    with caplog.at_level(logging.ERROR):
        process(sm, msg, files, strict=True)

    assert "(discarded)" in caplog.text
    assert files.out.getvalue() == b""
    assert replies(files) == [NACK]


@pytest.mark.parametrize("strict", [False, True])
def test_unusual_values_are_logged_as_a_warning_and_never_discarded(
    sm: ModuleType,
    files: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    *,
    strict: bool,
) -> None:
    msg = inverter_post({8: 75.0})  # 75 Hz: outside 40..70, inside 0..110

    with caplog.at_level(logging.WARNING):
        process(sm, msg, files, strict=strict)

    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert (
        "Values outside the usual range: inverter 73124CBA Freq=75.0"
        in caplog.text
    )
    assert "discarded" not in caplog.text
    assert b"73124CBA" in files.out.getvalue()
    assert files.line.written


def test_a_frame_out_of_range_is_counted_in_the_summary(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    process(sm, inverter_post({18: 6.9513e34}), files)

    expected = (
        "0 messages rejected (0 look repairable with -R crc, 0 with -R data, "
        "0 with -R length), 0 repaired at level crc, 0 at level data, "
        "0 at level length, 1 with values out of range"
    )
    assert se.msg.TALLY.take_summary() == (logging.ERROR, expected)


def test_strict_passes_values_in_range(
    sm: ModuleType, files: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        process(sm, inverter_post(), files, strict=True)

    assert not caplog.text
    assert b"73124CBA" in files.out.getvalue()
    assert files.line.written


RATED_5000 = {None: (5000.0, None)}


def test_rated_power_logs_an_error_without_strict(
    sm: ModuleType, files: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    msg = inverter_post({23: 6000.0})  # Pac 6 kW on a 5 kW unit

    with caplog.at_level(logging.ERROR):
        process(sm, msg, files, rated_power=RATED_5000)

    (record,) = caplog.records
    assert record.levelno == logging.ERROR
    assert "Values out of range: inverter 73124CBA Pac=6000.0" in caplog.text
    assert "(discarded)" not in caplog.text
    assert b"73124CBA" in files.out.getvalue()


def test_rated_power_with_strict_discards_the_frame(
    sm: ModuleType, files: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    msg = inverter_post({23: 6000.0})

    with caplog.at_level(logging.ERROR):
        process(sm, msg, files, strict=True, rated_power=RATED_5000)

    assert "Values out of range (discarded): inverter 73124CBA Pac=6000.0" in (
        caplog.text
    )
    assert files.out.getvalue() == b""
    assert replies(files) == [NACK]


def test_the_same_frame_passes_without_rated_power(
    sm: ModuleType, files: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        process(sm, inverter_post({23: 6000.0}), files, strict=True)

    assert not caplog.text
    assert b"73124CBA" in files.out.getvalue()


def test_a_discarded_frame_is_written_as_received(
    sm: ModuleType, files: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    msg = inverter_post({23: 6000.0})  # Pac 6 kW on a 5 kW unit

    with caplog.at_level(logging.ERROR):
        process(sm, msg, files, strict=True, rated_power=RATED_5000)

    # the barker, then the frame byte for byte, with its own CRC
    assert files.rej_rec.getvalue() == MAGIC + msg
    assert files.out.getvalue() == b""
    assert replies(files) == [NACK]


def test_a_frame_with_a_bad_record_is_written_whole(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    msg = opt_frame(
        optimizer_record(GOOD_OPT, vmod=38.0),
        optimizer_record(BAD_OPT, vmod=200.0),
    )

    process(sm, msg, files, strict=True)

    assert files.rej_rec.getvalue() == MAGIC + msg
    assert files.out.getvalue() == b""
    assert replies(files) == [NACK]


def test_a_resent_frame_is_written_again(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    msg = opt_frame(
        optimizer_record(GOOD_OPT), optimizer_record(BAD_OPT, vmod=200.0)
    )

    process(sm, msg, files, strict=True)
    process(sm, msg, files, strict=True)

    assert files.rej_rec.getvalue() == (MAGIC + msg) * 2


def test_a_discarded_frame_is_nacked_as_a_reply(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    msg = inverter_post({18: 6.9513e34})

    process(sm, msg, files, strict=True)

    (reply,) = bytes(files.line.written).split(MAGIC)[1:]
    assert function_of(reply) == NACK
    assert answers(msg, reply)


def test_the_same_frame_is_nacked_up_to_max_then_acked(
    sm: ModuleType, files: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    msg = inverter_post({18: 6.9513e34})

    with caplog.at_level(logging.WARNING):
        for _ in range(sm.MAX_NACKS + 1):
            process(sm, msg, files, strict=True)

    assert replies(files) == [NACK] * sm.MAX_NACKS + [ACK]
    assert f"NACKed {sm.MAX_NACKS} times, frame acknowledged and discarded" in (
        caplog.text
    )
    assert files.out.getvalue() == b""


def test_the_count_starts_over_after_the_ack(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    msg = inverter_post({18: 6.9513e34})

    for _ in range(sm.MAX_NACKS + 2):
        process(sm, msg, files, strict=True)

    assert replies(files) == [NACK] * sm.MAX_NACKS + [ACK, NACK]


def test_a_resent_frame_with_a_new_sequence_number_is_the_same_frame(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    data = inverter_record({18: 6.9513e34})

    for seq in range(1, sm.MAX_NACKS + 2):
        process(sm, frame(POST_DATA, data, seq=seq), files, strict=True)

    assert replies(files) == [NACK] * sm.MAX_NACKS + [ACK]


def test_another_frame_out_of_range_does_not_reset_the_count(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    first = inverter_post({18: 6.9513e34})
    second = inverter_post({18: 7.0e34})

    for _ in range(sm.MAX_NACKS):
        process(sm, first, files, strict=True)
    process(sm, second, files, strict=True)

    assert replies(files) == [NACK] * sm.MAX_NACKS + [ACK]


def test_a_frame_in_range_does_not_reset_the_count(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    msg = inverter_post({18: 6.9513e34})

    for _ in range(sm.MAX_NACKS):
        process(sm, msg, files, strict=True)
        process(sm, inverter_post(), files, strict=True)
    process(sm, msg, files, strict=True)

    assert replies(files) == [NACK, ACK] * sm.MAX_NACKS + [ACK]


def test_each_inverter_has_its_own_count(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    data = inverter_record({18: 6.9513e34})

    for _ in range(sm.MAX_NACKS):
        process(sm, frame(POST_DATA, data), files, strict=True)
    process(sm, frame(POST_DATA, data, source=SLAVE + 1), files, strict=True)
    process(sm, frame(POST_DATA, data), files, strict=True)

    assert replies(files) == [NACK] * (sm.MAX_NACKS + 1) + [ACK]


def test_without_strict_a_frame_out_of_range_is_acked(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    process(sm, inverter_post({18: 6.9513e34}), files)

    assert replies(files) == [ACK]


@pytest.mark.parametrize(
    "mode", [FILE_MODE, LISTEN_MODE], ids=["file", "not-master"]
)
def test_only_the_master_nacks(
    sm: ModuleType,
    files: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    mode: se.env.RunMode,
) -> None:
    msg = inverter_post({18: 6.9513e34})

    with caplog.at_level(logging.WARNING):
        for _ in range(sm.MAX_NACKS + 1):
            process(sm, msg, files, mode, strict=True)

    assert not files.line.written
    assert "NACKed" not in caplog.text
    assert files.out.getvalue() == b""


@pytest.mark.parametrize(
    "changes", [{}, {8: 75.0}], ids=["in-range", "warning-only"]
)
def test_frames_that_are_not_discarded_write_no_rejects(
    sm: ModuleType, files: SimpleNamespace, changes: dict[int, Any]
) -> None:
    process(sm, inverter_post(changes), files, strict=True)

    assert files.rej_rec.getvalue() == b""


def test_without_strict_nothing_is_rejected(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    process(sm, inverter_post({23: 6000.0}), files, rated_power=RATED_5000)

    assert files.rej_rec.getvalue() == b""


def test_the_rej_rec_replays_to_the_same_error_without_strict(
    run_semonitor: Callable[..., Any],
) -> None:
    msg = opt_frame(
        optimizer_record(GOOD_OPT), optimizer_record(BAD_OPT, vmod=200.0)
    )
    Path("in.rec").write_bytes(MAGIC + msg)

    run = run_semonitor("-x", "--strict", "-r", "out.rec", "in.rec")

    assert run.returncode == 0
    assert "(discarded)" in run.stderr
    assert Path("out.rej.rec").read_bytes() == MAGIC + msg

    replay = run_semonitor("-x", "out.rej.rec")

    assert replay.returncode == 0
    assert "(discarded)" not in replay.stderr
    assert out_of_range_line(replay.stderr) == out_of_range_line(run.stderr)
    assert "Values out of range: optimizer A02 Vmod=200.0" in replay.stderr
    (line,) = replay.stdout.decode("latin-1").splitlines()
    assert sorted(json.loads(line)["optimizers"]) == ["A01", "A02"]


def out_of_range_line(stderr: str) -> str:
    (line,) = [
        text
        for text in stderr.splitlines()
        if text.startswith("Values out of range")
    ]
    return line.replace(" (discarded)", "")


def test_rejects_replay_to_the_same_value_out_of_range(
    run_semonitor: Callable[..., Any],
) -> None:
    msg = inverter_post({23: 6000.0})
    Path("in.rec").write_bytes(MAGIC + msg)

    run = run_semonitor(
        "-x", "--strict", "--rated-power", "5000", "-r", "out.rec", "in.rec"
    )

    assert run.returncode == 0
    assert Path("out.rej.rec").read_bytes() == MAGIC + msg

    replay = run_semonitor("-x", "--rated-power", "5000", "out.rej.rec")

    assert replay.returncode == 0
    assert "Values out of range: inverter 73124CBA Pac=6000.0" in replay.stderr
    assert "(discarded)" not in replay.stderr


def test_the_o_file_never_gets_a_rejects_file(
    run_semonitor: Callable[..., Any],
) -> None:
    Path("in.rec").write_bytes(MAGIC + inverter_post({23: 6000.0}))

    run = run_semonitor(
        "-x",
        "--strict",
        "--rated-power",
        "5000",
        "-r",
        "out.rec",
        "-o",
        "out.json",
        "in.rec",
    )

    assert "(discarded)" in run.stderr
    assert sorted(p.name for p in Path().glob("*.rej*")) == ["out.rej.rec"]


def test_strict_without_r_drops_the_frame_and_writes_no_rejects(
    run_semonitor: Callable[..., Any],
) -> None:
    Path("in.rec").write_bytes(MAGIC + inverter_post({23: 6000.0}))

    run = run_semonitor("-v", "--strict", "--rated-power", "5000", "in.rec")

    assert "(discarded)" in run.stderr
    assert run.stdout == b""
    assert not list(Path().glob("*.rej*"))


# --- process_msg: end-of-day event --------------------------------------------


def test_event_mode_starts_without_an_end_of_day_event(sm: ModuleType) -> None:
    assert not sm.eod_event.is_set()


def test_end_of_day_event_is_seen_in_event_mode(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    eod = messages_with_event(EOD_RECORDING, 0)[0]

    process(sm, eod, files, nadir=se.env.NADIR_EVENT)

    assert sm.eod_event.is_set()


def test_data_is_written_and_acknowledged_before_the_event_exits(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    eod = messages_with_event(EOD_RECORDING, 0)[0]

    process(sm, eod, files, nadir=se.env.NADIR_EVENT)

    assert b"73124CBA" in files.out.getvalue()
    assert files.line.written  # the ack, in master mode
    assert sm.eod_event.is_set()


def test_wake_events_do_not_end_the_run(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    messages = messages_with_event(WAKE_RECORDING, 1)
    assert messages

    for msg in messages:
        process(sm, msg, files, nadir=se.env.NADIR_EVENT)

    assert not sm.eod_event.is_set()


def test_other_event_types_do_not_end_the_run(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    # Type 114 is junk that shows up in the recordings
    for msg in messages_with_event(EOD_RECORDING, 114):
        process(sm, msg, files, nadir=se.env.NADIR_EVENT)

    assert not sm.eod_event.is_set()


def test_end_of_day_event_is_ignored_without_event_mode(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    eod = messages_with_event(EOD_RECORDING, 0)[0]

    process(sm, eod, files)

    assert not sm.eod_event.is_set()


# --- read_data ----------------------------------------------------------------


def run_line(
    sm: ModuleType,
    caplog: pytest.LogCaptureFixture,
    data: bytes,
    mode: se.env.RunMode,
) -> tuple[SimpleNamespace, int]:
    """Read data from a line, and count the ignored messages it logs."""
    files = make_files()
    files.line = FakeLine(data)
    caplog.clear()
    with caplog.at_level(se.logutils.LOG_LEVEL_DATA):
        read(sm, files, mode)
    return (files, caplog.text.count("Ignoring this message"))


@pytest.mark.parametrize(
    "mode", [FILE_MODE, LISTEN_MODE], ids=["file", "serial-listen"]
)
def test_a_partial_message_before_the_first_magic_number_is_discarded(
    sm: ModuleType,
    caplog: pytest.LogCaptureFixture,
    golden: Callable[..., Any],
    sample: str,
    mode: se.env.RunMode,
) -> None:
    rec = golden("rec", sample).read_bytes()
    partial = recorded_messages(sample)[1][5:]

    (plain, plain_ignored) = run_line(sm, caplog, rec, mode)
    (cut, cut_ignored) = run_line(sm, caplog, partial + rec, mode)

    assert plain.out.getvalue() == golden("json", sample).read_bytes()
    assert cut.out.getvalue() == plain.out.getvalue()
    # The partial message is no frame, as it has no magic number in front of
    # it. It is discarded before the first magic number, in every mode, and
    # is not handed on as a message to be ignored.
    assert cut_ignored == plain_ignored
    assert "Discarding" in caplog.text
    assert not cut.line.written
    assert not sm.thread_lock.locked()


def test_every_frame_that_is_not_whole_is_rejected_with_a_reason(
    sm: ModuleType,
    files: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    golden: Callable[..., Any],
    sample: str,
) -> None:
    rec = golden("rec", sample).read_bytes()
    files.line = FakeLine(rec)
    with caplog.at_level(logging.ERROR, logger="se.msg"):
        read(sm, files, FILE_MODE)

    assert files.out.getvalue() == golden("json", sample).read_bytes()
    frames = rec.split(MAGIC)[1:-1]
    rejected = [
        r
        for r in caplog.records
        if r.name == "se.msg" and r.levelno == logging.ERROR
    ]
    not_whole = [frame for frame in frames if not is_whole(frame)]
    # A frame with a whole header is rejected with an error of its own, also
    # if it ends before its checksum and the bytes of the next magic number
    # are read as the checksum. A header cut short by the next magic number is
    # no frame: it is skipped without a message, and counted in the summary.
    fragments = [
        frame for frame in not_whole if len(frame) < se.msg.MSG_HDR_LEN
    ]
    assert len(rejected) == len(not_whole) - len(fragments)
    assert all(r.getMessage() for r in rejected)
    assert se.msg.TALLY.rejected >= len(not_whole)


@pytest.mark.parametrize(
    ("stream", "logged"),
    [
        pytest.param(b"", True, id="empty"),
        pytest.param(b"x" + MAGIC + b"y", True, id="data"),
    ],
)
def test_end_of_file_ends_the_reading(
    sm: ModuleType,
    files: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    stream: bytes,
    *,
    logged: bool,
) -> None:
    files.line = FakeLine(stream)

    with caplog.at_level(logging.INFO):
        read(sm, files)

    assert ("End of file" in caplog.text) is logged
    assert not files.out.getvalue()


def test_messages_of_zeros_or_nothing_are_ignored(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
) -> None:
    # A frame of zeros is never read whole, so the reader is given them
    seen = []
    monkeypatch.setattr(sm, "process_msg", lambda msg, *_rest: seen.append(msg))
    good, _ = recorded_exchange(sample, POST_DATA, carries_data)
    replies = iter(
        [(b"", False), (bytes(8), False), (good, False), (b"\x00\x01", True)]
    )
    monkeypatch.setattr(
        sm.se.msg.MsgReader, "read_msg", lambda *_args: next(replies)
    )

    read(sm, files)

    assert seen == [good, b"\x00\x01"]


def test_message_that_fails_to_parse_is_logged_and_skipped(
    sm: ModuleType,
    files: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    golden: Callable[..., Any],
    sample: str,
) -> None:
    broken = frame(POST_DATA, b"\x00\x01")
    good, _ = recorded_exchange(sample, POST_DATA, carries_data)
    files.line = FakeLine(b"x" + MAGIC + broken + MAGIC + good)

    with caplog.at_level(logging.INFO):
        read(sm, files)

    assert "Failed to parse message" in caplog.text
    assert files.out.getvalue() == first_json_line(golden, sample)
    assert not sm.thread_lock.locked()
    assert files.state["threadLock"][1] is False


def test_message_that_fails_to_parse_stops_the_reading_with_x(
    sm: ModuleType, files: SimpleNamespace, sample: str
) -> None:
    good, _ = recorded_exchange(sample, POST_DATA, carries_data)
    files.line = FakeLine(
        b"x" + MAGIC + frame(POST_DATA, b"\x00\x01") + MAGIC + good
    )

    with pytest.raises(struct.error):
        read(sm, files, xerror=True)

    assert not files.out.getvalue()
    assert not sm.thread_lock.locked()


# --- master_grant -------------------------------------------------------------


@pytest.mark.parametrize(
    ("grant", "_reply"),
    cases("master-grant", first_exchanges(GRANT)),
)
def test_master_grant_sends_the_grant_of_the_real_master(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    grant: bytes,
    _reply: bytes,
) -> None:
    fake_bus(sm, monkeypatch)  # or the real 10 second timeout is waited for
    seq, _, dest, _ = fields(grant)
    slave_arg = f"{dest:08x}"
    Path(sm.SEQ_FILE_NAME).write_text(f"{seq - 1}\n")

    sm.master_grant(files.state, files.line, files.rec, slave_arg)

    assert bytes(files.line.written) == MAGIC + grant
    assert files.rec.getvalue() == MAGIC + grant
    assert Path(sm.SEQ_FILE_NAME).read_text() == f"{seq}\n"


def test_master_grant_hands_over_the_bus_until_the_slave_releases_it(
    sm: ModuleType, files: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = fake_bus(sm, monkeypatch)
    lock_held: dict[str, Any] = {"write": [], "wait": []}
    write = files.line.write

    def probe_write(data: bytes) -> int:
        lock_held["write"].append(sm.thread_lock.locked())
        written: int = write(data)
        return written

    def slave_releases_the_bus() -> None:
        lock_held["wait"].append(sm.thread_lock.locked())
        bus.event.set()

    monkeypatch.setattr(files.line, "write", probe_write)
    bus.event.on_wait = slave_releases_the_bus

    sm.master_grant(files.state, files.line, files.rec, SLAVE_ARG)

    grant = MAGIC + frame(GRANT, seq=1, source=MASTER_ADDR, dest=SLAVE)
    assert bytes(files.line.written) == grant
    assert files.rec.getvalue() == grant
    # The grant is sent under the lock, but the reply must be able to come in.
    assert lock_held == {"write": [True], "wait": [False]}
    (timer,) = bus.timers
    assert timer.interval == sm.MASTER_MSG_TIMEOUT
    assert timer.started
    assert timer.canceled
    assert bus.event.waits == 1
    assert files.state["masterTimer"][1] is False
    assert files.state["masterEvent"][1] is True


def test_master_grant_releases_the_bus_when_the_slave_is_silent(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bus = fake_bus(sm, monkeypatch)

    def timeout() -> None:
        bus.timers[0].function()

    bus.event.on_wait = timeout

    with caplog.at_level(logging.DEBUG):
        sm.master_grant(files.state, files.line, files.rec, SLAVE_ARG)

    assert "RS485 master ack timeout" in caplog.text
    assert bus.event.is_set()
    assert bus.timers[0].canceled
    assert files.state["masterTimer"][1] is False


# --- master_commands ----------------------------------------------------------


def test_master_commands_grant_all_slaves_over_and_over(
    sm: ModuleType, files: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    granted = []
    sleeps: list[Any] = []

    def grant(
        state: dict[str, list[bool | float]],
        line: FakeLine,
        rec: io.BytesIO,
        slave: str,
    ) -> None:
        granted.append((state, line, rec, slave))

    def sleep(seconds: int) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise StopLoopError

    monkeypatch.setattr(sm, "master_grant", grant)
    monkeypatch.setattr(sm, "time", fake_time(sleep=sleep))

    slaves = ["a1", "b2"]

    with pytest.raises(StopLoopError):
        sm.master_commands(files.state, files.line, files.rec, slaves)

    assert granted == [
        (files.state, files.line, files.rec, slave) for slave in slaves * 2
    ]
    assert sleeps == [sm.MASTER_MSG_INTERVAL] * 2
    assert files.state["masterThread"][1] is True


# --- do_commands --------------------------------------------------------------


COMMANDS = [["1f", "h1234", "l01020304", "b07"], ["20"]]


def _recordings_with(function: int) -> set[str]:
    return {recording for recording, _, _ in first_exchanges(function)}


# Send COMMANDS to a slave that answers them, with no delay. The answers are
# real messages: an acknowledgment, then a time. Only recordings that have
# both are used.
COMMAND_RECORDINGS = [
    recording
    for recording in SAMPLES
    if recording in _recordings_with(POST_DATA)
    and recording in _recordings_with(GET_GMT)
]


@pytest.fixture(params=COMMAND_RECORDINGS)
def command_recording(request: pytest.FixtureRequest) -> str:
    param: str = request.param
    return param


@pytest.fixture
def command_run(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    command_recording: str,
) -> SimpleNamespace:
    sleeps: list[Any] = []
    monkeypatch.setattr(sm, "time", fake_time(sleep=sleeps.append))
    (_, ack) = recorded_exchange(command_recording, POST_DATA)
    (_, time_reply) = recorded_exchange(command_recording, GET_GMT)
    files.line = FakeLine(MAGIC + ack + MAGIC + time_reply + MAGIC)
    return SimpleNamespace(sleeps=sleeps, time_reply=time_reply)


def sent_commands() -> list[bytes]:
    first = struct.pack("<hlb", 0x1234, 0x01020304, 7)
    return [
        MAGIC + frame(function, data, seq=seq, source=MASTER_ADDR, dest=SLAVE)
        for seq, function, data in ((1, 0x1F, first), (2, 0x20, b""))
    ]


def test_commands_are_sent_and_their_responses_written(
    sm: ModuleType, files: SimpleNamespace, command_run: SimpleNamespace
) -> None:
    args = make_args(commands=COMMANDS, slaves=[SLAVE_ARG])

    sm.do_commands(
        args,
        COMMAND_MODE,
        files.state,
        sm.Files(files.line, files.out, files.rec),
    )

    assert bytes(files.line.written) == b"".join(sent_commands())
    assert files.rec.getvalue().startswith(sent_commands()[0])
    (stamp, offset) = struct.unpack(
        "<Ll", command_run.time_reply[HEADER.size :][:8]
    )
    written = [json.loads(line) for line in files.out.getvalue().splitlines()]
    assert written == [
        {"command": 0x1F, "data": "", "response": ACK, "sequence": 1},
        {
            "command": 0x20,
            "data": {"time": stamp, "tz": offset},
            "response": RESP_GMT,
            "sequence": 2,
        },
    ]
    assert command_run.sleeps == [sm.COMMAND_DELAY] * 2
    assert Path(sm.SEQ_FILE_NAME).read_text() == "2\n"


@pytest.mark.usefixtures("command_run")
def test_unsigned_parameters_of_a_command_are_sent_unsigned(
    sm: ModuleType, files: SimpleNamespace
) -> None:
    args = make_args(commands=[["1f", "HFFFF", "LFFFFFFFF"]], slaves=["7f"])

    sm.do_commands(
        args,
        COMMAND_MODE,
        files.state,
        sm.Files(files.line, files.out, files.rec),
    )

    sent = frame(
        0x1F,
        struct.pack("<HL", 0xFFFF, 0xFFFFFFFF),
        seq=1,
        source=MASTER_ADDR,
        dest=0x7F,
    )
    assert bytes(files.line.written) == MAGIC + sent


def test_master_gives_the_bus_to_the_slave_after_each_command(
    sm: ModuleType,
    files: SimpleNamespace,
    command_run: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent_when_granted = []

    def grant(
        _state: dict[str, list[float | str]],
        line: FakeLine,
        _rec: io.BytesIO,
        slave: str,
    ) -> None:
        sent_when_granted.append((len(line.written), slave))

    monkeypatch.setattr(sm, "master_grant", grant)
    args = make_args(commands=COMMANDS, slaves=[SLAVE_ARG, "ignored"])

    sm.do_commands(
        args,
        MASTER_MODE,
        files.state,
        sm.Files(files.line, files.out, files.rec),
    )

    first_length = len(sent_commands()[0])
    assert sent_when_granted == [
        (first_length, SLAVE_ARG),
        (len(b"".join(sent_commands())), SLAVE_ARG),
    ]
    assert command_run.sleeps == [sm.COMMAND_DELAY] * 2


# --- start_master -------------------------------------------------------------


def test_start_master_starts_a_daemon_thread(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    created = []

    class FakeThread:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.daemon = False
            self.started = False
            created.append(self)

        def start(self) -> None:
            self.started = True

    monkeypatch.setattr(threading, "Thread", FakeThread)
    args = (files.state, files.line, files.rec, ["a1"])

    with caplog.at_level(logging.INFO):
        sm.start_master(args)

    (thread,) = created
    assert thread.kwargs == {
        "name": "master thread",
        "target": sm.master_commands,
        "args": args,
    }
    assert thread.daemon
    assert thread.started
    assert "starting master thread" in caplog.text


# --- block -------------------------------------------------------------------


def test_block_dumps_the_state_on_a_keyboard_interrupt(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sleeps: list[Any] = []

    def interrupt(seconds: int) -> None:
        sleeps.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr(sm, "time", fake_time(sleep=interrupt))
    files.state["readThread"] = [FROZEN_TIME, True]

    with caplog.at_level(logging.INFO):
        sm.block(files.state)

    assert sleeps == [1]
    assert "state:" in caplog.text
    assert "readThread: True" in caplog.text


def test_block_keeps_waiting_until_it_is_interrupted(
    sm: ModuleType, files: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[Any] = []

    def sleep(seconds: int) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(sm, "time", fake_time(sleep=sleep))

    sm.block(files.state)

    assert sleeps == [1, 1, 1]


def test_block_exits_with_0_once_the_nadir_has_passed(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [FROZEN_TIME]

    def sleep(seconds: int) -> None:
        now[0] += seconds

    monkeypatch.setattr(
        sm, "time", SimpleNamespace(time=lambda: now[0], sleep=sleep)
    )
    nadir_epoch = FROZEN_TIME + 3

    with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as exit_:
        sm.block(files.state, nadir_epoch)

    assert exit_.value.code == 0
    assert "Nadir reached, exiting" in caplog.text


def test_block_keeps_waiting_before_the_nadir(
    sm: ModuleType, files: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[Any] = []

    def sleep(seconds: int) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(sm, "time", fake_time(sleep=sleep))

    sm.block(files.state, FROZEN_TIME + 3600)

    assert sleeps == [1, 1]


def test_block_exits_with_0_on_the_end_of_day_event(
    sm: ModuleType,
    files: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sleeps: list[Any] = []
    monkeypatch.setattr(sm, "time", fake_time(sleep=sleeps.append))
    sm.eod_event.set()

    with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as exit_:
        sm.block(files.state)

    assert exit_.value.code == 0
    assert "Nadir event received, exiting" in caplog.text
    assert sleeps == []


# --- next_seq -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        pytest.param(None, 1, id="no-file"),
        pytest.param("41\n", 42, id="increments"),
        pytest.param("9", 10, id="no-newline"),
        pytest.param("65534\n", 65535, id="last"),
        pytest.param("65535\n", 1, id="wraps-around"),
    ],
)
def test_next_sequence_number(
    sm: ModuleType, stored: str | None, expected: int
) -> None:
    if stored is not None:
        Path(sm.SEQ_FILE_NAME).write_text(stored)

    assert sm.next_seq() == expected
    assert Path(sm.SEQ_FILE_NAME).read_text() == f"{expected}\n"


def test_sequence_numbers_keep_counting(sm: ModuleType) -> None:
    assert [sm.next_seq() for _ in range(3)] == [1, 2, 3]


def test_next_sequence_number_fails_when_it_can_not_be_saved(
    sm: ModuleType,
) -> None:
    Path(sm.SEQ_FILE_NAME).mkdir()

    with pytest.raises(OSError, match=r"seseq\.dat"):
        sm.next_seq()


def test_sequence_file_is_in_the_state_directory(
    sm: ModuleType, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = workdir / "state"
    state_dir.mkdir()
    monkeypatch.setenv("STATE_DIRECTORY", str(state_dir))

    assert sm.next_seq() == 1
    assert (state_dir / sm.SEQ_FILE_NAME).read_text() == "1\n"
    assert not Path(sm.SEQ_FILE_NAME).exists()


def test_the_state_directory_is_the_first_of_the_state_directories(
    sm: ModuleType, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = workdir / "first"
    monkeypatch.setenv("STATE_DIRECTORY", f"{first}:{workdir / 'second'}")

    assert sm.state_dir() == first


def test_the_state_directory_is_created_when_it_is_missing(
    sm: ModuleType, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = workdir / "missing" / "state"
    monkeypatch.setenv("STATE_DIRECTORY", str(state_dir))

    assert sm.next_seq() == 1
    assert (state_dir / sm.SEQ_FILE_NAME).read_text() == "1\n"


def test_the_state_directory_is_in_the_xdg_state_home(
    sm: ModuleType, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("STATE_DIRECTORY")
    monkeypatch.setenv("XDG_STATE_HOME", str(workdir / "xdg"))

    assert sm.state_dir() == workdir / "xdg" / "semonitor"
    assert sm.next_seq() == 1
    assert (workdir / "xdg" / "semonitor" / sm.SEQ_FILE_NAME).is_file()


@pytest.mark.parametrize("state_home", [None, "", "relative/state"])
@pytest.mark.parametrize("state_dir", [None, ""])
def test_the_state_directory_defaults_to_the_home_directory(
    sm: ModuleType,
    workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
    state_dir: str | None,
    state_home: str | None,
) -> None:
    monkeypatch.delenv("STATE_DIRECTORY")
    if state_dir is not None:
        monkeypatch.setenv("STATE_DIRECTORY", state_dir)
    if state_home is not None:
        monkeypatch.setenv("XDG_STATE_HOME", state_home)

    assert sm.state_dir() == workdir / "home" / ".local" / "state" / "semonitor"


@pytest.mark.parametrize("stored", ["garbage\n", ""])
def test_next_sequence_number_restarts_after_a_damaged_file(
    sm: ModuleType, stored: str
) -> None:
    Path(sm.SEQ_FILE_NAME).write_text(stored)

    assert sm.next_seq() == 1
    assert Path(sm.SEQ_FILE_NAME).read_text() == "1\n"


# --- next_nadir_epoch --------------------------------------------------------


def test_nadir_is_today_when_it_is_still_to_come(sm: ModuleType) -> None:
    epoch = sm.next_nadir_epoch(dt.time(1, 40), local_epoch(2026, 11, 13, 1, 0))

    assert local_date_time(epoch) == (2026, 11, 13, 1, 40)


def test_nadir_is_tomorrow_once_it_has_passed(sm: ModuleType) -> None:
    epoch = sm.next_nadir_epoch(dt.time(1, 40), local_epoch(2026, 11, 13, 2, 0))

    assert local_date_time(epoch) == (2026, 11, 14, 1, 40)


def test_nadir_exactly_now_is_tomorrow(sm: ModuleType) -> None:
    epoch = sm.next_nadir_epoch(
        dt.time(1, 40), local_epoch(2026, 11, 13, 1, 40)
    )

    assert local_date_time(epoch) == (2026, 11, 14, 1, 40)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        pytest.param((2026, 12, 31, 2, 0), (2027, 1, 1, 1, 40), id="year-end"),
        pytest.param((2028, 2, 28, 2, 0), (2028, 2, 29, 1, 40), id="leap-day"),
    ],
)
def test_nadir_tomorrow_can_be_in_the_next_month_or_year(
    sm: ModuleType,
    now: tuple[int, int, int, int, int],
    expected: tuple[int, int, int, int, int],
) -> None:
    epoch = sm.next_nadir_epoch(dt.time(1, 40), local_epoch(*now))

    assert local_date_time(epoch) == expected


def test_nadir_is_the_next_calendar_day_across_a_dst_change(
    sm: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the day the clocks go back is 25 hours long: tomorrow's nadir is at
    # 01:40 on the calendar, not 24 hours after today's
    set_zone(monkeypatch, TZ_EUROPE)

    epoch = sm.next_nadir_epoch(
        dt.time(1, 40), local_epoch(2026, 10, 24, 12, 0)
    )
    assert local_date_time(epoch) == (2026, 10, 25, 1, 40)

    epoch = sm.next_nadir_epoch(
        dt.time(1, 40), local_epoch(2026, 10, 25, 1, 40)
    )
    assert local_date_time(epoch) == (2026, 10, 26, 1, 40)


def test_nadir_defaults_to_the_current_time(
    sm: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: local_epoch(2026, 11, 13, 1, 0))

    epoch = sm.next_nadir_epoch(dt.time(1, 40))

    assert local_date_time(epoch) == (2026, 11, 13, 1, 40)


# --- program as a whole ------------------------------------------------------


@pytest.mark.parametrize("source", [["-"], ["stdin"], []])
def test_stdin_is_read_when_there_is_no_file(
    run_semonitor: Callable[..., Any],
    golden: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    source: list[str],
    sample: str,
) -> None:
    rec = golden("rec", sample).read_bytes()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(NamedBytesIO(rec)))

    result = run_semonitor("-x", *source)

    assert result.returncode == 0
    assert result.stdout == golden("json", sample).read_bytes()


def test_file_is_read_and_the_json_goes_to_a_file(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any], sample: str
) -> None:
    result = run_semonitor("-x", "-o", "out.json", golden("rec", sample))

    assert result.returncode == 0
    assert result.stdout == b""
    assert Path("out.json").read_bytes() == golden("json", sample).read_bytes()


def test_rs485_device_without_master_is_read_by_a_thread(
    run_semonitor: Callable[..., Any],
    golden: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
) -> None:
    line = FakeSerialLine(golden("rec", sample).read_bytes(), DEVICE)
    opened = install_serial(monkeypatch, line)

    result = run_semonitor(
        "-t", "4", "-b", "9600", "-r", "in.rec", "-o", "out.json", DEVICE
    )

    # the line stops after the recording, which is a lost device
    assert result.returncode == 1
    assert DEVICE in result.stderr
    assert opened == [(DEVICE, 9600)]
    assert result.stdout == b""
    assert Path("out.json").read_bytes() == golden("json", sample).read_bytes()
    assert Path("in.rec").read_bytes() == golden("rec", sample).read_bytes()
    assert not line.written
    assert line.closed


def test_serial_device_output_is_appended_with_option_a(
    run_semonitor: Callable[..., Any],
    golden: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
) -> None:
    rec = golden("rec", sample).read_bytes()
    install_serial(monkeypatch, FakeSerialLine(rec, DEVICE))
    args = ("-t", "4", "-r", "in.rec", "-o", "out.json", DEVICE)
    # the line stops after the recording, which is a lost device
    first = run_semonitor(*args)
    assert first.returncode == 1
    assert DEVICE in first.stderr
    install_serial(monkeypatch, FakeSerialLine(rec, DEVICE))

    second = run_semonitor("-a", *args)
    assert second.returncode == 1
    assert DEVICE in second.stderr

    expected = golden("json", sample).read_bytes()
    assert Path("out.json").read_bytes() == expected * 2
    assert Path("in.rec").read_bytes() == rec * 2


def test_rs232_device_is_read_by_a_thread_while_the_program_waits(
    run_semonitor: Callable[..., Any],
    golden: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
) -> None:
    line = FakeSerialLine(golden("rec", sample).read_bytes(), DEVICE)
    install_serial(monkeypatch, line)
    threads = patch_threads(monkeypatch)
    join_on_sleep(monkeypatch, threads)

    result = run_semonitor("-v", "-t", "2", DEVICE)

    # the line stops after the recording, which is a lost device
    assert result.returncode == 1
    assert DEVICE in result.stderr
    assert result.stdout == golden("json", sample).read_bytes()
    (reader,) = threads.real
    assert reader.name == "read thread"
    assert not threads.stubbed
    assert "starting read thread" in result.stderr
    assert "state:" in result.stderr
    assert not line.written
    assert line.closed


def test_command_mode_sends_the_commands_and_writes_the_responses(
    run_semonitor: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
) -> None:
    (_, ack) = recorded_exchange(sample, POST_DATA)
    line = FakeSerialLine(MAGIC + ack + MAGIC, DEVICE)
    install_serial(monkeypatch, line)
    delays: list[Any] = []
    monkeypatch.setattr(time, "sleep", delays.append)

    result = run_semonitor(
        "-t", "4", "-s", SLAVE_ARG, "-c", "1f,h1234", "-o", "out.json", DEVICE
    )

    assert result.returncode == 0
    sent = frame(
        0x1F, struct.pack("<h", 0x1234), seq=1, source=MASTER_ADDR, dest=SLAVE
    )
    assert bytes(line.written) == MAGIC + sent
    assert json.loads(Path("out.json").read_bytes()) == {
        "command": 0x1F,
        "data": "",
        "response": ACK,
        "sequence": 1,
    }
    assert delays == [2]
    assert line.closed


def test_command_mode_as_master_grants_the_bus_after_each_command(
    run_semonitor: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
) -> None:
    (_, ack) = recorded_exchange(sample, POST_DATA)
    line = FakeSerialLine(MAGIC + ack + MAGIC, DEVICE)
    install_serial(monkeypatch, line)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    timers = []

    def make_timer(interval: int, function: Callable[..., Any]) -> FakeTimer:
        timers.append(FakeTimer(interval, function))
        return timers[-1]

    # Nothing answers the grant, so waiting for it must not block.
    monkeypatch.setattr(threading, "Timer", make_timer)
    monkeypatch.setattr(threading, "Event", NoWaitEvent)

    result = run_semonitor(
        "-t", "4", "-m", "-s", SLAVE_ARG, "-c", "1f", "-o", "out.json", DEVICE
    )

    assert result.returncode == 0
    command = frame(0x1F, seq=1, source=MASTER_ADDR, dest=SLAVE)
    grant = frame(GRANT, seq=2, source=MASTER_ADDR, dest=SLAVE)
    assert bytes(line.written) == MAGIC + command + MAGIC + grant
    (timer,) = timers
    assert (timer.interval, timer.started, timer.canceled) == (10, True, True)
    assert line.closed


def test_master_mode_answers_the_traffic_of_a_real_master(
    run_semonitor: Callable[..., Any],
    golden: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
) -> None:
    (request, _) = recorded_exchange(sample, POST_DATA)
    slave_arg = f"{fields(request)[1]:08x}"
    rec = golden("rec", sample).read_bytes()
    # the next magic number ends the last message, which a line does not do
    line = HeldSerialLine(rec + MAGIC, DEVICE)
    install_serial(monkeypatch, line)
    threads = patch_threads(monkeypatch)
    interrupt_on_sleep(monkeypatch, threads, line)
    before = int(time.time())

    result = run_semonitor(
        "-v", "-t", "4", "-m", "-s", slave_arg, "-o", "out.json", DEVICE
    )

    after = int(time.time())
    assert result.returncode == 0
    requests = [
        msg
        for msg in recorded_messages(sample)
        if function_of(msg) in (POST_DATA, GET_GMT, ENCRYPTION_KEY)
    ]
    replies = [msg for msg in bytes(line.written).split(MAGIC) if msg]
    assert len(replies) == len(requests)
    assert Path("out.json").read_bytes() == golden("json", sample).read_bytes()
    for request, reply in zip(requests, replies, strict=True):
        (seq, source, dest, function) = fields(request)
        if function in (POST_DATA, ENCRYPTION_KEY):
            assert reply == frame(ACK, seq=seq, source=dest, dest=source)
        else:
            (stamp, offset) = struct.unpack("<Ll", reply[HEADER.size :][:8])
            assert reply == frame(
                RESP_GMT,
                struct.pack("<Ll", stamp, offset),
                seq=seq,
                source=dest,
                dest=source,
            )
            assert before <= stamp <= after
            assert offset == 0
    (reader,) = threads.real
    assert reader.name == "read thread"
    assert reader.daemon
    (master,) = threads.stubbed
    assert master.daemon
    assert master.spec["name"] == "master thread"
    assert master.spec["target"].__name__ == "master_commands"
    (state, master_line, _, slaves) = master.spec["args"]
    assert master_line is line
    assert slaves == [slave_arg]
    assert "masterEvent" in state
    expected = [
        "starting read thread",
        "starting master thread",
        "closing out.json",
    ]
    # The bus is only released where the master sent a grant ack to release it.
    if any(function_of(msg) == GRANT_ACK for msg in recorded_messages(sample)):
        expected.append("masterEvent: True")
    for text in expected:
        assert text in result.stderr
    assert line.closed


def test_records_without_a_date_or_time_do_not_set_the_skew(
    sm: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sm, "time", fake_time(FROZEN_TIME))
    sm.get_inverter_time(
        {
            "inverters": {"73124CBA": {"Date": "2016-01-01"}},
            "optimizers": {"ABC": "not a record"},
        }
    )

    assert sm.inverter_skew["seconds"] is None


# --- the summary at the end of a run ----------------------------------------

# an acknowledgment, without data, and the bits to damage in it
SUMMARY_FRAME = frame(0x0080)
CHECKSUM_BIT = (-1, 0x80)  # looks repairable with -R crc
DATA_BIT = (6, 0x01)  # looks repairable with -R data, frame byte 6 bit 0


def recording_of(workdir: Path, msg: bytes) -> None:
    (workdir / "in.rec").write_bytes(MAGIC + msg)


def flip_at(msg: bytes, index: int, mask: int) -> bytes:
    broken = bytearray(msg)
    broken[index] ^= mask
    return bytes(broken)


def test_a_run_without_rejected_or_repaired_messages_has_no_summary(
    run_semonitor: Callable[..., Any], workdir: Path
) -> None:
    recording_of(workdir, SUMMARY_FRAME)

    result = run_semonitor("-x", "-o", "out.json", "in.rec")

    assert result.returncode == 0
    assert "messages rejected" not in result.stderr


@pytest.mark.parametrize(
    ("bit", "counts"),
    [
        pytest.param(
            CHECKSUM_BIT,
            "1 messages rejected (1 look repairable with -R crc, 0 with -R data, "
            "0 with -R length), 0 repaired at level crc, 0 at level data, "
            "0 at level length",
            id="checksum-bit",
        ),
        pytest.param(
            DATA_BIT,
            "1 messages rejected (0 look repairable with -R crc, 1 with -R data, "
            "0 with -R length), 0 repaired at level crc, 0 at level data, "
            "0 at level length",
            id="data-bit",
        ),
    ],
)
def test_a_rejected_frame_that_looks_repairable_is_counted_by_level(
    run_semonitor: Callable[..., Any],
    workdir: Path,
    bit: tuple[int, int],
    counts: str,
) -> None:
    recording_of(workdir, flip_at(SUMMARY_FRAME, *bit))

    result = run_semonitor("-x", "-o", "out.json", "in.rec")

    assert result.returncode == 0
    assert counts in result.stderr
    assert Path("out.json").read_bytes() == b""


def test_a_repaired_frame_is_counted_with_the_level_that_repaired_it(
    run_semonitor: Callable[..., Any], workdir: Path
) -> None:
    recording_of(workdir, flip_at(SUMMARY_FRAME, *DATA_BIT))

    result = run_semonitor("-v", "-x", "-R", "data", "-o", "out.json", "in.rec")

    assert result.returncode == 0
    assert (
        "0 messages rejected (0 look repairable with -R crc, 0 with -R data, "
        "0 with -R length), 0 repaired at level crc, 1 at level data, "
        "0 at level length"
    ) in result.stderr


def test_a_repaired_checksum_bit_is_counted_at_the_crc_level(
    run_semonitor: Callable[..., Any], workdir: Path
) -> None:
    recording_of(workdir, flip_at(SUMMARY_FRAME, *CHECKSUM_BIT))

    result = run_semonitor("-v", "-x", "-R", "crc", "-o", "out.json", "in.rec")

    assert result.returncode == 0
    assert (
        "0 messages rejected (0 look repairable with -R crc, 0 with -R data, "
        "0 with -R length), 1 repaired at level crc, 0 at level data, "
        "0 at level length"
    ) in result.stderr


def test_event_mode_exits_0_right_after_the_end_of_day_event(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any]
) -> None:
    recording = golden("rec", EOD_RECORDING)

    plain = run_semonitor("-x", recording)
    result = run_semonitor("-x", "-n", "event", recording)

    assert result.returncode == 0
    assert plain.returncode == 0
    lines = result.stdout.splitlines()
    assert len(lines) == EOD_LINE
    assert lines == plain.stdout.splitlines()[:EOD_LINE]
    assert len(plain.stdout.splitlines()) > EOD_LINE


def test_event_mode_keeps_reading_without_an_end_of_day_event(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any]
) -> None:
    result = run_semonitor("-x", "-n", "event", golden("rec", WAKE_RECORDING))

    assert result.returncode == 0
    assert (
        result.stdout
        == run_semonitor("-x", golden("rec", WAKE_RECORDING)).stdout
    )


# --- waiting for a valid time ------------------------------------------------


def test_a_serial_device_is_not_opened_when_the_time_is_not_valid(
    run_semonitor: Callable[..., Any],
    golden: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
) -> None:
    line = FakeSerialLine(golden("rec", sample).read_bytes(), DEVICE)
    opened = install_serial(monkeypatch, line)
    monkeypatch.setenv("SE_START_EPOCH", "2099-01-01")
    monkeypatch.setenv("SE_START_TIMEOUT", "0")

    result = run_semonitor("-t", "4", "-o", "out.json", DEVICE)

    assert result.returncode == 1
    assert "System time still invalid after 0 seconds" in result.stderr
    assert opened == []
    assert not Path("out.json").exists()


def test_the_start_has_to_be_valid_to_read_from_a_serial_device(
    run_semonitor: Callable[..., Any],
    golden: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
) -> None:
    line = FakeSerialLine(golden("rec", sample).read_bytes(), DEVICE)
    opened = install_serial(monkeypatch, line)
    monkeypatch.setenv("SE_START_EPOCH", "nonsense")

    result = run_semonitor("-t", "4", "-o", "out.json", DEVICE)

    assert result.returncode == 1
    assert "Invalid 'SE_START_EPOCH' 'nonsense'" in result.stderr
    assert opened == []


def test_a_file_is_read_without_waiting_for_a_valid_time(
    run_semonitor: Callable[..., Any],
    golden: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
) -> None:
    monkeypatch.setenv("SE_START_EPOCH", "2099-01-01")
    monkeypatch.setenv("SE_START_TIMEOUT", "0")

    result = run_semonitor("-x", "-o", "out.json", golden("rec", sample))

    assert result.returncode == 0
    assert Path("out.json").read_bytes() == golden("json", sample).read_bytes()
