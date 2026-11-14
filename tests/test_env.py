import logging
import logging.handlers
import re
import sys
from typing import TYPE_CHECKING, Any

import pytest
import serial.tools.list_ports
import serial.tools.list_ports_common

import se.env
import se.logutils

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


def entry(watts: float, opt_watts: float | None = None) -> tuple[Any, ...]:
    """Return a rated power entry, as validated_rated_power makes them."""
    return (watts, opt_watts)


FILE_TIMESTAMP = r"[A-Z][a-z]{2} \d\d \d\d:\d\d:\d\d"
NO_SLAVES = "At least one slave address must be specified for master mode"
ONE_SLAVE = "Exactly one slave address must be specified for command mode"
RS485_ONLY = "Master mode only allowed with RS485 serial device"
NO_SERIAL_TYPE = "Input device type 2 or 4 must be specified for serial device"
NOT_SERIAL = " is not a valid serial device\n"
ONLY_SERIAL = "Input device types 2 and 4 are only valid for a serial device"
ONLY_SERIAL_COMMAND = "Command mode only allowed with a serial device"


def verbose_flags(count: int) -> list[str]:
    return ["-" + ("v" * count)] if count else []


def run_mode(**fields: Any) -> se.env.RunMode:
    return se.env.RunMode(
        **{
            "serial_device": False,
            "master_mode": False,
            "following": False,
            **fields,
        }
    )


# no serial port is listed, the port lists are faked
pytestmark = pytest.mark.usefixtures("no_serial_ports")


@pytest.fixture
def no_serial_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(serial.tools.list_ports, "comports", list)


# The name of a serial port that exists, for both kinds of port list.
# pyserial gives ListPortInfo objects, older versions gave plain tuples.
@pytest.fixture(
    params=["/dev/ttyUSB0", "/dev/ttyS9"], ids=["ListPortInfo", "tuple"]
)
def serial_port(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> str:
    ports = [
        serial.tools.list_ports_common.ListPortInfo(
            "/dev/ttyUSB0", skip_link_detection=True
        ),
        ("/dev/ttyS9", "description", "hardware id"),
    ]
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: ports)
    param: str = request.param
    return param


# Return a function that runs se.env.get_args() with the given arguments.
# get_args() adds a handler to the root logger and sets its level. Undo that,
# but only for the handlers added here: the root logger also holds the
# handlers of pytest itself.
@pytest.fixture
def get_args(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Any]]:
    root = logging.getLogger()
    level = root.level
    added: list[Any] = []

    def run(*argv: str) -> tuple[Any, se.env.RunMode]:
        before = root.handlers[:]
        monkeypatch.setattr(sys, "argv", ["semonitor.py", *map(str, argv)])
        try:
            return se.env.get_args()
        finally:
            added.extend(h for h in root.handlers if h not in before)

    yield run

    for handler in added:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(level)


@pytest.fixture
def usage_error(
    get_args: Callable[..., Any], capsys: pytest.CaptureFixture[str]
) -> Callable[..., Any]:

    def run(*argv: str) -> str:
        with pytest.raises(SystemExit) as exit_:
            get_args(*argv)
        captured = capsys.readouterr()
        assert exit_.value.code == 2
        assert captured.out.startswith("usage: ")
        return captured.err

    return run


# the defaults


def test_defaults_without_arguments(get_args: Callable[..., Any]) -> None:
    args, mode = get_args()

    assert vars(args) == {
        "append": False,
        "baudrate": 115200,
        "commands": [],
        "datasource": "stdin",
        "follow": False,
        "logfile": "stderr",
        "master": False,
        "nadir": None,
        "outfile": "stdout",
        "rated_power": {},
        "record": None,
        "repair": [],
        "slaves": [],
        "strict": False,
        "type": None,
        "verbose": 0,
        "xerror": False,
    }
    assert mode == run_mode()


def test_strict_is_stored(get_args: Callable[..., Any]) -> None:
    args, _mode = get_args("--strict")

    assert args.strict


def test_strict_short_option_is_stored(get_args: Callable[..., Any]) -> None:
    args, _mode = get_args("-S")

    assert args.strict


def test_strict_does_not_swallow_the_datasource(
    get_args: Callable[..., Any],
) -> None:
    args, _mode = get_args("-S", "rec.bin")

    assert args.strict
    assert args.datasource == "rec.bin"


