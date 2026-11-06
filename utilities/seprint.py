#!/usr/bin/env python3

# print selected data from a JSON file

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


# get program arguments and options
inFile = open_input(sys.argv[1:])

# read the input
with inFile:
    jsonStr = inFile.readline()
    while jsonStr != "":
        inDict = json.loads(jsonStr)
        if inDict["inverters"] != {}:
            print("Inverters")
            for inverter in sorted(inDict["inverters"].keys()):
                invDict = inDict["inverters"][inverter]
                print(
                    f"  {invDict['Date']} {invDict['Time']} {inverter}"
                    f" Eday:{invDict['Eday']:9.2f}"
                    f" Pac:{invDict['Pac']:7.2f}"
                    f" Vac:{invDict['Vac']:6.2f}"
                )
        if inDict["optimizers"] != {}:
            print("Optimizers")
            for optimizer in sorted(inDict["optimizers"].keys()):
                optDict = inDict["optimizers"][optimizer]
                print(
                    f"  {optDict['Date']} {optDict['Time']} {optimizer}"
                    f" Eday:{optDict['Eday']:7.2f}"
                )
        if inDict["events"] != {}:
            print("Events")
            for event in sorted(inDict["events"].keys()):
                eventDict = inDict["events"][event]
                print(f"  {eventDict['Date']} {eventDict['Time']} {event}")
        jsonStr = inFile.readline()
