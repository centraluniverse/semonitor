"""
SolarEdge inverter performance monitoring using the SolarEdge protocol.

Reads SolarEdge messages from a file or serial device, extracts the
performance data, and can send commands and act as an RS485 master.
"""

import dataclasses
import os
import struct
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, NoReturn

import se.clock
import se.commands
import se.data
import se.env
import se.files
import se.logutils
import se.msg

if TYPE_CHECKING:
    import argparse
    import datetime as dt

    from se.env import RunMode
    from se.files import DataFile


logger = se.logutils.get_logger(__name__)

# action parameters
COMMAND_DELAY = 2
READ_THREAD_NAME = "read thread"
MASTER_THREAD_NAME = "master thread"
MASTER_MSG_INTERVAL = 5
MASTER_MSG_TIMEOUT = 10
MASTER_ADDR = 0xFFFFFFFE
SEQ_FILE_NAME = "seseq.dat"
STATE_DIR_ENV = "STATE_DIRECTORY"
XDG_STATE_ENV = "XDG_STATE_HOME"
STATE_DIR_NAME = "semonitor"
SEQ_NUMBER_MAX = 0xFFFF
MAX_TIME_SKEW = 300
# NACKs to an inverter before its next frame out of range is ACKed and dropped,
# whatever the frames: a bound that no order of frames can get around
MAX_NACKS = 3

# global variables
thread_lock = threading.Lock()  # lock to synchronize reads and writes
master_event = threading.Event()  # event to signal RS485 master release
eod_event = threading.Event()  # end-of-day event of the inverter received
# source address: NACKs since its last frame out of range was ACKed
nacks: dict[int, int] = {}
# inverter clock minus ours, None if unknown
inverter_skew: dict[str, float | None] = {"seconds": None}


@dataclasses.dataclass
class Files:
    """The files semonitor reads from and writes to."""

    data: DataFile  # the serial device or file to read the data from
    out: BinaryIO | None  # the file to write the JSON to
    rec: BinaryIO | None  # the file to record the data to, if any
    # the file to record the discarded frames to, if any
    rej: BinaryIO | None = None


def log_summary() -> None:
    """Log the messages rejected and repaired since the last summary, if any."""
    summary = se.msg.TALLY.take_summary()
    if summary is not None:
        logger.log(*summary)


def terminate(code: int = 0, msg: str | bytes = b"") -> NoReturn:
    """Log msg, at info level for code 0 or error level otherwise, and exit."""
    log_summary()
    if code == 0:
        logger.info(msg)
    else:
        logger.error(msg)
    sys.exit(code)


def get_inverter_time(msg_data: dict[str, Any]) -> None:
    """
    Remember how far the inverter's clock is from ours.

    The newest valid timestamp of the inverters and optimizers in the
    performance data is taken as the inverter's time. Nothing is changed when
    there is no valid timestamp.

    Args:
        msg_data: The parsed performance data of a message.
    """
    stamps = []
    try:
        for kind in ("inverters", "optimizers"):
            for rec in msg_data.get(kind, {}).values():
                if rec.get("Date") != "invalid":
                    stamp = rec["Date"] + " " + rec["Time"]
                    stamps.append(
                        time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
                    )
    except AttributeError, KeyError, ValueError:
        return
    if stamps:
        inverter_skew["seconds"] = max(stamps) - time.time()


def check_time_skew() -> None:
    """
    Log a warning when our clock differs from the inverter's by too much.

    Nothing is logged while the inverter's time is unknown, or while the
    difference is at most MAX_TIME_SKEW seconds.
    """
    skew = inverter_skew["seconds"]
    if skew is not None and abs(skew) > MAX_TIME_SKEW:
        logger.warning(
            "our clock is %d seconds %s the inverter's, check the system time",
            abs(skew),
            "behind" if skew > 0 else "ahead of",
        )


def check_frame(
    msg: bytes,
    msg_data: dict[str, Any],
    args: argparse.Namespace,
    rej_file: BinaryIO | None,
) -> bool:
    """
    Log the values of a performance data frame that are out of range (-P).

    With --strict (-S), a frame with values out of range is discarded and
    recorded to the rejects file, if any.

    Returns:
        True to pass the frame on, False if it is discarded.
    """
    errors, warnings = se.data.check_values(msg_data)
    if warnings:
        logger.warning(
            "Values outside the usual range: %s, frame %s",
            ", ".join(warnings),
            msg.hex(),
        )
    if not errors:
        return True
    se.msg.TALLY.add_out_of_range()
    logger.error(
        "Values out of range%s: %s, frame %s",
        " (discarded)" if args.strict else "",
        ", ".join(errors),
        msg.hex(),
    )
    if not args.strict:
        return True
    if rej_file:
        # the frame as received: the barker, then the message with its
        # original CRC, so that it replays
        se.msg.record_msg(se.msg.magic + msg, rej_file)
    return False