def test_rated_power_is_empty_by_default(get_args: Callable[..., Any]) -> None:
    args, _mode = get_args()

    assert args.rated_power == {}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("5000", {None: entry(5000.0)}),
        ("73124cba=5000", {"73124CBA": entry(5000.0)}),
        ("0712abcd=5000", {"712ABCD": entry(5000.0)}),
        ("73924CBA=5000", {"73124CBA": entry(5000.0)}),
        ("5000.5", {None: entry(5000.5)}),
        ("200000", {None: entry(200000.0)}),
        ("1e3", {None: entry(1000.0)}),
        (
            "73124CBA=3000,7e1a0823=4000",
            {"73124CBA": entry(3000.0), "7E1A0823": entry(4000.0)},
        ),
        (
            "5000,73124CBA=3000",
            {None: entry(5000.0), "73124CBA": entry(3000.0)},
        ),
        ("5000:440", {None: entry(5000.0, 440.0)}),
        ("73124cba=5000:440", {"73124CBA": entry(5000.0, 440.0)}),
        (
            "73124CBA=5000:440,7E1A0823=100000",
            {"73124CBA": entry(5000.0, 440.0), "7E1A0823": entry(100000.0)},
        ),
    ],
)
def test_rated_power_is_stored_per_inverter(
    get_args: Callable[..., Any], value: str, expected: dict[Any, Any]
) -> None:
    args, _mode = get_args("--rated-power", value)

    assert args.rated_power == expected


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("0", "Invalid rated power: 0"),
        ("-1", "Invalid rated power: -1"),
        ("abc", "Invalid rated power: abc"),
        ("nan", "Invalid rated power: nan"),
        ("inf", "Invalid rated power: inf"),
        ("200001", "Invalid rated power: 200001"),
        ("73124CBA=0", "Invalid rated power: 0"),
        ("73124CBA=", "Invalid rated power: "),
        ("5000,", "Invalid rated power: "),
        ("XYZ=5000", "Invalid inverter ID: XYZ"),
        ("=5000", "Invalid inverter ID: "),
        ("5000,73124CBA=abc", "Invalid rated power: abc"),
        ("5000:", "Invalid rated optimizer power: "),
        ("5000:0", "Invalid rated optimizer power: 0"),
        ("5000:abc", "Invalid rated optimizer power: abc"),
        ("5000:5001", "Invalid rated optimizer power: 5001"),
        (":440", "Invalid rated power: "),
    ],
)
def test_invalid_rated_power_is_rejected(
    usage_error: Callable[..., Any], value: str, message: str
) -> None:
    err = usage_error("--rated-power", value)

    assert message in err


def test_a_repeated_inverter_is_a_usage_error(
    usage_error: Callable[..., Any],
) -> None:
    err = usage_error("--rated-power", "73124cba=5000,73124CBA=6000")

    assert "duplicate inverter ID: 73124CBA" in err


def test_a_repeated_inverter_with_a_leading_zero_is_a_usage_error(
    usage_error: Callable[..., Any],
) -> None:
    err = usage_error("--rated-power", "712abcd=5000,0712ABCD=6000")

    assert "duplicate inverter ID: 712ABCD" in err


def test_two_bare_rated_powers_are_a_usage_error(
    usage_error: Callable[..., Any],
) -> None:
    err = usage_error("--rated-power", "5000,6000")

    assert "only one bare rated power is allowed" in err


def test_the_option_given_twice_is_a_usage_error(
    usage_error: Callable[..., Any],
) -> None:
    err = usage_error("--rated-power", "5000", "--rated-power", "6000")

    assert "--rated-power may be given only once" in err


def test_the_short_option_is_the_same_as_the_long_one(
    get_args: Callable[..., Any],
) -> None:
    short = get_args("-P", "73124CBA=5000:440")
    long = get_args("--rated-power", "73124CBA=5000:440")

    assert short[0].rated_power == long[0].rated_power


def test_a_bare_rated_power_option_is_a_usage_error(
    usage_error: Callable[..., Any],
) -> None:
    err = usage_error("--rated-power")

    assert "expected one argument" in err


def test_verbose_dumps_the_rated_power(
    get_args: Callable[..., Any], capsys: pytest.CaptureFixture[str]
) -> None:
    get_args("-v", "--rated-power", "73124CBA=5000:440,7E1A0823=100000")

    assert "rated_power: 73124CBA=5000.0:440.0,7E1A0823=100000.0\n" in (
        capsys.readouterr().err
    )


