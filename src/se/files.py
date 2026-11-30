"""SolarEdge input data and file management."""

import logging
import sys
import time
from pathlib import Path

import serial

logger = logging.getLogger(__name__)
DATE_PLACEHOLDER = "__date__"
TIME_PLACEHOLDER = "__time__"


def open_serial(in_file_name, baud_rate):
    """
    Open the serial device in_file_name at baud_rate.

    Args:
        in_file_name: The name of the serial device.
        baud_rate: The baud rate to open it at.

    Returns:
        The open serial port.
    """
    return serial.Serial(in_file_name, baudrate=baud_rate)


def open_in_file(in_file_name):
    """
    Open the data source for reading in binary mode.

    The name "stdin" gives the binary buffer of standard input instead.

    Args:
        in_file_name: The name of the file to open, or "stdin".

    Returns:
        The binary file object to read the data from.
    """
    if in_file_name == "stdin":
        return sys.stdin.buffer
    # Explicitly specify mode rb to keep Windows happy!
    return Path(in_file_name).open("rb")


def close_data(data_file):
    """Close the data source, and log its name."""
    logger.info("closing %s", data_file.name)
    data_file.close()


def open_out_file(file_name, write_mode="wb"):
    """
    Open the output file in write_mode, or return None if no name is given.

    The tokens __date__ and __time__ in the name are replaced by the current
    date (%Y%m%d) and time (%H%M%S), so __date____time__ gives both. The parent
    directories of the file are created when they are missing. In write mode an
    existing file is never overwritten or truncated: the first free numbered
    name is used instead, out.json becoming out.1.json and so on.

    Args:
        file_name: The name of the file, which may be empty or None.
        write_mode: The mode to open the file in.

    Returns:
        The open file, or None if no name is given.
    """
    if file_name:
        file_name = file_name.replace(DATE_PLACEHOLDER, time.strftime("%Y%m%d"))
        file_name = file_name.replace(TIME_PLACEHOLDER, time.strftime("%H%M%S"))
        path = Path(file_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if write_mode == "wb":
            return _create_new_file(path)
        return path.open(write_mode)
    return None


def _create_new_file(path):
    """
    Create path, or the first free numbered name, without truncating anything.

    The file is created exclusively, so a file that appears between the check
    and the create, as with two starts at once, is never overwritten: the next
    numbered name is tried instead.

    Args:
        path: The Path of the file wanted.

    Returns:
        The open file.
    """
    candidate = path
    count = 0
    while True:
        try:
            return candidate.open("xb")
        except FileExistsError:
            count += 1
            candidate = path.with_name(f"{path.stem}.{count}{path.suffix}")


def close_out_files(rec_file, out_file):
    """Close the record and output files, logging the name of each closed."""
    if rec_file:
        logger.info("closing %s", rec_file.name)
        rec_file.close()
    if out_file:
        logger.info("closing %s", out_file.name)
        out_file.close()
