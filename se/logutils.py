"""
SolarEdge logging and debugging.

Adds the custom DATA and RAW log levels, a filter that collapses repeated
records, and helpers to dump messages and state variables to the log.
"""

import logging
import sys
import time
import traceback
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Iterator


LOG_LEVEL_DATA = 9
LOG_LEVEL_RAW = 8

logging.addLevelName(LOG_LEVEL_DATA, "DATA")
logging.addLevelName(LOG_LEVEL_RAW, "RAW")


class SeLogger(logging.Logger):
    """A logger with methods for the additional levels, and for messages."""

    def data(self, msg: object, *args: object, **kwargs: Any) -> None:
        """Log a message at the DATA level."""
        if self.isEnabledFor(LOG_LEVEL_DATA):
            self._log(LOG_LEVEL_DATA, msg, args, **kwargs)

    def raw(self, msg: object, *args: object, **kwargs: Any) -> None:
        """Log a message at the RAW level."""
        if self.isEnabledFor(LOG_LEVEL_RAW):
            self._log(LOG_LEVEL_RAW, msg, args, **kwargs)

    def message(
        self,
        direction: str,
        seq: int,
        msg: bytes | bytearray,
        end_point: str | None = "",
    ) -> None:
        """Log an incoming or outgoing data message, and its raw data."""
        # Call the internal _log() method to report the caller properly.
        if not self.isEnabledFor(logging.DEBUG):
            return
        self._log(
            logging.DEBUG,
            "%s %s message: %s length: %s",
            (end_point, direction, seq, len(msg)),
        )
        if self.isEnabledFor(LOG_LEVEL_RAW):
            for line in format_data(msg):
                self._log(LOG_LEVEL_RAW, line, ())


def format_data(data: bytes | bytearray) -> Iterator[str]:
    """Yield a hex dump of data, with 16 bytes on each line."""
    line_width = 16
    for i in range(0, len(data), line_width):
        yield "data:       " + " ".join(
            f"{x:02x}" for x in data[i : i + line_width]
        )


logging.setLoggerClass(SeLogger)


def get_logger(name: str) -> SeLogger:
    """
    Return the logger with the given name, which has the additional levels.

    Args:
        name: The name of the logger.

    Returns:
        The logger, a SeLogger.
    """
    return cast("SeLogger", logging.getLogger(name))


def set_state(state: dict[str, Any], item: str, value: Any) -> None:
    """Store value under item in state, with the current time."""
    state[item] = [time.time(), value]


def dump_state(state: dict[str, Any]) -> None:
    """
    Log the state variables, and the stack traces of all threads.

    Args:
        state: A dict of state variables, as set by set_state.
    """
    logger = logging.getLogger(__name__)
    logger.info("state:")
    for item in state:
        logger.info(
            "      %s %s: %s",
            time.strftime("%H:%M:%S", time.localtime(state[item][0])),
            item,
            state[item][1],
        )
    for thread_id, stack in sys._current_frames().items():  # noqa: SLF001  # no public way to get the stacks
        logger.info("ThreadID: %s", thread_id)
        for filename, lineno, name, line in traceback.extract_stack(stack):
            logger.info(
                '      File: "%s", line %d, in %s', filename, lineno, name
            )
            if line:
                logger.info("            %s", line)
