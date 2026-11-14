"""
SolarEdge data interpretation.

Turns the payload of each protocol message into Python values, and formats
values back into bytes. Parsed device data is written out as JSON lines.
"""

import json
import math
import struct
import time
from typing import TYPE_CHECKING, Any, BinaryIO

import se.commands
import se.logutils
from se.datadevices import ParseDevice, merge_update
from se.dataparams import (
    EVENT_IDX,
    EVENT_IN_FMT,
    EVENT_IN_FMT_LEN,
    EVENT_ITEMS,
    INV_3PH_IDX,
    INV_3PH_IN_FMT,
    INV_3PH_IN_FMT_LEN,
    INV_3PH_ITEMS,
    INV_IDX,
    INV_IN_FMT,
    INV_IN_FMT_LEN,
    INV_ITEMS,
    LIMITS,
    NO_VALUE,
    OPT_IDX,
    OPT_IN_FMT,
    OPT_IN_FMT_LEN,
    OPT_ITEMS,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from se.dataparams import Limit


logger = se.logutils.get_logger(__name__)

# the rated power in watts of an inverter, and of its optimizers, by the ID of
# the inverter, or None for all of them
type RatedPower = dict[str | None, tuple[float, float | None]]


# the device types in the data of a performance data message
DEVICE_OPTIMIZER_P_SERIES_V1 = 0x0000
DEVICE_INVERTER = 0x0010
DEVICE_INVERTER_3PH = 0x0011
DEVICE_OPTIMIZER_P_SERIES_V2 = 0x0080
DEVICE_OPTIMIZER_S_SERIES = 0x0082
DEVICE_EVENT = 0x0300


class OutSeq:
    """Debugging sequence number of the messages written."""

    out = 0


# functions with no arguments
NO_ARGUMENTS = frozenset(
    {
        se.commands.PROT_RESP_ACK,
        se.commands.PROT_RESP_NACK,
        se.commands.PROT_CMD_MISC_GET_VER,
        se.commands.PROT_CMD_MISC_GET_TYPE,
        se.commands.PROT_CMD_SERVER_GET_GMT,
        se.commands.PROT_CMD_SERVER_GET_NAME,
        se.commands.PROT_CMD_POLESTAR_GET_STATUS,
        se.commands.PROT_CMD_POLESTAR_MASTER_GRANT,
        se.commands.PROT_RESP_POLESTAR_MASTER_GRANT_ACK,
    }
)


def parse_data(function: int, data: bytes) -> Any:
    """
    Decode the payload of a protocol message.

    Functions without arguments, and functions with no known parser, are
    returned as a hex string of their data. Unknown functions are logged.

    Args:
        function: The function code of the message.
        data: The payload bytes of the message.

    Returns:
        The decoded payload, a dict for most functions, or a hex string.
    """
    name = se.commands.code2function.get(function, "unknown function")
    if function in NO_ARGUMENTS:
        parsed: str | dict[str, Any] = data.hex()
    elif function in DATA_PARSERS:
        parsed = DATA_PARSERS[function](data)
    else:
        logger.info("No parser for %s (0x%04x)", name, function)
        return data.hex()
    logger.debug("Parsed %s (0x%04x)", name, function)
    return parsed


def parse_energy_stats(data: bytes) -> dict[str, Any]:
    """
    Decode energy statistics: today, month, year, total energy, and time.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "Eday", "Emon", "Eyear" and "Etot" energies, and the
        "Time1" time as a string.
    """
    (eday, emon, eyear, etot, time1) = struct.unpack("<ffffL", data[0:20])
    return {
        "Eday": eday,
        "Emon": emon,
        "Eyear": eyear,
        "Etot": etot,
        "Time1": format_date_time(time1),
    }


def parse_param(data: bytes) -> dict[str, Any]:
    """
    Decode a single 16-bit little-endian parameter.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "param".
    """
    param = struct.unpack("<H", data)[0]
    logger.data("param:     %04x", param)
    return {"param": param}


def parse_version(data: bytes) -> dict[str, Any]:
    """
    Decode a version as a "major.minor" string with 4-digit parts.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "version" string.
    """
    (major, minor) = struct.unpack("<HH", data[0:4])
    version = f"{major:04d}.{minor:04d}"
    logger.data("version:    %s", version)
    return {"version": version}


def format_param(param: int) -> bytes:
    """
    Pack a 16-bit parameter as little-endian bytes.

    Args:
        param: The parameter to pack.

    Returns:
        The packed bytes.
    """
    return struct.pack("<H", param)


def parse_offset_length(data: bytes) -> dict[str, Any]:
    """
    Decode a 32-bit offset and length, and keep the rest as the data.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "offset" and "length", and the rest of the payload as
        "data".
    """
    (offset, length) = struct.unpack("<LL", data[0:8])
    logger.data("offset:   %08x", offset)
    logger.data("length:   %08x", length)
    return {"offset": offset, "length": length, "data": data[8:]}


def parse_long(data: bytes) -> dict[str, Any]:
    """
    Decode a single 32-bit little-endian parameter.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "param".
    """
    param = struct.unpack("<L", data)[0]
    logger.data("param:     %08x", param)
    return {"param": param}


def format_long(param: int) -> bytes:
    """
    Pack a 32-bit parameter as little-endian bytes.

    Args:
        param: The parameter to pack.

    Returns:
        The packed bytes.
    """
    return struct.pack("<L", param)


def parse_value_type(data: bytes) -> dict[str, Any]:
    """
    Decode a 32-bit value followed by a 16-bit type.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "value" and the "type".
    """
    (value, data_type) = struct.unpack("<LH", data)
    logger.data("value:     %08x", value)
    logger.data("type:      %04x", data_type)
    return {"value": value, "type": data_type}


def format_value_type(value: int, data_type: int) -> bytes:
    """
    Pack a value and a data type as little-endian bytes.

    Args:
        value: The value to pack.
        data_type: The data type to pack.

    Returns:
        The packed bytes.
    """
    return struct.pack("<LH", value, data_type)


def parse_param_value(data: bytes) -> dict[str, Any]:
    """
    Decode a 16-bit parameter followed by a 32-bit value.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "param" and the "value".
    """
    (param, value) = struct.unpack("<HL", data)
    logger.data("param:     %04x", param)
    logger.data("value:     %08x", value)
    return {"param": param, "value": value}


def format_param_value(param: int, value: int) -> bytes:
    """
    Pack a 16-bit parameter and a 32-bit value as little-endian bytes.

    Args:
        param: The parameter to pack.
        value: The value to pack.

    Returns:
        The packed bytes.
    """
    return struct.pack("<HL", param, value)


def parse_time(data: bytes) -> dict[str, Any]:
    """
    Decode a Unix time and a signed time zone offset in seconds.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "time" and the "tz" offset.
    """
    (time_value, tz_offset) = struct.unpack("<Ll", data)
    logger.data("time:      %s", time.asctime(time.gmtime(time_value)))
    logger.data("tz:        UTC%+d", tz_offset / 60 / 60)
    return {"time": time_value, "tz": tz_offset}


def format_time(time_value: int, tz_offset: int) -> bytes:
    """
    Pack a Unix time and a signed time zone offset as bytes.

    Args:
        time_value: The Unix time to pack.
        tz_offset: The time zone offset in seconds to pack.

    Returns:
        The packed bytes.
    """
    return struct.pack("<Ll", time_value, tz_offset)


def parse_status(data: bytes) -> dict[str, Any]:
    """
    Log the status data as a hex dump, and return a status of 0.

    The status is not decoded yet, so the result is always 0. It is believed
    to be seven unsigned 16 bit values (struct format "<HHHHHHH").

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with a "status" of 0.
    """
    for line in se.logutils.format_data(data):
        logger.data(line)
    return {"status": 0}


def parse_device_data(data: bytes) -> dict[str, Any]:
    """
    Parse the devices in the payload of a performance data message.

    Each device has an 8-byte header with its type, ID and length. Inverters,
    optimizers and events are grouped under their own keys. Any other device
    is parsed by ParseDevice and merged into the result.

    Returns:
        A dict with "inverters", "optimizers" and "events" keys, and the
        attributes of any other devices.
    """
    dev_hdr_len = 8
    inv_dict: dict[str, Any] = {}
    opt_dict: dict[str, Any] = {}
    event_dict: dict[str, Any] = {}
    # Add a master dictionary, to store anything parsed by ParseDevice,
    # indexed by the `dev_type`
    devs_dict: dict[str, Any] = {}

    data_ptr = 0
    while data_ptr < len(data):
        # device header
        (se_type, se_id, dev_len) = struct.unpack(
            "<HLH", data[data_ptr : data_ptr + dev_hdr_len]
        )
        se_id = parse_id(se_id)
        data_ptr += dev_hdr_len
        # device data
        if se_type == DEVICE_OPTIMIZER_P_SERIES_V1:
            opt_dict[se_id] = parse_optimizer_p_series_v1_data(
                se_id, OPT_ITEMS, data[data_ptr : data_ptr + dev_len]
            )
            log_device(
                "optimizer:     ", se_type, se_id, dev_len, opt_dict[se_id]
            )
        elif se_type == DEVICE_OPTIMIZER_P_SERIES_V2:
            opt_dict[se_id] = parse_optimizer_p_series_v2_data(
                se_id, OPT_ITEMS, data[data_ptr : data_ptr + dev_len]
            )
            log_device(
                "optimizer:     ", se_type, se_id, dev_len, opt_dict[se_id]
            )
        elif se_type == DEVICE_OPTIMIZER_S_SERIES:
            opt_dict[se_id] = parse_optimizer_s_series_data(
                se_id, OPT_ITEMS, data[data_ptr : data_ptr + dev_len]
            )
            log_device(
                "optimizer:     ", se_type, se_id, dev_len, opt_dict[se_id]
            )
        elif se_type == DEVICE_INVERTER:
            inv_dict[se_id] = parse_inverter_data(
                se_id, INV_ITEMS, data[data_ptr : data_ptr + dev_len]
            )
            log_device(
                "inverter:     ", se_type, se_id, dev_len, inv_dict[se_id]
            )
        elif se_type == DEVICE_INVERTER_3PH:
            inv_dict[se_id] = parse_inverter_3ph_data(
                se_id, INV_3PH_ITEMS, data[data_ptr : data_ptr + dev_len]
            )
            log_device(
                "inverter:     ", se_type, se_id, dev_len, inv_dict[se_id]
            )
        elif se_type == DEVICE_EVENT:
            event_dict[se_id] = parse_event_data(
                se_id, EVENT_ITEMS, data[data_ptr : data_ptr + dev_len]
            )
            log_device(
                "event:         ", se_type, se_id, dev_len, event_dict[se_id]
            )
        else:  # unknown device type, or one that ParseDevice can handle
            # ParseDevice does not explore by default, which would give
            # excessively long, mostly useless parse results for unknown
            # device types.
            parsed_device = ParseDevice(
                data[data_ptr - dev_hdr_len : data_ptr + dev_len]
            )
            # Add the new device attributes (wrapped in a dictionary of
            # appropriate identifiers) to the dictionary of devices
            merge_update(devs_dict, parsed_device.wrap_in_ids())
            log_device(
                f"{parsed_device.dev_type}: ",
                se_type,
                se_id,
                dev_len,
                parsed_device.wrap_in_ids(),
            )

        data_ptr += dev_len
    # Lazy way out: embed the pre-existing dictionaries into devsDict
    devs_dict["inverters"] = inv_dict
    devs_dict["optimizers"] = opt_dict
    devs_dict["events"] = event_dict

    return devs_dict


# the parser of the data of each function, which are all defined above
DATA_PARSERS: dict[int, Callable[[bytes], dict[str, Any]]] = {
    se.commands.PROT_CMD_SERVER_POST_DATA: parse_device_data,
    se.commands.PROT_RESP_POLESTAR_GET_STATUS: parse_status,
    se.commands.PROT_CMD_PARAMS_GET_SINGLE: parse_param,
    se.commands.PROT_CMD_UPGRADE_START: parse_param,
    se.commands.PROT_CMD_MISC_RESET: parse_value_type,
    se.commands.PROT_RESP_PARAMS_SINGLE: parse_value_type,
    se.commands.PROT_RESP_MISC_GET_VER: parse_version,
    se.commands.PROT_CMD_PARAMS_SET_SINGLE: parse_param_value,
    se.commands.PROT_CMD_UPGRADE_WRITE: parse_offset_length,
    se.commands.PROT_RESP_UPGRADE_SIZE: parse_long,
    se.commands.PROT_RESP_MISC_GET_TYPE: parse_param,
    se.commands.PROT_RESP_SERVER_GMT: parse_time,
    se.commands.PROT_RESP_POLESTAR_GET_ENERGY_STATISTICS_STATUS: parse_energy_stats,
}


def parse_event_data(
    se_id: str, event_items: list[str], dev_data: bytes
) -> dict[str, Any]:
    """
    Decode the data of a wake or sleep event device.

    Args:
        se_id: The ID of the device.
        event_items: The names of the data items of an event.
        dev_data: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see dev_data_dict.
    """
    # unpack data and map to items
    se_event_data = [
        struct.unpack(EVENT_IN_FMT, dev_data[:EVENT_IN_FMT_LEN])[i]
        for i in EVENT_IDX
    ]
    se_event_data[2] = format_date_time(se_event_data[2])
    if se_event_data[1] == 0:
        se_event_data[3] = format_date_time(se_event_data[3])
    else:
        se_event_data[4] = format_date_time(se_event_data[4])
    return dev_data_dict(se_id, event_items, se_event_data)


def parse_inverter_data(
    se_id: str, inv_items: list[str], dev_data: bytes
) -> dict[str, Any]:
    """
    Decode the data of a single phase inverter.

    Args:
        se_id: The ID of the device.
        inv_items: The names of the data items of an inverter.
        dev_data: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see dev_data_dict.
    """
    # unpack data and map to items
    se_inv_data = [
        struct.unpack(INV_IN_FMT, dev_data[:INV_IN_FMT_LEN])[i] for i in INV_IDX
    ]
    return dev_data_dict(se_id, inv_items, se_inv_data)


def parse_inverter_3ph_data(
    se_id: str, inv_items: list[str], dev_data: bytes
) -> dict[str, Any]:
    """
    Decode the data of a three phase inverter.

    Args:
        se_id: The ID of the device.
        inv_items: The names of the data items of a three phase inverter.
        dev_data: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see dev_data_dict.
    """
    # unpack data and map to items
    se_inv_data = [
        struct.unpack(INV_3PH_IN_FMT, dev_data[:INV_3PH_IN_FMT_LEN])[i]
        for i in INV_3PH_IDX
    ]
    return dev_data_dict(se_id, inv_items, se_inv_data)


def parse_optimizer_p_series_v1_data(
    se_id: str, opt_items: list[str], dev_data: bytes
) -> dict[str, Any]:
    """
    Decode the data of a P-series optimizer in the first format.

    Args:
        se_id: The ID of the device.
        opt_items: The names of the data items of an optimizer.
        dev_data: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see dev_data_dict.
    """
    # unpack data and map to items
    se_opt_data = [
        struct.unpack(OPT_IN_FMT, dev_data[:OPT_IN_FMT_LEN])[i] for i in OPT_IDX
    ]
    se_opt_data[1] = parse_id(se_opt_data[1])
    return dev_data_dict(se_id, opt_items, se_opt_data)


def parse_optimizer_p_series_v2_data(
    se_id: str, opt_items: list[str], dev_data: bytes
) -> dict[str, Any]:
    """
    Decode the data of a P-series optimizer in the second format.

    Args:
        se_id: The ID of the device.
        opt_items: The names of the data items of an optimizer.
        dev_data: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see dev_data_dict.
    """
    data = bytearray()
    data.extend(dev_data)
    (time_stamp, uptime) = struct.unpack("<LH", dev_data[0:6])
    vpan = 0.125 * (data[6] | ((data[7] & 0x03) << 8))
    vopt = 0.125 * (data[7] >> 2 | ((data[8] & 0x0F) << 6))
    imod = 0.00625 * (data[9] << 4 | (data[8] >> 4 & 0xF))
    eday = 0.25 * (data[11] << 8 | data[10])
    temp = 2.0 * struct.unpack("<b", dev_data[12:13])[0]
    # Don't have an inverter ID in the data, substitute 0
    return dev_data_dict(
        se_id, opt_items, [time_stamp, 0, uptime, vpan, vopt, imod, eday, temp]
    )


def parse_optimizer_s_series_data(
    se_id: str, opt_items: list[str], dev_data: bytes
) -> dict[str, Any]:
    """
    Decode S-series (such as S440) optimizer data.

    These have no energy or temperature.

    Args:
        se_id: The ID of the device.
        opt_items: The names of the data items of an optimizer.
        dev_data: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see dev_data_dict.
    """
    data = bytearray()
    data.extend(dev_data)
    (time_stamp, uptime) = struct.unpack("<LH", dev_data[0:6])
    vpan = 0.125 * (data[6] | ((data[7] & 0x03) << 8))
    vopt = 0.125 * (data[7] >> 2 | ((data[8] & 0x0F) << 6))
    imod = 0.00625 * (data[9] << 4 | (data[8] >> 4 & 0xF))
    # we don't have those fields
    eday = 0
    temp = 0
    # Don't have an inverter ID in the data, substitute 0
    return dev_data_dict(
        se_id, opt_items, [time_stamp, 0, uptime, vpan, vopt, imod, eday, temp]
    )


def dev_data_dict(
    se_id: str, item_names: list[str], item_values: list[Any]
) -> dict[str, Any]:
    """
    Build the dict of a device's data items.

    The first value is a timestamp, which is split into "Date" and "Time".
    An invalid timestamp gives "invalid" for both.

    Args:
        se_id: The ID of the device.
        item_names: The names of the data items, the first three of which are
            not used as the first value is the timestamp.
        item_values: The values of the data items, the timestamp first.

    Returns:
        A dict with the "Date", "Time" and "ID" of the device, and each of the
        other data items by its name.
    """
    dev_dict: dict[str, Any] = {}
    try:
        dev_dict["Date"] = format_date_stamp(item_values[0])
        dev_dict["Time"] = format_time_stamp(item_values[0])
    except (OverflowError, OSError, TypeError, ValueError) as ex:
        logger.info("Invalid timestamp: %s %s", item_values[0], ex)
        dev_dict["Date"] = "invalid"
        dev_dict["Time"] = "invalid"
    dev_dict["ID"] = se_id
    for i in range(3, len(item_names)):
        dev_dict[item_names[i]] = item_values[i - 2]
    return dev_dict


def _json_value(value: Any) -> Any:
    """
    Return the value with every float that is not reported as None.

    NO_VALUE is a float that is not reported, and so are NaN and infinity, which
    are not valid JSON (RFC 8259) either. In JSON, these are all null.

    Args:
        value: The value, which may hold nested dicts, lists and tuples.

    Returns:
        The value, with dicts and lists copied, ready for json.dumps.
    """
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, float) and (
        value == NO_VALUE or not math.isfinite(value)
    ):
        return None
    return value