def nack_frame(source: int) -> bool:
    """
    Count a discarded frame of source, towards the NACKs it may get.

    Up to MAX_NACKS times per source, after which one is ACKed and the count
    starts again.

    Returns:
        True to NACK the frame, False to ACK it.
    """
    # neither frames in range nor other data reset the count: an inverter
    # that interleaves them would otherwise be NACKed forever
    if nacks.get(source, 0) >= MAX_NACKS:
        logger.warning(
            "%x NACKed %d times, frame acknowledged and discarded",
            source,
            MAX_NACKS,
        )
        nacks[source] = 0
        return False
    nacks[source] = nacks.get(source, 0) + 1
    return True


def read_data(
    args: argparse.Namespace, mode: RunMode, state: dict[str, Any], files: Files
) -> None:
    """
    Read and process messages until the end of the input.

    Messages that are all zeros are ignored. A message that fails to
    process is logged and re-raised only if the xerror option is set.
    """
    eof = False
    reader = se.msg.MsgReader(files.data, files.rec, mode, state, args.repair)
    while not eof:
        (msg, eof) = reader.read_msg()
        if eof:  # end of file
            logger.info("End of file")
        if msg == b"\x00" * len(msg):  # ignore messages containing all zeros
            logger.data(msg)
        else:
            with thread_lock:
                se.logutils.set_state(state, "threadLock", value=True)
                try:
                    process_msg(msg, args, mode, state, files)
                except Exception as ex:
                    logger.info("Failed to parse message: %s", ex)
                    for line in se.logutils.format_data(msg):
                        logger.data(line)
                    if args.xerror:
                        raise
                se.logutils.set_state(state, "threadLock", value=False)
                if eod_event.is_set():  # exit, the main thread terminates
                    break


def process_msg(
    msg: bytes,
    args: argparse.Namespace,
    mode: RunMode,
    state: dict[str, Any],
    files: Files,
) -> None:
    """
    Parse a received message and act on it.

    Performance data is written to the output file, and in master mode a reply
    is sent when one is due. Data with values out of range is counted and
    logged as an error, and discarded with --strict (see check_frame).
    """
    # parse the message
    (msg_seq, from_addr, to_addr, function, data) = se.msg.parse_msg(
        msg, args.repair
    )
    if function == 0:
        # message could not be processed
        logger.data("Ignoring this message")
        for line in se.logutils.format_data(data):
            logger.data(line)
    else:
        msg_data = se.data.parse_data(function, data)
        passed = True
        if (
            function == se.commands.PROT_CMD_SERVER_POST_DATA and data
        ):  # performance data
            passed = check_frame(msg, msg_data, args, files.rej)
            if passed:
                se.data.write_data(msg_data, files.out)
                get_inverter_time(msg_data)
        if mode.master_mode:  # send reply
            (reply_function, reply_data) = master_reply(
                function, state, nack=not passed and nack_frame(from_addr)
            )
            if reply_function:
                reply = se.msg.format_msg(
                    msg_seq, to_addr, from_addr, reply_function, reply_data
                )
                se.msg.send_msg(files.data, reply, files.rec)
        # the data is written and acknowledged, so the end-of-day event
        # can end the run
        if (
            args.nadir == se.env.NADIR_EVENT
            and function == se.commands.PROT_CMD_SERVER_POST_DATA
            and data
            and any(
                e.get("Type") == 0 for e in msg_data.get("events", {}).values()
            )
        ):
            logger.info("nadir event received")
            eod_event.set()