def test_plain_options_are_stored(get_args: Callable[..., Any]) -> None:
    args, mode = get_args(
        "-a", "-b", 9600, "-f", "-o", "out.json", "-r", "rec.bin", "-x"
    )

    assert args.append
    assert args.baudrate == 9600
    assert args.follow
    assert args.outfile == "out.json"
    assert args.record == "rec.bin"
    assert args.xerror
    assert mode == run_mode(following=True)


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["-R", "crc"], id="short"),
        pytest.param(["--repair", "crc"], id="long"),
        pytest.param(["--repair=crc"], id="long-equals"),
    ],
)
def test_repair_takes_the_crc_level(
    get_args: Callable[..., Any], argv: list[str]
) -> None:
    args, _ = get_args(*argv)

    assert args.repair == ["crc"]


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["-R", "data"], id="short"),
        pytest.param(["--repair=data"], id="long-equals"),
    ],
)
def test_repair_takes_the_data_level(
    get_args: Callable[..., Any], argv: list[str]
) -> None:
    args, _ = get_args(*argv)

    assert args.repair == ["data"]


def test_repair_is_repeatable(get_args: Callable[..., Any]) -> None:
    args, _ = get_args("-R", "crc", "--repair", "crc")

    assert args.repair == ["crc", "crc"]


def test_repair_levels_can_be_combined(get_args: Callable[..., Any]) -> None:
    args, _ = get_args("-R", "crc", "-R", "data")

    assert args.repair == ["crc", "data"]


def test_repair_help_says_what_each_level_repairs(
    get_args: Callable[..., Any], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        get_args("--help")
    help_text = " ".join(capsys.readouterr().out.split())

    assert "a bit of the header or data" in help_text
    assert "length (a length field)" in help_text
    assert "is always logged" in help_text


def test_repair_is_off_by_default(get_args: Callable[..., Any]) -> None:
    args, _ = get_args()

    assert args.repair == []


@pytest.mark.parametrize(
    "value",
    ["", "all", "CRC", "crc-hi", "crc-lo", "crc-set", "crc,crc", "1"],
)
def test_repair_rejects_other_levels(
    usage_error: Callable[..., Any], value: str
) -> None:
    message = usage_error("-R", value)

    assert message.startswith("argument -R/--repair: invalid choice: ")


def test_run_mode_has_a_name_for_each_field() -> None:
    assert se.env.RunMode._fields == (
        "serial_device",
        "master_mode",
        "following",
    )


# the argument parser


def test_parser_error_prints_the_usage_and_exits_with_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = se.env.SeArgumentParser(prog="prog")

    with pytest.raises(SystemExit) as exit_:
        parser.error("something is wrong")

    captured = capsys.readouterr()
    assert exit_.value.code == 2
    assert captured.out.startswith("usage: prog")
    assert captured.err == "something is wrong\n"


# the argument validators


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("0", [["0"]], id="single"),
        pytest.param("0a", [["0a"]], id="hex"),
        pytest.param("FfA0", [["FfA0"]], id="upper-case"),
        pytest.param("0a,b1", [["0a", "b1"]], id="byte-argument"),
        pytest.param(
            "0a,b1,H22,l3F", [["0a", "b1", "H22", "l3F"]], id="all-widths"
        ),
        pytest.param("0a/0b", [["0a"], ["0b"]], id="two-commands"),
        pytest.param(
            "0a,l10/0b/ff,B1,h2",
            [["0a", "l10"], ["0b"], ["ff", "B1", "h2"]],
            id="three-commands",
        ),
    ],
)
def test_commands_are_split_per_command_and_argument(
    get_args: Callable[..., Any],
    serial_port: str,
    value: str,
    expected: list[list[str]],
) -> None:
    args, _ = get_args("-t", "4", "-c", value, "-s", "1", serial_port)

    assert args.commands == expected


@pytest.mark.parametrize(
    ("value", "bad"),
    [
        pytest.param("", "", id="empty"),
        pytest.param("xyz", "xyz", id="not-hex"),
        pytest.param("0a,", "0a,", id="trailing-comma"),
        pytest.param("0a,10", "0a,10", id="argument-without-width"),
        pytest.param("0a,x10", "0a,x10", id="unknown-width"),
        pytest.param("0a,b", "0a,b", id="width-without-value"),
        pytest.param("0a/", "", id="trailing-slash"),
        pytest.param("0a//0b", "", id="empty-command"),
        pytest.param("0a/zz", "zz", id="second-command-bad"),
        pytest.param("0a b", "0a b", id="space"),
    ],
)
def test_invalid_commands_are_rejected(
    usage_error: Callable[..., Any], value: str, bad: str
) -> None:
    message = usage_error("-c", value, "-s", "1")

    assert message == f"argument -c: Invalid command: {bad}\n"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("1", ["1"], id="single"),
        pytest.param("7f104920", ["7f104920"], id="serial-number"),
        pytest.param("7F104920,0a", ["7F104920", "0a"], id="two"),
        pytest.param("1,2,3", ["1", "2", "3"], id="three"),
    ],
)
def test_slaves_are_a_list_of_ids(
    get_args: Callable[..., Any], value: str, expected: list[str]
) -> None:
    args, _ = get_args("-s", value)

    assert args.slaves == expected


