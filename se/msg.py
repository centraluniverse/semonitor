"""
SolarEdge message protocol.

Reads, parses, formats, validates and sends the framed messages exchanged
with SolarEdge inverters, including their CRC-16 checksums.
"""

import struct
import time
from typing import TYPE_CHECKING, Any, BinaryIO, NamedTuple

import se.files
import se.logutils

if TYPE_CHECKING:
    from se.env import RunMode
    from se.files import DataFile


logger = se.logutils.get_logger(__name__)

SLEEP_INTERVAL = 0.1
READ_SIZE = 65536  # the most bytes to read from the input at once

# message constants
magic = b"\x12\x34\x56\x79"
MAGIC_LEN = len(magic)
MSG_HDR_LEN = 16
CHECKSUM_LEN = 2


class MsgHdr(NamedTuple):
    """The header of a message."""

    data_len: int
    data_len_inv: int
    msg_seq: int
    from_addr: int
    to_addr: int
    function: int


class MsgSeq:
    """Debugging sequence numbers of the messages read and written."""

    data_in = 0
    data_out = 0


class MsgReader:
    """
    Read the messages of an input, a serial port, a file or stdin.

    An RS232 frame is read as the magic number, header, data and checksum in
    turn. Any other input is read in chunks, whatever has arrived, and cut at
    the magic numbers. What is read after a message stays in the reader, so
    one reader must read the whole input.
    """

    def __init__(
        self,
        in_file: DataFile,
        rec_file: BinaryIO | None,
        mode: RunMode,
        state: dict[str, Any],
    ) -> None:
        """
        Start reading the input, from its current position.

        Args:
            in_file: The input, a serial port or a file.
            rec_file: The file to record the input to, or None.
            mode: The run mode, see se.env.RunMode.
            state: The state for the log, see se.logutils.set_state.
        """
        self._in_file = in_file
        self._rec_file = rec_file
        self._mode = mode
        self._log_state = state
        self._buf = bytearray()

    def read_msg(self) -> tuple[bytes, bool]:
        """
        Read the next message from the input.

        Returns:
            A tuple (msg, eof), where msg is the message without its magic
            number and eof is True when the end of the input was reached.
        """
        se.logutils.set_state(
            self._log_state, "passiveMode", self._mode.passive_mode
        )
        se.logutils.set_state(
            self._log_state, "serialType", self._mode.serial_type
        )
        MsgSeq.data_in += 1
        if self._mode.serial_type == "2":
            (msg, eof) = self._read_rs232_frame()
        else:
            (msg, eof) = self._read_to_magic()
        if len(msg) > 0:  # don't log zero length messages
            logger.message(
                "-->", MsgSeq.data_in, magic + msg, self._in_file.name
            )
        return (msg, eof)

    def _read_rs232_frame(self) -> tuple[bytes, bool]:
        """
        Read an RS232 frame, by the length in its header.

        Returns:
            A tuple (msg, eof), as for read_msg.
        """
        # read the magic number and header
        msg = read_bytes(
            self._in_file,
            self._rec_file,
            MAGIC_LEN + MSG_HDR_LEN,
            self._mode,
            self._log_state,
        )
        if len(msg) < MAGIC_LEN + MSG_HDR_LEN:  # end of file in the header
            return (b"", True)
        (data_len, _data_len_inv, _msg_seq, _from_addr, _to_addr, _function) = (
            struct.unpack("<HHHLLH", msg[MAGIC_LEN:])
        )
        # read the data and checksum
        msg += read_bytes(
            self._in_file,
            self._rec_file,
            data_len + CHECKSUM_LEN,
            self._mode,
            self._log_state,
        )
        return (msg[MAGIC_LEN:], False)  # without the magic number

    def _read_to_magic(self) -> tuple[bytes, bool]:
        """
        Read up to the next magic number, or to the end of the input.

        Returns:
            A tuple (msg, eof), as for read_msg.
        """
        while True:
            index = self._buf.find(magic)
            if index >= 0:
                msg = bytes(self._buf[:index])
                del self._buf[: index + MAGIC_LEN]
                return (msg, False)
            chunk = self._read_chunk()
            if not chunk:  # end of file
                msg = bytes(self._buf)
                self._buf.clear()
                return (msg, True)
            self._buf += chunk

    def _read_chunk(self) -> bytes:
        """
        Read the bytes that have arrived, and record them.

        When following a growing file, waits for more data at the end of the
        file. Read and write errors are raised, as they are not the end of the
        data.

        Returns:
            The bytes read, or b"" at the end of the input.
        """
        chunk = se.files.read_available(self._in_file, READ_SIZE)
        while not chunk and self._mode.following:  # at eof wait for more data
            time.sleep(SLEEP_INTERVAL)
            chunk = se.files.read_available(self._in_file, READ_SIZE)
        if chunk:
            record_msg(chunk, self._rec_file)
            # keep the last byte read at the end of the file
            se.logutils.set_state(
                self._log_state, "lastByteRead", f"{chunk[-1]:02x}"
            )
        return chunk