def write_data(msg_dict: dict[str, Any], out_file: BinaryIO | None) -> None:
    """
    Write a message dict to out_file as one line of sorted, valid JSON.

    A float that is not reported is written as null.
    Nothing is written if out_file is None or empty.
    """
    if out_file:
        OutSeq.out += 1
        msg = json.dumps(_json_value(msg_dict), sort_keys=True, allow_nan=False)
        logger.data(msg)
        out_file.write(msg.encode() + b"\n")
        out_file.flush()


def parse_id(se_id: int) -> str:
    """Return a device ID as uppercase hex, without its extra high bit."""
    return f"{se_id & 0xFF7FFFFF:X}"


def format_date_stamp(time_stamp: float) -> str:
    """
    Format a Unix timestamp as a local date, YYYY-MM-DD.

    Args:
        time_stamp: The Unix timestamp.

    Returns:
        The date as a string.
    """
    return time.strftime("%Y-%m-%d", time.localtime(time_stamp))


def format_time_stamp(time_stamp: float) -> str:
    """
    Format a Unix timestamp as a local time, HH:MM:SS.

    Args:
        time_stamp: The Unix timestamp.

    Returns:
        The time as a string.
    """
    return time.strftime("%H:%M:%S", time.localtime(time_stamp))


def format_date_time(time_stamp: int) -> str:
    """
    Format a Unix timestamp as a local time string, using asctime.

    Args:
        time_stamp: The Unix timestamp.

    Returns:
        The time string, the hex of the packed value if the timestamp is out
        of range, and "invalid" for other bad values.
    """
    try:
        return time.asctime(time.localtime(time_stamp))
    except ValueError:
        return struct.pack("<L", time_stamp).hex()
    except (OverflowError, OSError, TypeError) as ex:
        logger.info("Invalid timestamp: %s %s", time_stamp, ex)
        return "invalid"


