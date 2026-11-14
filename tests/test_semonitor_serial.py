import calendar
import fcntl
import os
import select
import signal
import struct
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import se.msg

from .conftest import REPO_ROOT, SEMONITOR
from .test_semonitor import (
    EOD_RECORDING,
    messages_with_event,
    recorded_messages,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


# The bytes travel over a pseudo terminal to the real pyserial, which opens
# and reads the port as it does a real one, so this tests the whole way from
# the bytes on the line to the JSON. A pseudo terminal has no UART: parity,
# framing and baud rate errors do not exist, they show up as wrong bytes,
# which the faults below inject. The line is driven, not slowed down. The
# waits poll up to a deadline, so a slow host only makes them longer.

SAMPLE = "Geoff99.190801.1135.test"
MAGIC = b"\x12\x34\x56\x79"
DEADLINE = 20  # seconds, only used up when something is wrong
EXIT_WAIT = 10  # seconds, to see that semonitor does not end

# The frames of the recording (what follows each magic number) that hold
# measurements, and the line of the golden JSON that each one becomes.
JSON_FRAMES = {5: 0, 7: 1, 9: 2, 15: 3, 18: 4, 20: 5}
FIRST = min(JSON_FRAMES)
LAST = max(JSON_FRAMES)
TARGET = 9  # the frame that the faults are injected in

LENGTH_ERRORS = (
    "is too big for a message",
    "doesn't match inverse length",
)
CHECKSUM_ERRORS = ("Checksum error",)
# the bytes of a frame that is lost, are discarded before the next magic number
DISCARDED = ("Discarding",)
ANY_ERROR = (*LENGTH_ERRORS, *CHECKSUM_ERRORS, "too short", "Failed to parse")

# Pyserial only lists the real ports, so the pseudo terminal is added to the
# list. The test is told that the port is open, as pyserial throws away what
# arrived before.
LAUNCHER = """
import os, runpy, sys
import serial
import serial.tools.list_ports

ready_fd, port, script, clock_start, *argv = sys.argv[1:]
sys.argv[:] = [script, *argv]
if float(clock_start):
    import time

    real_start = time.time()
    real_time = time.time
    time.time = lambda: float(clock_start) + real_time() - real_start
serial.tools.list_ports.comports = lambda: [(port, "pty", "n/a")]


class ReportingSerial(serial.Serial):
    def open(self):
        super().open()
        os.write(int(ready_fd), b"1")


serial.Serial = ReportingSerial
runpy.run_path(script, run_name="__main__")
"""


class SerialSemonitor:
    """semonitor.py, in a process of its own, on a pseudo terminal."""

    def __init__(
        self, workdir: Path, tty_type: str, *options: str, clock_start: int = 0
    ) -> None:
        self.workdir = Path(workdir)
        self.master: Any
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        os.set_blocking(self.master, False)
        port = os.ttyname(self.slave)
        self.log_file = (self.workdir / "stderr.log").open("wb")
        (self.ready, ready_write) = os.pipe()
        try:
            self.proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    LAUNCHER,
                    str(ready_write),
                    port,
                    str(SEMONITOR),
                    str(clock_start),
                    "-vvv",
                    "-x",
                    "-t",
                    tty_type,
                    "-r",
                    "out.rec",
                    "-o",
                    "out.json",
                    *options,
                    port,
                ],
                cwd=self.workdir,
                env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=self.log_file,
                pass_fds=(ready_write,),
            )
        except BaseException:
            # No process to reap: release everything opened so far.
            for fd in (self.ready, self.master, self.slave):
                os.close(fd)
            self.log_file.close()
            raise
        finally:
            os.close(ready_write)

    def wait_until_open(self) -> None:
        opened = select.select([self.ready], [], [], DEADLINE)[0]
        message = f"semonitor did not open the port\n{self.log}"
        assert opened, message
        assert os.read(self.ready, 1), message

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=DEADLINE)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc.wait()
        for fd in (self.ready, self.master, self.slave):
            if fd is not None:
                os.close(fd)
        self.log_file.close()

    @property
    def log(self) -> str:
        return (self.workdir / "stderr.log").read_text(errors="replace")

    def rejected(self, kinds: tuple[Any, ...]) -> bool:
        return any(kind in self.log for kind in kinds)

    def received(self) -> bytes:
        return (self.workdir / "out.rec").read_bytes()

    def output(self) -> list[bytes]:
        path = self.workdir / "out.json"
        data = path.read_bytes() if path.exists() else b""
        return data[: data.rfind(b"\n") + 1].splitlines(keepends=True)

    def _alive(self) -> None:
        returncode = self.proc.poll()
        assert returncode is None, (
            f"semonitor ended early ({returncode})\n{self.log}"
        )

    def _wait_for(self, what: str, done: Callable[..., Any]) -> None:
        end = time.monotonic() + DEADLINE
        while not done():
            if self.proc.poll() is not None and not done():
                self._alive()
            assert time.monotonic() < end, f"{what}\n{self.log}"
            time.sleep(0.02)

    def send(self, data: bytes) -> None:
        view = memoryview(data)
        end = time.monotonic() + DEADLINE
        while view:
            self._alive()
            assert time.monotonic() < end, f"data not taken\n{self.log}"
            if select.select([], [self.master], [], 0.1)[1]:
                try:
                    view = view[os.write(self.master, view[:512]) :]
                except BlockingIOError:
                    # pty buffer full: retry until the deadline expires
                    continue

    def _queued(self) -> int:
        queued = fcntl.ioctl(self.slave, termios.FIONREAD, b"\0" * 4)
        return int(struct.unpack("i", queued)[0])

    def wait_until_taken(self) -> None:
        """
        Wait until the reader has taken all that was sent.

        What it has not taken is lost when the port is unplugged.
        """
        quiet = 0
        end = time.monotonic() + DEADLINE
        while quiet < 4:
            self._alive()
            assert time.monotonic() < end, f"data not taken\n{self.log}"
            quiet = 0 if self._queued() else quiet + 1
            time.sleep(0.005)

    def send_in_chunks(self, data: bytes, cuts: list[int]) -> None:
        """Send data in pieces, each one taken before the next is sent."""
        start = 0
        for cut in [*sorted(cuts), len(data)]:
            self.send(data[start:cut])
            self.wait_until_taken()
            start = cut

    def wait_for_output(self, lines: int) -> None:
        self._wait_for(
            f"fewer than {lines} lines of JSON",
            lambda: len(self.output()) >= lines,
        )

    def unplug(self) -> None:
        os.close(self.master)
        self.master = None

    def wait_for_exit(self, seconds: int) -> int | None:
        try:
            return self.proc.wait(seconds)
        except subprocess.TimeoutExpired:
            return None

    def finish(self) -> None:
        """Unplug the port, and wait for the end of semonitor."""
        self.wait_until_taken()
        self.unplug()
        # Waits for a Ctrl-C when the read thread has nothing to read.
        self._wait_for(
            "the end of the data was not noticed",
            lambda: self.proc.poll() is not None or "End of file" in self.log,
        )
        self.proc.send_signal(signal.SIGINT)
        assert self.wait_for_exit(DEADLINE) is not None, (
            f"semonitor did not end\n{self.log}"
        )
        assert "Traceback" not in self.log, self.log
        # Every serial device is read by the read thread, RS232 and RS485 alike.
        assert "starting read thread" in self.log, self.log


