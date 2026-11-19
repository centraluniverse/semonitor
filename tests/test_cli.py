import json
import runpy
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import serial.tools.list_ports

from se import (
    env,
    se2csv,
    se2file,
    se2graphite,
    se2hass,
    se2influx,
    se2mqtt,
    se2state,
    seprint,
)

if TYPE_CHECKING:
    from collections.abc import Callable


DEVICE = {
    "Date": "2020-01-01",
    "Time": "10:00:00",
    "Eday": 1.0,
    "Pac": 2.0,
    "Vac": 3.0,
}
DATA = {"inverters": {"I1": DEVICE}, "optimizers": {}, "events": {}}


# The entry points call main() without arguments, so main() has to take the
# arguments of the process then. Giving it arguments has to work as well, and
# has to ignore those of the process.
def test_seprint_main_reads_the_file_it_is_given(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "in.json"
    path.write_text(json.dumps(DATA) + "\n")

    seprint.main([str(path)])

    assert capsys.readouterr().out.splitlines()[0] == "Inverters"


def test_seprint_main_defaults_to_the_arguments_of_the_process(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "in.json"
    path.write_text(json.dumps(DATA) + "\n")
    monkeypatch.setattr("sys.argv", ["seprint", str(path)])

    seprint.main()

    assert capsys.readouterr().out.splitlines()[0] == "Inverters"


def test_se2csv_main_uses_the_arguments_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "in.json"
    path.write_text(json.dumps(DATA) + "\n")
    monkeypatch.setattr("sys.argv", ["se2csv", "--no-such-option"])

    se2csv.main(["-P", str(tmp_path / "out"), str(path)])

    assert (tmp_path / "out.inverters.csv").exists()


# Every tool parses its options with argparse, so -h and --help describe the
# tool and a stray option is a usage error, not a file name.
SRC = Path(__file__).resolve().parent.parent / "src" / "se"
TOOLS = ["se2mqtt", "se2state", "se2graphite", "seprint", "debug2hex"]


def run_tool(
    monkeypatch: pytest.MonkeyPatch, tool: str, *args: str
) -> str | int | None:
    monkeypatch.setattr(sys, "argv", [tool, *args])
    with pytest.raises(SystemExit) as exit_:
        runpy.run_path(str(SRC / f"{tool}.py"), run_name="__main__")
    return exit_.value.code


@pytest.mark.parametrize("flag", ["-h", "--help"])
@pytest.mark.parametrize("tool", TOOLS)
def test_every_tool_answers_help(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool: str,
    flag: str,
) -> None:
    assert run_tool(monkeypatch, tool, flag) == 0
    assert capsys.readouterr().out.startswith("usage: ")


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("seprint", ("-x",)),
        ("debug2hex", ("log.txt", "-x")),
        (
            "se2mqtt",
            ("-j", "c", "-u", "u", "-W", "p", "-H", "s", "-T", "t", "-x"),
        ),
        ("se2state", ("-S", "state.json", "-x")),
        ("se2graphite", ("-x",)),
    ],
)
def test_a_stray_option_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool: str,
    args: tuple[Any, ...],
) -> None:
    assert run_tool(monkeypatch, tool, *args) == 2
    assert "-x" in capsys.readouterr().err


# Every long option has the same meaning as its short option: both spellings
# must parse to the same values. The parsers are compared, not the output.
def parsed(parse: Callable[..., object], argv: list[str]) -> dict[str, Any]:
    return vars(parse(argv))


PORT = "/dev/ttyUSB0"


@pytest.fixture
def serial_port(monkeypatch: pytest.MonkeyPatch) -> None:
    # the master mode and the device types are only valid for a serial port
    ports = [(PORT, "USB serial", "n/a")]
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: ports)


def semonitor_args(argv: list[str]) -> Any:
    (args, _mode) = env.get_args(argv)
    return args


@pytest.mark.parametrize(
    ("short", "long"),
    [
        (
            [
                "-a",
                "-b",
                "9600",
                "-c",
                "0012",
                "-d",
                "x.log",
                "-f",
                "-m",
                "-s",
                "7f101234",
                "-t",
                "4",
                PORT,
            ],
            [
                "--append",
                "--baudrate",
                "9600",
                "--commands",
                "0012",
                "--logfile",
                "x.log",
                "--follow",
                "--master",
                "--slave",
                "7f101234",
                "--type",
                "4",
                PORT,
            ],
        ),
        (
            [
                "-n",
                "default",
                "-o",
                "out.json",
                "-r",
                "rec.bin",
                "-s",
                "7f101234",
            ],
            [
                "--nadir",
                "default",
                "--outfile",
                "out.json",
                "--record",
                "rec.bin",
                "--slave",
                "7f101234",
            ],
        ),
        (
            ["-t", "4", "-v", "-x", PORT],
            ["--type", "4", "--verbose", "--xerror", PORT],
        ),
    ],
)
@pytest.mark.usefixtures("serial_port")
def test_the_long_options_of_semonitor_are_the_short_ones(
    short: list[str], long: list[str]
) -> None:
    assert parsed(semonitor_args, long) == parsed(semonitor_args, short)