def log_device(
    dev_type: str,
    se_type: int,
    se_id: str,
    dev_len: int,
    dev_data: dict[str, Any],
) -> None:
    """
    Log a header line for a device, then each of its data items.

    Args:
        dev_type: The device type, such as inverter or batteries.
        se_type: The device type code, such as DEVICE_INVERTER.
        se_id: The ID of the device, as formatted by parseId.
        dev_len: The length in bytes of the data of the device.
        dev_data: The dict of the data items of the device.
    """
    logger.data("%s %s type: %04x len: %04x", dev_type, se_id, se_type, dev_len)
    for k, v in dev_data.items():
        logger.data("    %s : %s", k, v)


# Headroom of a scaled limit over the rated power.
RATED_FACTOR = 1.1
# Grid voltage (V) that turns the rated power into the highest 1-phase Iac: the
# lowest voltage worldwide, as the current is highest there.
GRID_VMIN_1P = 183

# The limits that check_values checks against, until set_limits narrows them:
# for an inverter kind, inverter ID (None for the other inverters) to its
# field to Limit table; for the optimizers, the one such table.
limits: dict[str, dict[str | None, dict[str, Limit]]] = {
    kind: {None: table} for kind, table in LIMITS.items() if kind != "optimizer"
}
optimizer_limits = dict(LIMITS["optimizer"])