@pytest.fixture
def serial_run(workdir: Path) -> Iterator[Callable[..., Any]]:
    runs = []

    def start(tty_type: str, *options: str, **settings: Any) -> SerialSemonitor:
        runs.append(SerialSemonitor(workdir, tty_type, *options, **settings))
        runs[-1].wait_until_open()
        return runs[-1]

    yield start
    for run in runs:
        run.close()


class Recording:
    """The frames of a recording, and the JSON that they become."""

    def __init__(self, data: bytes, lines: list[bytes]) -> None:
        assert data.startswith(MAGIC)
        self.frames = data.split(MAGIC)[1:]
        self.lines = lines

    def unit(self, index: int) -> bytes:
        return MAGIC + self.frames[index]

    def stream(
        self,
        replace: dict[int, bytes] | None = None,
        *,
        upto: int | None = None,
    ) -> bytes:
        replace = replace or {}
        frames = range(len(self.frames) if upto is None else upto)
        return b"".join(replace.get(i, self.unit(i)) for i in frames)

    def json(
        self, lost: set[int] | tuple[()] = (), upto: int | None = None
    ) -> list[bytes]:
        frames = range(len(self.frames) if upto is None else upto)
        return [
            self.lines[JSON_FRAMES[i]]
            for i in frames
            if i in JSON_FRAMES and i not in lost
        ]


