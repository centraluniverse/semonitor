# SolarEdge input data and file management

import serial
import sys
import logging
import se.logutils
from typing import BinaryIO, cast, overload

logger = logging.getLogger(__name__)

# what the messages are read from and written to
type DataFile = BinaryIO | serial.Serial

# open serial device
def openSerial(inFileName: str, baudRate: int) -> serial.Serial:
    return serial.Serial(inFileName, baudrate=baudRate)

def openInFile(inFileName: str) -> BinaryIO:
    if inFileName == "stdin":
        if sys.version_info >= (3,0):
            return sys.stdin.buffer
        else:
            return sys.stdin
    else:
        # Explicitly specify mode rb to keep Windows happy!
        return open(inFileName, 'rb')

# close the data source
def closeData(dataFile: DataFile) -> None:
    logger.info("closing %s", dataFile.name)
    dataFile.close()


# open the output file if it is specified
@overload
def openOutFile(fileName: str, writeMode: str = "wb") -> BinaryIO: ...


@overload
def openOutFile(
    fileName: str | None, writeMode: str = "wb"
) -> BinaryIO | None: ...


def openOutFile(
    fileName: str | None, writeMode: str = "wb"
) -> BinaryIO | None:
    if fileName:
        return cast("BinaryIO", open(fileName, writeMode))
    return None

# close output files
def closeOutFiles(recFile: BinaryIO | None, outFile: BinaryIO | None) -> None:
    if recFile:
        logger.info("closing %s", recFile.name)
        recFile.close()
    if outFile:
        logger.info("closing %s", outFile.name)
        outFile.close()
