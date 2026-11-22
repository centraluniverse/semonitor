"""
SolarEdge command line argument parsing and validation.

Defines the run mode derived from the arguments, and parses and validates
the command line.
"""

import argparse
import datetime as dt
import logging
import logging.handlers
import math
import re
import sys
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn

import serial.tools.list_ports

import se.data
import se.logutils
import se.msg

if TYPE_CHECKING:
    from se.data import RatedPower


logger = logging.getLogger(__name__)

# upper bounds (W) for -P: only typos and unit mix-ups are rejected
MAX_RATED_POWER_INVERTER = 200000
MAX_RATED_POWER_OPTIMIZER = 5000

# local time of day for the daily exit when -n is given 'default'
NADIR_DEFAULT = dt.time(1, 40)
# nadir given as 'event': exit on the inverter's end-of-day event instead of a
# time
NADIR_EVENT = "event"


# run environment that is derived from the arguments that defines how the
# program will behave
class RunMode(NamedTuple):
    """How the program behaves, derived from the arguments."""

    serial_device: bool
    master_mode: bool
    following: bool


class SeArgumentParser(argparse.ArgumentParser):
    """Argument parser that prints its usage and exits on errors."""

    def error(self, message: str) -> NoReturn:
        """Print usage, write the message to stderr and exit with status 2."""
        self.print_usage()
        sys.stderr.write(message + "\n")
        sys.exit(2)


def validated_commands(command_str: str) -> list[list[str]]:
    """
    Split and validate a "/"-separated list of commands.

    Each command is a hex function code, optionally followed by
    comma-separated typed hex parameters (e.g. "10,b01,h0002").

    Args:
        command_str: The "/"-separated list of commands.

    Returns:
        A list with a list of strings for each command: its function code,
        followed by its parameters.

    Raises:
        argparse.ArgumentTypeError: If a command is malformed.
    """
    commands: list[list[str]] = []
    for c in command_str.split("/"):
        if not re.match(r"^[0-9a-fA-F]+(,[bhlBHL][0-9a-fA-F]+)*$", c):
            msg = f"Invalid command: {c}"
            raise argparse.ArgumentTypeError(msg)
        commands.append(c.split(","))
    return commands


def validated_slaves(slave_str: str) -> list[str]:
    """
    Split and validate a comma-separated list of hex slave IDs.

    Args:
        slave_str: The comma-separated list of slave IDs.

    Returns:
        The list of slave IDs, as strings.

    Raises:
        argparse.ArgumentTypeError: If a slave ID is not hexadecimal.
    """
    slaves = []
    for s in slave_str.split(","):
        if not re.match(r"^[0-9a-fA-F]+$", s):
            msg = f"Invalid slave ID: {s}"
            raise argparse.ArgumentTypeError(msg)
        slaves.append(s)
    return slaves


def validated_watts(watts_str: str, max_watts: float, what: str) -> float:
    """
    Validate a power in watts.

    Args:
        watts_str: The power as the user gave it.
        max_watts: The upper bound of the power, in watts.
        what: What the power is, for the error message.

    Returns:
        The power, as a float: 0 < watts <= max_watts.

    Raises:
        argparse.ArgumentTypeError: If the power is not a number in range.
    """
    try:
        watts = float(watts_str)
    except ValueError:
        watts = math.nan
    if not (math.isfinite(watts) and 0 < watts <= max_watts):
        msg = f"Invalid {what}: {watts_str} (watts, 0 < W <= {max_watts})"
        raise argparse.ArgumentTypeError(msg)
    return watts


def validated_rated_power(rated_str: str) -> RatedPower:
    """
    Split and validate a list of rated powers, [ID=]WATTS[:OPTWATTS],...

    Args:
        rated_str: The comma-separated list of rated powers.

    Returns:
        A dict of the inverter ID, or None for all other inverters, to the
        (watts, optimizer watts or None) of the inverter and its optimizers.

    Raises:
        argparse.ArgumentTypeError: If an entry is malformed or given twice.
    """
    rated: RatedPower = {}
    for part in rated_str.split(","):
        inv_id: str | None
        inv_id, sep, power_str = part.rpartition("=")
        if sep:
            if not re.match(r"^[0-9a-fA-F]+$", inv_id):
                msg = f"Invalid inverter ID: {inv_id}"
                raise argparse.ArgumentTypeError(msg)
            # the form the decoded frames carry, see parse_id
            inv_id = se.data.parse_id(int(inv_id, 16))
        else:
            inv_id = None
        watts_str, sep, opt_str = power_str.partition(":")
        watts = validated_watts(
            watts_str, MAX_RATED_POWER_INVERTER, "rated power"
        )
        opt_watts = None
        if sep:
            opt_watts = validated_watts(
                opt_str, MAX_RATED_POWER_OPTIMIZER, "rated optimizer power"
            )
        if inv_id in rated:
            msg = (
                f"duplicate inverter ID: {inv_id}"
                if inv_id is not None
                else "only one bare rated power is allowed"
            )
            raise argparse.ArgumentTypeError(msg)
        rated[inv_id] = (watts, opt_watts)
    return rated


