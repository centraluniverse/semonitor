"""
SolarEdge data interpretation.

Turns the payload of each protocol message into Python values, and formats
values back into bytes. Parsed device data is written out as JSON lines.
"""

import codecs
import json
import logging
import math
import struct
import time

import se.commands
import se.logutils
from se.datadevices import ParseDevice, merge_update
from se.dataparams import (
    LIMITS,
    eventIdx,
    eventInFmt,
    eventItems,
    inv3PhIdx,
    inv3PhInFmt,
    inv3PhInFmtLen,
    inv3PhItems,
    invIdx,
    invInFmt,
    invInFmtLen,
    invItems,
    optIdx,
    optInFmt,
    optInFmtLen,
    optItems,
)

logger = logging.getLogger(__name__)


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


def parseData(function, data):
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
        parsed = "".join(x.encode("hex") for x in data)
    elif function in DATA_PARSERS:
        parsed = DATA_PARSERS[function](data)
    else:
        logger.info("No parser for %s (0x%04x)", name, function)
        return codecs.encode(data, "hex").decode("ascii")
    logger.debug("Parsed %s (0x%04x)", name, function)
    return parsed


def parseEnergyStats(data):
    """
    Decode energy statistics: today, month, year, total energy, and time.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "Eday", "Emon", "Eyear" and "Etot" energies, and the
        "Time1" time as a string.
    """
    (Eday, Emon, Eyear, Etot, Time1) = struct.unpack("<ffffL", data[0:20])
    return {
        "Eday": Eday,
        "Emon": Emon,
        "Eyear": Eyear,
        "Etot": Etot,
        "Time1": formatDateTime(Time1),
    }


def parseParam(data):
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


def parseVersion(data):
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


def formatParam(param):
    """
    Pack a 16-bit parameter as little-endian bytes.

    Args:
        param: The parameter to pack.

    Returns:
        The packed bytes.
    """
    return struct.pack("<H", param)


def parseOffsetLength(data):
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


def parseLong(data):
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


def formatLong(param):
    """
    Pack a 32-bit parameter as little-endian bytes.

    Args:
        param: The parameter to pack.

    Returns:
        The packed bytes.
    """
    return struct.pack("<L", param)


def parseValueType(data):
    """
    Decode a 32-bit value followed by a 16-bit type.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "value" and the "type".
    """
    (value, dataType) = struct.unpack("<LH", data)
    logger.data("value:     %08x", value)
    logger.data("type:      %04x", dataType)
    return {"value": value, "type": dataType}


def formatValueType(value, dataType):
    """
    Pack a value and a data type as little-endian bytes.

    Args:
        value: The value to pack.
        dataType: The data type to pack.

    Returns:
        The packed bytes.
    """
    return struct.pack("<HL", value, dataType)


def parseParamValue(data):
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


def formatParamValue(param, value):
    """
    Pack a 16-bit parameter and a 32-bit value as little-endian bytes.

    Args:
        param: The parameter to pack.
        value: The value to pack.

    Returns:
        The packed bytes.
    """
    return struct.pack("<HL", param, value)


def parseTime(data):
    """
    Decode a Unix time and a signed time zone offset in seconds.

    Args:
        data: The payload bytes of the message.

    Returns:
        A dict with the "time" and the "tz" offset.
    """
    (timeValue, tzOffset) = struct.unpack("<Ll", data)
    logger.data("time:      %s", time.asctime(time.gmtime(timeValue)))
    logger.data("tz:        UTC%+d", tzOffset / 60 / 60)
    return {"time": timeValue, "tz": tzOffset}


def formatTime(timeValue, tzOffset):
    """
    Pack a Unix time and a signed time zone offset as bytes.

    Args:
        timeValue: The Unix time to pack.
        tzOffset: The time zone offset in seconds to pack.

    Returns:
        The packed bytes.
    """
    return struct.pack("<Ll", timeValue, tzOffset)


def parseStatus(data):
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


