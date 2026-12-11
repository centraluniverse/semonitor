#!/usr/bin/env python3
"""
Maintain a file containing the current state and selected statistics.

The state covers SolarEdge inverters and optimizers.
"""

import getopt
import json
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from common import open_input

if TYPE_CHECKING:
    from collections.abc import Iterable


initialize = False


def reported_items(item_dict: dict[str, Any], item_attr: str) -> list[float]:
    """
    Return the reported values of an attribute of the items in a dictionary.

    The stats item, and the values that are not reported (null), are ignored.

    Args:
        item_dict: The dictionary of items.
        item_attr: The name of the attribute.

    Returns:
        The list of the reported values.
    """
    return [
        item_dict[item][item_attr]
        for item in item_dict
        if item != "stats" and item_dict[item][item_attr] is not None
    ]


def sum_items(item_dict: dict[str, Any], item_attr: str) -> float:
    """
    Return the sum of an attribute over the items in a dictionary.

    The stats item, and the values that are not reported, are ignored.

    Args:
        item_dict: The dictionary of items.
        item_attr: The name of the attribute to sum.

    Returns:
        The sum of the attribute.
    """
    return sum(reported_items(item_dict, item_attr))


def avg_items(item_dict: dict[str, Any], item_attr: str) -> float:
    """
    Return the average of an attribute over the items in a dictionary.

    The stats item, and the values that are not reported, are ignored.

    Args:
        item_dict: The dictionary of items.
        item_attr: The name of the attribute to average.

    Returns:
        The average of the attribute, 0 when there are no reported values.
    """
    values = reported_items(item_dict, item_attr)
    return sum(values) / len(values) if values else 0


def zeroed_state(inverters: Iterable[str] = ()) -> dict[str, Any]:
    """Return a state with zeroed statistics, and zeroed inverters if given."""
    stats = {
        "Vac": 0.0,
        "Pac": 0.0,
        "Eac": 0.0,
        "Eday": 0.0,
        "Etot": 0.0,
        "Temp": 0.0,
    }
    state_dict = {
        "inverters": {"stats": dict(stats)},
        "optimizers": {"stats": {"Temp": 0.0}},
    }
    for inverter in inverters:
        state_dict["inverters"][inverter] = dict(stats)
    return state_dict


def write_state(state_dict: dict[str, Any], out_file_name: str) -> None:
    """Write the state dictionary to the state file as JSON."""
    with Path(out_file_name).open("w") as out_file:
        json.dump(state_dict, out_file)


# get program arguments and options
(opts, args) = getopt.getopt(sys.argv[1:], "i:o:")
in_file = open_input(args)
for opt in opts:
    if opt[0] == "-i":
        initialize = True
        inverters = opt[1].split(",")
    if opt[0] == "-o":
        out_file_name = opt[1]

# initialize the state dictionary
if initialize:
    state_dict = zeroed_state(inverters)
    write_state(state_dict, out_file_name)
else:
    # start with values from the file if it exists
    try:
        with Path(out_file_name).open() as state_file:
            state_dict = json.load(state_file)
    except OSError:
        # Without a state file, start from zeroed statistics
        state_dict = zeroed_state()

# read the input forever
with in_file:
    while True:
        json_str = ""
        # wait for data
        while json_str == "":
            time.sleep(0.1)
            json_str = in_file.readline()
        in_dict = json.loads(json_str)
        # update the state values
        state_dict["inverters"].update(in_dict["inverters"])
        state_dict["optimizers"].update(in_dict["optimizers"])
        # compute optimizer power
        for optimizer in state_dict["optimizers"]:
            if optimizer != "stats":
                vmod = state_dict["optimizers"][optimizer]["Vmod"]
                imod = state_dict["optimizers"][optimizer]["Imod"]
                # Not reported (null) when either of them is not reported
                state_dict["optimizers"][optimizer]["Pdc"] = (
                    None if vmod is None or imod is None else vmod * imod
                )
        # compute the stats
        state_dict["inverters"]["stats"]["Vac"] = avg_items(
            state_dict["inverters"], "Vac"
        )
        state_dict["inverters"]["stats"]["Pac"] = sum_items(
            state_dict["inverters"], "Pac"
        )
        state_dict["inverters"]["stats"]["Eac"] = sum_items(
            state_dict["inverters"], "Eac"
        )
        Eday = sum_items(state_dict["inverters"], "Eday")
        # only update Eday if it increases
        state_dict["inverters"]["stats"]["Eday"] = max(
            state_dict["inverters"]["stats"]["Eday"], Eday
        )
        state_dict["inverters"]["stats"]["Etot"] = sum_items(
            state_dict["inverters"], "Etot"
        )
        state_dict["inverters"]["stats"]["Temp"] = avg_items(
            state_dict["inverters"], "Temp"
        )
        state_dict["optimizers"]["stats"]["Temp"] = avg_items(
            state_dict["optimizers"], "Temp"
        )
        # zero current energy and power for devices when an event occurs
        if len(in_dict["events"]) != 0:
            for inverter in state_dict["inverters"]:
                state_dict["inverters"][inverter]["Eac"] = 0.0
                state_dict["inverters"][inverter]["Pac"] = 0.0
            for optimizer in state_dict["optimizers"]:
                state_dict["optimizers"][optimizer]["Vmod"] = 0.0
                state_dict["optimizers"][optimizer]["Vopt"] = 0.0
                state_dict["optimizers"][optimizer]["Imod"] = 0.0
        write_state(state_dict, out_file_name)