def master_reply(
    function: int, state: dict[str, Any], *, nack: bool = False
) -> tuple[int, bytes]:
    """
    Return the RS485 master's reply to a message.

    Acknowledges data and key messages, answers time requests with the
    current GMT time, and releases the bus on a grant acknowledgment.

    Args:
        function: The function of the message.
        state: The state variables, to log the master event in.
        nack: Whether the data of the message was discarded, which is
            answered with a NACK so the inverter can send it again.

    Returns:
        A tuple (function, data) of the reply. The function is b"" when no
        reply is needed.
    """
    if nack and function == se.commands.PROT_CMD_SERVER_POST_DATA:
        return (se.commands.PROT_RESP_NACK, b"")
    if function in (
        se.commands.PROT_CMD_SERVER_POST_DATA,
        se.commands.PROT_CMD_SERVER_GET_PRIVKEY,
    ):  # send ack
        return (se.commands.PROT_RESP_ACK, b"")
    if function == se.commands.PROT_CMD_SERVER_GET_GMT:
        check_time_skew()
        # set time
        return (
            se.commands.PROT_RESP_SERVER_GMT,
            se.data.format_time(
                int(time.time()),
                time.localtime().tm_gmtoff,
            ),
        )
    if function == se.commands.PROT_RESP_POLESTAR_MASTER_GRANT_ACK:
        # RS485 master release
        master_event.set()
        se.logutils.set_state(state, "masterEvent", master_event.is_set())
    return (0, b"")


def master_commands(
    state: dict[str, Any],
    data_file: DataFile,
    rec_file: BinaryIO | None,
    slave_addrs: list[str],
) -> None:
    """
    Run the RS485 master loop, granting the bus to each slave in turn.

    Runs forever, pausing MASTER_MSG_INTERVAL seconds after each round.
    """
    se.logutils.set_state(state, "masterThread", value=True)
    while True:
        for slave_addr in slave_addrs:
            master_grant(state, data_file, rec_file, slave_addr)
        time.sleep(MASTER_MSG_INTERVAL)


def master_grant(
    state: dict[str, Any],
    data_file: DataFile,
    rec_file: BinaryIO | None,
    slave_addr: str,
) -> None:
    """
    Grant the RS485 bus to a slave and wait for it to release the bus.

    The wait ends when the slave acknowledges the grant or when
    MASTER_MSG_TIMEOUT seconds have passed.
    """
    with thread_lock:
        se.logutils.set_state(state, "threadLock", value=True)
        # grant control of the bus to the slave
        se.msg.send_msg(
            data_file,
            se.msg.format_msg(
                next_seq(),
                MASTER_ADDR,
                int(slave_addr, 16),
                se.commands.PROT_CMD_POLESTAR_MASTER_GRANT,
            ),
            rec_file,
        )
        se.logutils.set_state(state, "threadLock", value=False)

    def master_timer_expire() -> None:
        logger.debug("RS485 master ack timeout")
        master_event.set()
        se.logutils.set_state(state, "masterEvent", master_event.is_set())
        se.logutils.set_state(state, "masterTimer", value=False)

    # start a timeout to release the bus if the slave doesn't respond
    master_timer = threading.Timer(MASTER_MSG_TIMEOUT, master_timer_expire)
    master_timer.start()
    se.logutils.set_state(state, "masterTimer", value=True)
    # wait for slave to release the bus
    master_event.clear()
    se.logutils.set_state(state, "masterEvent", master_event.is_set())
    master_event.wait()
    se.logutils.set_state(state, "masterEvent", master_event.is_set())
    # cancel the timeout
    master_timer.cancel()
    se.logutils.set_state(state, "masterTimer", value=False)


def do_commands(
    args: argparse.Namespace, mode: RunMode, state: dict[str, Any], files: Files
) -> None:
    """
    Send each command to the slave, wait for its response and record it.

    Responses are written to the output file, with a pause between commands.
    """
    reader = se.msg.MsgReader(files.data, files.rec, mode, state, args.repair)
    for command in args.commands:
        # format the command parameters
        function = int(command[0], 16)
        struct_fmt = "<" + "".join(c[0] for c in command[1:])
        params = [int(p[1:], 16) for p in command[1:]]
        seq = next_seq()
        # send the command
        se.msg.send_msg(
            files.data,
            se.msg.format_msg(
                seq,
                MASTER_ADDR,
                int(args.slaves[0], 16),
                function,
                struct.pack(struct_fmt, *tuple(params)),
            ),
            files.rec,
        )
        if mode.master_mode:  # send RS485 master command
            # grant control of the bus to the slave
            master_grant(state, files.data, files.rec, args.slaves[0])
        # wait for the response to the command
        (msg, _eof) = reader.read_msg()
        (_msg_seq, _from_addr, _to_addr, response, data) = se.msg.parse_msg(
            msg, args.repair
        )
        msg_data = se.data.parse_data(response, data)
        # write response to output file
        se.data.write_data(
            {
                "command": function,
                "response": response,
                "sequence": seq,
                "data": msg_data,
            },
            files.out,
        )
        # wait a bit before sending the next one
        time.sleep(COMMAND_DELAY)


