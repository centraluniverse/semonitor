# SolarEdge data interpretation

import codecs
import json
import struct
import time
from typing import TYPE_CHECKING, Any, BinaryIO

import se.commands
import se.logutils
from se.datadevices import ParseDevice, merge_update
from se.dataparams import (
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


# parse the message data
def parseData(function: int, data: bytes) -> Any:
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


def parseEnergyStats(data: bytes) -> dict[str, Any]:
    (Eday, Emon, Eyear, Etot, Time1) = struct.unpack("<ffffL", data[0:20])
    return {
        "Eday": Eday,
        "Emon": Emon,
        "Eyear": Eyear,
        "Etot": Etot,
        "Time1": formatDateTime(Time1),
    }


def parseParam(data: bytes) -> dict[str, Any]:
    param = struct.unpack("<H", data)[0]
    logger.data("param:     %04x", param)
    return {"param": param}


def parseVersion(data: bytes) -> dict[str, Any]:
    (major, minor) = struct.unpack("<HH", data[0:4])
    version = f"{major:04d}.{minor:04d}"
    logger.data("version:    %s", version)
    return {"version": version}


def formatParam(param: int) -> bytes:
    return struct.pack("<H", param)


def parseOffsetLength(data: bytes) -> dict[str, Any]:
    (offset, length) = struct.unpack("<LL", data[0:8])
    logger.data("offset:   %08x", offset)
    logger.data("length:   %08x", length)
    return {"offset": offset, "length": length, "data": data[8:]}


def parseLong(data: bytes) -> dict[str, Any]:
    param = struct.unpack("<L", data)[0]
    logger.data("param:     %08x", param)
    return {"param": param}


def formatLong(param: int) -> bytes:
    return struct.pack("<L", param)


def parseValueType(data: bytes) -> dict[str, Any]:
    (value, dataType) = struct.unpack("<LH", data)
    logger.data("value:     %08x", value)
    logger.data("type:      %04x", dataType)
    return {"value": value, "type": dataType}


def formatValueType(value: int, dataType: int) -> bytes:
    return struct.pack("<HL", value, dataType)


def parseParamValue(data: bytes) -> dict[str, Any]:
    (param, value) = struct.unpack("<HL", data)
    logger.data("param:     %04x", param)
    logger.data("value:     %08x", value)
    return {"param": param, "value": value}


def formatParamValue(param: int, value: int) -> bytes:
    return struct.pack("<HL", param, value)


def parseTime(data: bytes) -> dict[str, Any]:
    (timeValue, tzOffset) = struct.unpack("<Ll", data)
    logger.data("time:      %s", time.asctime(time.gmtime(timeValue)))
    logger.data("tz:        UTC%+d", tzOffset / 60 / 60)
    return {"time": timeValue, "tz": tzOffset}


def formatTime(timeValue: int, tzOffset: int) -> bytes:
    return struct.pack("<Ll", timeValue, tzOffset)


# parse status data
def parseStatus(data: bytes) -> dict[str, Any]:
    #    if len(data) > 0:
    #        status = struct.unpack("<HHHHHHH", data)
    #        logger.data("status", "%d "*len(status) % status)
    #    return {"status": status}
    for line in se.logutils.format_data(data):
        logger.data(line)
    return {"status": 0}


# parse device data
def parseDeviceData(data: bytes) -> dict[str, Any]:
    devHdrLen = 8
    invDict: dict[str, Any] = {}
    optDict: dict[str, Any] = {}
    eventDict: dict[str, Any] = {}
    # Add a master dictionary, to store anything parsed by ParseDevice, indexed by the `devType`
    devsDict: dict[str, Any] = {}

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
            optDict[seId] = parseOptimizerPSeriesV1Data(
                seId, optItems, data[dataPtr : dataPtr + devLen]
            )
            logDevice("optimizer:     ", seType, seId, devLen, optDict[seId])
        elif seType == DEVICE_OPTIMIZER_P_SERIES_V2:
            optDict[seId] = parseOptimizerPSeriesV2Data(
                seId, optItems, data[dataPtr : dataPtr + devLen]
            )
            logDevice("optimizer:     ", seType, seId, devLen, optDict[seId])
        elif seType == DEVICE_OPTIMIZER_S_SERIES:
            optDict[seId] = parseOptimizerSSeriesData(
                seId, optItems, data[dataPtr : dataPtr + devLen]
            )
            logDevice("optimizer:     ", seType, seId, devLen, optDict[seId])
        elif seType == DEVICE_INVERTER:
            invDict[seId] = parseInverterData(
                seId, invItems, data[dataPtr : dataPtr + devLen]
            )
            # Correct odd case where SolarEdge inverter sends NaN value in opposite byte order to all other float values
            # i.e. SolarEdge sends b'\xff\xff\x7f\xff' which in little endian format unpacks as -3.402... * 10 ** 38
            # but b'\xff\x7f\xff\xff' unpacks as NaN, which is the "correct" value when this byte pattern is seen.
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
            # In production you would usually set explorer to False, to prevent excessively long (and mostly useless)
            # parse results for unknown device types.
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
    # A bit of a lazy way out, but embed the pre-existing dictionaries into devsDict
    devsDict["inverters"] = invDict
    devsDict["optimizers"] = optDict
    devsDict["events"] = eventDict

    return devsDict


# the parser of the data of each function, which are all defined above
DATA_PARSERS: dict[int, Callable[[bytes], dict[str, Any]]] = {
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


def parseEventData(
    seId: str, eventItems: list[str], devData: bytes
) -> dict[str, Any]:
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


def parseInverterData(
    seId: str, invItems: list[str], devData: bytes
) -> dict[str, Any]:
    # unpack data and map to items
    seInvData = [
        struct.unpack(invInFmt, devData[:invInFmtLen])[i] for i in invIdx
    ]
    return devDataDict(seId, invItems, seInvData)


def parseInverter3PhData(
    seId: str, invItems: list[str], devData: bytes
) -> dict[str, Any]:
    # unpack data and map to items
    seInvData = [
        struct.unpack(inv3PhInFmt, devData[:inv3PhInFmtLen])[i]
        for i in inv3PhIdx
    ]
    return devDataDict(seId, invItems, seInvData)


def parseOptimizerPSeriesV1Data(
    seId: str, optItems: list[str], devData: bytes
) -> dict[str, Any]:
    # unpack data and map to items
    seOptData = [
        struct.unpack(optInFmt, devData[:optInFmtLen])[i] for i in optIdx
    ]
    seOptData[1] = parseId(seOptData[1])
    return devDataDict(seId, optItems, seOptData)


def parseOptimizerPSeriesV2Data(
    seId: str, optItems: list[str], devData: bytes
) -> dict[str, Any]:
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


def parseOptimizerSSeriesData(
    seId: str, optItems: list[str], devData: bytes
) -> dict[str, Any]:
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


# create a dictionary of device data items
def devDataDict(
    seId: str, itemNames: list[str], itemValues: list[Any]
) -> dict[str, Any]:
    devDict: dict[str, Any] = {}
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


# write device data to output files
def writeData(msgDict: dict[str, Any], outFile: BinaryIO | None) -> None:
    if outFile:
        OutSeq.out += 1
        msg = json.dumps(msgDict, sort_keys=True)
        logger.data(msg)
        outFile.write(msg.encode("latin-1") + b"\n")
        outFile.flush()


# remove the extra bit that is sometimes set in a device ID and uppercase the letters
def parseId(seId: int) -> str:
    return ("%x" % (seId & 0xFF7FFFFF)).upper()


# format a date
def formatDateStamp(timeStamp: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(timeStamp))


# format a time
def formatTimeStamp(timeStamp: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(timeStamp))


# format a timestamp using asctime
# return the hex value if timestamp is invalid
def formatDateTime(timeStamp: int) -> str:
    try:
        return time.asctime(time.localtime(timeStamp))
    except ValueError:
        return "".join(x.encode("hex") for x in struct.pack("<L", timeStamp))  # type: ignore[attr-defined]  # idem
    except (OverflowError, OSError, TypeError) as ex:
        logger.info("Invalid timestamp: %s %s", timeStamp, ex)
        return "invalid"


# formatted print of device data
def logDevice(
    devType: str, seType: int, seId: str, devLen: int, devData: dict[str, Any]
) -> None:
    logger.data("%s %s type: %04x len: %04x", devType, seId, seType, devLen)
    for k, v in devData.items():
        logger.data("    %s : %s", k, v)
