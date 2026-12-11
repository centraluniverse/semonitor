"""
SolarEdge message protocol.

Reads, parses, formats, validates and sends the framed messages exchanged
with SolarEdge inverters, including their CRC-16 checksums.
"""

import enum
import functools
import logging
import struct
import threading
import time
from typing import TYPE_CHECKING, Any, BinaryIO, NamedTuple, cast

import se.commands
import se.data
import se.files
import se.logutils

if TYPE_CHECKING:
    from collections.abc import Collection

    from se.env import RunMode
    from se.files import DataFile


logger = se.logutils.get_logger(__name__)

SLEEP_INTERVAL = 0.1
READ_SIZE = 65536  # the most bytes to read from the input at once
# the character times a serial line is quiet before the optional bytes of a
# damaged length are given up, the usual gap between frames on RS485
QUIET_CHARS = 3.5
# junk without a magic number is discarded in blocks of this size, so it is not
# kept until a magic number comes
JUNK_BLOCK = 65536

# message constants
# The magic number starts each telegram. 12 34 56 78 was the original protocol
# version, it is no longer seen.
magic = b"\x12\x34\x56\x79"
MAGIC_LEN = len(magic)
MAGIC_MIN_CUT = 2  # bytes of a magic number at the end of a header, to count it
MSG_HDR_LEN = 16
CHECKSUM_LEN = 2
# repairs that can be enabled: "crc" repairs a bit of the checksum, "data" a bit
# of the header or data, and implies "crc", "length" a damaged length field
REPAIR_LEVELS = ("crc", "data", "length")
REPAIR_MAX_BITS = 32767  # CRC-16 0x8005 has distance 4 only up to this length
REPAIR_MAX_LEN = REPAIR_MAX_BITS // 8  # the longest frame that is repaired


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

    The input is read in chunks, whatever has arrived, and cut into frames by
    a Framer. What kind of input it is does not matter to the framing, only
    how a chunk is read, see se.files.read_available.
    """

    def __init__(
        self,
        in_file: DataFile,
        rec_file: BinaryIO | None,
        mode: RunMode,
        state: dict[str, Any],
        repair: Collection[str] = (),
    ) -> None:
        """
        Start reading the input, from its current position.

        Args:
            in_file: The input, a serial port or a file.
            rec_file: The file to record the input to, or None.
            mode: The run mode, see se.env.RunMode.
            state: The state for the log, see se.logutils.set_state.
            repair: The repair levels that are enabled, see validate_msg.
        """
        self._in_file = in_file
        self._rec_file = rec_file
        self._mode = mode
        self._log_state = state
        self._framer = Framer(repair)

    def read_msg(self) -> tuple[bytes, bool]:
        """
        Read the next message from the input.

        Returns:
            A tuple (msg, eof), where msg is the message without its magic
            number, which is not checked yet, see parse_msg. At the end of the
            input msg is empty and eof is True.
        """
        MsgSeq.data_in += 1
        (msg, eof) = self._read_frame()
        if len(msg) > 0:  # don't log zero length messages
            logger.message(
                "-->", MsgSeq.data_in, magic + msg, self._in_file.name
            )
        return (msg, eof)

    def _read_frame(self) -> tuple[bytes, bool]:
        """
        Read until the framer has a frame, or the input has ended.

        The framer waits for the bytes it needs. Bytes it can do without, see
        Framer.optional, are waited for only while they arrive: on a serial
        port until the line is quiet for QUIET_CHARS character times, see
        se.files.is_ready.

        Returns:
            A tuple (frame, eof), as for read_msg.
        """
        eof = False
        starved = False
        while True:
            frame = self._framer.next_frame(eof=eof, starved=starved)
            if frame is not None:
                return (frame, False)
            if eof:
                return (b"", True)
            if self._framer.optional and not se.files.is_ready(
                self._in_file, QUIET_CHARS
            ):
                starved = True
                continue
            chunk = self._read_chunk()
            if chunk:
                self._framer.feed(chunk)
                starved = False
            else:
                eof = True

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


class Stage(enum.Enum):
    """Where the Framer is in the input."""

    SYNC = enum.auto()  # looking for the magic number
    # at the header of the first frame of a telegram
    FIRST = enum.auto()
    # after a frame, where the next one may follow at once
    CHAINED = enum.auto()


# what a step of the framer gives besides a frame: the state changed, go on
class _Again(enum.Enum):
    """The type of _AGAIN, an enum so that a type checker knows the value."""

    AGAIN = enum.auto()


_AGAIN = _Again.AGAIN


class Framer:
    """
    Cut the bytes of an input into frames.

    The framer reads nothing and writes nothing: the bytes read are given to
    feed, and next_frame returns the frames in the bytes it has got. What is
    not a frame yet stays in the buffer, so a frame that needs more bytes is
    cut the same way, however the bytes arrive. Anything the framer is not
    sure of stays in the buffer too, and is looked at again for the next magic
    number, so no bytes are lost with a frame that is damaged.

    A telegram is the magic number and one or more frames. A frame is
    delimited by its length: the header gives the length of the data, and the
    checksum follows the data. The bytes before the magic number are discarded,
    in blocks while no magic number comes, so that junk does not fill memory.
    The frame after a frame that is framed (its checksum is correct, or
    explained by a bit) follows it at once, the magic number comes again with
    the next telegram. A frame that is not framed is returned to be rejected or
    repaired, see validate_msg, and its bytes are looked at again.

    A length that disagrees with its inverse is repaired, see check_frame. For
    that the framer looks at the bytes of the longest length that the header
    can give. These it can do without: see optional.

    Attributes:
        optional: True if next_frame returned None for bytes that it could do
            without, as it only repairs a frame with them. When called with
            starved=True it decides with the bytes there are.
    """

    def __init__(self, repair: Collection[str] = ()) -> None:
        """
        Start with an empty buffer, looking for the magic number.

        Args:
            repair: The repair levels that are enabled, see validate_msg.
        """
        self.optional = False
        self._repair = repair
        self._buf = bytearray()
        self._stage = Stage.SYNC
        # True if the first frame of the telegram was valid or repaired, which
        # the frames after it need to be repaired too
        self._usable = False
        # the bytes at the start of the buffer that are counted as rejected
        # already, as they were part of a message that was rejected
        self._counted = 0
        # the bytes at the start of the buffer without a magic number in them
        self._scanned = 0
        # True if a block of the junk before the magic number was counted as
        # rejected already, so the rest of it is not counted again
        self._junk_counted = False

    def feed(self, data: bytes) -> None:
        """Add the bytes read to the buffer."""
        self._buf += data

    def next_frame(
        self, *, eof: bool = False, starved: bool = False
    ) -> bytes | None:
        """
        Return the next frame in the bytes that were fed.

        Args:
            eof: True if no more bytes will be fed. What is left is a frame
                that was cut short, or it is discarded.
            starved: True to decide without the bytes that are optional.

        Returns:
            The frame without its magic number, or None if there is no frame
            in the bytes fed yet, or none is left at the end of the input.
        """
        self.optional = False
        while True:
            if self._stage is Stage.SYNC:
                step = self._sync(eof=eof)
            elif self._stage is Stage.FIRST:
                step = self._first_frame(eof=eof, starved=starved)
            else:
                step = self._chained_frame(eof=eof, starved=starved)
            if step is not _AGAIN:
                return step

    def _sync(self, *, eof: bool) -> bytes | _Again | None:
        """
        Look for the magic number, and discard the bytes before it.

        Returns:
            _AGAIN once the magic number is found, or None if it is not yet.
        """
        index = self._buf.find(magic, self._scanned)
        if index < 0:
            if eof:  # no magic number before the end of the input
                self._discard_junk(len(self._buf), ended=True)
                self._scanned = 0
            else:  # a cut off magic number may end the buffer
                self._scanned = max(0, len(self._buf) - MAGIC_LEN + 1)
                self._scanned -= self._discard_junk(self._scanned, ended=False)
            return None
        self._scanned = 0
        if index == 0:  # nothing is discarded, the bytes counted are behind us
            self._counted = 0
        self._discard_junk(index, ended=True)
        del self._buf[:MAGIC_LEN]
        self._stage = Stage.FIRST
        return _AGAIN

    def _first_frame(
        self, *, eof: bool, starved: bool
    ) -> bytes | _Again | None:
        """
        Return the frame that follows a magic number.

        A frame is returned whatever its checksum, so that it is rejected or
        repaired. If the length is confirmed by its inverse but the checksum is
        wrong, a lost or added byte may have shifted the frame, so the frame
        that follows may be in its bytes. They are kept, for the magic number
        search, and not counted again when they are discarded.

        Returns:
            The frame, _AGAIN or None, see next_frame.
        """
        buf = self._buf
        if len(buf) < MSG_HDR_LEN and not eof:
            return None
        header = bytes(buf[:MSG_HDR_LEN])
        if self._skip_junk_header(header):
            return _AGAIN
        length = header_length(header)
        if length is None:
            return self._repaired_frame(eof=eof, starved=starved, quiet=False)
        if len(buf) < length and not eof:
            return None
        msg = bytes(buf[:length])
        framed = framed_length(msg) is not None
        if framed:
            self._usable = usable_frame(msg, self._repair)
        if len(msg) == length and not framed:
            self._counted = len(msg)
        else:
            del buf[: len(msg)]
        self._stage = Stage.CHAINED if framed else Stage.SYNC
        return msg

    def _skip_junk_header(self, header: bytes) -> bool:
        """
        Skip the bytes of a header that are no header of a frame.

        That is a header cut short by the end of the input, a repeated magic
        number, and a fragment before a magic number. They are skipped so that
        the frame that follows is not lost.

        Returns:
            True if bytes were skipped, False if header may be a header.
        """
        if len(header) < MSG_HDR_LEN:  # end of the input in the header
            self._discard(len(header))
            self._stage = Stage.SYNC
            return True
        # a repeated magic number (M M X) is skipped, a header can't start with
        # it. Not logged: it is no data, and on real data it occurs about 73
        # thousand times a day, which the scan of the magic numbers ignored too.
        if header[:MAGIC_LEN] == magic:
            del self._buf[:MAGIC_LEN]
            return True
        offset = magic_offset(header)
        if offset is not None:
            # a fragment before a magic number: resync at once, and keep the
            # magic number and what follows it
            self._discard(offset)
            self._stage = Stage.SYNC
            return True
        return False

    def _chained_frame(
        self, *, eof: bool, starved: bool
    ) -> bytes | _Again | None:
        """
        Return the frame that follows a framed frame, without a magic number.

        The frame is taken when its header agrees with its inverse length, and
        its checksum is correct or explained by one bit, see framed_length. A
        damaged length is repaired, but only when the first frame of the
        telegram was usable. Anything else is left in the buffer, for the
        magic number search, and so is the magic number of the next telegram.

        Returns:
            The frame, _AGAIN or None, see next_frame.
        """
        buf = self._buf
        # the magic number of the next telegram
        ended = buf[:MAGIC_LEN] == magic
        if len(buf) < MSG_HDR_LEN and not (eof or ended):
            return None
        header = bytes(buf[:MSG_HDR_LEN])
        is_header = (
            not ended
            and len(header) == MSG_HDR_LEN
            and magic_offset(header) is None
        )
        length = header_length(header) if is_header else None
        if is_header and length is None and self._usable:
            # the bytes are kept if they are not a frame, and only the frame is
            # counted and logged
            return self._repaired_frame(eof=eof, starved=starved, quiet=True)
        if length is not None:
            if len(buf) < length and not eof:
                return None
            msg = bytes(buf[:length])
            if len(msg) == length and framed_length(msg) is not None:
                del buf[:length]
                return msg
        self._stage = Stage.SYNC  # the telegram ended, or not a frame
        return _AGAIN

    def _repaired_frame(
        self, *, eof: bool, starved: bool, quiet: bool
    ) -> bytes | _Again | None:
        """
        Repair the frame of a header whose length and inverse length disagree.

        The bytes of the longest length that the header gives are looked at,
        and checked by check_frame. They are optional: when starved, the frame
        is checked with the bytes there are. What is not used is left in the
        buffer, to be read as the next frame. A repaired frame needs no magic
        number after it, as the next frame of its telegram may follow at once.

        Args:
            eof: As for next_frame.
            starved: As for next_frame.
            quiet: As for check_frame.

        Returns:
            The repaired frame, or None if the bytes are to be waited for. If
            it was rejected, an empty frame for the first frame of a telegram
            and _AGAIN for a later one. The rejected bytes are left in the
            buffer and counted, see _discard.
        """
        sizes = length_candidates(bytes(self._buf[:MSG_HDR_LEN]))
        wanted = sizes[-1] if sizes else MSG_HDR_LEN
        if len(self._buf) < wanted and not eof:
            if not starved:
                self.optional = True
                return None
            wanted = len(self._buf)  # decide with the bytes there are
        window = bytes(self._buf[:wanted])
        (frame, rest) = check_frame(
            window, self._repair, open_ended=True, quiet=quiet
        )
        del self._buf[: len(window) - len(rest)]
        if frame is None:  # the rejected bytes are counted, see _discard
            self._counted = len(rest)
            self._stage = Stage.SYNC
            # A rejected first frame is an empty message, so that a caller that
            # waits for a response goes on. A later frame is not a message of
            # its own, only the bytes after a frame.
            return _AGAIN if quiet else b""
        self._usable = True
        self._stage = Stage.CHAINED
        return frame

    def _discard_junk(self, length: int, *, ended: bool) -> int:
        """
        Discard the bytes before a magic number, in blocks of JUNK_BLOCK.

        Junk without a magic number is not kept until one comes: each block
        of it is discarded as soon as it is scanned, so the buffer does not
        grow without limit. The blocks are the same however the bytes arrive,
        and the junk is counted once, however many blocks it takes.

        Args:
            length: The number of bytes at the start without a magic number.
            ended: True if the junk ends at length, and the rest of it is
                discarded too.

        Returns:
            The number of bytes discarded.
        """
        discarded = 0
        while length - discarded >= JUNK_BLOCK:
            # the counted bytes of a rejected message may go past the block
            counted = max(0, self._counted - JUNK_BLOCK)
            self._junk_counted |= self._discard(JUNK_BLOCK)
            self._counted = counted
            discarded += JUNK_BLOCK
        if ended:
            self._discard(length - discarded)
            discarded = length
            self._junk_counted = False
        return discarded

    def _discard(self, length: int) -> bool:
        """
        Log the bytes that are discarded before a magic number, and count them.

        A rejected message that was kept to be read again is already counted,
        so the discard of its bytes is not counted again, nor is the rest of
        junk of which a block was counted. Each discard is logged at DATA, as
        the stream is damaged, not the program.

        Args:
            length: The number of bytes to discard from the start.

        Returns:
            True if the discard was counted as a rejected message.
        """
        if not length:
            return False
        data = bytes(self._buf[:length])
        del self._buf[:length]
        counted = self._counted
        self._counted = 0
        logger.data("Discarding %s bytes before the magic number", len(data))
        for line in se.logutils.format_data(data):
            logger.data(line)
        if len(data) > counted and not self._junk_counted:
            TALLY.add_rejected()
            return True
        return False


def magic_offset(msg: bytes) -> int | None:
    """
    Return the offset of a magic number in msg, after its first byte.

    A magic number cut off at the end of msg counts too, if at least
    MAGIC_MIN_CUT of its bytes are there, as the rest of it may follow the msg.

    Returns:
        The offset, or None if msg holds no magic number after its first byte.
    """
    for offset in range(1, len(msg)):
        tail = msg[offset : offset + MAGIC_LEN]
        if len(tail) >= MAGIC_MIN_CUT and magic.startswith(tail):
            return offset
    return None


def header_length(msg: bytes) -> int | None:
    """
    Return the length of the frame that the header of msg gives.

    Returns:
        The length including the checksum, or None if the header is too short
        or its inverse length does not agree with its length.
    """
    if len(msg) < MSG_HDR_LEN:
        return None
    (data_len, data_len_inv) = struct.unpack("<HH", msg[:4])
    if data_len != ~data_len_inv & 0xFFFF:
        return None
    return int(MSG_HDR_LEN + data_len + CHECKSUM_LEN)


def frame_length(msg: bytes) -> int | None:
    """
    Return the length of the frame at the start of msg, if it is valid.

    The frame is valid when its inverse length agrees, the data fits in msg,
    and the checksum is correct.

    Returns:
        The length of the frame including its checksum, or None if the frame
        is not valid.
    """
    if len(msg) < MSG_HDR_LEN + CHECKSUM_LEN:
        return None
    (data_len, data_len_inv, msg_seq, from_addr, to_addr, function) = (
        struct.unpack("<HHHLLH", msg[0:MSG_HDR_LEN])
    )
    length: int = MSG_HDR_LEN + data_len + CHECKSUM_LEN
    if data_len != ~data_len_inv & 0xFFFF or length > len(msg):
        return None
    data = msg[MSG_HDR_LEN : MSG_HDR_LEN + data_len]
    checksum = struct.unpack("<H", msg[length - CHECKSUM_LEN : length])[0]
    calcsum = calc_crc(
        struct.pack(">HLLH", msg_seq, from_addr, to_addr, function) + data
    )
    if calcsum != checksum:
        return None
    return length


def framed_length(msg: bytes) -> int | None:
    """
    Return the length of the frame at the start of msg, if it is explained.

    A frame is explained when its checksum is correct, or when exactly one bit
    of it is wrong, see find_fault, and it does not end in the start of a magic
    number. Such a frame is not kept to be searched for the magic number
    again, and the frame after it may follow without a magic number.

    Returns:
        The length of the frame including its checksum, or None if the frame
        is not explained.
    """
    length = frame_length(msg)
    if length is not None or len(msg) < MSG_HDR_LEN + CHECKSUM_LEN:
        return length
    (data_len, data_len_inv, msg_seq, from_addr, to_addr, function) = (
        struct.unpack("<HHHLLH", msg[0:MSG_HDR_LEN])
    )
    size: int = MSG_HDR_LEN + data_len + CHECKSUM_LEN
    if data_len != ~data_len_inv & 0xFFFF or size > len(msg):
        return None
    data = msg[MSG_HDR_LEN : size - CHECKSUM_LEN]
    checksum = struct.unpack("<H", msg[size - CHECKSUM_LEN : size])[0]
    calcsum = calc_crc(
        struct.pack(">HLLH", msg_seq, from_addr, to_addr, function) + data
    )
    if find_fault(checksum, calcsum, data_len, size) is None:
        return None
    # A frame that ends in the start of a magic number may be a frame that is
    # cut short by the next telegram, and explained by a bit only by chance.
    if any(msg[size - n : size] == magic[:n] for n in range(1, MAGIC_LEN)):
        return None
    return size


class Tally:
    """
    Count the messages rejected and repaired, for the summary of a run.

    The reader can run in a thread, so the counts are kept under a lock.
    """

    def __init__(self) -> None:
        """Start the counts at zero."""
        self._lock = threading.Lock()
        self._clear()

    def _clear(self) -> None:
        self.rejected = 0
        self.looks = dict.fromkeys(REPAIR_LEVELS, 0)
        self.repaired = dict.fromkeys(REPAIR_LEVELS, 0)
        self.out_of_range = 0

    def add_rejected(self) -> None:
        """Count a rejected message."""
        with self._lock:
            self.rejected += 1

    def add_looks(self, level: str) -> None:
        """Count a rejected message that looks repairable at the level."""
        with self._lock:
            self.looks[level] += 1

    def add_repaired(self, level: str) -> None:
        """Count a message that is repaired at the level."""
        with self._lock:
            self.repaired[level] += 1

    def add_out_of_range(self) -> None:
        """Count a frame with values out of range, or a repair of one."""
        with self._lock:
            self.out_of_range += 1

    def take_summary(self) -> tuple[int, str] | None:
        """
        Return the summary of the counts, and clear them.

        Returns:
            A tuple (level, text) for the log, or None if nothing was counted.
        """
        with self._lock:
            rejected, looks, repaired, out_of_range = (
                self.rejected,
                dict(self.looks),
                dict(self.repaired),
                self.out_of_range,
            )
            self._clear()
        if not rejected and not any(repaired.values()) and not out_of_range:
            return None
        text = (
            f"{rejected} messages rejected ({looks['crc']} look repairable "
            f"with -R crc, {looks['data']} with -R data, {looks['length']} "
            f"with -R length), {repaired['crc']} repaired at level crc, "
            f"{repaired['data']} at level data, {repaired['length']} at level "
            f"length, {out_of_range} with values out of range"
        )
        return (
            logging.ERROR if rejected or out_of_range else logging.WARNING,
            text,
        )


TALLY = Tally()


def parse_msg(
    msg: bytes, repair: Collection[str] = ()
) -> tuple[int, int, int, int, bytes]:
    """
    Parse a message into its sequence, addresses, function and data.

    Messages shorter than a header plus checksum are thrown out.

    Args:
        msg: The message, without its magic number.
        repair: The repair levels that are enabled, see validate_msg.

    Returns:
        A tuple (msgSeq, fromAddr, toAddr, function, data). All fields are
        zero and data is empty if the message is rejected.
    """
    if (
        len(msg) < MSG_HDR_LEN + CHECKSUM_LEN
    ):  # throw out messages that are too short
        logger.data("Threw out a message that was too short")
        TALLY.add_rejected()
        return (0, 0, 0, 0, b"")
    (msg_seq, from_addr, to_addr, function, data) = validate_msg(msg, repair)
    return (msg_seq, from_addr, to_addr, function, data)


def reject_msg(
    msg: bytes, reason: str, *args: object
) -> tuple[int, int, int, int, bytes]:
    """
    Log why a message is rejected and dump the message data.

    Returns:
        The empty message tuple (0, 0, 0, 0, b"").
    """
    TALLY.add_rejected()
    logger.error(reason, *args)
    for line in se.logutils.format_data(msg):
        logger.data(line)
    return (0, 0, 0, 0, b"")


def reject_inverse(
    msg: bytes, data_len: int, data_len_inv: int, hint_text: str = ""
) -> tuple[int, int, int, int, bytes]:
    """
    Reject a message whose data length does not match its inverse length.

    Returns:
        The empty message tuple (0, 0, 0, 0, b"").
    """
    return reject_msg(
        msg,
        "Data length 0x%04x doesn't match inverse length 0x%04x, "
        "expected 0x%04x%s",
        data_len,
        data_len_inv,
        ~data_len & 0xFFFF,
        hint_text,
    )


class Fault(NamedTuple):
    """A bit that is wrong in a frame, and the level that repairs it."""

    level: str  # "crc" for a bit of the checksum, "data" for a covered bit
    # the byte of the frame, None for a bit of the checksum
    frame_byte: int | None
    mask: int  # the bit of the checksum, or of the frame byte
    direction: str  # "1->0" or "0->1" for a bit of the checksum, else ""


def find_fault(
    checksum: int, calcsum: int, data_len: int, frame_len: int
) -> Fault | None:
    """
    Find the one bit that is wrong in a frame of exactly its declared length.

    The syndrome, the XOR of the received and the calculated checksum, is one
    bit for a bit of the checksum that is wrong. A bit of the sequence,
    addresses, function or data has a syndrome of its own, see data_syndromes.
    A frame longer than REPAIR_MAX_BITS is not looked at.

    Returns:
        A Fault, or None if no single bit explains the checksum.
    """
    if 8 * frame_len > REPAIR_MAX_BITS:
        return None
    diff = checksum ^ calcsum
    if diff == 0:
        return None
    if (diff & (diff - 1)) == 0:  # one bit: the checksum
        direction = "1->0" if checksum & diff else "0->1"
        return Fault("crc", None, diff, direction)
    found = data_syndromes(data_len).get(diff)
    if found is None:
        return None
    return Fault("data", found[0], found[1], "")


def describe(fault: Fault) -> str:
    """
    Return where the wrong bit is, in the words of the log.

    Returns:
        The bit of the checksum or of the frame byte, with its bit number.
    """
    bit = fault.mask.bit_length() - 1
    if fault.frame_byte is None:
        return f"checksum bit {bit} {fault.direction}"
    return f"frame byte {fault.frame_byte} bit {bit}"


def hint(fault: Fault) -> str:
    """
    Return what the reject reason says when a frame is repairable, but off.

    Returns:
        The hint to add to the checksum error, naming the level to repair it.
    """
    return f", looks repairable with -R {fault.level}: {describe(fault)}"


def _enabled(levels: Collection[str], level: str) -> bool:
    """
    Return whether a repair level is enabled, data implies the crc level.

    Returns:
        True if the level is enabled.
    """
    return level in levels or (level == "crc" and "data" in levels)


# the covered header fields as (frame offset, size), in the order of the CRC
CRC_FIELDS = ((4, 2), (6, 4), (10, 4), (14, 2))  # sequence, from, to, function
CRC_HDR_LEN = 12  # the covered header fields, before the data


def crc_frame_byte(index: int) -> int:
    """
    Return the frame byte of a byte of the CRC input.

    The header fields are big endian in the CRC input, and little endian in
    the frame, so their bytes are in reverse order.

    Returns:
        The index of the byte in the frame.

    Raises:
        ValueError: If the index is not a covered byte of the header.
    """
    if index >= CRC_HDR_LEN:  # data
        return index + MSG_HDR_LEN - CRC_HDR_LEN
    start = 0
    for offset, size in CRC_FIELDS:
        if index < start + size:
            return offset + size - 1 - (index - start)
        start += size
    msg = f"no CRC field at {index}"
    raise ValueError(msg)


@functools.cache
def data_syndromes(data_len: int) -> dict[int, tuple[int, int]]:
    """
    Map the syndrome of each covered bit to its frame byte and mask.

    The covered bytes are the sequence, addresses, function and data, as the
    CRC takes them. The syndrome of a bit only depends on its position, so the
    table is made once per data length. A table with a repeated syndrome, or
    with a syndrome of an even number of bits or of one bit, is empty.

    Returns:
        A dict {syndrome: (frame_byte, mask)}.
    """
    entries = []
    column = [CRC_TABLE[1 << bit] for bit in range(8)]
    for index in range(CRC_HDR_LEN + data_len - 1, -1, -1):
        for bit, syndrome in enumerate(column):
            entries.append((syndrome, crc_frame_byte(index), 1 << bit))
        column = [CRC_TABLE[s & 0xFF] ^ (s >> 8) for s in column]
    syndromes = [entry[0] for entry in entries]
    if len(set(syndromes)) != len(syndromes) or any(
        s.bit_count() % 2 == 0 or s & (s - 1) == 0 for s in syndromes
    ):
        return {}
    return {syndrome: (byte, mask) for syndrome, byte, mask in entries}


def flipped_frame(msg: bytes, fault: Fault, checksum: int) -> bytes | None:
    """
    Return the frame with the bit of a fault flipped back, see repair_frame.

    A bit of the checksum is repaired by the checksum alone, the data is not
    changed. A covered bit is flipped back, and then the checksum must match.
    Nothing is logged.

    Returns:
        The repaired frame, or None if the flip does not give the checksum.
    """
    fixed = bytearray(msg)
    if fault.frame_byte is not None:
        fixed[fault.frame_byte] ^= fault.mask
    (data_len,) = struct.unpack_from("<H", msg, 0)
    (msg_seq, from_addr, to_addr, function) = struct.unpack(
        "<HLLH", fixed[4:MSG_HDR_LEN]
    )
    data = bytes(fixed[MSG_HDR_LEN : MSG_HDR_LEN + data_len])
    if (
        fault.frame_byte is not None
        and calc_crc(
            struct.pack(">HLLH", msg_seq, from_addr, to_addr, function) + data
        )
        != checksum
    ):
        return None
    return bytes(fixed)


def repair_frame(
    msg: bytes, fault: Fault, checksum: int, calcsum: int
) -> bytes | None:
    """
    Repair the bit of a fault, and log the repair at WARNING.

    Returns:
        The repaired message, or None if the flip does not give the checksum.
    """
    fixed = flipped_frame(msg, fault, checksum)
    if fixed is None:
        return None
    (msg_seq, from_addr, to_addr, function) = struct.unpack(
        "<HLLH", fixed[4:MSG_HDR_LEN]
    )
    logger.warning(
        "Repaired frame seq %d from 0x%08x to 0x%08x function 0x%04x: %s, "
        "checksum 0x%04x -> 0x%04x",
        msg_seq,
        from_addr,
        to_addr,
        function,
        describe(fault),
        checksum,
        calcsum,
    )
    return fixed


def usable_frame(msg: bytes, repair: Collection[str]) -> bool:
    """
    Return True if msg is a frame that validate_msg accepts, valid or repaired.

    The length must be the one the header gives, and the checksum correct, or
    one bit wrong at an enabled level that repairs it, with values in range.
    Nothing is logged or counted, see validate_msg.

    Returns:
        True if the frame is usable.
    """
    length = header_length(msg)
    if length is None or len(msg) != length:
        return False
    (checksum, calcsum, fault) = length_fault(
        msg, length - MSG_HDR_LEN - CHECKSUM_LEN
    )
    if checksum == calcsum:
        return True
    if fault is None or not _enabled(repair, fault.level):
        return False
    fixed = flipped_frame(msg, fault, checksum)
    if fixed is None:
        return False
    (function,) = struct.unpack_from("<H", fixed, MSG_HDR_LEN - 2)
    data = fixed[MSG_HDR_LEN : length - CHECKSUM_LEN]
    return not repaired_violations(function, data)


def length_fault(frame: bytes, length: int) -> tuple[int, int, Fault | None]:
    """
    Check the checksum of the frame at the start of frame, read with length.

    Returns:
        A tuple (checksum, calcsum, fault), where fault is as for find_fault.
    """
    size = MSG_HDR_LEN + length + CHECKSUM_LEN
    (checksum,) = struct.unpack_from("<H", frame, size - CHECKSUM_LEN)
    (msg_seq, from_addr, to_addr, function) = struct.unpack_from(
        "<HLLH", frame, 4
    )
    data = bytes(frame[MSG_HDR_LEN : size - CHECKSUM_LEN])
    calcsum = calc_crc(
        struct.pack(">HLLH", msg_seq, from_addr, to_addr, function) + data
    )
    return (checksum, calcsum, find_fault(checksum, calcsum, length, size))


def length_candidates(msg: bytes) -> list[int]:
    """
    Return the frame sizes that the header of msg gives, both ways.

    The data length and its inverse each give a frame size, including the
    header and checksum. Sizes longer than REPAIR_MAX_LEN are left out.

    Returns:
        The sorted list of the frame sizes, empty if none is repairable.
    """
    (data_len, data_len_inv) = struct.unpack_from("<HH", msg)
    sizes = sorted(
        {
            MSG_HDR_LEN + n + CHECKSUM_LEN
            for n in (data_len, ~data_len_inv & 0xFFFF)
        }
    )
    return [size for size in sizes if size <= REPAIR_MAX_LEN]


def explain(
    buf: bytes, *, open_ended: bool
) -> list[tuple[int, int, int, Fault | None]]:
    """
    Explain each length of the header of buf as the true length of the frame.

    A length is explained when the frame it gives has a correct checksum, or
    one bit wrong (see find_fault). The frame must fit in buf. When open_ended
    is False, the frame must also end at the end of buf, as a message does.
    This function reads nothing, and changes nothing.

    Returns:
        A list of (size, checksum, calcsum, fault), one for each explained
        length, see length_fault.
    """
    found = []
    for size in length_candidates(buf):
        if size > len(buf) or (not open_ended and size != len(buf)):
            continue
        (checksum, calcsum, fault) = length_fault(
            buf, size - MSG_HDR_LEN - CHECKSUM_LEN
        )
        if checksum == calcsum or fault is not None:
            found.append((size, checksum, calcsum, fault))
    return found


def check_frame(
    buf: bytes,
    repair: Collection[str],
    *,
    open_ended: bool,
    quiet: bool = False,
) -> tuple[bytes | None, bytes]:
    """
    Repair a frame whose length and inverse length disagree, or reject it.

    Exactly one explained length must give the frame (see explain), else the
    frame is ambiguous or unexplained and is rejected. A frame that is
    explained only with a repair level that is not enabled in repair is
    rejected with a hint, and counted as looking repairable. A repaired frame
    must pass the value limits, see repaired_violations. A repaired frame is
    logged at WARNING and counted.

    Args:
        buf: The header of the frame, followed by the bytes read after it.
        repair: The repair levels that are enabled, see validate_msg.
        open_ended: True if buf may hold bytes after the frame, False if the
            frame must end at the end of buf.
        quiet: True if a frame that is not explained is only counted as
            rejected, not logged, as it is junk after a valid frame, see
            Framer._chained_frame. Its bytes are logged when discarded.

    Returns:
        A tuple (frame, rest), where frame is the repaired frame, or None if
        it was rejected, and rest is the bytes of buf after the frame that are
        to be read again, or all of buf if it was rejected.
    """
    (data_len, data_len_inv) = struct.unpack_from("<HH", buf)
    found = explain(buf, open_ended=open_ended)
    if len(found) != 1:
        if quiet:
            TALLY.add_rejected()
            return (None, buf)
        hint_text = ", ambiguous length, not repaired" if found else ""
        reject_inverse(buf, data_len, data_len_inv, hint_text)
        return (None, buf)
    (size, checksum, calcsum, fault) = found[0]
    length = size - MSG_HDR_LEN - CHECKSUM_LEN
    levels = ("length",) if fault is None else ("length", fault.level)
    if not all(_enabled(repair, level) for level in levels):
        TALLY.add_looks("length")
        names = " and ".join(f"-R {level}" for level in levels)
        extra = "" if fault is None else f", {describe(fault)}"
        reject_inverse(
            buf,
            data_len,
            data_len_inv,
            f", looks repairable with {names}: length {length}{extra}",
        )
        return (None, buf)
    fixed = bytearray(buf[:size])
    struct.pack_into("<HH", fixed, 0, length, ~length & 0xFFFF)
    if fault is not None:  # the flip of the syndrome gives the checksum
        # explain found the fault, so the frame can be repaired
        fixed = bytearray(
            cast("bytes", repair_frame(bytes(fixed), fault, checksum, calcsum))
        )
        if fault.frame_byte is None:  # the data is right, the checksum is not
            struct.pack_into("<H", fixed, size - CHECKSUM_LEN, calcsum)
    (function,) = struct.unpack_from("<H", fixed, MSG_HDR_LEN - 2)
    violations = repaired_violations(
        function, bytes(fixed[MSG_HDR_LEN : MSG_HDR_LEN + length])
    )
    if violations:
        TALLY.add_out_of_range()
        reject_msg(
            bytes(fixed),
            "Repaired frame has values out of range: %s",
            ", ".join(violations),
        )
        return (None, buf[size:])
    (msg_seq,) = struct.unpack_from("<H", buf, 4)
    logger.warning(
        "Repaired frame seq %d length to 0x%04x, received as 0x%04x and "
        "inverse 0x%04x",
        msg_seq,
        length,
        data_len,
        data_len_inv,
    )
    TALLY.add_repaired("length")
    return (bytes(fixed), buf[size:])


def validate_msg(
    msg: bytes, repair: Collection[str] = ()
) -> tuple[int, int, int, int, bytes]:
    """
    Parse the header of a message and check its lengths and checksum.

    Extra bytes after the message are logged and discarded. A checksum that
    does not match is looked at for one bit that is wrong, see find_fault. The
    frame is repaired when that bit's level is in repair, and is rejected
    otherwise. A frame that looks repairable is logged as such, either way.

    Args:
        msg: The message, without its magic number.
        repair: The repair levels that are enabled, see REPAIR_LEVELS.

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
        (frame, _rest) = check_frame(msg, repair, open_ended=False)
        if frame is None:
            return (0, 0, 0, 0, b"")
        return validate_msg(frame, repair)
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
        return repair_checksum(msg, extra_len, checksum, calcsum, repair)
    return (msg_seq, from_addr, to_addr, function, data)


