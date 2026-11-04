# SolarEdge performance data parameters

from typing import NamedTuple

# event data interpretation
#
#   timeStamp = devData[0]
#   Type = devData[1] # 0 or 1
#   timeStamp = devData[2] # event start time
#   timeStamp = devData[3] # event end time (Type == 0) or tzOffset (Type == 1)
#   timeStamp = devData[4] # 0 (Type == 0) or event end time (Type == 1)
#   data5 = devData[5] # 0
#   data6 = devData[6] # 0

# format string used to unpack input data
eventInFmt = "<LLLlLLL"
# length of data that will be unpacked
eventInFmtLen = (len(eventInFmt) - 1) * 4
# mapping of input data to device data items
eventIdx = [0, 1, 2, 3, 4]
# device data item names
eventItems = ["Date", "Time", "ID", "Type", "Event1", "Event2", "Event3"]

# inverter data interpretation
#
#   timeStamp = devData[0]
#   Uptime = devData[1] # uptime (s) ?
#   Interval = devData[2] # time in last interval (s) ?
#   Temp = devData[3] # temperature (°C)
#   Eday = devData[4] # energy produced today (Wh)
#   Eac = devData[5] # energy produced in last interval (Wh)
#   Vac = devData[6] # AC volts
#   Iac = devData[7] # AC current
#   freq = devData[8] # frequency (Hz)
#   data9 = devData[9] # 0xff7fffff
#   data10 = devData[10] # 0xff7fffff
#   Vdc = devData[11] # DC volts
#   data12 = devData[12] # 0xff7fffff
#   Etot = devData[13] # total energy produced (Wh)
#   data14 = devData[14] # ?
#   data15 = devData[15] # 0xff7fffff
#   data16 = devData[16] # 0.0
#   data17 = devData[17] # 0.0
#   Pmax = devData[18] # max power (W) = 5000
#   data19 = devData[19] # 0.0
#   data20 = devData[20] # ?
#   data21 = devData[21] # 0xff7fffff
#   data22 = devData[22] # 0xff7fffff
#   Pac = devData[23] # AC power (W)
#   data24 = devData[24] # ?
#   data25 = devData[25] # 0xff7fffff

# format string used to unpack input data
invInFmt = "<LLLffffffLLfLffLfffffLLffL"
# length of data that will be unpacked
invInFmtLen = (len(invInFmt) - 1) * 4
# mapping of input data to device data items
invIdx = [0, 1, 2, 3, 4, 5, 6, 7, 8, 11, 13, 18, 23]
# device data item names
invItems = [
    "Date",
    "Time",
    "ID",
    "Uptime",
    "Interval",
    "Temp",
    "Eday",
    "Eac",
    "Vac",
    "Iac",
    "Freq",
    "Vdc",
    "Etot",
    "Pmax",
    "Pac",
]
# device data output file format strings
invOutFmt = [
    "%s",
    "%s",
    "%s",
    "%d",
    "%d",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
]

# 3 phase inverter data interpretation
#
#   timeStamp = devData[0]
#   Uptime = devData[1] # uptime (s)
#   Interval = devData[2] # time in last interval (s)
#   Temp = devData[3] # temperature (°C)
#   Eday = devData[4] # energy produced today (Wh)
#   Eac = devData[5] # energy produced in last interval (Wh)
#   Vac1 = devData[6] # AC volts
#   Vac2 = devData[7] # AC volts
#   Vac3 = devData[8] # AC volts
#   Iac1 = devData[9] # AC current
#   Iac2 = devData[10] # AC current
#   Iac3 = devData[11] # AC current
#   freq1 = devData[12] # frequency (Hz)
#   freq2 = devData[13] # frequency (Hz)
#   freq3 = devData[14] # frequency (Hz)
#   EdayDC = devData[15] # Same as Eday, but measured at DC side. Obfuscated by SE because it would directly reveal inverter efficiency.
#   Edc = devData[16] # Same as Eac, but measured at DC side. Obfuscated by SE just like EdayDC.
#   Vdc = devData[17] # DC volts
#   Idc = devData[18] # Same as Iac, but at DC side. Obfuscated by SE.
#   Etot = devData[19] # total energy produced (Wh)
#   Irdc = devData[20] # What's this?
#   data21 = devData[21] # 0xff7fffff
#   data22 = devData[22] # 0.0
#   data23 = devData[23] # 0.0
#   CosPhi1 = devData[24] # cos φ, phase 1
#   CosPhi2 = devData[25] # cos φ, phase 2
#   CosPhi3 = devData[26] # cos φ, phase 3
#   mode = devData[27] # Mode (1=OFF, 2=SLEEPING, 3=STARTING, 4=MPPT, 6=SHUTTING_DOWN, 8=STANDBY)
#   GndFrR = devData[28] # Ground Fault Resistance, a float value
#   data29 = devData[29] # Is this Power Limit in percent? Always 100 or 0
#   IoutDC = devData[30] # This is what SolarEdge calls it.
#   data31 = devData[31] # 0xff7fffff

