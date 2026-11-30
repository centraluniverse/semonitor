#!/usr/bin/env python3

# SolarEdge inverter performance monitoring using the SolarEdge protocol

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


# program termination
def terminate(code=0, msg=b""):
    if code == 0:
        logger.info(msg)
    else:
        logger.error(msg)
    sys.exit(code)


# return "pass" to write the frame out, "nack" to discard and NACK it, or
# "drop" to discard and ACK it (-P, -S)
def checkFrame(msg, source, msgData, args, mode, rejFile):
    errors, warnings = se.data.check_values(msgData)
    if warnings:
        logger.warning(
            "Values outside the usual range: %s, frame %s",
            ", ".join(warnings),
            msg.hex(),
        )
    if not errors:
        return "pass"
    logger.error(
        "Values out of range%s: %s, frame %s",
        " (discarded)" if args.strict else "",
        ", ".join(errors),
        msg.hex(),
    )
    if not args.strict:
        return "pass"
    if rejFile:
        # the frame as received: the barker, then the message with its
        # original CRC, so that it replays
        se.msg.recordMsg(se.msg.magic + msg, rejFile)
    if not mode.masterMode:
        return "drop"
    # neither frames in range nor other data reset the count: an inverter
    # that interleaves them would otherwise be NACKed forever
    if nacks.get(source, 0) >= MAX_NACKS:
        logger.warning(
            "%x NACKed %d times, frame acknowledged and discarded",
            source,
            MAX_NACKS,
        )
        nacks[source] = 0
        return "drop"
    nacks[source] = nacks.get(source, 0) + 1
    return "nack"


# process the input data
def readData(args, mode, state, dataFile, recFile, outFile, rejFile):
    eof = False
    if mode.passiveMode:
        # skip data until the start of the first complete message
        (msg, eof) = se.msg.readMsg(dataFile, recFile, mode, state)
    while not eof:
        (msg, eof) = se.msg.readMsg(dataFile, recFile, mode, state)
        if eof:  # end of file
            logger.info("End of file")
        if msg == b"\x00" * len(msg):  # ignore messages containing all zeros
            logger.data(msg)
        else:
            with threadLock:
                se.logutils.setState(state, "threadLock", value=True)
                try:
                    processMsg(
                        msg,
                        args,
                        mode,
                        state,
                        dataFile,
                        recFile,
                        outFile,
                        rejFile,
                    )
                except Exception as ex:
                    logger.info("Failed to parse message: %s", ex)
                    for line in se.logutils.format_data(msg):
                        logger.data(line)
                    if args.xerror:
                        raise
                se.logutils.setState(state, "threadLock", value=False)


# process a received message
def processMsg(msg, args, mode, state, dataFile, recFile, outFile, rejFile):
    # parse the message
    (msgSeq, fromAddr, toAddr, function, data) = se.msg.parseMsg(msg)
    if function == 0:
        # message could not be processed
        logger.data("Ignoring this message")
        for line in se.logutils.format_data(data):
            logger.data(line)
    else:
        msgData = se.data.parseData(function, data)
        verdict = "pass"
        if (
            function == se.commands.PROT_CMD_SERVER_POST_DATA and data
        ):  # performance data
            verdict = checkFrame(msg, fromAddr, msgData, args, mode, rejFile)
            if verdict == "pass":
                se.data.writeData(msgData, outFile)
        if mode.masterMode:  # send reply
            replyFunction = b""
            if (
                function == se.commands.PROT_CMD_SERVER_POST_DATA
            ):  # performance data
                if verdict == "nack":
                    replyFunction = se.commands.PROT_RESP_NACK
                else:
                    replyFunction = se.commands.PROT_RESP_ACK
                replyData = b""
            elif (
                function == se.commands.PROT_CMD_SERVER_GET_PRIVKEY
            ):  # send ack
                replyFunction = se.commands.PROT_RESP_ACK
                replyData = b""
            elif (
                function == se.commands.PROT_CMD_SERVER_GET_GMT
            ):  # time request
                # set time
                replyFunction = se.commands.PROT_RESP_SERVER_GMT
                replyData = se.data.formatTime(
                    int(time.time()),
                    (time.localtime().tm_hour - time.gmtime().tm_hour)
                    * 60
                    * 60,
                )
            elif (
                function == se.commands.PROT_RESP_POLESTAR_MASTER_GRANT_ACK
            ):  # RS485 master release
                masterEvent.set()
                se.logutils.setState(state, "masterEvent", masterEvent.is_set())
            if replyFunction:
                msg = se.msg.formatMsg(
                    msgSeq, toAddr, fromAddr, replyFunction, replyData
                )
                se.msg.sendMsg(dataFile, msg, recFile)