def test_the_long_options_of_se2csv_are_the_short_ones() -> None:
    short = ["-a", "-F", ";", "-L", "-P", "out"]
    long = ["--append", "--delimiter", ";", "--headers", "--prefix", "out"]
    assert parsed(se2csv.parse_args, long) == parsed(se2csv.parse_args, short)


def test_the_long_options_of_se2file_are_the_short_ones() -> None:
    short = ["-v", "-B", "d", "-P", "p_", "-D", "-l", "5", "-w", "-M"]
    long = [
        "--verbose",
        "--basedir",
        "d",
        "--prefix",
        "p_",
        "--daily",
        "--linger",
        "5",
        "--wait",
        "--make-daily-dir",
    ]
    assert parsed(se2file.getargs, long) == parsed(se2file.getargs, short)


def test_the_long_options_of_se2graphite_are_the_short_ones() -> None:
    def values(argv: list[str]) -> tuple[Any, ...]:
        options = se2graphite.parse_options(argv)
        return (
            options.base,
            options.host_name,
            options.port,
            options.following,
            options.text,
        )

    short = ["-P", "p", "-H", "h", "-p", "2203", "-f", "-e"]
    long = [
        "--prefix",
        "p",
        "--host",
        "h",
        "--port",
        "2203",
        "--follow",
        "--text",
    ]
    assert values(long) == values(short)


def test_the_long_options_of_se2mqtt_are_the_short_ones() -> None:
    parse_args = se2mqtt.parse_args

    short = ["-j", "c", "-u", "u", "-W", "p", "-H", "h", "-T", "t", "in.json"]
    long = [
        "--client-id",
        "c",
        "--username",
        "u",
        "--password",
        "p",
        "--host",
        "h",
        "--topic",
        "t",
        "in.json",
    ]
    assert parsed(parse_args, long) == parsed(parse_args, short)


def test_the_long_options_of_se2state_are_the_short_ones() -> None:
    short = ["-s", "I1,I2", "-S", "state.json", "in.json"]
    long = ["--slave", "I1,I2", "--state-file", "state.json", "in.json"]
    assert parsed(se2state.parse_args, long) == parsed(
        se2state.parse_args, short
    )


def test_the_long_options_of_se2influx_are_the_short_ones() -> None:
    parse_args = se2influx.parse_args

    short = ["-H", "db.lan", "-p", "9999", "-u", "me", "-W", "pw"]
    long = [
        "--host",
        "db.lan",
        "--port",
        "9999",
        "--username",
        "me",
        "--password",
        "pw",
    ]
    assert parsed(parse_args, long) == parsed(parse_args, short)
    assert parsed(parse_args, short)["port"] == 9999
    assert isinstance(parsed(parse_args, short)["port"], int)


# --key without --cert is a usage error that is found before main() opens
# anything, so these tests do not open sockets.
def test_se2hass_main_uses_the_arguments_it_is_given(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["se2hass", "--no-such-option"])

    with pytest.raises(SystemExit) as exit_:
        se2hass.main(["--key", "key.pem"])

    assert exit_.value.code == 2
    assert "--key needs --cert" in capsys.readouterr().err


def test_se2hass_main_defaults_to_the_arguments_of_the_process(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["se2hass", "--key", "key.pem"])

    with pytest.raises(SystemExit) as exit_:
        se2hass.main()

    assert exit_.value.code == 2
    assert "--key needs --cert" in capsys.readouterr().err


def test_se2hass_main_prints_the_help_of_the_arguments_it_is_given(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["se2hass", "--no-such-option"])

    with pytest.raises(SystemExit) as exit_:
        se2hass.main(["-h"])

    assert exit_.value.code == 0
    assert "--state-file" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("short", "long"),
    [
        (["-S", "state.json"], ["--state-file", "state.json"]),
        (["-C", "cert.pem"], ["--cert", "cert.pem"]),
    ],
)
def test_the_long_options_of_se2hass_are_the_short_ones(
    short: list[str], long: list[str]
) -> None:
    parse = se2hass.build_parser().parse_args

    assert vars(parse(long)) == vars(parse(short))


def test_se2hass_port_zero_is_accepted_by_the_parser() -> None:
    assert se2hass.build_parser().parse_args(["-p", "0"]).port == 0
