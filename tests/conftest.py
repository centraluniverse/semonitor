import io
import logging
import runpy
import struct
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest

import se.data
import se.msg

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


REPO_ROOT = Path(__file__).resolve().parent.parent
SEMONITOR = REPO_ROOT / "src" / "se" / "semonitor.py"

# The golden data, test/<kind>/<sample>.<ext>, and is shared with test/test.sh.
GOLDEN_DIR = REPO_ROOT / "test"
SAMPLES = sorted(path.stem for path in (GOLDEN_DIR / "rec").glob("*.rec"))


def crc16(data: bytes) -> int:
    """Return the CRC-16 of data, bit by bit: reflected 0x8005, init 0x5a5a."""
    crc = 0x5A5A
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def is_whole(msg: bytes) -> bool:
    """Whether msg is a whole frame, its length and checksum agree with it."""
    if len(msg) < 18:
        return False
    (data_len,) = struct.unpack_from("<H", msg, 0)
    end = 16 + data_len
    if len(msg) < end + 2:
        return False
    (seq, source, dest, function) = struct.unpack_from("<HLLH", msg, 4)
    body = struct.pack(">HLLH", seq, source, dest, function) + msg[16:end]
    crc: int = struct.unpack_from("<H", msg, end)[0]
    return crc == crc16(body)


class RunResult(NamedTuple):
    returncode: int
    stdout: bytes
    stderr: str


class _KeepOpenBytesIO(io.BytesIO):
    name = "<stdout>"

    def close(self) -> None:
        self.flush()


def _is_se_module(name: str) -> bool:
    return name == "se" or name.startswith("se.")


def _exit_code(code: str | int | None) -> int:
    if code is None:
        return 0
    return code if isinstance(code, int) else 1


@pytest.fixture(autouse=True)
def utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "UTC0")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture(autouse=True)
def absolute_limits() -> Iterator[None]:
    """Reset the limits a test, or a run of semonitor, has set."""
    yield
    se.data.set_limits()


@pytest.fixture(autouse=True)
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    # keep the state, which a service gets in its state directory, in here too
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path


@pytest.fixture(autouse=True)
def tally() -> None:
    # the messages rejected are counted in module state, so start at zero
    se.msg.TALLY.take_summary()


@pytest.fixture(autouse=True)
def root_logger() -> Iterator[logging.Logger]:
    # Parsing the arguments configures the root logger; put it back so the
    # next test sees the handlers, level and filters it had before.
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level
    filters = root.filters[:]
    yield root
    for handler in root.handlers[:]:
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)
    root.filters[:] = filters


@pytest.fixture
def golden_dir() -> Path:
    return GOLDEN_DIR


@pytest.fixture
def golden(golden_dir: Path) -> Callable[..., Any]:

    def path(kind: str, sample: str) -> Path:
        return golden_dir / kind / f"{sample}.{kind}"

    return path


@pytest.fixture(params=SAMPLES)
def sample(request: pytest.FixtureRequest) -> str:
    param: str = request.param
    return param


# Return a function that runs `semonitor.py ARGS` inside this process, to
# measure the coverage. The state semonitor keeps in module globals and in
# the logging setup is thrown away after each run, so the runs do not
# influence each other.
@pytest.fixture
def run_semonitor(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:

    def run(*args: Path | str) -> RunResult:
        stdout = io.TextIOWrapper(
            _KeepOpenBytesIO(), encoding="latin-1", write_through=True
        )
        stderr = io.StringIO()

        root = logging.getLogger()
        handlers = root.handlers[:]
        level = root.level
        modules = {
            name: module
            for name, module in sys.modules.items()
            if _is_se_module(name)
        }
        for name in modules:
            del sys.modules[name]

        returncode = 0
        with monkeypatch.context() as patch:
            patch.setattr(sys, "argv", [str(SEMONITOR), *map(str, args)])
            patch.setattr(sys, "stdout", stdout)
            patch.setattr(sys, "stderr", stderr)
            try:
                runpy.run_path(str(SEMONITOR), run_name="__main__")
            except SystemExit as exit_:
                returncode = _exit_code(exit_.code)
            finally:
                for handler in root.handlers[:]:
                    if handler not in handlers:
                        root.removeHandler(handler)
                        handler.close()
                root.setLevel(level)
                for name in [n for n in sys.modules if _is_se_module(n)]:
                    del sys.modules[name]
                sys.modules.update(modules)

        return RunResult(
            returncode, stdout.buffer.getvalue(), stderr.getvalue()
        )

    return run