@pytest.mark.parametrize(
    ("value", "bad"),
    [
        pytest.param("", "", id="empty"),
        pytest.param("xyz", "xyz", id="not-hex"),
        pytest.param("1,,2", "", id="empty-slave"),
        pytest.param("1,", "", id="trailing-comma"),
        pytest.param("1,0x2", "0x2", id="prefix"),
        pytest.param("1,g", "g", id="second-bad"),
    ],
)
def test_invalid_slaves_are_rejected(
    usage_error: Callable[..., Any], value: str, bad: str
) -> None:
    message = usage_error("-s", value)

    assert message == f"argument -s: Invalid slave ID: {bad}\n"


@pytest.mark.parametrize("value", ["2", "4"])
def test_type_accepts_rs232_and_rs485(
    get_args: Callable[..., Any], serial_port: str, value: str
) -> None:
    args, _ = get_args("-t", value, serial_port)

    assert args.type == value


@pytest.mark.parametrize("value", ["", "1", "3", "n", "N", "x", "24"])
def test_type_rejects_other_values(
    usage_error: Callable[..., Any], value: str
) -> None:
    message = usage_error("-t", value)

    assert message.startswith("argument -t: invalid choice: ")


@pytest.mark.parametrize("option", ["-p"])
def test_options_of_other_versions_are_gone(
    usage_error: Callable[..., Any], option: str
) -> None:
    message = usage_error(option, "80")

    assert message == f"unrecognized arguments: {option}\n"


def test_baudrate_must_be_a_number(usage_error: Callable[..., Any]) -> None:
    message = usage_error("-b", "fast")

    assert "argument -b: invalid int value: 'fast'" in message


def test_unknown_option_is_a_usage_error(
    usage_error: Callable[..., Any],
) -> None:
    message = usage_error("--no-such-option")

    assert message == "unrecognized arguments: --no-such-option\n"


def test_only_one_datasource_is_accepted(
    usage_error: Callable[..., Any],
) -> None:
    message = usage_error("one.rec", "two.rec")

    assert message == "unrecognized arguments: two.rec\n"


# logging


def test_logs_to_stderr_by_default(
    get_args: Callable[..., Any], capsys: pytest.CaptureFixture[str]
) -> None:
    get_args("-v")

    captured = capsys.readouterr()
    assert "xerror: False\n" in captured.err
    assert not captured.out


def test_logs_to_stderr_when_asked(
    get_args: Callable[..., Any], capsys: pytest.CaptureFixture[str]
) -> None:
    get_args("-v", "-d", "stderr")

    captured = capsys.readouterr()
    assert "xerror: False\n" in captured.err
    assert not captured.out


def test_logs_to_stdout_when_asked(
    get_args: Callable[..., Any], capsys: pytest.CaptureFixture[str]
) -> None:
    get_args("-v", "-d", "stdout")

    captured = capsys.readouterr()
    assert "xerror: False\n" in captured.out
    assert not captured.err


def test_the_log_collapses_a_message_that_repeats(
    get_args: Callable[..., Any], capsys: pytest.CaptureFixture[str]
) -> None:
    get_args("-v")
    capsys.readouterr()
    logger = logging.getLogger("test_env.repeats")

    for _ in range(3):
        logger.info("same")
    logger.info("other")
    logger.info("same")

    assert capsys.readouterr().err == (
        "same\nPrevious message occurred 3 times in total, 2 not shown\nother\nsame\n"
    )


def test_logs_to_syslog_when_asked(
    get_args: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    created = []

    def fake_syslog_handler(*args: Any, **kwargs: Any) -> logging.NullHandler:
        handler = logging.NullHandler()
        created.append((args, kwargs, handler))
        return handler

    monkeypatch.setattr(logging.handlers, "SysLogHandler", fake_syslog_handler)

    get_args("-d", "syslog")

    ((args, kwargs, handler),) = created
    assert (args, kwargs) == ((), {"address": "/dev/log"})
    assert handler in logging.getLogger().handlers
    record = logging.makeLogRecord({"msg": "hello"})
    assert handler.format(record) == "hello"


def test_logs_to_a_file_with_a_timestamp(
    get_args: Callable[..., Any], workdir: Path
) -> None:
    get_args("-v", "-d", "semonitor.log")

    lines = (workdir / "semonitor.log").read_text().splitlines()
    assert lines
    assert all(re.fullmatch(FILE_TIMESTAMP + " .+", line) for line in lines)
    assert any(line.endswith(" xerror: False") for line in lines)


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param([], "", id="truncates"),
        pytest.param(["-a"], "old\n", id="appends"),
    ],
)
def test_log_file_is_truncated_unless_appending(
    get_args: Callable[..., Any],
    workdir: Path,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    expected: str,
) -> None:
    logfile = workdir / "semonitor.log"
    logfile.write_text("old\n")

    get_args(*options, "-d", "semonitor.log")

    assert logfile.read_text() == expected
    assert not capsys.readouterr().err