@pytest.fixture
def recording(golden: Callable[..., Any]) -> Recording:
    return Recording(
        golden("rec", SAMPLE).read_bytes(),
        golden("json", SAMPLE).read_bytes().splitlines(keepends=True),
    )


# Both serial types are read the same way, which is checked at the end of each
# run.
TTY_TYPES = [
    "4",
    "2",
]


def flip(offset: int, mask: int = 0x01) -> Callable[..., Any]:
    return lambda unit: (
        unit[: offset % len(unit)]
        + bytes([unit[offset] ^ mask])
        + unit[offset % len(unit) + 1 :]
    )


def drop(offset: int) -> Callable[..., Any]:
    return lambda unit: (
        unit[: offset % len(unit)] + unit[offset % len(unit) + 1 :]
    )


def insert(offset: int, value: int = 0xA5) -> Callable[..., Any]:
    return lambda unit: (
        unit[: offset % len(unit)] + bytes([value]) + unit[offset % len(unit) :]
    )


# A unit is the magic (0-3), length (4-5), inverse length (6-7), sequence
# (8-9), source (10-13), destination (14-17), function (18-19), the data and
# the checksum (the last 2 bytes).
FIRST_DATA = 20
IN_THE_DATA = 60
LAST_DATA = -3
CHECKSUM_LOW = -2
CHECKSUM_HIGH = -1

# These move the next magic number, so the frame before it is not ended by
# its length, but the frame is lost and discarded, and none of the others.
FLIPPED_MAGIC = [
    pytest.param(flip(0, 0x01), id="flip-magic-0"),
    pytest.param(flip(1, 0x80), id="flip-magic-1"),
    pytest.param(flip(2, 0x10), id="flip-magic-2"),
    pytest.param(flip(3, 0x08), id="flip-magic-3"),
]

FRAMING_FAULTS = [
    *[pytest.param(*f.values, DISCARDED, id=f.id) for f in FLIPPED_MAGIC],
    pytest.param(drop(1), DISCARDED, id="drop-magic"),
    pytest.param(flip(4, 0x01), LENGTH_ERRORS, id="flip-length"),
    pytest.param(flip(7, 0x80), LENGTH_ERRORS, id="flip-inverse-length"),
    pytest.param(drop(8), CHECKSUM_ERRORS, id="drop-header"),
    pytest.param(drop(IN_THE_DATA), CHECKSUM_ERRORS, id="drop-data"),
    pytest.param(drop(CHECKSUM_HIGH), CHECKSUM_ERRORS, id="drop-checksum"),
    pytest.param(insert(8), CHECKSUM_ERRORS, id="insert-header"),
    pytest.param(insert(IN_THE_DATA), CHECKSUM_ERRORS, id="insert-data"),
]

# These leave the frames where they are, for RS232 as well.
FIELD_FAULTS = [
    pytest.param(flip(8, 0x40), CHECKSUM_ERRORS, id="flip-sequence"),
    pytest.param(flip(10, 0x01), CHECKSUM_ERRORS, id="flip-source"),
    pytest.param(flip(17, 0x80), CHECKSUM_ERRORS, id="flip-destination"),
    pytest.param(flip(19, 0x02), CHECKSUM_ERRORS, id="flip-function"),
    pytest.param(flip(FIRST_DATA), CHECKSUM_ERRORS, id="flip-first-data"),
    pytest.param(flip(IN_THE_DATA, 0x20), CHECKSUM_ERRORS, id="flip-data"),
    pytest.param(flip(LAST_DATA, 0x80), CHECKSUM_ERRORS, id="flip-last-data"),
    pytest.param(flip(CHECKSUM_LOW), CHECKSUM_ERRORS, id="flip-checksum-low"),
    pytest.param(flip(CHECKSUM_HIGH), CHECKSUM_ERRORS, id="flip-checksum-high"),
]