# RS485 master commands thread
def masterCommands(state, dataFile, recFile, slaveAddrs):
    se.logutils.setState(state, "masterThread", value=True)
    while True:
        for slaveAddr in slaveAddrs:
            masterGrant(state, dataFile, recFile, slaveAddr)
        time.sleep(MASTER_MSG_INTERVAL)


# send RS485 master grant command and wait for an ACK
def masterGrant(state, dataFile, recFile, slaveAddr):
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


# perform the specified commands
def doCommands(args, mode, state, dataFile, recFile, outFile):
    for command in args.commands:
        # format the command parameters
        function = int(command[0], 16)
        struct_fmt = "<" + "".join(c[0] for c in command[1:])
        params = [int(p[1:], 16) for p in command[1:]]
        seq = nextSeq()
        # send the command
        se.msg.sendMsg(
            dataFile,
            se.msg.formatMsg(
                seq,
                MASTER_ADDR,
                int(args.slaves[0], 16),
                function,
                struct.pack(struct_fmt, *tuple(params)),
            ),
            recFile,
        )
        if mode.masterMode:  # send RS485 master command
            # grant control of the bus to the slave
            masterGrant(state, dataFile, recFile, args.slaves[0])
        # wait for the response to the command
        (msg, _eof) = se.msg.readMsg(dataFile, recFile, mode, state)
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
            outFile,
        )
        # wait a bit before sending the next one
        time.sleep(COMMAND_DELAY)


# start RS485 master thread
def startMaster(args):
    # start a thread to send RS485 master commands
    masterThread = threading.Thread(
        name=MASTER_THREAD_NAME, target=masterCommands, args=args
    )
    masterThread.daemon = True
    masterThread.start()
    logger.info("starting %s", MASTER_THREAD_NAME)


def readInput(args, mode, state, dataFile, recFile, outFile, rejFile):
    """
    Read the input, and log the device that failed if it does.

    Returns:
        True at the end of the input, False when reading the input failed.
    """
    try:
        readData(args, mode, state, dataFile, recFile, outFile, rejFile)
    except OSError as ex:
        error = ex
    else:
        return True
    se.files.closeData(dataFile)
    logger.error("Reading %s failed: %s", dataFile.name, error)
    return False


def readPassive(args, mode, state, dataFile, recFile, outFile, rejFile):
    """Read the input to its end, and exit with an error if that fails."""
    if not readInput(args, mode, state, dataFile, recFile, outFile, rejFile):
        terminate(1, "Reading the input failed, exiting")


# wait until keyboard interrupt
def block(state, readThread=None):
    try:
        while True:
            # a read thread that stopped lost its input, which is an error
            if readThread is not None and not readThread.is_alive():
                se.logutils.dumpState(state)
                terminate(1, "Reading stopped, the input was lost")
            time.sleep(1)
    except KeyboardInterrupt:
        se.logutils.dumpState(state)


# get next sequence number
def nextSeq():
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

    # figure out what to do based on the mode of operation
    if mode.passiveMode:  # only reading from file or serial device
        # read until eof then terminate
        readPassive(args, mode, state, dataFile, recFile, outFile, rejFile)
    # reading and writing to a serial device
    elif args.commands:  # commands were specified
        # perform commands then terminate
        doCommands(args, mode, state, dataFile, recFile, outFile)
    else:  # interacting over RS232 or RS485
        # start a separate thread for reading
        readThread = threading.Thread(
            name=READ_THREAD_NAME,
            target=readInput,
            args=(
                args,
                mode,
                state,
                dataFile,
                recFile,
                outFile,
                rejFile,
            ),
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
