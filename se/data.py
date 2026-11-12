"""
SolarEdge data interpretation.

Turns the payload of each protocol message into Python values, and formats
values back into bytes. Parsed device data is written out as JSON lines.
"""

import codecs
import json
import struct
import time
from typing import TYPE_CHECKING, Any, BinaryIO

import se.commands
import se.logutils
from se.datadevices import ParseDevice, merge_update
from se.dataparams import (
    EVENT_IDX,
    EVENT_IN_FMT,
    EVENT_ITEMS,
    INV_3PH_IDX,
    INV_3PH_IN_FMT,
    INV_3PH_IN_FMT_LEN,
    INV_3PH_ITEMS,
    INV_IDX,
    INV_IN_FMT,
    INV_IN_FMT_LEN,
    INV_ITEMS,
    OPT_IDX,
    OPT_IN_FMT,
    OPT_IN_FMT_LEN,
    OPT_ITEMS,
)

if TYPE_CHECKING:
    from collections.abc import Callable

logger = se.logutils.get_logger(__name__)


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
        parsed: str | dict[str, Any] = "".join(x.encode("hex") for x in data)  # type: ignore[attr-defined]  # only python 2 has it
    elif function in DATA_PARSERS:
        parsed = DATA_PARSERS[function](data)
    else:
        logger.info("No parser for %s (0x%04x)", name, function)
        return codecs.encode(data, "hex").decode("ascii")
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
    return struct.pack("<HL", value, data_type)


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
            # Correct odd case where SolarEdge inverter sends NaN value in
            # opposite byte order to all other float values i.e. SolarEdge sends
            # b'\xff\xff\x7f\xff' which in little endian format unpacks as
            # -3.402... * 10 ** 38 but b'\xff\x7f\xff\xff' unpacks as NaN, which
            # is the "correct" value when this byte pattern is seen.
            if inv_dict[se_id]["Pmax"] < -3 * 10**38:
                inv_dict[se_id]["Pmax"] = float("nan")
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
            # In production, set explorer to False to prevent excessively long,
            # mostly useless parse results for unknown device types.
            parsed_device = ParseDevice(
                data[data_ptr - dev_hdr_len : data_ptr + dev_len],
                explorer=False,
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
        struct.unpack(EVENT_IN_FMT, dev_data[:INV_IN_FMT_LEN])[i]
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
    vpan = 0.125 * (data[6] | (data[7] << 8 & 0x300))
    vopt = 0.125 * (data[7] >> 2 | (data[8] << 6 & 0x3C0))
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
    vpan = 0.125 * (data[6] | (data[7] << 8 & 0x300))
    vopt = 0.125 * (data[7] >> 2 | (data[8] << 6 & 0x3C0))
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


def write_data(msg_dict: dict[str, Any], out_file: BinaryIO | None) -> None:
    """
    Write a message dict to out_file as one line of sorted JSON.

    Nothing is written if out_file is None or empty.
    """
    if out_file:
        OutSeq.out += 1
        msg = json.dumps(msg_dict, sort_keys=True)
        logger.data(msg)
        out_file.write(msg.encode("latin-1") + b"\n")
        out_file.flush()


def parse_id(se_id: int) -> str:
    """Return a device ID as uppercase hex, without its extra high bit."""
    return ("%x" % (se_id & 0xFF7FFFFF)).upper()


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
        return "".join(x.encode("hex") for x in struct.pack("<L", time_stamp))  # type: ignore[attr-defined]  # idem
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
