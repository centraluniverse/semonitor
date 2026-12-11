"""SolarEdge input data and file management."""

import logging
import sys
import time
from pathlib import Path
from typing import BinaryIO, cast, overload

import serial

logger = logging.getLogger(__name__)

# what the messages are read from and written to
type DataFile = BinaryIO | serial.Serial

DATE_PLACEHOLDER = "__date__"
TIME_PLACEHOLDER = "__time__"
BITS_PER_CHAR = 10  # a start bit, 8 data bits and a stop bit


def open_serial(in_file_name: str, baud_rate: int) -> serial.Serial:
    """
    Open the serial device in_file_name at baud_rate.

    Args:
        in_file_name: The name of the serial device.
        baud_rate: The baud rate to open it at.

    Returns:
        The open serial port.
    """
    return serial.Serial(in_file_name, baudrate=baud_rate)


def open_in_file(in_file_name: str) -> BinaryIO:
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


def close_data(data_file: DataFile) -> None:
    """Close the data source, and log its name."""
    logger.info("closing %s", data_file.name)
    data_file.close()


@overload
def open_out_file(file_name: str, write_mode: str = "wb") -> BinaryIO: ...


@overload
def open_out_file(
    file_name: str | None, write_mode: str = "wb"
) -> BinaryIO | None: ...


def open_out_file(
    file_name: str | None, write_mode: str = "wb"
) -> BinaryIO | None:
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
        return cast("BinaryIO", path.open(write_mode))
    return None


def _create_new_file(path: Path) -> BinaryIO:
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


def close_out_files(
    rec_file: BinaryIO | None,
    out_file: BinaryIO | None,
    rej_file: BinaryIO | None,
) -> None:
    """
    Close the record, rejects and output files, logging the name of each.

    Args:
        rec_file: The record file, or None.
        out_file: The output file, or None.
        rej_file: The rejects file, or None.
    """
    if rec_file:
        logger.info("closing %s", rec_file.name)
        rec_file.close()
    if rej_file:
        logger.info("closing %s", rej_file.name)
        rej_file.close()
    if out_file:
        logger.info("closing %s", out_file.name)
        out_file.close()


def reject_name(file_name: str | None) -> str | None:
    """
    Return the name of the rejects file of a record file.

    ".rej" goes before the suffix, so that data.rec gives data.rej.rec.

    Args:
        file_name: The name of the record file, or None.

    Returns:
        The name of the rejects file, or None if there is no record file, or
        it is a device or a pipe (nothing is rejected to those).
    """
    if file_name is None:
        return None
    path = Path(file_name)
    if path.exists() and not path.is_file():
        return None
    return str(path.with_suffix(f".rej{path.suffix}"))


def read_available(data_file: DataFile, size: int) -> bytes:
    """
    Read the bytes that have arrived at the data source, up to size.

    Waits until there is at least one byte, which is the difference with
    read(), that waits for all size bytes. A serial port is read as far as it
    reports bytes waiting, a file or a pipe is read once.

    Args:
        data_file: The data source, a serial port or a binary file.
        size: The most bytes to read.

    Returns:
        The bytes read, which are empty at the end of the input.
    """
    if hasattr(data_file, "read1"):  # a buffered file, a pipe or stdin
        return bytes(data_file.read1(size))
    waiting = getattr(data_file, "in_waiting", None)
    if waiting is None:
        return bytes(data_file.read(size))
    return bytes(data_file.read(max(1, min(size, waiting))))


def is_ready(data_file: DataFile, chars: float = 0) -> bool:
    """
    Return True unless reading the data source would wait for bytes.

    Only a serial port tells how many bytes are waiting. A file or a pipe
    can't, so they are said to be ready: a read waits as far as it needs to.
    A serial port with its baud rate is given chars character times for a
    byte to arrive, so that the line is quiet before it is said to be idle.

    Args:
        data_file: The data source, a serial port or a binary file.
        chars: The character times to wait for a byte on a serial port.

    Returns:
        False if the data source has no bytes waiting, else True.
    """
    waiting = getattr(data_file, "in_waiting", None)
    if waiting is None or waiting > 0:
        return True
    baud_rate = getattr(data_file, "baudrate", None)
    if not chars or not baud_rate:
        return False
    char_time = BITS_PER_CHAR / baud_rate
    deadline = time.monotonic() + chars * char_time
    while time.monotonic() < deadline:
        time.sleep(char_time)
        if cast("serial.Serial", data_file).in_waiting > 0:
            return True
    return False