def _narrowed(
    table: dict[str, Limit],
    bounds: dict[str, tuple[float | None, float | None]],
) -> dict[str, Limit]:
    """Return the table with each bound narrowed to (lo, hi), never widened."""
    narrowed = dict(table)
    for field, (lo, hi) in bounds.items():
        rule = table[field]
        narrowed[field] = rule._replace(
            lo=rule.lo if lo is None else max(rule.lo, lo),
            hi=rule.hi if hi is None else min(rule.hi, hi),
        )
    return narrowed


def _inverter_limits(kind: str, watts: float | None) -> dict[str, Limit]:
    """
    Return the limits of an inverter kind, narrowed by its rated power.

    Pac, Pmax, Pavg and Sac follow the rated power; Eday follows it over 24 h;
    the 1-phase Iac follows it at the lowest grid voltage. The 3-phase Iac is
    not scaled, Sac covers it with the measured voltages.

    A backup-capable unit draws its locked-rotor current (up to 106 A on the
    Home Hub) on motor starts, which the scaled 1-phase Iac limit flags: do not
    give it a rated power, or accept that those frames are flagged.

    Returns:
        A dict of field to Limit, as LIMITS[kind] but narrowed.
    """
    table = LIMITS[kind]
    if watts is None:
        return table
    max_w = RATED_FACTOR * watts
    bounds: dict[str, tuple[float | None, float | None]] = {
        "Pac": (-max_w, max_w),
        "Pmax": (None, max_w),
        "Pavg": (-max_w, max_w),
        "Sac": (None, max_w),
        "Eday": (None, max_w * 24),
    }
    if kind == "inverter":
        bounds["Iac"] = (None, max_w / GRID_VMIN_1P)
    return _narrowed(table, {f: b for f, b in bounds.items() if f in table})


