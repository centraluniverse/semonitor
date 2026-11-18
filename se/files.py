# SolarEdge input data and file management

import logging
import sys
from pathlib import Path

import serial

logger = logging.getLogger(__name__)


# open serial device
def openSerial(inFileName, baudRate):
    return serial.Serial(inFileName, baudrate=baudRate)


def openInFile(inFileName):
    if inFileName == "stdin":
        return sys.stdin.buffer
    # Explicitly specify mode rb to keep Windows happy!
    return Path(inFileName).open("rb")


# close the data source
def closeData(dataFile):
    logger.info("closing %s", dataFile.name)
    dataFile.close()


# open the output file if it is specified
def openOutFile(fileName, writeMode="wb"):
    if fileName:
        return Path(fileName).open(writeMode)
    return None


def rejectName(fileName):
    if fileName is None:
        return None
    path = Path(fileName)
    # not for a device or pipe, such as -r /dev/null
    if path.exists() and not path.is_file():
        return None
    return str(path.with_suffix(f".rej{path.suffix}"))


# close output files
def closeOutFiles(recFile, outFile, rejFile):
    if recFile:
        logger.info("closing %s", recFile.name)
        recFile.close()
    if rejFile:
        logger.info("closing %s", rejFile.name)
        rejFile.close()
    if outFile:
        logger.info("closing %s", outFile.name)
        outFile.close()
