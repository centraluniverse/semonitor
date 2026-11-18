# SolarEdge logging and debugging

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


# logger with methods for the additional levels, and for messages
class SeLogger(logging.Logger):
    def data(self, msg: object, *args: object, **kwargs: Any) -> None:
        if self.isEnabledFor(LOG_LEVEL_DATA):
            self._log(LOG_LEVEL_DATA, msg, args, **kwargs)

    def raw(self, msg: object, *args: object, **kwargs: Any) -> None:
        if self.isEnabledFor(LOG_LEVEL_RAW):
            self._log(LOG_LEVEL_RAW, msg, args, **kwargs)

    # log an incoming or outgoing data message
    # call internal _log() method to ensure caller information is properly reported
    def message(
        self,
        direction: str,
        seq: int,
        msg: bytes | bytearray,
        endPoint: str | None = "",
    ) -> None:
        if not self.isEnabledFor(logging.DEBUG):
            return
        #        if direction == "-->":
        #            self._log(logging.DEBUG, " ", ())
        self._log(
            logging.DEBUG,
            "%s %s message: %s length: %s",
            (endPoint, direction, seq, len(msg)),
        )
        if self.isEnabledFor(LOG_LEVEL_RAW):
            for line in format_data(msg):
                self._log(LOG_LEVEL_RAW, line, ())


#        if direction == "<--":
#            self._log(logging.DEBUG, " ", ())


# hex dump data
def format_data(data: bytes | bytearray) -> Iterator[str]:
    line_width = 16
    for i in range(0, len(data), line_width):
        yield "data:       " + " ".join(
            f"{x:02x}" for x in data[i : i + line_width]
        )


logging.setLoggerClass(SeLogger)


# return the logger with the given name, which has the additional levels
def get_logger(name: str) -> SeLogger:
    return cast("SeLogger", logging.getLogger(name))


# set a state variable
def setState(state: dict[str, Any], item: str, value: Any) -> None:
    state[item] = [time.time(), value]


# dump out the state variables and stack traces of all threads
def dumpState(state: dict[str, Any]) -> None:
    logger = logging.getLogger(__name__)
    logger.info("state:")
    for item in state:
        logger.info(
            "      %s %s: %s",
            time.strftime("%H:%M:%S", time.localtime(state[item][0])),
            item,
            state[item][1],
        )
    for threadId, stack in sys._current_frames().items():  # noqa: SLF001  # no public way to get the stacks
        logger.info("ThreadID: %s", threadId)
        for filename, lineno, name, line in traceback.extract_stack(stack):
            logger.info(
                '      File: "%s", line %d, in %s', filename, lineno, name
            )
            if line:
                logger.info("            %s", line)