# format string used to unpack input data
inv3PhInFmt = "<LLLffffffffffffLLfLffLLLfffLfffL"
# length of data that will be unpacked
inv3PhInFmtLen = (len(inv3PhInFmt) - 1) * 4
# mapping of input data to device data items
# inv3PhIdx = [0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,17,19,24,29]
inv3PhIdx = [
    0,
    1,
    2,
    3,
    4,
    5,
    6,
    7,
    8,
    9,
    10,
    11,
    12,
    13,
    14,
    15,
    16,
    17,
    18,
    19,
    20,
    21,
    22,
    23,
    24,
    25,
    26,
    27,
    28,
    29,
    30,
    31,
]
# device data item names
inv3PhItems = [
    "Date",
    "Time",
    "ID",
    "Uptime",
    "Interval",
    "Temp",
    "Eday",
    "Eac",
    "Vac1",
    "Vac2",
    "Vac3",
    "Iac1",
    "Iac2",
    "Iac3",
    "Freq1",
    "Freq2",
    "Freq3",
    "EdayDC",
    "Edc",
    "Vdc",
    "Idc",
    "Etot",
    "Irdc",
    "data21",
    "data22",
    "data23",
    "CosPhi1",
    "CosPhi2",
    "CosPhi3",
    "mode",
    "GndFrR",
    "data29",
    "IoutDC",
    "data31",
]
# device data output file format strings
# inv3PhOutFmt = ["%s", "%s", "%s", "%d", "%d", "%f", "%f", "%f", "%f", "%f", "%f", "%f", "%f", "%f", "%f", "%f", "%f", "%f", "%f", "%f", "%f"]
inv3PhOutFmt = [
    "%s",
    "%s",
    "%s",
    "%d",
    "%d",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%f",
    "%d",
    "%d",
    "%f",
    "%d",
    "%f",
    "%f",
    "%d",
    "%d",
    "%d",
    "%f",
    "%f",
    "%f",
    "%d",
    "%f",
    "%f",
    "%f",
    "%d",
]

# optimizer data interpretation
#
#   timeStamp = devData[0]
#   inverter = devData[1] & 0xff7fffff
#   Uptime = devData[3] # uptime (s) ?
#   Vmod = devData[4] # module voltage
#   Vopt = devData[5] # optimizer voltage
#   Imod = devData[6] # module current
#   Eday = devData[7] # energy produced today (Wh)
#   Temp = devData[8] # temperature (°C)

# format string used to unpack input data
optInFmt = "<LLLLfffff"
# length of data that will be unpacked
optInFmtLen = (len(optInFmt) - 1) * 4
# mapping of input data to device data items
optIdx = [0, 1, 3, 4, 5, 6, 7, 8]
# device data item names
optItems = [
    "Date",
    "Time",
    "ID",
    "Inverter",
    "Uptime",
    "Vmod",
    "Vopt",
    "Imod",
    "Eday",
    "Temp",
]
# device data output file format strings
optOutFmt = ["%s", "%s", "%s", "%s", "%d", "%f", "%f", "%f", "%f", "%f"]

# Decode optimizer data in packet type 0x0080
#  (into same order as original data)
#
# Byte index (in reverse order):
#
# 0c 0b 0a 09 08 07 06 05 04 03 02 01 00
# Tt Ee ee Cc cO o# pp Uu uu Dd dd dd dd
#  # = oo|Pp
#
#  Temp, 8 bit (1.6 °C)  Signed?, 1.6 is best guess at factor
#  Energy in day, 16 bit (1/4 Wh)
#  Current (panel), 12 bit (1/160 A)
#  Voltage output, 10 bit (1/8 V)
#  Voltage panel, 10 bit (1/8 V)
#  Uptime of optimizer, 16 bit (s)
#  DateTime, 32 bit (s)

# Decode optimizer data in packet type 0x0082
#  (into same order as original data)
#
# Byte index (in reverse order):
#
# 0e 0d 0c 0b 0a 09 08 07 06 05 04 03 02 01 00
# ?? ?? ?? ?? ?? Cc cO o# pp Uu uu Dd dd dd dd
#  # = oo|Pp
#  ?? ?? ?? ?? ?? always contain the same bytes
#
#  Current (panel), 12 bit (1/160 A)
#  voltage Output, 10 bit (1/8 V)
#  voltage Panel, 10 bit (1/8 V)
#  Uptime of optimizer, 16 bit (s)
#  DateTime, 32 bit (s)
#

# Limits of the values by physics and the protocol, at least the spec maximum.
#
# The firmware sends -FLT_MAX (C's name for the largest finite float32) for a
# float field that has no value.
FLOAT32_MAX = (2 - 2**-23) * 2**127
NO_VALUE = -FLOAT32_MAX


class Limit(NamedTuple):
    """
    The range of a field, and the NO_VALUE and NaN it may also hold.

    Values outside lo..hi are errors. Values inside lo..hi but outside
    warn_lo..warn_hi (if set) are warnings. no_value, if set, is always
    accepted, and so is NaN if nan_ok.
    """

    lo: float
    hi: float
    warn_lo: float | None = None
    warn_hi: float | None = None
    no_value: float | None = None
    # NaN is the NO_VALUE the decoder still turns into NaN, see PMAX_INVERTER
    nan_ok: bool = False