def parseDeviceData(data):
    """
    Parse the devices in the payload of a performance data message.

    Each device has an 8-byte header with its type, ID and length. Inverters,
    optimizers and events are grouped under their own keys. Any other device
    is parsed by ParseDevice and merged into the result.

    Returns:
        A dict with "inverters", "optimizers" and "events" keys, and the
        attributes of any other devices.
    """
    devHdrLen = 8
    invDict = {}
    optDict = {}
    eventDict = {}
    # Add a master dictionary, to store anything parsed by ParseDevice,
    # indexed by the `devType`
    devsDict = {}

    dataPtr = 0
    while dataPtr < len(data):
        # device header
        (seType, seId, devLen) = struct.unpack(
            "<HLH", data[dataPtr : dataPtr + devHdrLen]
        )
        seId = parseId(seId)
        dataPtr += devHdrLen
        # device data
        if seType == DEVICE_OPTIMIZER_P_SERIES_V1:
            optDict[seId] = parsePSeriesV1OptData(
                seId, optItems, data[dataPtr : dataPtr + devLen]
            )
            logDevice("optimizer:     ", seType, seId, devLen, optDict[seId])
        elif seType == DEVICE_OPTIMIZER_P_SERIES_V2:
            optDict[seId] = parsePSeriesV2OptData(
                seId, optItems, data[dataPtr : dataPtr + devLen]
            )
            logDevice("optimizer:     ", seType, seId, devLen, optDict[seId])
        elif seType == DEVICE_OPTIMIZER_S_SERIES:
            optDict[seId] = parseSSeriesOptData(
                seId, optItems, data[dataPtr : dataPtr + devLen]
            )
            logDevice("optimizer:     ", seType, seId, devLen, optDict[seId])
        elif seType == DEVICE_INVERTER:
            invDict[seId] = parseInverterData(
                seId, invItems, data[dataPtr : dataPtr + devLen]
            )
            # Correct odd case where SolarEdge inverter sends NaN value in
            # opposite byte order to all other float values i.e. SolarEdge sends
            # b'\xff\xff\x7f\xff' which in little endian format unpacks as
            # -3.402... * 10 ** 38 but b'\xff\x7f\xff\xff' unpacks as NaN, which
            # is the "correct" value when this byte pattern is seen.
            if invDict[seId]["Pmax"] < -3 * 10**38:
                invDict[seId]["Pmax"] = float("nan")
            logDevice("inverter:     ", seType, seId, devLen, invDict[seId])
        elif seType == DEVICE_INVERTER_3PH:
            invDict[seId] = parseInverter3PhData(
                seId, inv3PhItems, data[dataPtr : dataPtr + devLen]
            )
            logDevice("inverter:     ", seType, seId, devLen, invDict[seId])
        elif seType == DEVICE_EVENT:
            eventDict[seId] = parseEventData(
                seId, eventItems, data[dataPtr : dataPtr + devLen]
            )
            logDevice("event:         ", seType, seId, devLen, eventDict[seId])
        else:  # unknown device type, or one that ParseDevice can handle
            # In production, set explorer to False to prevent excessively long,
            # mostly useless parse results for unknown device types.
            parsedDevice = ParseDevice(
                data[dataPtr - devHdrLen : dataPtr + devLen], explorer=False
            )
            # Add the new device attributes (wrapped in a dictionary of
            # appropriate identifiers) to the dictionary of devices
            merge_update(devsDict, parsedDevice.wrap_in_ids())
            logDevice(
                f"{parsedDevice.devType}: ",
                seType,
                seId,
                devLen,
                parsedDevice.wrap_in_ids(),
            )

        dataPtr += devLen
    # A bit of a lazy way out, embed the pre-existing dictionaries into devsDict
    devsDict["inverters"] = invDict
    devsDict["optimizers"] = optDict
    devsDict["events"] = eventDict

    return devsDict


# the parser of the data of each function, which are all defined above
DATA_PARSERS = {
    se.commands.PROT_CMD_SERVER_POST_DATA: parseDeviceData,
    se.commands.PROT_RESP_POLESTAR_GET_STATUS: parseStatus,
    se.commands.PROT_CMD_PARAMS_GET_SINGLE: parseParam,
    se.commands.PROT_CMD_UPGRADE_START: parseParam,
    se.commands.PROT_CMD_MISC_RESET: parseValueType,
    se.commands.PROT_RESP_PARAMS_SINGLE: parseValueType,
    se.commands.PROT_RESP_MISC_GET_VER: parseVersion,
    se.commands.PROT_CMD_PARAMS_SET_SINGLE: parseParamValue,
    se.commands.PROT_CMD_UPGRADE_WRITE: parseOffsetLength,
    se.commands.PROT_RESP_UPGRADE_SIZE: parseLong,
    se.commands.PROT_RESP_MISC_GET_TYPE: parseParam,
    se.commands.PROT_RESP_SERVER_GMT: parseTime,
    se.commands.PROT_RESP_POLESTAR_GET_ENERGY_STATISTICS_STATUS: parseEnergyStats,
}


def parseEventData(seId, eventItems, devData):
    """
    Decode the data of a wake or sleep event device.

    Args:
        seId: The ID of the device.
        eventItems: The names of the data items of an event.
        devData: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see devDataDict.
    """
    # unpack data and map to items
    seEventData = [
        struct.unpack(eventInFmt, devData[:invInFmtLen])[i] for i in eventIdx
    ]
    seEventData[2] = formatDateTime(seEventData[2])
    if seEventData[1] == 0:
        seEventData[3] = formatDateTime(seEventData[3])
    else:
        seEventData[4] = formatDateTime(seEventData[4])
    return devDataDict(seId, eventItems, seEventData)


