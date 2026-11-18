#!/usr/bin/env python3

"""
SolarEdge inverter performance monitoring using the SolarEdge protocol.

Reads SolarEdge messages from a file or serial device, extracts the
performance data, and can send commands and act as an RS485 master.
"""

import dataclasses
import logging
import os
import struct
import sys
import threading
import time
from pathlib import Path

import se.commands
import se.data
import se.env
import se.files
import se.logutils
import se.msg

logger = logging.getLogger(__name__)

# action parameters
COMMAND_DELAY = 2
READ_THREAD_NAME = "read thread"
MASTER_THREAD_NAME = "master thread"
MASTER_MSG_INTERVAL = 5
MASTER_MSG_TIMEOUT = 10
MASTER_ADDR = 0xFFFFFFFE
SEQ_FILE_NAME = "seseq.dat"
SEQ_NUMBER_MAX = 0xFFFF
# NACKs to an inverter before its next frame out of range is ACKed and dropped,
# whatever the frames: a bound that no order of frames can get around
MAX_NACKS = 3

# global variables
threadLock = threading.Lock()  # lock to synchronize reads and writes
masterEvent = threading.Event()  # event to signal RS485 master release
nacks = {}  # source address: NACKs since its last frame out of range was ACKed


@dataclasses.dataclass
class Files:
    """The files semonitor reads from and writes to."""

    data: object  # the serial device or file to read the data from
    out: object  # the file to write the JSON to
    rec: object  # the file to record the data to, if any
    rej: object = None  # the file to record the discarded frames to, if any


def terminate(code=0, msg=b""):
    """Log msg, at info level for code 0 or error level otherwise, and exit."""
    if code == 0:
        logger.info(msg)
    else:
        logger.error(msg)
    sys.exit(code)


def checkFrame(msg, msgData, args, rejFile):
    """
    Log the values of a performance data frame that are out of range (-P).

    With --strict (-S), a frame with values out of range is discarded and
    recorded to the rejects file, if any.

    Returns:
        True to pass the frame on, False if it is discarded.
    """
    errors, warnings = se.data.check_values(msgData)
    if warnings:
        logger.warning(
            "Values outside the usual range: %s, frame %s",
            ", ".join(warnings),
            msg.hex(),
        )
    if not errors:
        return True
    logger.error(
        "Values out of range%s: %s, frame %s",
        " (discarded)" if args.strict else "",
        ", ".join(errors),
        msg.hex(),
    )
    if not args.strict:
        return True
    if rejFile:
        # the frame as received: the barker, then the message with its
        # original CRC, so that it replays
        se.msg.recordMsg(se.msg.magic + msg, rejFile)
    return False


def nackFrame(source):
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


def readData(args, mode, state, files):
    """
    Read and process messages until the end of the input.

    Messages that are all zeros are ignored. A message that fails to
    process is logged and re-raised only if the xerror option is set.
    """
    eof = False
    if mode.passiveMode:
        # skip data until the start of the first complete message
        (msg, eof) = se.msg.readMsg(files.data, files.rec, mode, state)
    while not eof:
        (msg, eof) = se.msg.readMsg(files.data, files.rec, mode, state)
        if eof:  # end of file
            logger.info("End of file")
        if msg == b"\x00" * len(msg):  # ignore messages containing all zeros
            logger.data(msg)
        else:
            with threadLock:
                se.logutils.setState(state, "threadLock", value=True)
                try:
                    processMsg(msg, args, mode, state, files)
                except Exception as ex:
                    logger.info("Failed to parse message: %s", ex)
                    for line in se.logutils.format_data(msg):
                        logger.data(line)
                    if args.xerror:
                        raise
                se.logutils.setState(state, "threadLock", value=False)


def processMsg(msg, args, mode, state, files):
    """
    Parse a received message and act on it.

    Performance data is written to the output file, and in master mode a reply
    is sent when one is due. Data with values out of range is logged as an
    error, and discarded with --strict (see checkFrame).
    """
    # parse the message
    (msgSeq, fromAddr, toAddr, function, data) = se.msg.parseMsg(msg)
    if function == 0:
        # message could not be processed
        logger.data("Ignoring this message")
        for line in se.logutils.format_data(data):
            logger.data(line)
    else:
        msgData = se.data.parseData(function, data)
        passed = True
        if (
            function == se.commands.PROT_CMD_SERVER_POST_DATA and data
        ):  # performance data
            passed = checkFrame(msg, msgData, args, files.rej)
            if passed:
                se.data.writeData(msgData, files.out)
        if mode.masterMode:  # send reply
            (replyFunction, replyData) = master_reply(
                function, state, nack=not passed and nackFrame(fromAddr)
            )
            if replyFunction:
                msg = se.msg.formatMsg(
                    msgSeq, toAddr, fromAddr, replyFunction, replyData
                )
                se.msg.sendMsg(files.data, msg, files.rec)