def test_log_file_is_appended_to_after_the_old_content(
    get_args: Callable[..., Any], workdir: Path
) -> None:
    logfile = workdir / "semonitor.log"
    logfile.write_text("old\n")

    get_args("-v", "-a", "-d", "semonitor.log")

    lines = logfile.read_text().splitlines()
    assert lines[0] == "old"
    assert len(lines) > 1


def test_empty_log_destination_is_a_usage_error(
    usage_error: Callable[..., Any],
) -> None:
    message = usage_error("-d", "")

    assert "The log destination must not be empty" in message


@pytest.mark.parametrize(
    ("count", "level"),
    [
        pytest.param(0, logging.ERROR, id="none"),
        pytest.param(1, logging.INFO, id="v"),
        pytest.param(2, logging.DEBUG, id="vv"),
        pytest.param(3, se.logutils.LOG_LEVEL_DATA, id="vvv"),
        pytest.param(4, se.logutils.LOG_LEVEL_RAW, id="vvvv"),
        pytest.param(5, se.logutils.LOG_LEVEL_RAW, id="vvvvv"),
        pytest.param(9, se.logutils.LOG_LEVEL_RAW, id="vvvvvvvvv"),
    ],
)
def test_verbosity_sets_the_log_level(
    get_args: Callable[..., Any], count: int, level: int
) -> None:
    args, _ = get_args(*verbose_flags(count))

    assert args.verbose == count
    assert logging.getLogger().level == level


def test_verbosity_can_be_split_over_options(
    get_args: Callable[..., Any],
) -> None:
    args, _ = get_args("-v", "-v", "-v")

    assert args.verbose == 3
    assert logging.getLogger().level == se.logutils.LOG_LEVEL_DATA


def test_log_levels_get_more_verbose_with_each_v(
    get_args: Callable[..., Any],
) -> None:
    levels = []
    for count in range(5):
        get_args(*verbose_flags(count))
        levels.append(logging.getLogger().level)

    assert levels == sorted(levels, reverse=True)
    assert len(set(levels)) == len(levels)