def parseInverterData(seId, invItems, devData):
    """
    Decode the data of a single phase inverter.

    Args:
        seId: The ID of the device.
        invItems: The names of the data items of an inverter.
        devData: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see devDataDict.
    """
    # unpack data and map to items
    seInvData = [
        struct.unpack(invInFmt, devData[:invInFmtLen])[i] for i in invIdx
    ]
    return devDataDict(seId, invItems, seInvData)


def parseInverter3PhData(seId, invItems, devData):
    """
    Decode the data of a three phase inverter.

    Args:
        seId: The ID of the device.
        invItems: The names of the data items of a three phase inverter.
        devData: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see devDataDict.
    """
    # unpack data and map to items
    seInvData = [
        struct.unpack(inv3PhInFmt, devData[:inv3PhInFmtLen])[i]
        for i in inv3PhIdx
    ]
    return devDataDict(seId, invItems, seInvData)


def parsePSeriesV1OptData(seId, optItems, devData):
    """
    Decode the data of a P-series optimizer in the first format.

    Args:
        seId: The ID of the device.
        optItems: The names of the data items of an optimizer.
        devData: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see devDataDict.
    """
    # unpack data and map to items
    seOptData = [
        struct.unpack(optInFmt, devData[:optInFmtLen])[i] for i in optIdx
    ]
    seOptData[1] = parseId(seOptData[1])
    return devDataDict(seId, optItems, seOptData)


def parsePSeriesV2OptData(seId, optItems, devData):
    """
    Decode the data of a P-series optimizer in the second format.

    Args:
        seId: The ID of the device.
        optItems: The names of the data items of an optimizer.
        devData: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see devDataDict.
    """
    data = bytearray()
    data.extend(devData)
    (timeStamp, uptime) = struct.unpack("<LH", devData[0:6])
    vpan = 0.125 * (data[6] | (data[7] << 8 & 0x300))
    vopt = 0.125 * (data[7] >> 2 | (data[8] << 6 & 0x3C0))
    imod = 0.00625 * (data[9] << 4 | (data[8] >> 4 & 0xF))
    eday = 0.25 * (data[11] << 8 | data[10])
    temp = 2.0 * struct.unpack("<b", devData[12:13])[0]
    # Don't have an inverter ID in the data, substitute 0
    return devDataDict(
        seId, optItems, [timeStamp, 0, uptime, vpan, vopt, imod, eday, temp]
    )


def parseSSeriesOptData(seId, optItems, devData):
    """
    Decode S-series (such as S440) optimizer data.

    These have no energy or temperature.

    Args:
        seId: The ID of the device.
        optItems: The names of the data items of an optimizer.
        devData: The bytes of the data of the device.

    Returns:
        The dict of the data items of the device, see devDataDict.
    """
    data = bytearray()
    data.extend(devData)
    (timeStamp, uptime) = struct.unpack("<LH", devData[0:6])
    vpan = 0.125 * (data[6] | (data[7] << 8 & 0x300))
    vopt = 0.125 * (data[7] >> 2 | (data[8] << 6 & 0x3C0))
    imod = 0.00625 * (data[9] << 4 | (data[8] >> 4 & 0xF))
    # we don't have those fields
    eday = 0
    temp = 0
    # Don't have an inverter ID in the data, substitute 0
    return devDataDict(
        seId, optItems, [timeStamp, 0, uptime, vpan, vopt, imod, eday, temp]
    )


def devDataDict(seId, itemNames, itemValues):
    """
    Build the dict of a device's data items.

    The first value is a timestamp, which is split into "Date" and "Time".
    An invalid timestamp gives "invalid" for both.

    Args:
        seId: The ID of the device.
        itemNames: The names of the data items, the first three of which are
            not used as the first value is the timestamp.
        itemValues: The values of the data items, the timestamp first.

    Returns:
        A dict with the "Date", "Time" and "ID" of the device, and each of the
        other data items by its name.
    """
    devDict = {}
    try:
        devDict["Date"] = formatDateStamp(itemValues[0])
        devDict["Time"] = formatTimeStamp(itemValues[0])
    except (OverflowError, OSError, TypeError, ValueError) as ex:
        logger.info("Invalid timestamp: %s %s", itemValues[0], ex)
        devDict["Date"] = "invalid"
        devDict["Time"] = "invalid"
    devDict["ID"] = seId
    for i in range(3, len(itemNames)):
        devDict[itemNames[i]] = itemValues[i - 2]
    return devDict