def start_master(args: tuple[Any, ...]) -> None:
    """Start the daemon thread that sends the RS485 master commands."""
    # start a thread to send RS485 master commands
    master_thread = threading.Thread(
        name=MASTER_THREAD_NAME, target=master_commands, args=args
    )
    master_thread.daemon = True
    master_thread.start()
    logger.info("starting %s", MASTER_THREAD_NAME)


def read_input(
    args: argparse.Namespace, mode: RunMode, state: dict[str, Any], files: Files
) -> bool:
    """
    Read the input, and log the device that failed if it does.

    Returns:
        True at the end of the input, False when reading the input failed.
    """
    try:
        read_data(args, mode, state, files)
    except OSError as ex:
        error = ex
    else:
        return True
    se.files.close_data(files.data)
    logger.error("Reading %s failed: %s", files.data.name, error)
    return False


def read_to_end(
    args: argparse.Namespace, mode: RunMode, state: dict[str, Any], files: Files
) -> None:
    """
    Read a file or stdin to its end on this thread, then return.

    Exits with an error if reading fails. The nadir does not apply here.
    """
    if not read_input(args, mode, state, files):
        terminate(1, "Reading the input failed, exiting")


def block(
    state: dict[str, Any],
    nadir_epoch: float | None = None,
    read_thread: threading.Thread | None = None,
) -> None:
    """Sleep until a keyboard interrupt, the nadir, or the end-of-day event."""
    try:
        while True:
            if nadir_epoch is not None and time.time() >= nadir_epoch:
                terminate(0, "Nadir reached, exiting")
            if eod_event.is_set():
                terminate(0, "Nadir event received, exiting")
            # a read thread that stopped lost its input, which is an error
            if read_thread is not None and not read_thread.is_alive():
                se.logutils.dump_state(state)
                terminate(1, "Reading stopped, the input was lost")
            time.sleep(1)
    except KeyboardInterrupt:
        se.logutils.dump_state(state)


def state_dir() -> Path:
    """
    Return the directory where semonitor keeps its state.

    This is $STATE_DIRECTORY, which systemd sets for a service with
    StateDirectory= and the container image sets to its volume. Of several
    directories, separated by a colon, the first one is used. Otherwise it is
    "semonitor" in $XDG_STATE_HOME, which is ~/.local/state by default.
    Without a home directory to find that in, Path.home() raises RuntimeError.

    Returns:
        The path of the state directory, which may not exist yet.
    """
    state_dir_name = os.environ.get(STATE_DIR_ENV, "").split(":")[0]
    if state_dir_name:
        return Path(state_dir_name)
    # the base of the state of all applications, which XDG wants absolute
    xdg_state_home = os.environ.get(XDG_STATE_ENV, "")
    if xdg_state_home and Path(xdg_state_home).is_absolute():
        return Path(xdg_state_home, STATE_DIR_NAME)
    return Path.home() / ".local" / "state" / STATE_DIR_NAME


def seq_file_path() -> Path:
    """
    Return the path of the file that stores the message sequence number.

    Returns:
        The path of the sequence file in the state directory.
    """
    return state_dir() / SEQ_FILE_NAME


def next_seq() -> int:
    """
    Return the next message sequence number and store it in the sequence file.

    The number wraps to 1 after SEQ_NUMBER_MAX. It starts at 1 if the file is
    missing or unreadable.

    Returns:
        The next sequence number.
    """
    seq_file_name = seq_file_path()
    try:
        with seq_file_name.open() as seq_file:
            seq = int(seq_file.read().rstrip("\n"))
        seq += 1
        if seq > SEQ_NUMBER_MAX:
            seq = 1
    except OSError, ValueError:
        seq = 1
    seq_file_name.parent.mkdir(parents=True, exist_ok=True)
    with seq_file_name.open("w") as seq_file:
        seq_file.write(str(seq) + "\n")
    return seq


def next_nadir_epoch(nadir: dt.time, now: float | None = None) -> float:
    """
    Return the UNIX epoch timestamp of the next occurrence of a local time.

    The nadir is that local time of day, and the next occurrence is later
    today or tomorrow. Now is a UNIX epoch timestamp as well, and defaults to
    the current time.

    Args:
        nadir: The local time of day, with hour, minute and second.
        now: The UNIX epoch timestamp to count from, or None for the current
            time.

    Returns:
        The UNIX epoch timestamp of the next occurrence.
    """
    now = time.time() if now is None else now
    today = time.localtime(now)

    # Build the day from the calendar date, not by adding 24h to the instant:
    # a day is 23 or 25 hours long when the clocks change. mktime() takes care
    # of that, and of a day past the end of the month.
    def at(day: int) -> float:
        return time.mktime(
            (*today[:2], day, nadir.hour, nadir.minute, nadir.second, 0, 0, -1)
        )

    target = at(today.tm_mday)
    return target if target > now else at(today.tm_mday + 1)


