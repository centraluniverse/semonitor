# SolarEdge input data and file management

import logging
import os
import pathlib
import stat
import sys

import serial

logger = logging.getLogger(__name__)


# open serial device
def openSerial(inFileName, baudRate):
    return serial.Serial(inFileName, baudrate=baudRate)


def openInFile(inFileName):
    if inFileName == "stdin":
        if sys.version_info >= (3, 0):
            return sys.stdin.buffer
        return sys.stdin
    # Explicitly specify mode rb to keep Windows happy!
    return pathlib.Path(inFileName).open("rb")


# close the data source
def closeData(dataFile):
    logger.info("closing %s", dataFile.name)
    dataFile.close()


# open the output file if it is specified
def openOutFile(fileName, writeMode="wb"):
    if fileName:
        return pathlib.Path(fileName).open(writeMode)


def rejectName(fileName):
    if fileName is None:
        return None
    # not for a device or pipe, such as -r /dev/null
    if pathlib.Path(fileName).exists() and not stat.S_ISREG(
        os.stat(fileName).st_mode
    ):
        return None
    base, ext = os.path.splitext(fileName)
    if ext:
        return base + ".rej" + ext
    return fileName + ".rej"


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