NOISE = [
    pytest.param(bytes(range(0x80, 0xA0)), id="noise"),
    pytest.param(b"\x00" * 64, id="line-held-low"),
    pytest.param(b"\xff" * 64, id="line-held-high"),
]


def converted(
    run: SerialSemonitor, recording: Recording, stream: bytes, **expected: Any
) -> None:
    """Send the stream, pull the cable and check what came out."""
    run.send(stream)
    run.finish()
    assert run.output() == recording.json(**expected)


@pytest.mark.parametrize("tty_type", TTY_TYPES)
def test_nothing_on_the_line_ends_without_output(
    serial_run: Callable[..., Any], tty_type: str
) -> None:
    run = serial_run(tty_type)

    run.finish()

    assert run.output() == []
    assert not run.received()
    assert not run.rejected(ANY_ERROR)


@pytest.mark.parametrize("tty_type", TTY_TYPES)
def test_the_recording_is_converted(
    serial_run: Callable[..., Any], recording: Recording, tty_type: str
) -> None:
    run = serial_run(tty_type)
    stream = recording.stream()

    converted(run, recording, stream)

    assert run.received() == stream
    assert not run.rejected(ANY_ERROR)


@pytest.mark.parametrize("tty_type", TTY_TYPES)
@pytest.mark.parametrize(
    "cut",
    [
        pytest.param(2, id="2-bytes-in"),
        pytest.param(4, id="4-bytes-in"),
        pytest.param(10, id="10-bytes-in"),
        pytest.param(20, id="20-bytes-in"),
        pytest.param(-3, id="3-bytes-before-the-end"),
        pytest.param(-1, id="1-byte-before-the-end"),
    ],
)
def test_the_data_is_converted_whatever_the_chunks(
    serial_run: Callable[..., Any],
    recording: Recording,
    tty_type: str,
    cut: int,
) -> None:
    run = serial_run(tty_type)
    stream = recording.stream()
    cuts = []
    for index in range(len(recording.frames)):
        unit = recording.unit(index)
        cuts.append(len(recording.stream(upto=index)) + cut % len(unit))

    run.send_in_chunks(stream, cuts)
    run.finish()

    assert run.output() == recording.json()
    assert run.received() == stream
    assert not run.rejected(ANY_ERROR)


# A frame ends by its length, on RS485 as on RS232, so the message is converted
# without the next magic number. The port stays open: waiting for more bytes
# than the message has, to fill a buffer, would hold the message back for ever.
@pytest.mark.parametrize("tty_type", TTY_TYPES)
def test_a_message_is_converted_without_waiting_for_more(
    serial_run: Callable[..., Any], recording: Recording, tty_type: str
) -> None:
    run = serial_run(tty_type)

    run.send(recording.stream(upto=FIRST + 1) + MAGIC)
    run.wait_for_output(1)

    assert run.output() == recording.json(upto=FIRST + 1)
    run.finish()
    assert not run.rejected(ANY_ERROR)


@pytest.mark.parametrize(("fault", "errors"), [*FRAMING_FAULTS, *FIELD_FAULTS])
def test_a_damaged_frame_is_lost_and_the_rest_is_converted(
    serial_run: Callable[..., Any],
    recording: Recording,
    fault: Callable[..., Any],
    errors: tuple[Any, ...],
) -> None:
    run = serial_run("4")
    stream = recording.stream({TARGET: fault(recording.unit(TARGET))})

    converted(run, recording, stream, lost={TARGET})

    assert run.rejected(errors), run.log
    assert run.received() == stream


@pytest.mark.parametrize(("fault", "errors"), FIELD_FAULTS)
def test_a_damaged_frame_is_lost_and_the_rest_is_converted_on_rs232(
    serial_run: Callable[..., Any],
    recording: Recording,
    fault: Callable[..., Any],
    errors: tuple[str],
) -> None:
    run = serial_run("2")
    stream = recording.stream({TARGET: fault(recording.unit(TARGET))})

    converted(run, recording, stream, lost={TARGET})

    assert run.rejected(errors), run.log
    assert run.received() == stream