def read_bytes(
    in_file: DataFile,
    rec_file: BinaryIO | None,
    length: int,
    mode: RunMode,
    state: dict[str, Any],
) -> bytes:
    """
    Read the specified number of bytes from the input file.

    When following a growing file, waits for more data at the end of the
    file. The bytes read are also written to the record file. Read and write
    errors are raised, as they are not the end of the data.

    Returns:
        The bytes read, or b"" at end of file.
    """
    se.logutils.set_state(state, "readLength", length)
    in_buf = bytes(in_file.read(length))
    if not in_buf and mode.following:  # at eof wait for more data
        while not in_buf:
            time.sleep(SLEEP_INTERVAL)
            in_buf = in_file.read(length)
    record_msg(in_buf, rec_file)
    if in_buf:  # keep the last byte read at the end of the file
        se.logutils.set_state(
            state, "lastByteRead", f"{bytearray(in_buf)[-1]:02x}"
        )
    return in_buf


def parse_msg(msg: bytes) -> tuple[int, int, int, int, bytes]:
    """
    Parse a message into its sequence, addresses, function and data.

    Messages shorter than a header plus checksum are thrown out.

    Returns:
        A tuple (msgSeq, fromAddr, toAddr, function, data). All fields are
        zero and data is empty if the message is rejected.
    """
    if (
        len(msg) < MSG_HDR_LEN + CHECKSUM_LEN
    ):  # throw out messages that are too short
        logger.data("Threw out a message that was too short")
        return (0, 0, 0, 0, b"")
    (msg_seq, from_addr, to_addr, function, data) = validate_msg(msg)
    return (msg_seq, from_addr, to_addr, function, data)


def reject_msg(
    msg: bytes, reason: str, *args: object
) -> tuple[int, int, int, int, bytes]:
    """
    Log why a message is rejected and dump the message data.

    Returns:
        The empty message tuple (0, 0, 0, 0, b"").
    """
    logger.error(reason, *args)
    for line in se.logutils.format_data(msg):
        logger.data(line)
    return (0, 0, 0, 0, b"")


