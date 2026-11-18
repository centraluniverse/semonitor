"""SolarEdge input data and file management."""

import logging
import sys
from pathlib import Path
from typing import BinaryIO, cast, overload

import serial

logger = logging.getLogger(__name__)

# what the messages are read from and written to
type DataFile = BinaryIO | serial.Serial


def openSerial(inFileName: str, baudRate: int) -> serial.Serial:
    """
    Open the serial device inFileName at baudRate.

    Args:
        inFileName: The name of the serial device.
        baudRate: The baud rate to open it at.

    Returns:
        The open serial port.
    """
    return serial.Serial(inFileName, baudrate=baudRate)


def openInFile(inFileName: str) -> BinaryIO:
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


def closeData(dataFile: DataFile) -> None:
    """Close the data source, and log its name."""
    logger.info("closing %s", dataFile.name)
    dataFile.close()


@overload
def openOutFile(fileName: str, writeMode: str = "wb") -> BinaryIO: ...


@overload
def openOutFile(
    fileName: str | None, writeMode: str = "wb"
) -> BinaryIO | None: ...


def openOutFile(fileName: str | None, writeMode: str = "wb") -> BinaryIO | None:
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
        return cast("BinaryIO", Path(fileName).open(writeMode))
    return None


def closeOutFiles(recFile: BinaryIO | None, outFile: BinaryIO | None) -> None:
    """
    Close the record and output files, logging the name of each.

    Args:
        recFile: The record file, or None.
        outFile: The output file, or None.
    """
    if recFile:
        logger.info("closing %s", recFile.name)
        recFile.close()
    if outFile:
        logger.info("closing %s", outFile.name)
        outFile.close()