# Noise after a frame is not a frame: it is discarded, and the frame is kept.
@pytest.mark.parametrize("noise", NOISE)
def test_noise_between_the_frames_is_not_a_frame(
    serial_run: Callable[..., Any], recording: Recording, noise: bytes
) -> None:
    run = serial_run("4")
    stream = recording.stream({TARGET: recording.unit(TARGET) + noise})

    converted(run, recording, stream)

    assert run.received() == stream
    assert not run.rejected(ANY_ERROR)


@pytest.mark.parametrize("noise", NOISE)
def test_noise_before_the_first_frame_is_skipped(
    serial_run: Callable[..., Any], recording: Recording, noise: bytes
) -> None:
    run = serial_run("4")
    stream = noise + recording.stream()

    converted(run, recording, stream)

    assert run.received() == stream
    assert not run.rejected(ANY_ERROR)


@pytest.mark.parametrize("tty_type", TTY_TYPES)
@pytest.mark.parametrize(
    "cut",
    [
        pytest.param(2, id="inside-the-magic"),
        pytest.param(4, id="after-the-magic"),
        pytest.param(10, id="inside-the-header"),
        pytest.param(20, id="after-the-header"),
        pytest.param(IN_THE_DATA, id="inside-the-data"),
        pytest.param(CHECKSUM_HIGH, id="inside-the-checksum"),
    ],
)
def test_a_frame_cut_off_by_the_end_of_the_line_is_lost(
    serial_run: Callable[..., Any],
    recording: Recording,
    tty_type: str,
    cut: int,
) -> None:
    run = serial_run(tty_type)
    port = os.ttyname(run.slave)  # not readable once the line is unplugged
    unit = recording.unit(LAST)
    stream = recording.stream(upto=LAST) + unit[: cut % len(unit)]

    converted(run, recording, stream, upto=LAST)

    # a lost line is a failure, and the log names the device that was lost
    assert run.proc.returncode not in (None, 0), run.log
    assert port in run.log
    # only what is read whole is recorded, so not a cut off message
    assert stream.startswith(run.received())


# The 4 byte integer of the first meter, that is 0 in the recording, is
# the magic number (0x79563412, as the bytes are in little endian order).
def with_the_magic_in_the_data(recording: Recording) -> bytes:
    frame = recording.frames[TARGET]
    (length, _, sequence, source, destination, function) = struct.unpack(
        "<HHHLLH", frame[:16]
    )
    data = bytearray(frame[16 : 16 + length])
    assert data[8 + 22 : 8 + 26] == bytes(4)
    data[8 + 22 : 8 + 26] = MAGIC
    return MAGIC + bytes(
        se.msg.format_msg(sequence, source, destination, function, bytes(data))
    )


@pytest.mark.parametrize("tty_type", ["4", "2"])
def test_a_frame_with_the_magic_in_its_data_is_one_frame(
    serial_run: Callable[..., Any], recording: Recording, tty_type: str
) -> None:
    run = serial_run(tty_type)
    unit = with_the_magic_in_the_data(recording)
    assert unit.count(MAGIC) == 2
    stream = recording.stream({TARGET: unit})
    expected = recording.json()
    expected[JSON_FRAMES[TARGET]] = expected[JSON_FRAMES[TARGET]].replace(
        b'"Totaloff22_int4": 0', b'"Totaloff22_int4": 2035692562', 1
    )

    run.send(stream)
    run.finish()

    assert run.output() == expected
    assert run.received() == stream
    assert not run.rejected(ANY_ERROR)


# The length of the frame is all that finds the next frame, so
# a frame that does not have that length loses all the frames after it.
@pytest.mark.parametrize(
    "fault",
    [
        pytest.param(drop(IN_THE_DATA), id="drop-data"),
        pytest.param(insert(IN_THE_DATA), id="insert-data"),
        pytest.param(flip(4, 0x01), id="flip-length"),
    ],
)
def test_rs232_finds_the_next_frame_after_a_lost_one(
    serial_run: Callable[..., Any],
    recording: Recording,
    fault: Callable[..., Any],
) -> None:
    run = serial_run("2")
    stream = recording.stream({TARGET: fault(recording.unit(TARGET))})

    converted(run, recording, stream, lost={TARGET})