def validate_msg(msg: bytes) -> tuple[int, int, int, int, bytes]:
    """
    Parse the header of a message and check its lengths and checksum.

    Extra bytes after the message are logged and discarded.

    Returns:
        A tuple (msgSeq, fromAddr, toAddr, function, data), or the rejected
        message tuple from reject_msg if the message is invalid.
    """
    # message must be at least a header and checksum
    if len(msg) < MSG_HDR_LEN + CHECKSUM_LEN:
        return reject_msg(
            msg,
            "Message of %d bytes is too short, at least %d bytes needed",
            len(msg),
            MSG_HDR_LEN + CHECKSUM_LEN,
        )
    # parse the message header
    (data_len, data_len_inv, msg_seq, from_addr, to_addr, function) = (
        struct.unpack("<HHHLLH", msg[0:MSG_HDR_LEN])
    )
    log_msg_hdr(
        MsgHdr(data_len, data_len_inv, msg_seq, from_addr, to_addr, function)
    )
    # data length must match inverse length, before the length is used
    if data_len != ~data_len_inv & 0xFFFF:
        return reject_msg(
            msg,
            "Data length 0x%04x doesn't match inverse length 0x%04x, "
            "expected 0x%04x",
            data_len,
            data_len_inv,
            ~data_len & 0xFFFF,
        )
    # header + data + checksum can't be longer than the message
    if MSG_HDR_LEN + data_len + CHECKSUM_LEN > len(msg):
        return reject_msg(
            msg,
            "Data length %d is too big for a message of %d bytes",
            data_len,
            len(msg),
        )
    data = msg[MSG_HDR_LEN : MSG_HDR_LEN + data_len]
    # discard extra bytes after the message
    extra_len = len(msg) - (MSG_HDR_LEN + data_len + CHECKSUM_LEN)
    if extra_len != 0:
        logger.data("Discarding %s extra bytes", extra_len)
        for line in se.logutils.format_data(msg[-extra_len:]):
            logger.data(line)
    # validate the checksum
    checksum = struct.unpack(
        "<H",
        msg[MSG_HDR_LEN + data_len : MSG_HDR_LEN + data_len + CHECKSUM_LEN],
    )[0]
    calcsum = calc_crc(
        struct.pack(">HLLH", msg_seq, from_addr, to_addr, function) + data
    )
    if calcsum != checksum:
        return reject_msg(
            msg,
            "Checksum error. Expected 0x%04x, got 0x%04x",
            calcsum,
            checksum,
        )
    return (msg_seq, from_addr, to_addr, function, data)


def format_msg(
    msg_seq: int, from_addr: int, to_addr: int, function: int, data: bytes = b""
) -> bytearray:
    """
    Build a complete message, with its length fields and checksum.

    Returns:
        The message as a bytearray, without the magic number.
    """
    checksum = calc_crc(
        bytearray(struct.pack(">HLLH", msg_seq, from_addr, to_addr, function))
        + data
    )
    msg = bytearray(
        struct.pack(
            "<HHHLLH",
            len(data),
            ~len(data) & 0xFFFF,
            msg_seq,
            from_addr,
            to_addr,
            function,
        )
        + data
        + struct.pack("<H", checksum)
    )
    log_msg_hdr(
        MsgHdr(
            len(data),
            ~len(data) & 0xFFFF,
            msg_seq,
            from_addr,
            to_addr,
            function,
        )
    )
    return msg


def send_msg(
    data_file: DataFile, msg: bytes | bytearray, rec_file: BinaryIO | None
) -> None:
    """Write a message, prefixed with the magic number, to the data file."""
    MsgSeq.data_out += 1
    logger.message("<--", MsgSeq.data_out, magic + msg, data_file.name)
    data_file.write(magic + msg)
    data_file.flush()
    record_msg(magic + msg, rec_file)


def record_msg(msg: bytes | bytearray, rec_file: BinaryIO | None) -> None:
    """Write a message to the record file, if one is open."""
    if rec_file:
        rec_file.write(msg)
        rec_file.flush()


# CRC calculation
#
# CRC-16 with the following parameters:
#
# width=16 poly=0x8005 init=0x5a5a refin=true refout=true xorout=0x0000