def repair_checksum(
    msg: bytes,
    extra_len: int,
    checksum: int,
    calcsum: int,
    repair: Collection[str],
) -> tuple[int, int, int, int, bytes]:
    """
    Repair a message whose checksum does not match, see validate_msg.

    The repaired frame must also pass the value limits, see
    repaired_violations, or it is rejected.

    Returns:
        A tuple (msgSeq, fromAddr, toAddr, function, data), or the rejected
        message tuple from reject_msg.
    """
    (data_len,) = struct.unpack_from("<H", msg, 0)
    fault = None
    if extra_len == 0:  # the length of the message is confirmed
        fault = find_fault(checksum, calcsum, data_len, len(msg))
    enabled = fault is not None and _enabled(repair, fault.level)
    repaired = (
        repair_frame(msg, fault, checksum, calcsum)
        if fault is not None and enabled
        else None
    )
    if repaired is None or fault is None:
        reason = "Checksum error. Expected 0x%04x, got 0x%04x"
        if fault is not None and not enabled:
            TALLY.add_looks(fault.level)
            reason += hint(fault)
        return reject_msg(msg, reason, calcsum, checksum)
    (msg_seq, from_addr, to_addr, function) = struct.unpack(
        "<HLLH", repaired[4:MSG_HDR_LEN]
    )
    data = repaired[MSG_HDR_LEN : MSG_HDR_LEN + data_len]
    violations = repaired_violations(function, data)
    if violations:
        TALLY.add_out_of_range()
        return reject_msg(
            repaired,
            "Repaired frame has values out of range: %s",
            ", ".join(violations),
        )
    TALLY.add_repaired(fault.level)
    return (msg_seq, from_addr, to_addr, function, data)


def repaired_violations(function: int, data: bytes) -> list[str]:
    """
    Return the values out of range of a repaired performance data frame.

    A repaired frame must pass the limits of se.data.check_values, as
    a repair that is not the right bit can still give a valid checksum.

    Returns:
        The list of violations, as check_values describes them, empty if the
        frame is not performance data.
    """
    if function != se.commands.PROT_CMD_SERVER_POST_DATA or not data:
        return []
    try:
        devs = se.data.parse_data(function, data)
    except struct.error:
        return ["frame - data=undecodable"]
    errors, _warnings = se.data.check_values(devs)
    return errors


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