def set_limits(rated_power: RatedPower | None = None) -> None:
    """
    Set the limits, narrowed by the rated power (--rated-power).

    An inverter takes the rated power of its own ID, else the bare one (ID
    None), else no scaling. A frame does not say which inverter an optimizer
    is wired to, so the optimizers take the largest optimizer power of all
    entries, which only scales their Eday, over 24 h.

    Args:
        rated_power: A dict of inverter ID or None to (watts, optimizer watts
            or None). None or {} gives the absolute limits.
    """
    rated_power = rated_power or {}
    limits.clear()
    for kind in ("inverter", "inverter3"):
        limits[kind] = {
            inv_id: _inverter_limits(kind, watts)
            for inv_id, (watts, _opt_watts) in rated_power.items()
        }
        limits[kind].setdefault(None, LIMITS[kind])
    opt_watts = max(
        (opt for _watts, opt in rated_power.values() if opt is not None),
        default=None,
    )
    optimizer = LIMITS["optimizer"]
    if opt_watts is not None:
        bounds: dict[str, tuple[float | None, float | None]] = {
            "Eday": (None, RATED_FACTOR * opt_watts * 24)
        }
        optimizer = _narrowed(optimizer, bounds)
    optimizer_limits.clear()
    optimizer_limits.update(optimizer)