# fmt: off
CRC_TABLE = [
    0x0000, 0xC0C1, 0xC181, 0x0140, 0xC301, 0x03C0, 0x0280, 0xC241,
    0xC601, 0x06C0, 0x0780, 0xC741, 0x0500, 0xC5C1, 0xC481, 0x0440,
    0xCC01, 0x0CC0, 0x0D80, 0xCD41, 0x0F00, 0xCFC1, 0xCE81, 0x0E40,
    0x0A00, 0xCAC1, 0xCB81, 0x0B40, 0xC901, 0x09C0, 0x0880, 0xC841,
    0xD801, 0x18C0, 0x1980, 0xD941, 0x1B00, 0xDBC1, 0xDA81, 0x1A40,
    0x1E00, 0xDEC1, 0xDF81, 0x1F40, 0xDD01, 0x1DC0, 0x1C80, 0xDC41,
    0x1400, 0xD4C1, 0xD581, 0x1540, 0xD701, 0x17C0, 0x1680, 0xD641,
    0xD201, 0x12C0, 0x1380, 0xD341, 0x1100, 0xD1C1, 0xD081, 0x1040,
    0xF001, 0x30C0, 0x3180, 0xF141, 0x3300, 0xF3C1, 0xF281, 0x3240,
    0x3600, 0xF6C1, 0xF781, 0x3740, 0xF501, 0x35C0, 0x3480, 0xF441,
    0x3C00, 0xFCC1, 0xFD81, 0x3D40, 0xFF01, 0x3FC0, 0x3E80, 0xFE41,
    0xFA01, 0x3AC0, 0x3B80, 0xFB41, 0x3900, 0xF9C1, 0xF881, 0x3840,
    0x2800, 0xE8C1, 0xE981, 0x2940, 0xEB01, 0x2BC0, 0x2A80, 0xEA41,
    0xEE01, 0x2EC0, 0x2F80, 0xEF41, 0x2D00, 0xEDC1, 0xEC81, 0x2C40,
    0xE401, 0x24C0, 0x2580, 0xE541, 0x2700, 0xE7C1, 0xE681, 0x2640,
    0x2200, 0xE2C1, 0xE381, 0x2340, 0xE101, 0x21C0, 0x2080, 0xE041,
    0xA001, 0x60C0, 0x6180, 0xA141, 0x6300, 0xA3C1, 0xA281, 0x6240,
    0x6600, 0xA6C1, 0xA781, 0x6740, 0xA501, 0x65C0, 0x6480, 0xA441,
    0x6C00, 0xACC1, 0xAD81, 0x6D40, 0xAF01, 0x6FC0, 0x6E80, 0xAE41,
    0xAA01, 0x6AC0, 0x6B80, 0xAB41, 0x6900, 0xA9C1, 0xA881, 0x6840,
    0x7800, 0xB8C1, 0xB981, 0x7940, 0xBB01, 0x7BC0, 0x7A80, 0xBA41,
    0xBE01, 0x7EC0, 0x7F80, 0xBF41, 0x7D00, 0xBDC1, 0xBC81, 0x7C40,
    0xB401, 0x74C0, 0x7580, 0xB541, 0x7700, 0xB7C1, 0xB681, 0x7640,
    0x7200, 0xB2C1, 0xB381, 0x7340, 0xB101, 0x71C0, 0x7080, 0xB041,
    0x5000, 0x90C1, 0x9181, 0x5140, 0x9301, 0x53C0, 0x5280, 0x9241,
    0x9601, 0x56C0, 0x5780, 0x9741, 0x5500, 0x95C1, 0x9481, 0x5440,
    0x9C01, 0x5CC0, 0x5D80, 0x9D41, 0x5F00, 0x9FC1, 0x9E81, 0x5E40,
    0x5A00, 0x9AC1, 0x9B81, 0x5B40, 0x9901, 0x59C0, 0x5880, 0x9841,
    0x8801, 0x48C0, 0x4980, 0x8941, 0x4B00, 0x8BC1, 0x8A81, 0x4A40,
    0x4E00, 0x8EC1, 0x8F81, 0x4F40, 0x8D01, 0x4DC0, 0x4C80, 0x8C41,
    0x4400, 0x84C1, 0x8581, 0x4540, 0x8701, 0x47C0, 0x4680, 0x8641,
    0x8201, 0x42C0, 0x4380, 0x8341, 0x4100, 0x81C1, 0x8081, 0x4040,
]
# fmt: on


def calc_crc(data: bytes | bytearray) -> int:
    """Return the CRC-16 checksum of data, using the table above."""
    crc = 0x5A5A  # initial value
    for d in data:
        crc = CRC_TABLE[(crc ^ d) & 0xFF] ^ (crc >> 8)
    return crc


def log_msg_hdr(hdr: MsgHdr) -> None:
    """Log each field of a message header at the data log level."""
    logger.data("dataLen:    %04x", hdr.data_len)
    logger.data("dataLenInv: %04x", hdr.data_len_inv)
    logger.data("sequence:   %04x", hdr.msg_seq)
    logger.data("source:     %08x", hdr.from_addr)
    logger.data("dest:       %08x", hdr.to_addr)
    logger.data("function:   %04x", hdr.function)
