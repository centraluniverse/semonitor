"""Print selected data from a JSON file."""

import argparse
import json
import sys
from pathlib import Path
from typing import TextIO


def open_input(args: list[str]) -> TextIO:
    """
    Open the input.

    The input is the file named by the first argument, or stdin when there is
    none. A file that was asked for but cannot be opened is an error, it must
    not silently turn into reading stdin. The error is then written to stderr
    and the exit status is 1.

    Args:
        args: The positional command line arguments. The first one, if there is
            one, names the input file.

    Returns:
        The open input file, or sys.stdin when there is no argument.
    """
    if not args:
        return sys.stdin
    try:
        return Path(args[0]).open()
    except OSError as ex:
        sys.exit(f"{sys.argv[0]}: {ex}")


def main(argv: list[str] | None = None) -> None:
    """
    Print the data of the input with the given arguments.

    Args:
        argv: The command line arguments, without the program name. The
            arguments of the process are used when this is None.
    """
    parser = argparse.ArgumentParser(
        description="Print selected data from a JSON file.",
    )
    parser.add_argument(
        "infile",
        nargs="?",
        help="file containing performance data in JSON format (default: stdin)",
    )
    # get program arguments and options
    args = parser.parse_args(argv)
    in_file = open_input([] if args.infile is None else [args.infile])

    # read the input
    with in_file:
        json_str = in_file.readline()
        while json_str != "":
            in_dict = json.loads(json_str)
            if in_dict["inverters"] != {}:
                sys.stdout.write("Inverters\n")
                for inverter in sorted(in_dict["inverters"].keys()):
                    inv_dict = in_dict["inverters"][inverter]
                    sys.stdout.write(
                        f"  {inv_dict['Date']} {inv_dict['Time']} {inverter}"
                        f" Eday:{inv_dict['Eday']:9.2f}"
                        f" Pac:{inv_dict['Pac']:7.2f}"
                        f" Vac:{inv_dict['Vac']:6.2f}\n"
                    )
            if in_dict["optimizers"] != {}:
                sys.stdout.write("Optimizers\n")
                for optimizer in sorted(in_dict["optimizers"].keys()):
                    opt_dict = in_dict["optimizers"][optimizer]
                    sys.stdout.write(
                        f"  {opt_dict['Date']} {opt_dict['Time']} {optimizer}"
                        f" Eday:{opt_dict['Eday']:7.2f}\n"
                    )
            if in_dict["events"] != {}:
                sys.stdout.write("Events\n")
                for event in sorted(in_dict["events"].keys()):
                    event_dict = in_dict["events"][event]
                    sys.stdout.write(
                        f"  {event_dict['Date']} {event_dict['Time']} {event}\n"
                    )
            json_str = in_file.readline()


if __name__ == "__main__":
    main()