def master_reply(function, state, *, nack=False):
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
        # set time
        return (
            se.commands.PROT_RESP_SERVER_GMT,
            se.data.formatTime(
                int(time.time()),
                (time.localtime().tm_hour - time.gmtime().tm_hour) * 60 * 60,
            ),
        )
    if function == se.commands.PROT_RESP_POLESTAR_MASTER_GRANT_ACK:
        # RS485 master release
        masterEvent.set()
        se.logutils.setState(state, "masterEvent", masterEvent.is_set())
    return (b"", b"")


def masterCommands(state, dataFile, recFile, slaveAddrs):
    """
    Run the RS485 master loop, granting the bus to each slave in turn.

    Runs forever, pausing MASTER_MSG_INTERVAL seconds after each round.
    """
    se.logutils.setState(state, "masterThread", value=True)
    while True:
        for slaveAddr in slaveAddrs:
            masterGrant(state, dataFile, recFile, slaveAddr)
        time.sleep(MASTER_MSG_INTERVAL)


def masterGrant(state, dataFile, recFile, slaveAddr):
    """
    Grant the RS485 bus to a slave and wait for it to release the bus.

    The wait ends when the slave acknowledges the grant or when
    MASTER_MSG_TIMEOUT seconds have passed.
    """
    with threadLock:
        se.logutils.setState(state, "threadLock", value=True)
        # grant control of the bus to the slave
        se.msg.sendMsg(
            dataFile,
            se.msg.formatMsg(
                nextSeq(),
                MASTER_ADDR,
                int(slaveAddr, 16),
                se.commands.PROT_CMD_POLESTAR_MASTER_GRANT,
            ),
            recFile,
        )
        se.logutils.setState(state, "threadLock", value=False)

    def masterTimerExpire():
        logger.debug("RS485 master ack timeout")
        masterEvent.set()
        se.logutils.setState(state, "masterEvent", masterEvent.is_set())
        se.logutils.setState(state, "masterTimer", value=False)

    # start a timeout to release the bus if the slave doesn't respond
    masterTimer = threading.Timer(MASTER_MSG_TIMEOUT, masterTimerExpire)
    masterTimer.start()
    se.logutils.setState(state, "masterTimer", value=True)
    # wait for slave to release the bus
    masterEvent.clear()
    se.logutils.setState(state, "masterEvent", masterEvent.is_set())
    masterEvent.wait()
    se.logutils.setState(state, "masterEvent", masterEvent.is_set())
    # cancel the timeout
    masterTimer.cancel()
    se.logutils.setState(state, "masterTimer", value=False)


def doCommands(args, mode, state, files):
    """
    Send each command to the slave, wait for its response and record it.

    Responses are written to the output file, with a pause between commands.
    """
    for command in args.commands:
        # format the command parameters
        function = int(command[0], 16)
        struct_fmt = "<" + "".join(c[0] for c in command[1:])
        params = [int(p[1:], 16) for p in command[1:]]
        seq = nextSeq()
        # send the command
        se.msg.sendMsg(
            files.data,
            se.msg.formatMsg(
                seq,
                MASTER_ADDR,
                int(args.slaves[0], 16),
                function,
                struct.pack(struct_fmt, *tuple(params)),
            ),
            files.rec,
        )
        if mode.masterMode:  # send RS485 master command
            # grant control of the bus to the slave
            masterGrant(state, files.data, files.rec, args.slaves[0])
        # wait for the response to the command
        (msg, _eof) = se.msg.readMsg(files.data, files.rec, mode, state)
        (_msgSeq, _fromAddr, _toAddr, response, data) = se.msg.parseMsg(msg)
        msgData = se.data.parseData(response, data)
        # write response to output file
        se.data.writeData(
            {
                "command": function,
                "response": response,
                "sequence": seq,
                "data": msgData,
            },
            files.out,
        )
        # wait a bit before sending the next one
        time.sleep(COMMAND_DELAY)