def test_nothing_is_dumped_without_verbose(
    get_args: Callable[..., Any],
    serial_port: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    get_args("-t", "4", "-c", "0a", "-s", "1", serial_port)

    assert not capsys.readouterr().err


def test_verbose_dumps_the_default_arguments(
    get_args: Callable[..., Any], capsys: pytest.CaptureFixture[str]
) -> None:
    get_args("-v")

    assert capsys.readouterr().err == (
        "append: False\n"
        "baudrate: 115200\n"
        "commands: \n"
        "datasource: stdin\n"
        "follow: False\n"
        "logfile: stderr\n"
        "master: False\n"
        "nadir: None\n"
        "outfile: stdout\n"
        "rated_power: \n"
        "record: None\n"
        "repair: []\n"
        "slaves: \n"
        "strict: False\n"
        "type: None\n"
        "verbose: 1\n"
        "xerror: False\n"
    )


def test_verbose_dumps_all_arguments_sorted_by_name(
    get_args: Callable[..., Any],
    serial_port: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    get_args(
        *("-a", "-b", 9600, "-c", "0a,l10/0b", "-f", "-o", "out.json"),
        *("-r", "rec.bin", "-s", "7f", "-v", "-x", "--strict"),
        *("-t", "4", serial_port),
    )

    assert capsys.readouterr().err == (
        "append: True\n"
        "baudrate: 9600\n"
        "commands: 0a,l10 0b\n"
        f"datasource: {serial_port}\n"
        "follow: True\n"
        "logfile: stderr\n"
        "master: False\n"
        "nadir: None\n"
        "outfile: out.json\n"
        "rated_power: \n"
        "record: rec.bin\n"
        "repair: []\n"
        "slaves: 7f\n"
        "strict: True\n"
        "type: 4\n"
        "verbose: 1\n"
        "xerror: True\n"
    )


def test_verbose_dumps_multiple_slaves(
    get_args: Callable[..., Any], capsys: pytest.CaptureFixture[str]
) -> None:
    get_args("-v", "-s", "7f,80,81")

    lines = capsys.readouterr().err.splitlines()
    assert "slaves: 7f,80,81" in lines


# the data source and the mode


NON_SERIAL_MODES = [
    pytest.param([], "stdin", run_mode(), id="stdin-by-default"),
    pytest.param(["-"], "stdin", run_mode(), id="stdin-dash"),
    pytest.param(["stdin"], "stdin", run_mode(), id="stdin-name"),
    pytest.param(["capture.rec"], "capture.rec", run_mode(), id="file"),
    pytest.param(
        ["-f", "capture.rec"],
        "capture.rec",
        run_mode(following=True),
        id="file-following",
    ),
    pytest.param(
        ["-f"], "stdin", run_mode(following=True), id="stdin-following"
    ),
]


@pytest.mark.parametrize(("argv", "datasource", "expected"), NON_SERIAL_MODES)
def test_mode_without_a_serial_device(
    get_args: Callable[..., Any],
    argv: list[str],
    datasource: str,
    expected: se.env.RunMode,
) -> None:
    args, mode = get_args(*argv)

    assert args.datasource == datasource
    assert mode == expected


# A serial device is always followed, see test_serial_device_is_followed.
# The RunMode is compared without that field here, so that these tests only
# check the rest. The -t type is not part of the RunMode, see
# test_serial_device_with_its_type.
SERIAL_MODES = [
    pytest.param(
        ["-t", "4", "{port}"], run_mode(serial_device=True), id="rs485"
    ),
    pytest.param(
        ["-t", "2", "{port}"], run_mode(serial_device=True), id="rs232"
    ),
    pytest.param(
        ["-f", "-t", "4", "{port}"],
        run_mode(serial_device=True),
        id="rs485-follow-option",
    ),
    pytest.param(
        ["-m", "-t", "4", "-s", "1,2", "{port}"],
        run_mode(serial_device=True, master_mode=True),
        id="rs485-master",
    ),
    pytest.param(
        ["-t", "4", "-c", "0a", "-s", "1", "{port}"],
        run_mode(serial_device=True),
        id="rs485-command",
    ),
    pytest.param(
        ["-t", "2", "-c", "0a", "-s", "1", "{port}"],
        run_mode(serial_device=True),
        id="rs232-command",
    ),
    pytest.param(
        ["-m", "-t", "4", "-s", "1", "-c", "0a", "{port}"],
        run_mode(serial_device=True, master_mode=True),
        id="rs485-master-and-command",
    ),
]


@pytest.mark.parametrize(("argv", "expected"), SERIAL_MODES)
def test_mode_with_a_serial_device(
    get_args: Callable[..., Any],
    serial_port: str,
    argv: list[str],
    expected: se.env.RunMode,
) -> None:
    args, mode = get_args(*(a.format(port=serial_port) for a in argv))

    assert args.datasource == serial_port
    assert mode._replace(following=False) == expected


@pytest.mark.parametrize("serial_type", ["2", "4"])
def test_serial_device_with_its_type(
    get_args: Callable[..., Any], serial_port: str, serial_type: str
) -> None:
    args, mode = get_args("-t", serial_type, serial_port)

    assert args.type == serial_type
    assert mode.serial_device
    assert not mode.master_mode


def test_serial_device_is_followed_with_the_follow_option(
    get_args: Callable[..., Any], serial_port: str
) -> None:
    _args, mode = get_args("-f", "-t", "4", serial_port)

    assert mode.following


@pytest.mark.usefixtures("serial_port")
def test_unknown_device_is_not_a_serial_device(
    get_args: Callable[..., Any],
) -> None:
    args, mode = get_args("/dev/ttyNOPE")

    assert args.datasource == "/dev/ttyNOPE"
    assert mode == run_mode()


@pytest.mark.usefixtures("serial_port")
@pytest.mark.parametrize(
    ("name", "expected"),
    [("/dev/ttyUSB0", True), ("/dev/ttyS9", True), ("/dev/ttyUSB1", False)],
)
def test_a_listed_port_is_a_serial_device_with_either_kind_of_listing(
    get_args: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    expected: bool,
) -> None:
    listed = [
        serial.tools.list_ports_common.ListPortInfo(
            "/dev/ttyUSB0", skip_link_detection=True
        ),
        ("/dev/ttyS9", "description", "hardware id"),
    ]
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: listed)

    _args, mode = get_args("-t", "4", name) if expected else get_args(name)

    assert mode.serial_device is expected


def test_only_the_device_name_of_a_port_counts(
    get_args: Callable[..., Any],
) -> None:
    args, mode = get_args("description")

    assert args.datasource == "description"
    assert mode == run_mode()


def test_a_port_that_is_not_listed_is_not_a_serial_device(
    usage_error: Callable[..., Any],
) -> None:
    message = usage_error("-t", "4", "/dev/ttyUSB0")

    assert message == f"/dev/ttyUSB0{NOT_SERIAL}{ONLY_SERIAL}\n"


@pytest.mark.parametrize("serial_type", ["2", "4"])
def test_serial_device_is_followed(
    get_args: Callable[..., Any], serial_port: str, serial_type: str
) -> None:
    _args, mode = get_args("-t", serial_type, serial_port)

    assert mode.following


@pytest.mark.parametrize("serial_type", ["2", "4"])
def test_serial_device_is_followed_as_a_master_or_not(
    get_args: Callable[..., Any], serial_port: str, serial_type: str
) -> None:
    _args, listener = get_args("-t", serial_type, serial_port)
    _args, command = get_args(
        "-t", serial_type, "-c", "0a", "-s", "1", serial_port
    )

    assert listener.following
    assert command.following


# the usage errors


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        pytest.param(
            ["-t", "2"],
            f"stdin{NOT_SERIAL}{ONLY_SERIAL}",
            id="rs232-on-stdin",
        ),
        pytest.param(
            ["-t", "4"],
            f"stdin{NOT_SERIAL}{ONLY_SERIAL}",
            id="rs485-on-stdin",
        ),
        pytest.param(
            ["-t", "4", "-"],
            f"stdin{NOT_SERIAL}{ONLY_SERIAL}",
            id="rs485-on-stdin-dash",
        ),
        pytest.param(
            ["-t", "4", "capture.rec"],
            f"capture.rec{NOT_SERIAL}{ONLY_SERIAL}",
            id="rs485-on-a-file",
        ),
        pytest.param(
            ["-t", "2", "/dev/ttyNOPE"],
            f"/dev/ttyNOPE{NOT_SERIAL}{ONLY_SERIAL}",
            id="rs232-on-a-missing-device",
        ),
        pytest.param(
            ["-m", "-t", "4", "-s", "1"],
            f"stdin{NOT_SERIAL}{ONLY_SERIAL}",
            id="master-rs485-on-stdin",
        ),
        pytest.param(["-m"], RS485_ONLY, id="master-on-stdin"),
        pytest.param(["-m", "-s", "1", "-f"], RS485_ONLY, id="master-on-file"),
        pytest.param(["-c", "0a"], ONE_SLAVE, id="command-without-slave"),
        pytest.param(
            ["-c", "0a", "-s", "1"],
            ONLY_SERIAL_COMMAND,
            id="command-on-stdin-without-type",
        ),
        pytest.param(
            ["-c", "0a", "-s", "1", "capture.rec"],
            ONLY_SERIAL_COMMAND,
            id="command-on-a-file-without-type",
        ),
        pytest.param(
            ["-c", "0a", "-s", "1", "-"],
            ONLY_SERIAL_COMMAND,
            id="command-on-stdin-dash",
        ),
        pytest.param(
            ["-c", "0a", "-s", "1,2"], ONE_SLAVE, id="command-with-two-slaves"
        ),
    ],
)
def test_invalid_combinations_are_usage_errors(
    usage_error: Callable[..., Any], argv: list[str], message: str
) -> None:
    assert usage_error(*argv) == f"{message}\n"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        pytest.param(["{port}"], NO_SERIAL_TYPE, id="no-type"),
        pytest.param(
            ["-m", "-t", "2", "-s", "1", "{port}"],
            RS485_ONLY,
            id="master-rs232",
        ),
        pytest.param(
            ["-m", "-s", "1", "{port}"], NO_SERIAL_TYPE, id="master-no-type"
        ),
        pytest.param(
            ["-m", "-t", "4", "{port}"], NO_SLAVES, id="master-no-slave"
        ),
        pytest.param(
            ["-t", "4", "-c", "0a", "{port}"], ONE_SLAVE, id="rs485-command"
        ),
        pytest.param(
            ["-t", "2", "-c", "0a", "{port}"], ONE_SLAVE, id="rs232-command"
        ),
        pytest.param(
            ["-m", "-t", "4", "-s", "1,2", "-c", "0a", "{port}"],
            ONE_SLAVE,
            id="master-command-two-slaves",
        ),
    ],
)
def test_invalid_serial_combinations_are_usage_errors(
    usage_error: Callable[..., Any],
    serial_port: str,
    argv: list[str],
    message: str,
) -> None:
    argv = [a.format(port=serial_port) for a in argv]

    assert usage_error(*argv) == f"{message}\n"