@pytest.mark.parametrize("fault", FLIPPED_MAGIC)
def test_rs232_does_not_take_a_frame_without_the_magic_number(
    serial_run: Callable[..., Any],
    recording: Recording,
    fault: Callable[..., Any],
) -> None:
    run = serial_run("2")
    stream = recording.stream({TARGET: fault(recording.unit(TARGET))})

    converted(run, recording, stream, lost={TARGET})

    assert run.received() == stream


# A port that is lost is a failure, so that a container is restarted, or
# the user notices. The unplugged port is how the other tests end the data.
def test_a_lost_rs485_port_is_a_failure(serial_run: Callable[..., Any]) -> None:
    run = serial_run("4")

    run.unplug()

    assert run.wait_for_exit(EXIT_WAIT) not in (None, 0), run.log


def test_a_lost_rs232_port_is_a_failure(serial_run: Callable[..., Any]) -> None:
    run = serial_run("2")

    run.unplug()

    assert run.wait_for_exit(EXIT_WAIT) not in (None, 0), run.log


# The nadir is a time of day, in whole minutes. The clock of semonitor starts
# at a fixed time, a few seconds before a minute, and runs on from there. That
# is far in the future, as semonitor waits for the time to be at least that of
# its installation. Every serial device is read by the read thread, which is
# what the nadir waits on, master or not.
CLOCK_START = calendar.timegm((2200, 1, 1, 12, 0, 52))
NADIR_AHEAD = "12:01"
NADIR_PASSED = "12:00"
STILL_RUNNING = 3  # seconds, to see that semonitor does not end
MASTER = ("-m", "-s", "7f104920")


@pytest.mark.parametrize("tty_type", TTY_TYPES)
def test_the_nadir_ends_semonitor_without_an_error(
    serial_run: Callable[..., Any], tty_type: str
) -> None:
    run = serial_run(tty_type, "-n", NADIR_AHEAD, clock_start=CLOCK_START)

    assert run.wait_for_exit(DEADLINE) == 0, run.log
    assert "Nadir reached, exiting" in run.log
    assert "Traceback" not in run.log


def test_the_nadir_ends_the_master_without_an_error(
    serial_run: Callable[..., Any],
) -> None:
    run = serial_run("4", *MASTER, "-n", NADIR_AHEAD, clock_start=CLOCK_START)

    assert run.wait_for_exit(DEADLINE) == 0, run.log
    assert "Nadir reached, exiting" in run.log
    assert "Traceback" not in run.log


def test_the_nadir_of_tomorrow_does_not_end_semonitor(
    serial_run: Callable[..., Any],
) -> None:
    run = serial_run("4", *MASTER, "-n", NADIR_PASSED, clock_start=CLOCK_START)

    assert run.wait_for_exit(STILL_RUNNING) is None, run.log


def test_without_a_nadir_semonitor_does_not_end(
    serial_run: Callable[..., Any],
) -> None:
    run = serial_run("4", *MASTER, clock_start=CLOCK_START)

    assert run.wait_for_exit(STILL_RUNNING) is None, run.log


def test_the_end_of_day_event_ends_semonitor_without_an_error(
    serial_run: Callable[..., Any],
) -> None:
    frames = recorded_messages(EOD_RECORDING)[1:]
    eod = frames.index(messages_with_event(EOD_RECORDING, 0)[0])
    run = serial_run("4", *MASTER, "-n", "event")

    # On RS485 a frame ends where the next one starts.
    run.send(b"".join(MAGIC + frame for frame in frames[: eod + 1]) + MAGIC)

    assert run.wait_for_exit(DEADLINE) == 0, run.log
    assert "Nadir event received, exiting" in run.log
    assert b"73124CBA" in (run.workdir / "out.json").read_bytes()
    assert "Traceback" not in run.log


def test_the_events_before_the_end_of_day_do_not_end_semonitor(
    serial_run: Callable[..., Any],
) -> None:
    frames = recorded_messages(EOD_RECORDING)[1:]
    eod = frames.index(messages_with_event(EOD_RECORDING, 0)[0])
    run = serial_run("4", *MASTER, "-n", "event")

    run.send(b"".join(MAGIC + frame for frame in frames[:eod]) + MAGIC)
    run.wait_until_taken()

    assert run.wait_for_exit(STILL_RUNNING) is None, run.log