class OnceAction(argparse.Action):
    """An option that may be given only once."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        """Store the value, or report an error when the option was given."""
        if getattr(namespace, self.dest) is not None:
            parser.error(f"{option_string} may be given only once")
        setattr(namespace, self.dest, values)


def validated_nadir(time_str: str) -> dt.time | str:
    """
    Validate the time of day to exit at, given as HH:MM, "default" or "event".

    Returns:
        The default time, the string "event" for the inverter's end-of-day
        event, or the given time as a time of day.

    Raises:
        argparse.ArgumentTypeError: If the time is not valid.
    """
    if time_str.lower() == "default":
        return NADIR_DEFAULT
    if time_str.lower() == NADIR_EVENT:
        return NADIR_EVENT
    m = re.match(r"^([01]?[0-9]|2[0-3]):([0-5][0-9])$", time_str)
    if not m:
        msg = (
            "Invalid nadir, expected 24h HH:MM, 'default' or 'event': "
            f"{time_str}"
        )
        raise argparse.ArgumentTypeError(msg)
    return dt.time(int(m.group(1)), int(m.group(2)))


# the parser of the command line
def _make_parser() -> SeArgumentParser:
    """
    Build the parser of the command line arguments.

    Returns:
        The parser, without any arguments parsed yet.
    """
    parser = SeArgumentParser(
        description="Parse Solaredge data to extract inverter and optimizer telemetry",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-a",
        "--append",
        dest="append",
        action="store_true",
        help="append to existing output files",
    )
    parser.add_argument(
        "-b",
        "--baudrate",
        dest="baudrate",
        type=int,
        default=115200,
        help="baud rate for serial data source",
    )
    parser.add_argument(
        "-c",
        "--commands",
        dest="commands",
        type=validated_commands,
        default=[],
        help="send the specified command functions",
    )
    parser.add_argument(
        "-d",
        "--logfile",
        dest="logfile",
        default="stderr",
        help="Where to write log messages: either a file name or one of ['stderr', 'syslog'].",
    )
    parser.add_argument(
        "-f",
        "--follow",
        dest="follow",
        action="store_true",
        help="Wait for appended data as the input file grows (as in tail -f).",
    )
    parser.add_argument(
        "-m",
        "--master",
        dest="master",
        action="store_true",
        help="function as an RS485 master",
    )
    parser.add_argument(
        "-o",
        "--outfile",
        dest="outfile",
        default="stdout",
        help=(
            "Write performance data to the specified file in JSON format "
            "(default: stdout). Supports __date__ and __time__."
        ),
    )
    parser.add_argument(
        "-P",
        "--rated-power",
        dest="rated_power",
        type=validated_rated_power,
        action=OnceAction,
        default=None,
        metavar="[ID=]WATTS[:OPTWATTS],...",
        help="rated power in watts, to narrow the value limits; ID=WATTS:OPTWATTS (e.g. 75123ABC=5000:440)",
    )
    parser.add_argument(
        "-r",
        "--record",
        dest="record",
        help="file to record all incoming and outgoing messages to. Supports __date__ and __time__.",
    )
    parser.add_argument(
        "-R",
        "--repair",
        dest="repair",
        action="append",
        choices=se.msg.REPAIR_LEVELS,
        default=[],
        metavar="LEVEL",
        help=(
            "repair a frame with one bit wrong, or a damaged length, when that "
            "is the only fault: crc (a bit of the checksum), data (a bit of the "
            "header or data, which implies crc) or length (a length field). "
            "A frame that looks repairable is always logged, -R "
            "repairs it, repeatable (default: no repair)"
        ),
    )
    parser.add_argument(
        "-n",
        "--nadir",
        dest="nadir",
        type=validated_nadir,
        default=None,
        metavar="HH:MM|default|event",
        help="exit daily at local HH:MM ('default' 01:40) or on the inverter end-of-day 'event'",
    )

    parser.add_argument(
        "-s",
        "--slave",
        dest="slaves",
        type=validated_slaves,
        default=[],
        help="comma-delimited list of SolarEdge slave inverter IDs",
    )
    parser.add_argument(
        "-S",
        "--strict",
        dest="strict",
        action="store_true",
        default=False,
        help="discard data with values out of range (default: log an error and pass on)",
    )
    parser.add_argument(
        "-t",
        "--type",
        dest="type",
        choices=["2", "4"],
        help="serial data source type (2=RS232, 4=RS485)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        dest="verbose",
        action="count",
        default=0,
        help="verbose output",
    )
    parser.add_argument(
        "-x",
        "--xerror",
        dest="xerror",
        action="store_true",
        help="halt on data exception",
    )
    parser.add_argument(
        "datasource",
        default="stdin",
        nargs="?",
        help="input filename or serial port",
    )

    return parser


def _configure_logging(args: argparse.Namespace) -> None:
    """Configure the root logger from the log file and verbosity options."""
    file_formatter = logging.Formatter(
        "%(asctime)s %(message)s", datefmt="%b %d %H:%M:%S"
    )

    # only the file handler needs a format, the others keep the default one,
    # which is the message only
    handler: logging.Handler
    if args.logfile == "syslog":
        handler = logging.handlers.SysLogHandler(address="/dev/log")
    elif args.logfile == "stderr":
        handler = logging.StreamHandler()
    elif args.logfile == "stdout":
        handler = logging.StreamHandler(stream=sys.stdout)
    else:
        handler = logging.FileHandler(
            args.logfile, mode="a" if args.append else "w"
        )
        handler.setFormatter(file_formatter)

    level = {  # -v count -> log level (old option names in the comments)
        1: logging.INFO,  # -v    debugFiles
        2: logging.DEBUG,  # -vv   debugMsgs
        3: se.logutils.LOG_LEVEL_DATA,  # -vvv  debugData
        4: se.logutils.LOG_LEVEL_RAW,  # -vvvv debugRaw
    }.get(min(args.verbose, 4), logging.ERROR)

    # a function that every message has would flood the log
    handler.addFilter(se.logutils.ConsecutiveDuplicateFilter())

    # configure the root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.addHandler(handler)


def _is_serial_device(args: argparse.Namespace) -> bool:
    """
    Find out if the data source is a serial device.

    Args:
        args: The parsed arguments, of which datasource is normalized.

    Returns:
        True if the data source is a serial device.
    """
    serial_device = False
    if args.datasource == "-":
        args.datasource = "stdin"
    elif args.datasource != "stdin":
        # figure out the list of valid serial ports on this server
        # this is either a list of tuples or ListPortInfo objects
        serial_ports = serial.tools.list_ports.comports()
        serial_port_names = (
            (
                p.device
                if isinstance(p, serial.tools.list_ports_common.ListPortInfo)
                else p[0]
            )
            for p in serial_ports
        )
        serial_device = args.datasource in serial_port_names
    return serial_device


def _validate_serial(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    serial_device: bool,
) -> None:
    """Validate the device type against the serial device."""
    if serial_device:
        args.follow = True
        if args.type not in ["2", "4"]:
            parser.error(
                "Input device type 2 or 4 must be specified for serial device"
            )
    elif args.type in ["2", "4"]:
        parser.error(
            args.datasource
            + " is not a valid serial device"
            + "\n"
            + "Input device types 2 and 4 are only valid for a serial device"
        )


def _validate_mode(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    serial_device: bool,
) -> None:
    """
    Validate the master and command mode.

    Args:
        parser: The parser, to report an invalid combination of options.
        args: The parsed arguments.
        serial_device: True if the data source is a serial device.
    """
    if args.master:
        if args.type != "4":
            parser.error("Master mode only allowed with RS485 serial device")
        if len(args.slaves) < 1:
            parser.error(
                "At least one slave address must be specified for master mode"
            )

    # command mode validation
    if args.commands:
        if len(args.slaves) != 1:
            parser.error(
                "Exactly one slave address must be specified for command mode"
            )
        if not serial_device:
            parser.error("Command mode only allowed with a serial device")


def _log_arguments(args: argparse.Namespace) -> None:
    """Log the arguments and options."""
    for k, v in sorted(vars(args).items()):
        value = v
        if k == "commands":
            value = " ".join(
                ",".join(cpart for cpart in command) for command in v
            )
        if k == "slaves":
            value = ",".join(slave for slave in v)
        if k == "rated_power":
            value = ",".join(
                (f"{i}=" if i else "") + (f"{w}" if ow is None else f"{w}:{ow}")
                for i, (w, ow) in v.items()
            )
        logger.info("%s: %s", k, value)


def get_args(
    argv: list[str] | None = None,
) -> tuple[argparse.Namespace, RunMode]:
    """
    Get the arguments from the command line, or argv, and validate them.

    Also configures logging from the verbosity option.

    Args:
        argv: The arguments to parse, those of the process when not given.

    Returns:
        A tuple (args, mode), where args is the parsed namespace and mode is
        the RunMode derived from it.
    """
    parser = _make_parser()
    args = parser.parse_args(argv)
    if not args.logfile:
        parser.error("The log destination must not be empty")
    if args.rated_power is None:
        args.rated_power = {}
    _configure_logging(args)
    serial_device = _is_serial_device(args)
    _validate_serial(parser, args, serial_device=serial_device)
    _validate_mode(parser, args, serial_device=serial_device)
    _log_arguments(args)

    return (
        args,
        RunMode(serial_device, args.master, args.follow),
    )
