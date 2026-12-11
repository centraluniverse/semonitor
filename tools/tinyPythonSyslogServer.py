#!/usr/bin/env python3
"""
Tiny Syslog Server in Python.

This is a tiny syslog server that is able to receive UDP-based syslog
entries on a specified port and save them to a file.
That's it... it does nothing else...
There are a few configuration parameters.
Originally sourced from the gist at https://gist.github.com/marcelom/4218010
"""

import argparse
import logging
import socketserver
import sys
from pathlib import Path

LOG_DIR = "logFiles"
LOG_FILE = f"{LOG_DIR}/syslog.log"
HOST, PORT = "127.0.0.1", 514

#
# NO USER SERVICEABLE PARTS BELOW HERE...
#

Path(LOG_DIR).mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="",
    filename=LOG_FILE,
    filemode="a",
)

logger = logging.getLogger(__name__)


class SyslogUDPHandler(socketserver.BaseRequestHandler):
    """Handle a UDP syslog message by logging it to the log file."""

    def handle(self) -> None:
        """Log the received message, and show it with the sender's address."""
        data = bytes.decode(self.request[0].strip(), errors="replace")
        sys.stderr.write(f"{self.client_address[0]} :  {data}\n")
        logger.info(str(data))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """
    Parse the command line.

    Args:
        argv: The command line arguments to use, or None for those of the
            process.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(
        description="Receive UDP syslog messages and log them to a file.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-H",
        "--host",
        dest="host",
        default=HOST,
        metavar="HOST",
        help="address to listen on, 0.0.0.0 for every interface",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    try:
        server = socketserver.UDPServer((args.host, PORT), SyslogUDPHandler)
        server.serve_forever(poll_interval=0.5)
    except OSError, SystemExit:
        raise
    except KeyboardInterrupt:
        sys.stderr.write("Ctrl+C Pressed. Shutting down.\n")
