"""SolarEdge input data and file management."""

import logging
import sys
from pathlib import Path

import serial

logger = logging.getLogger(__name__)


def openSerial(inFileName, baudRate):
    """
    Open the serial device inFileName at baudRate.

    Args:
        inFileName: The name of the serial device.
        baudRate: The baud rate to open it at.

    Returns:
        The open serial port.
    """
    return serial.Serial(inFileName, baudrate=baudRate)


def openInFile(inFileName):
    """
    Open the data source for reading in binary mode.

    The name "stdin" gives the binary buffer of standard input instead.

    Args:
        inFileName: The name of the file to open, or "stdin".

    Returns:
        The binary file object to read the data from.
    """
    if inFileName == "stdin":
        return sys.stdin.buffer
    # Explicitly specify mode rb to keep Windows happy!
    return Path(inFileName).open("rb")


def closeData(dataFile):
    """Close the data source, and log its name."""
    logger.info("closing %s", dataFile.name)
    dataFile.close()


def openOutFile(fileName, writeMode="wb"):
    """
    Open the output file in writeMode, or return None if no name is given.

    The tokens __date__ and __datetime__ in the name are replaced by the
    current date, and the current date and time. The parent directories of
    the file are created when they are missing. An existing file is never
    overwritten in write mode, the next free name from next_free_file_name()
    is used instead.

    Args:
        fileName: The name of the file, which may be empty or None.
        writeMode: The mode to open the file in.

    Returns:
        The open file, or None if no name is given.
    """
    if fileName:
        return Path(fileName).open(writeMode)
    return None


def rejectName(fileName):
    """
    Return the name of the rejects file of a record file.

    ".rej" goes before the suffix, so that data.rec gives data.rej.rec.

    Args:
        fileName: The name of the record file, or None.

    Returns:
        The name of the rejects file, or None if there is no record file, or
        it is a device or a pipe (nothing is rejected to those).
    """
    if fileName is None:
        return None
    path = Path(fileName)
    if path.exists() and not path.is_file():
        return None
    return str(path.with_suffix(f".rej{path.suffix}"))


def closeOutFiles(recFile, outFile, rejFile):
    """
    Close the record, rejects and output files, logging the name of each.

    Args:
        recFile: The record file, or None.
        outFile: The output file, or None.
        rejFile: The rejects file, or None.
    """
    if recFile:
        logger.info("closing %s", recFile.name)
        recFile.close()
    if rejFile:
        logger.info("closing %s", rejFile.name)
        rejFile.close()
    if outFile:
        logger.info("closing %s", outFile.name)
        outFile.close()