# the exit code of the program


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        pytest.param(["-c", "xyz"], "Invalid command: xyz", id="command"),
        pytest.param(["-s", "xyz"], "Invalid slave ID: xyz", id="slave"),
        pytest.param(["-t", "x"], "invalid choice", id="type"),
        pytest.param(["-p", "80"], "unrecognized arguments", id="no-ports"),
        pytest.param(["-t", "2"], NOT_SERIAL, id="rs232-on-stdin"),
        pytest.param(["-m"], RS485_ONLY, id="master"),
        pytest.param(["-c", "0a"], ONE_SLAVE, id="command"),
        pytest.param(
            ["-d", ""],
            "The log destination must not be empty",
            id="empty-log-destination",
        ),
    ],
)
def test_semonitor_exits_with_2_on_bad_arguments(
    run_semonitor: Callable[..., Any], argv: list[str], message: str
) -> None:
    result = run_semonitor(*argv)

    assert result.returncode == 2
    assert result.stdout.startswith(b"usage: ")
    assert message in result.stderr


# the help text


HELP_FRAGMENTS = [
    "Parse Solaredge data to extract inverter and optimizer telemetry",
    "datasource input filename or serial port (default: stdin)",
    "-h, --help show this help message and exit",
    "-a append to existing output files (default: False)",
    "-b BAUDRATE baud rate for serial data source (default: 115200)",
    "-c COMMANDS send the specified command functions (default: [])",
    "-d LOGFILE Where to write log messages: either a file name or one of "
    "['stderr', 'syslog']. (default: stderr)",
    "-f Wait for appended data as the input file grows (as in tail -f). "
    "(default: False)",
    "-m function as an RS485 master (default: False)",
    "-o OUTFILE Write performance data to the specified file in JSON format "
    "(default: stdout). Supports __date__ and __time__. (default: stdout)",
    "-r RECORD file to record all incoming and outgoing messages to. "
    "Supports __date__ and __time__. (default: None)",
    "-s SLAVES comma-delimited list of SolarEdge slave inverter IDs "
    "(default: [])",
    "-t {2,4} serial data source type (2=RS232, 4=RS485) (default: None)",
    "-v verbose output (default: 0)",
    "-x halt on data exception (default: False)",
]