# --- General ---
# Temperature (C), operating and storage ranges with headroom.
TEMP = Limit(-60, 125)
# Seconds since the inverter's previous report.
REPORT_INTERVAL = Limit(0, 86400)

# --- Energy ---
# Energy produced today (Wh), 1-phase. Spec: 12.5 kW x 24 h = 300 kWh, ~1.1x.
EDAY_INVERTER = Limit(0, 330_000)
# Energy produced today (Wh), 3-phase. Spec: 120 kW x 24 h = 2.88 MWh, ~1.1x.
EDAY_INVERTER3 = Limit(0, 3_200_000)
# Energy produced today (Wh), optimizer. Spec: 16 kWh.
EDAY_OPTIMIZER = Limit(0, 16_000)

# --- AC side ---
# AC volts, 1-phase. Spec: 264 V max, ~1.1x.
VAC_INVERTER = Limit(0, 300)
# AC volts, 3-phase, line to neutral (230 V on a 400 V grid). Spec: 277 V on a
# 480 V grid, +10%, ~1.1x.
VAC_INVERTER3 = Limit(0, 330)

# AC amps, 1-phase. Spec: 106 A in backup operation for Home Hub, ~1.1x.
IAC_INVERTER = Limit(0, 120)
# AC amps, 3-phase, per phase. Spec: 145 A per phase, ~1.1x.
IAC_INVERTER3 = Limit(0, 160)
# Frequency (Hz). Firmware accepts 0..100 Hz for its own freq parameters; grid
# trips are country configurable. 0 can be a legit "no grid" reading, so
# outside 40..70 Hz it only warns.
FREQ = Limit(0, 110, warn_lo=40, warn_hi=70)
# Power factor, -1..1 by definition.
COSPHI = Limit(-1, 1, no_value=NO_VALUE)

# --- Power ---
# AC power (W), 1-phase. Negative while an AC battery charges.
PAC_INVERTER = Limit(-14_000, 14_000)
# Max power (W), 1-phase. The firmware sends NO_VALUE when unset.
# We currently translate NO_VALUE to NaN.
PMAX_INVERTER = Limit(0, 14_000, nan_ok=True)
# Average AC power (W) over the interval, Eac / Interval (see check_values).
PAVG_INVERTER = PAC_INVERTER
# Average AC power (W), 3-phase. Spec: 120 kW, ~1.1x.
PAVG_INVERTER3 = Limit(-132_000, 132_000)
# Apparent AC power (VA), 3-phase, the sum of Vac * Iac of the phases (see
# check_values). Spec: 120 kVA, ~1.1x.
SAC_INVERTER3 = Limit(0, 132_000)

# --- DC side, inverter ---
# DC volts, 1-phase. Spec: 480 V max.
VDC_INVERTER = Limit(0, 550, no_value=NO_VALUE)
# DC volts, 3-phase. Spec: 1000 V max.
VDC_INVERTER3 = Limit(0, 1100, no_value=NO_VALUE)

# --- Optimizer module (panel) and output ---
# Module (panel) volts. Spec: 125 V absolute max Voc.
VMOD = Limit(0, 125)
# Module (panel) amps. Module Isc up to 20 A on the S1000/S1200, ~1.1x.
IMOD = Limit(0, 22)
# Optimizer output volts. Spec: 80 V max, ~1.1x.
VOPT = Limit(0, 90)

# Limits of each field, by device kind (not per unit model)
LIMITS = {
    "inverter": {
        "Interval": REPORT_INTERVAL,
        "Temp": TEMP,
        "Eday": EDAY_INVERTER,
        "Vac": VAC_INVERTER,
        "Iac": IAC_INVERTER,
        "Freq": FREQ,
        "Vdc": VDC_INVERTER,
        "Pmax": PMAX_INVERTER,
        "Pac": PAC_INVERTER,
        "Pavg": PAVG_INVERTER,
    },
    "inverter3": {
        "Interval": REPORT_INTERVAL,
        "Temp": TEMP,
        "Eday": EDAY_INVERTER3,
        "Vac1": VAC_INVERTER3,
        "Vac2": VAC_INVERTER3,
        "Vac3": VAC_INVERTER3,
        "Iac1": IAC_INVERTER3,
        "Iac2": IAC_INVERTER3,
        "Iac3": IAC_INVERTER3,
        "Freq1": FREQ,
        "Freq2": FREQ,
        "Freq3": FREQ,
        "Vdc": VDC_INVERTER3,
        "CosPhi1": COSPHI,
        "CosPhi2": COSPHI,
        "CosPhi3": COSPHI,
        "Pavg": PAVG_INVERTER3,
        "Sac": SAC_INVERTER3,
    },
    "optimizer": {
        "Vmod": VMOD,
        "Vopt": VOPT,
        "Imod": IMOD,
        "Eday": EDAY_OPTIMIZER,
        "Temp": TEMP,
    },
}