def _out_of_range(value: float, rule: Limit) -> str | None:
    """Return "error", "warning" or None (in range) for a value."""
    if rule.no_value is not None and value == rule.no_value:
        return None
    if not rule.lo <= value <= rule.hi:  # NaN is never within it either
        return "error"
    if rule.warn_lo is not None and value < rule.warn_lo:
        return "warning"
    if rule.warn_hi is not None and value > rule.warn_hi:
        return "warning"
    return None


def check_values(msg_data: dict[str, Any]) -> tuple[list[str], list[str]]:
    """
    Check the decoded device values against the limits (see set_limits).

    Each frame is checked on its own. Fields without a limit, and devices
    without a table (events, and other device types), are not checked. An
    inverter also gets its derived values checked:
    Pavg: The average AC power (W) over the interval, Eac (Wh) / Interval (s).
        Not derived for an interval of 0.
    Sac: The apparent AC power (VA) of a 3-phase inverter, the sum of Vac * Iac
        of the phases. Vac is line to neutral.

    Args:
        msg_data: The dict of the decoded devices, as parseData returns it.

    Returns:
        A tuple of two lists of strings, "kind id field=value", one per value
        out of range: the errors, then the warnings.
    """
    devices = []
    for dev_id, dev in msg_data.get("optimizers", {}).items():
        devices.append(("optimizer", dev_id, dev, optimizer_limits))
    for dev_id, dev in msg_data.get("inverters", {}).items():
        # 3 phase inverters are the only ones with Vac1 (see inv3PhItems)
        kind = "inverter3" if "Vac1" in dev else "inverter"
        rules = limits[kind].get(dev_id, limits[kind][None])
        values = dict(dev)
        if dev.get("Interval") and "Eac" in dev:
            values["Pavg"] = dev["Eac"] * 3600 / dev["Interval"]
        phases = [(f"Vac{p}", f"Iac{p}") for p in (1, 2, 3)]
        if kind == "inverter3" and all(
            v in dev and i in dev for v, i in phases
        ):
            values["Sac"] = sum(dev[v] * dev[i] for v, i in phases)
        devices.append((kind, dev_id, values, rules))
    found: dict[str, list[str]] = {"error": [], "warning": []}
    for kind, dev_id, dev, rules in devices:
        for field, rule in rules.items():
            level = _out_of_range(dev[field], rule) if field in dev else None
            if level is not None:
                found[level].append(f"{kind} {dev_id} {field}={dev[field]}")
    return found["error"], found["warning"]