@pytest.mark.parametrize("fragment", HELP_FRAGMENTS)
def test_help_lists_every_option_with_its_help_text(
    get_args: Callable[..., Any],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    fragment: str,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")

    with pytest.raises(SystemExit) as exit_:
        get_args("--help")

    assert exit_.value.code == 0
    assert fragment in " ".join(capsys.readouterr().out.split())


def test_help_starts_the_description_on_its_own_line(
    get_args: Callable[..., Any],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")

    with pytest.raises(SystemExit):
        get_args("--help")

    lines = capsys.readouterr().out.splitlines()
    assert (
        "Parse Solaredge data to extract inverter and optimizer telemetry"
        in lines
    )


# the log destinations and the data source


def test_logs_to_stdout_not_to_a_file_named_stdout(
    get_args: Callable[..., Any],
    workdir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    get_args("-v", "-d", "stdout")

    captured = capsys.readouterr()
    assert "xerror: False\n" in captured.out
    assert not captured.err
    assert not (workdir / "stdout").exists()


@pytest.mark.parametrize("argv", [[], ["stdin"]], ids=["default", "name"])
def test_stdin_is_never_looked_up_as_a_serial_port(
    get_args: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
) -> None:
    monkeypatch.setattr(
        serial.tools.list_ports, "comports", lambda: [("stdin", "d", "h")]
    )

    args, mode = get_args(*argv)

    assert args.datasource == "stdin"
    assert mode == run_mode()


# the state of a serial device


def test_serial_device_sets_follow_on_the_arguments(
    get_args: Callable[..., Any], serial_port: str
) -> None:
    args, _ = get_args("-t", "4", serial_port)

    assert args.follow is True


# main() of the commands passes its own arguments, which is how the entry
# points call it (without any), and how a program can call it with some.
def test_the_arguments_can_be_given_instead_of_those_of_the_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level
    monkeypatch.setattr(sys, "argv", ["semonitor.py", "--no-such-option"])
    try:
        args, _ = se.env.get_args(["-x", "in.rec"])
    finally:
        for handler in root.handlers[:]:
            if handler not in handlers:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(level)

    assert args.datasource == "in.rec"