def startMaster(args):
    """Start the daemon thread that sends the RS485 master commands."""
    # start a thread to send RS485 master commands
    masterThread = threading.Thread(
        name=MASTER_THREAD_NAME, target=masterCommands, args=args
    )
    masterThread.daemon = True
    masterThread.start()
    logger.info("starting %s", MASTER_THREAD_NAME)


def readInput(args, mode, state, files):
    """
    Read the input, and log the device that failed if it does.

    Returns:
        True at the end of the input, False when reading the input failed.
    """
    try:
        readData(args, mode, state, files)
    except OSError as ex:
        error = ex
    else:
        return True
    se.files.closeData(files.data)
    logger.error("Reading %s failed: %s", files.data.name, error)
    return False


def readPassive(args, mode, state, files):
    """Read the input to its end, and exit with an error if that fails."""
    if not readInput(args, mode, state, files):
        terminate(1, "Reading the input failed, exiting")


# wait until keyboard interrupt
def block(state, readThread=None):
    """Sleep until a keyboard interrupt, then dump the state."""
    try:
        while True:
            # a read thread that stopped lost its input, which is an error
            if readThread is not None and not readThread.is_alive():
                se.logutils.dumpState(state)
                terminate(1, "Reading stopped, the input was lost")
            time.sleep(1)
    except KeyboardInterrupt:
        se.logutils.dumpState(state)


def nextSeq():
    """
    Return the next message sequence number and store it in the sequence file.

    The number wraps to 1 after SEQ_NUMBER_MAX. It starts at 1 if the file is
    missing or unreadable.

    Returns:
        The next sequence number.
    """
    try:
        with Path(SEQ_FILE_NAME).open() as seqFile:
            seq = int(seqFile.read().rstrip("\n"))
        seq += 1
        if seq > SEQ_NUMBER_MAX:
            seq = 1
    except OSError:
        seq = 1
    with Path(SEQ_FILE_NAME).open("w") as seqFile:
        seqFile.write(str(seq) + "\n")
    return seq


def main():
    # create the state variables with timestamps
    state = {}
    se.logutils.setState(state, "readThread", value=False)
    se.logutils.setState(state, "masterThread", value=False)
    se.logutils.setState(state, "masterTimer", value=False)
    se.logutils.setState(state, "threadLock", value=False)
    se.logutils.setState(state, "masterEvent", value=False)

    # get the command line arguments and run mode
    (args, mode) = se.env.getArgs()

    # open the specified data source
    logger.info("opening %s", args.datasource)
    if mode.serialDevice:
        dataFile = se.files.openSerial(args.datasource, args.baudrate)
    else:
        dataFile = se.files.openInFile(args.datasource)

    # open the output files
    recFile = se.files.openOutFile(args.record, "ab" if args.append else "wb")
    rejFile = None
    if args.strict:
        rejFile = se.files.openOutFile(
            se.files.rejectName(args.record), "ab" if args.append else "wb"
        )
    se.data.set_limits(args.rated_power)
    if args.outfile == "stdout":
        outFile = sys.stdout.buffer
    else:
        outFile = se.files.openOutFile(
            args.outfile, "ab" if args.append else "wb"
        )

    files = Files(dataFile, outFile, recFile, rejFile)

    # figure out what to do based on the mode of operation
    if mode.passiveMode:  # only reading from file or serial device
        # read until eof then terminate
        readPassive(args, mode, state, files)
    # reading and writing to a serial device
    elif args.commands:  # commands were specified
        # perform commands then terminate
        doCommands(args, mode, state, files)
    else:  # interacting over RS232 or RS485
        # start a separate thread for reading
        readThread = threading.Thread(
            name=READ_THREAD_NAME,
            target=readInput,
            args=(args, mode, state, files),
        )
        readThread.daemon = True
        readThread.start()
        logger.info("starting %s", READ_THREAD_NAME)
        if args.master:  # send RS485 master commands
            startMaster(args=(state, dataFile, recFile, args.slaves))
        # wait for termination
        block(state)

    # cleanup
    se.files.closeData(dataFile)
    se.files.closeOutFiles(recFile, outFile, rejFile)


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