def writeData(msgDict, outFile):
    """
    Write a message dict to outFile as one line of sorted JSON.

    Nothing is written if outFile is None or empty.
    """
    if outFile:
        OutSeq.out += 1
        msg = json.dumps(msgDict, sort_keys=True)
        logger.data(msg)
        outFile.write(msg.encode("latin-1") + b"\n")
        outFile.flush()


def parseId(seId):
    """Return a device ID as uppercase hex, without its extra high bit."""
    return ("%x" % (seId & 0xFF7FFFFF)).upper()


def formatDateStamp(timeStamp):
    """
    Format a Unix timestamp as a local date, YYYY-MM-DD.

    Args:
        timeStamp: The Unix timestamp.

    Returns:
        The date as a string.
    """
    return time.strftime("%Y-%m-%d", time.localtime(timeStamp))


def formatTimeStamp(timeStamp):
    """
    Format a Unix timestamp as a local time, HH:MM:SS.

    Args:
        timeStamp: The Unix timestamp.

    Returns:
        The time as a string.
    """
    return time.strftime("%H:%M:%S", time.localtime(timeStamp))


def formatDateTime(timeStamp):
    """
    Format a Unix timestamp as a local time string, using asctime.

    Args:
        timeStamp: The Unix timestamp.

    Returns:
        The time string, the hex of the packed value if the timestamp is out
        of range, and "invalid" for other bad values.
    """
    try:
        return time.asctime(time.localtime(timeStamp))
    except ValueError:
        return "".join(x.encode("hex") for x in struct.pack("<L", timeStamp))
    except (OverflowError, OSError, TypeError) as ex:
        logger.info("Invalid timestamp: %s %s", timeStamp, ex)
        return "invalid"


def logDevice(devType, seType, seId, devLen, devData):
    """
    Log a header line for a device, then each of its data items.

    Args:
        devType: The device type, such as inverter or batteries.
        seType: The device type code, such as DEVICE_INVERTER.
        seId: The ID of the device, as formatted by parseId.
        devLen: The length in bytes of the data of the device.
        devData: The dict of the data items of the device.
    """
    logger.data("%s %s type: %04x len: %04x", devType, seId, seType, devLen)
    for k, v in devData.items():
        logger.data("    %s : %s", k, v)


# Headroom of a scaled limit over the rated power.
RATED_FACTOR = 1.1
# Grid voltage (V) that turns the rated power into the highest 1-phase Iac: the
# lowest voltage worldwide, as the current is highest there.
GRID_VMIN_1P = 183

# The limits that check_values checks against: device kind ("inverter",
# "inverter3" or "optimizer"), then inverter ID (None for every other one, and
# for every optimizer), then field, to its Limit. The absolute limits, until
# set_limits narrows them at startup.
limits = {kind: {None: table} for kind, table in LIMITS.items()}


def _narrowed(table, bounds):
    """Return the table with each bound narrowed to (lo, hi), never widened."""
    narrowed = dict(table)
    for field, (lo, hi) in bounds.items():
        rule = table[field]
        narrowed[field] = rule._replace(
            lo=rule.lo if lo is None else max(rule.lo, lo),
            hi=rule.hi if hi is None else min(rule.hi, hi),
        )
    return narrowed


def _inverter_limits(kind, watts):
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
    bounds = {
        "Pac": (-max_w, max_w),
        "Pmax": (None, max_w),
        "Pavg": (-max_w, max_w),
        "Sac": (None, max_w),
        "Eday": (None, max_w * 24),
    }
    if kind == "inverter":
        bounds["Iac"] = (None, max_w / GRID_VMIN_1P)
    return _narrowed(table, {f: b for f, b in bounds.items() if f in table})


def set_limits(rated_power=None):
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
        bounds = {"Eday": (None, RATED_FACTOR * opt_watts * 24)}
        optimizer = _narrowed(optimizer, bounds)
    limits["optimizer"] = {None: optimizer}


def _out_of_range(value, rule):
    """Return "error", "warning" or None (in range) for a value."""
    if math.isnan(value):
        return None if rule.nan_ok else "error"
    if rule.no_value is not None and value == rule.no_value:
        return None
    if not rule.lo <= value <= rule.hi:
        return "error"
    if rule.warn_lo is not None and value < rule.warn_lo:
        return "warning"
    if rule.warn_hi is not None and value > rule.warn_hi:
        return "warning"
    return None


def check_values(msg_data):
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
        devices.append(("optimizer", dev_id, dev, limits["optimizer"][None]))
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
    found = {"error": [], "warning": []}
    for kind, dev_id, dev, rules in devices:
        for field, rule in rules.items():
            level = _out_of_range(dev[field], rule) if field in dev else None
            if level is not None:
                found[level].append(f"{kind} {dev_id} {field}={dev[field]}")
    return found["error"], found["warning"]