def open_files(args: argparse.Namespace, mode: RunMode) -> Files:
    """
    Open the data source and the output files.

    With --strict, the frames it discards go to the .rej file of -r.

    Returns:
        The Files that semonitor reads from and writes to.
    """
    logger.info("opening %s", args.datasource)
    if mode.serial_device:
        data_file: DataFile = se.files.open_serial(
            args.datasource, args.baudrate
        )
    else:
        data_file = se.files.open_in_file(args.datasource)

    out_mode = "ab" if args.append else "wb"
    rec_file = se.files.open_out_file(args.record, out_mode)
    rej_file = None
    if args.strict:
        rej_file = se.files.open_out_file(
            se.files.reject_name(args.record), out_mode
        )
    out_file = (
        sys.stdout.buffer
        if args.outfile == "stdout"
        else se.files.open_out_file(args.outfile, out_mode)
    )
    return Files(data_file, out_file, rec_file, rej_file)


def run_following(
    args: argparse.Namespace,
    mode: RunMode,
    state: dict[str, Any],
    files: Files,
    nadir_epoch: float | None,
) -> None:
    """
    Read in a thread, and run as RS485 master if asked to, until terminated.

    Used for every serial device, RS232 or RS485, and for a followed file. The
    master thread runs only with the master option. Exits at the nadir, at the
    end-of-day event, or when the input is lost.
    """
    # start a separate thread for reading
    read_thread = threading.Thread(
        name=READ_THREAD_NAME,
        target=read_input,
        args=(args, mode, state, files),
    )
    read_thread.daemon = True
    read_thread.start()
    logger.info("starting %s", READ_THREAD_NAME)
    if args.master:  # send RS485 master commands
        start_master(args=(state, files.data, files.rec, args.slaves))
    # wait for termination
    block(state, nadir_epoch, read_thread)


def main(argv: list[str] | None = None) -> None:
    """
    Run semonitor with the arguments argv, or those of the process.

    Reads the data from a file or serial device, writes the performance data
    as JSON, and can send commands or act as an RS485 master. In the last two
    cases it runs until it is interrupted, or until the nadir.
    """
    # create the state variables with timestamps
    state: dict[str, Any] = {}
    se.msg.TALLY.take_summary()  # the counts of this run start at zero
    se.logutils.set_state(state, "readThread", value=False)
    se.logutils.set_state(state, "masterThread", value=False)
    se.logutils.set_state(state, "masterTimer", value=False)
    se.logutils.set_state(state, "threadLock", value=False)
    se.logutils.set_state(state, "masterEvent", value=False)

    # get the command line arguments and run mode
    (args, mode) = se.env.get_args(argv)

    # do not read, and so not write, data with a time that is not valid yet
    if mode.serial_device:
        try:
            se.clock.wait_for_valid_time()
        except se.clock.ClockError as ex:
            terminate(1, str(ex))

    # calculate the nadir once, only when enabled
    nadir_epoch = None
    if args.nadir == se.env.NADIR_EVENT:
        logger.info("nadir on inverter end-of-day event")
    elif args.nadir is not None:
        nadir_epoch = next_nadir_epoch(args.nadir)
        logger.info(
            "nadir at epoch %d (%s)",
            nadir_epoch,
            time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(nadir_epoch)),
        )

    files = open_files(args, mode)
    se.data.set_limits(args.rated_power)

    # figure out what to do based on the mode of operation
    if args.commands:  # commands were specified
        # perform commands on the serial device then terminate
        do_commands(args, mode, state, files)
    elif mode.following:  # a serial device or a followed file
        # read in a thread, until the nadir or the input is lost
        run_following(args, mode, state, files, nadir_epoch)
    else:  # a file or stdin
        # read until eof then terminate
        read_to_end(args, mode, state, files)

    # cleanup
    se.files.close_data(files.data)
    se.files.close_out_files(files.rec, files.out, files.rej)
    log_summary()


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        # the reader is gone, so nothing may be flushed to it at exit
        with Path(os.devnull).open("w") as devnull:
            os.dup2(devnull.fileno(), 1)  # the stdout descriptor
        terminate(1, "The reader of the output is gone")
    except OSError as ex:
        terminate(1, str(ex))
