import gzip
import importlib.util
import json
import logging
import os
import queue
import runpy
import select
import sys
import threading
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable


SCRIPT = Path(__file__).resolve().parent.parent / "src" / "se" / "se2influx.py"
# The time of the fixed_now fixture, as it is in the names of the archives.
FIXED_NOW_STAMP = "20160101123000"


class FakeInfluxClient:
    instances: ClassVar[list[FakeInfluxClient]] = []
    databases: ClassVar[list[Any]] = []
    list_error = None
    create_error = None
    write_error: Exception | None = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.created: list[Any] = []
        self.written: list[Any] = []
        FakeInfluxClient.instances.append(self)

    def get_list_database(self) -> list[dict[str, str]]:
        if FakeInfluxClient.list_error:
            raise FakeInfluxClient.list_error
        return [{"name": name} for name in FakeInfluxClient.databases]

    def create_database(self, name: str) -> None:
        if FakeInfluxClient.create_error:
            raise FakeInfluxClient.create_error
        self.created.append(name)

    def write_points(
        self, points: list[dict[str, dict[str, Any] | str]]
    ) -> None:
        if FakeInfluxClient.write_error:
            raise FakeInfluxClient.write_error
        self.written.append(points)


class FakeQueue:
    def __init__(self, *items: str) -> None:
        self.items = list(items)

    def get(self, *_args: int, **_kwargs: Any) -> str:
        if not self.items:
            raise queue.Empty
        return self.items.pop(0)

    def put(self, item: Any) -> None:
        self.items.append(item)

    def qsize(self) -> int:
        return len(self.items)


class FakeClock:
    def __init__(self, step: int) -> None:
        self.now = 0
        self.step = step

    def time(self) -> int:
        value = self.now
        self.now += self.step
        return value

    def sleep(self, seconds: Any) -> None:
        pass


@pytest.fixture
def se(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    FakeInfluxClient.instances = []
    FakeInfluxClient.databases = ["semonitor"]
    FakeInfluxClient.list_error = None
    FakeInfluxClient.create_error = None
    FakeInfluxClient.write_error = None
    influxdb: Any = types.ModuleType("influxdb")
    influxdb.InfluxDBClient = FakeInfluxClient
    monkeypatch.setitem(sys.modules, "influxdb", influxdb)
    spec = importlib.util.spec_from_file_location(
        "se2influx_under_test", SCRIPT
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def make(se: types.ModuleType) -> Callable[..., Any]:
    def create(
        queue_size: int = 100,
        log_path: str | None = None,
        max_log_size: int = 0,
        local_tz: str | None = "UTC",
        stat_timer_secs: int | None = None,
        **params: Any,
    ) -> Any:
        values = {
            "host": "influx.lan",
            "port": 8086,
            "username": "user",
            "password": "pass",
            "database": "semonitor",
            "ssl": False,
            "verify_ssl": False,
            "timeout": None,
            "retries": 3,
            "use_udp": False,
            "udp_port": 4444,
        }
        values.update(params)
        return se.Se2Influx(
            se.InfluxParams(**values),
            queue_size,
            se.LogParams(log_path, max_log_size),
            local_tz,
            stat_timer_secs,
        )

    return create


@pytest.fixture
def messages(caplog: pytest.LogCaptureFixture) -> Callable[..., Any]:
    caplog.set_level(logging.DEBUG)
    # The formatter adds the traceback of a logged exception to the message.
    formatter = logging.Formatter("%(message)s")
    return lambda level=None: [
        formatter.format(record)
        for record in caplog.records
        if level is None or record.levelno == level
    ]


def device(**attrs: Any) -> dict[str, Any]:
    return {"Date": "2016-01-01", "Time": "12:37:48", **attrs}


def line(**sections: Any) -> str:
    data: dict[str, Any] = {"events": {}, "inverters": {}, "optimizers": {}}
    data.update(sections)
    return json.dumps(data) + "\n"


def run_writer(obj: Any, *lines: str) -> FakeInfluxClient:
    obj.writer_queue = FakeQueue(*lines)
    obj.shutdown.set()
    obj.writer()
    (client,) = FakeInfluxClient.instances
    return client


# --- InfluxParams and the exceptions -----------------------------------------


def test_influx_params_are_the_arguments_of_the_influx_client(
    se: types.ModuleType,
) -> None:
    arguments = ("h", 1, "u", "p", "d", True, False, 5, 2, True, 4)

    params = se.InfluxParams(*arguments)

    assert params.__dict__ == {
        "host": "h",
        "port": 1,
        "username": "u",
        "password": "p",
        "database": "d",
        "ssl": True,
        "verify_ssl": False,
        "timeout": 5,
        "retries": 2,
        "use_udp": True,
        "udp_port": 4,
    }


def test_the_exceptions_are_exceptions(se: types.ModuleType) -> None:
    assert issubclass(se.DateError, Exception)


# --- constructor -------------------------------------------------------------


def test_the_queues_are_limited_to_the_queue_size(
    make: Callable[..., Any],
) -> None:
    obj = make(queue_size=7)

    assert obj.writer_queue.maxsize == 7
    assert obj.logger_queue.maxsize == 7


def test_the_shutdown_flag_starts_cleared(make: Callable[..., Any]) -> None:
    assert not make().shutdown.is_set()


def test_the_given_timezone_is_used(make: Callable[..., Any]) -> None:
    obj = make(local_tz="Europe/Amsterdam")

    assert obj.local_tz.utcoffset(
        datetime(2016, 7, 1, tzinfo=UTC)
    ) == timedelta(hours=2)
    assert obj.local_tz.utcoffset(
        datetime(2016, 1, 1, tzinfo=UTC)
    ) == timedelta(hours=1)


def test_without_a_timezone_the_timezone_of_the_machine_is_used(
    make: Callable[..., Any],
) -> None:
    obj = make(local_tz=None)

    # TZ is UTC0 in the tests
    assert obj.local_tz.utcoffset(
        datetime(2016, 7, 1, tzinfo=UTC)
    ) == timedelta(0)


def test_an_unknown_timezone_ends_the_program_with_a_message(
    make: Callable[..., Any],
) -> None:
    with pytest.raises(SystemExit) as exit_:
        make(local_tz="Nowhere/Land")

    assert "Nowhere/Land" in str(exit_.value.code)


def test_the_settings_are_kept(make: Callable[..., Any]) -> None:
    obj = make(log_path="x.log", max_log_size=5, stat_timer_secs=9, host="h")

    assert obj.log_path == "x.log"
    assert obj.max_log_size == 5
    assert obj.stat_timer_secs == 9
    assert obj.influx_params.host == "h"


# --- pop_utc_date -----------------------------------------------------------


@pytest.mark.parametrize(
    ("tz", "date", "time_", "expected"),
    [
        ("UTC", "2016-01-01", "12:37:48", "2016-01-01T12:37:48Z"),
        ("Europe/Amsterdam", "2016-01-01", "12:00:00", "2016-01-01T11:00:00Z"),
        ("Europe/Amsterdam", "2016-07-01", "12:00:00", "2016-07-01T10:00:00Z"),
        ("America/New_York", "2016-07-01", "23:30:00", "2016-07-02T03:30:00Z"),
        ("Asia/Kolkata", "2016-01-01", "00:00:00", "2015-12-31T18:30:00Z"),
        ("UTC", "2016-02-29", "23:59:59", "2016-02-29T23:59:59Z"),
    ],
)
def test_the_inverter_time_is_converted_from_its_timezone_to_utc(
    make: Callable[..., Any], tz: str, date: str, time_: str, expected: str
) -> None:
    obj = make(local_tz=tz)

    assert obj.pop_utc_date({"Date": date, "Time": time_}) == expected


def test_the_date_and_time_are_removed_from_the_data(
    make: Callable[..., Any],
) -> None:
    data = device(Pac=1)

    make().pop_utc_date(data)

    assert data == {"Pac": 1}


@pytest.mark.parametrize(
    ("date", "time_"),
    [
        ("2016-13-01", "12:00:00"),
        ("2016-01-01", "25:00:00"),
        ("01-01-2016", "12:00:00"),
        ("2016-01-01", "12:00"),
        ("", ""),
        (None, None),
    ],
)
def test_a_date_that_cannot_be_read_is_a_date_error(
    se: types.ModuleType,
    make: Callable[..., Any],
    date: str | None,
    time_: str | None,
) -> None:
    with pytest.raises(se.DateError):
        make().pop_utc_date({"Date": date, "Time": time_})


@pytest.mark.parametrize("missing", ["Date", "Time"])
def test_a_missing_date_or_time_is_a_key_error(
    make: Callable[..., Any], missing: str
) -> None:
    data = device()
    del data[missing]

    with pytest.raises(KeyError):
        make().pop_utc_date(data)


def test_the_date_error_keeps_the_cause(
    se: types.ModuleType, make: Callable[..., Any]
) -> None:
    with pytest.raises(se.DateError) as error:
        make().pop_utc_date({"Date": "x", "Time": "y"})

    assert isinstance(error.value.__cause__, ValueError)


# --- writer: the database ----------------------------------------------------


def test_the_client_is_made_from_the_parameters(
    make: Callable[..., Any],
) -> None:
    client = run_writer(make(host="db", port=9, use_udp=True))

    assert client.kwargs == {
        "host": "db",
        "port": 9,
        "username": "user",
        "password": "pass",
        "database": "semonitor",
        "ssl": False,
        "verify_ssl": False,
        "timeout": None,
        "retries": 3,
        "use_udp": True,
        "udp_port": 4444,
    }


def test_an_existing_database_is_not_created_again(
    make: Callable[..., Any],
) -> None:
    FakeInfluxClient.databases = ["other", "semonitor"]

    assert run_writer(make()).created == []


def test_a_missing_database_is_created(
    make: Callable[..., Any], messages: Callable[..., Any]
) -> None:
    FakeInfluxClient.databases = ["other"]

    client = run_writer(make(database="solar"))

    assert client.created == ["solar"]
    assert any("solar" in message for message in messages(logging.INFO))


@pytest.mark.parametrize("failing", ["list_error", "create_error"])
def test_a_database_that_cannot_be_reached_ends_the_writer_with_an_error(
    make: Callable[..., Any], messages: Callable[..., Any], failing: str
) -> None:
    FakeInfluxClient.databases = []
    setattr(FakeInfluxClient, failing, OSError("no route to host"))
    obj = make()
    obj.writer_queue = FakeQueue(line(inverters={"I1": device(Pac=1)}))
    obj.shutdown.set()

    obj.writer()

    (client,) = FakeInfluxClient.instances
    assert client.written == []
    assert any("no route to host" in m for m in messages(logging.ERROR))
    assert obj.writer_queue.qsize() == 1


# --- writer: the points ------------------------------------------------------


def test_an_inverter_becomes_a_point_with_its_serial_as_tag(
    make: Callable[..., Any],
) -> None:
    client = run_writer(
        make(), line(inverters={"7F104920": device(Pac=1.5, Vac=240)})
    )

    assert client.written == [
        [
            {
                "measurement": "inverters",
                "tags": {"serial": "7F104920"},
                "time": "2016-01-01T12:37:48Z",
                "fields": {"Pac": 1.5, "Vac": 240},
            }
        ]
    ]


def test_inverters_and_optimizers_are_written_in_one_call(
    make: Callable[..., Any],
) -> None:
    client = run_writer(
        make(),
        line(
            inverters={"I1": device(Pac=1)}, optimizers={"O1": device(Vmod=2)}
        ),
    )

    (points,) = client.written
    assert [(p["measurement"], p["tags"]["serial"]) for p in points] == [
        ("inverters", "I1"),
        ("optimizers", "O1"),
    ]


def test_every_line_is_written(make: Callable[..., Any]) -> None:
    client = run_writer(
        make(),
        line(inverters={"I1": device(Pac=1)}),
        line(inverters={"I1": device(Pac=2)}),
    )

    assert [call[0]["fields"]["Pac"] for call in client.written] == [1, 2]


def test_events_are_not_written(make: Callable[..., Any]) -> None:
    client = run_writer(make(), line(events={"I1": device(Type=1)}))

    assert client.written == []


def test_a_line_without_devices_writes_nothing(
    make: Callable[..., Any],
) -> None:
    assert run_writer(make(), line()).written == []


def test_null_fields_are_left_out(make: Callable[..., Any]) -> None:
    client = run_writer(
        make(), line(inverters={"I1": device(Pac=1.5, Temp=None)})
    )

    assert client.written[0][0]["fields"] == {"Pac": 1.5}


def test_only_null_fields_are_left_out(make: Callable[..., Any]) -> None:
    client = run_writer(
        make(),
        line(
            inverters={
                "I1": device(Pac=0.0, Name="x", Count=0, Flag=False, N=None)
            }
        ),
    )

    assert client.written[0][0]["fields"] == {
        "Pac": 0.0,
        "Name": "x",
        "Count": 0,
        "Flag": False,
    }


def test_the_time_zone_of_the_inverter_is_applied(
    make: Callable[..., Any],
) -> None:
    client = run_writer(
        make(local_tz="Europe/Amsterdam"),
        line(inverters={"I1": device(Pac=1)}),
    )

    assert client.written[0][0]["time"] == "2016-01-01T11:37:48Z"


def test_bad_json_is_logged_and_the_next_line_is_still_written(
    make: Callable[..., Any], messages: Callable[..., Any]
) -> None:
    client = run_writer(
        make(), "this is not json\n", line(inverters={"I1": device(Pac=1)})
    )

    assert len(client.written) == 1
    assert any("this is not json" in m for m in messages(logging.ERROR))


def test_json_without_inverters_or_optimizers_is_logged(
    make: Callable[..., Any], messages: Callable[..., Any]
) -> None:
    client = run_writer(make(), json.dumps({"events": {}}) + "\n")

    assert client.written == []
    assert any("missing required fields" in m for m in messages(logging.ERROR))


def test_a_device_without_a_date_is_logged_and_not_written(
    make: Callable[..., Any], messages: Callable[..., Any]
) -> None:
    client = run_writer(make(), line(inverters={"I1": {"Pac": 1}}))

    assert client.written == []
    assert messages(logging.ERROR)


def test_a_device_with_a_bad_date_is_logged_and_not_written(
    make: Callable[..., Any], messages: Callable[..., Any]
) -> None:
    bad = {"Date": "yesterday", "Time": "12:00:00", "Pac": 1}

    client = run_writer(make(), line(inverters={"I1": bad}))

    assert client.written == []
    assert any("converting dates" in m for m in messages(logging.ERROR))


def test_a_failing_write_is_logged_and_the_next_line_is_tried(
    make: Callable[..., Any], messages: Callable[..., Any]
) -> None:
    obj = make()
    obj.writer_queue = FakeQueue(
        line(inverters={"I1": device(Pac=1)}),
        line(inverters={"I1": device(Pac=2)}),
    )
    obj.shutdown.set()
    FakeInfluxClient.write_error = OSError("database is down")

    obj.writer()

    assert len(messages(logging.ERROR)) == 2
    assert obj.writer_queue.qsize() == 0
    assert all("database is down" in m for m in messages(logging.ERROR))


def test_the_writer_keeps_running_while_there_is_no_shutdown(
    make: Callable[..., Any],
) -> None:
    obj = make()
    obj.writer_queue = FakeQueue()
    calls: list[Any] = []

    def get(timeout: int | None = None) -> None:
        calls.append(timeout)
        if len(calls) == 3:
            obj.shutdown.set()
        raise queue.Empty

    obj.writer_queue.get = get

    obj.writer()

    assert len(calls) == 3


# --- writer: statistics ------------------------------------------------------


def test_the_number_of_points_is_logged_every_stat_timer_secs(
    se: types.ModuleType,
    make: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    messages: Callable[..., Any],
) -> None:
    clock = FakeClock(step=6)
    monkeypatch.setattr(se, "time", clock)
    obj = make(stat_timer_secs=10)

    run_writer(
        obj,
        line(inverters={"I1": device(Pac=1)}),
        line(inverters={"I1": device(Pac=2)}),
    )

    stats = [m for m in messages(logging.INFO) if "Data points written" in m]
    assert stats == ["Data points written to DB: 1"]


def test_without_a_stat_timer_the_number_of_points_is_not_logged(
    se: types.ModuleType,
    make: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    messages: Callable[..., Any],
) -> None:
    monkeypatch.setattr(se, "time", FakeClock(step=1000))

    run_writer(make(), *[line(inverters={"I1": device(Pac=1)})] * 3)

    assert not [m for m in messages() if "Data points written" in m]


# --- logger ------------------------------------------------------------------


def run_logger(obj: Any, *lines: str) -> None:
    obj.logger_queue = FakeQueue(*lines)
    obj.shutdown.set()
    obj.logger()


def test_the_logger_writes_every_line_unchanged(
    make: Callable[..., Any], workdir: Path
) -> None:
    log = workdir / "semonitor.log"

    run_logger(make(log_path=str(log)), '{"a": 1}\n', '{"b": 2}\n')

    assert log.read_text() == '{"a": 1}\n{"b": 2}\n'


def test_the_logger_extends_an_existing_log(
    make: Callable[..., Any], workdir: Path
) -> None:
    log = workdir / "semonitor.log"
    log.write_text("earlier\n")

    run_logger(make(log_path=str(log)), "later\n")

    assert log.read_text() == "earlier\nlater\n"


def test_the_logger_flushes_each_line(
    make: Callable[..., Any], workdir: Path
) -> None:
    log = workdir / "semonitor.log"
    obj = make(log_path=str(log))
    seen: list[Any] = []
    obj.logger_queue = FakeQueue("one\n", "two\n")
    original_get = obj.logger_queue.get

    def get(timeout: int | None = None) -> str:
        seen.append(log.read_text() if log.exists() else None)
        line: str = original_get(timeout)
        return line

    obj.logger_queue.get = get
    obj.shutdown.set()

    obj.logger()

    assert seen[:3] == ["", "one\n", "one\ntwo\n"]


def test_a_log_that_cannot_be_opened_is_logged_and_ends_the_logger(
    make: Callable[..., Any], workdir: Path, messages: Callable[..., Any]
) -> None:
    run_logger(make(log_path=str(workdir / "missing" / "semonitor.log")), "x\n")

    assert any("Error opening" in m for m in messages(logging.ERROR))


def test_the_logger_does_not_rotate_without_a_maximum_size(
    make: Callable[..., Any], workdir: Path
) -> None:
    log = workdir / "semonitor.log"

    run_logger(make(log_path=str(log), max_log_size=0), "x" * 5000 + "\n")

    assert [path.name for path in workdir.iterdir()] == ["semonitor.log"]


def test_the_logger_does_not_rotate_below_the_maximum_size(
    make: Callable[..., Any], workdir: Path
) -> None:
    log = workdir / "semonitor.log"

    run_logger(make(log_path=str(log), max_log_size=100), "x" * 10 + "\n")

    assert [path.name for path in workdir.iterdir()] == ["semonitor.log"]


@pytest.fixture
def fixed_now(se: types.ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, *_args: Any, **_kwargs: Any) -> Any:
            return cls(2016, 1, 1, 12, 30, 0)

    monkeypatch.setattr(se, "datetime", FixedDatetime)


@pytest.mark.usefixtures("fixed_now")
def test_a_log_over_the_maximum_size_is_compressed_and_started_again(
    make: Callable[..., Any], workdir: Path
) -> None:
    log = workdir / "semonitor.log"

    run_logger(
        make(log_path=str(log), max_log_size=10),
        "0123456789abc\n",
        "next line\n",
    )

    archive = workdir / f"semonitor-{FIXED_NOW_STAMP}.log.gz"
    assert gzip.decompress(archive.read_bytes()) == b"0123456789abc\n"
    assert log.read_text() == "next line\n"


def test_rotation_failing_is_logged_and_the_logging_goes_on(
    make: Callable[..., Any],
    workdir: Path,
    messages: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = workdir / "semonitor.log"
    obj = make(log_path=str(log), max_log_size=1)

    def broken() -> None:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr(obj, "rotate_log", broken)

    run_logger(obj, "first\n", "second\n")

    assert log.read_text() == "first\nsecond\n"
    assert any(
        "Failed to rotate" in m and "disk full" in m
        for m in messages(logging.ERROR)
    )


# --- rotate_log -------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "archive"),
    [
        ("semonitor.log", f"semonitor-{FIXED_NOW_STAMP}.log.gz"),
        ("semonitor.data.log", f"semonitor.data-{FIXED_NOW_STAMP}.log.gz"),
        ("semonitor", f"semonitor-{FIXED_NOW_STAMP}.gz"),
    ],
)
@pytest.mark.usefixtures("fixed_now")
def test_the_archive_is_named_after_the_log_with_the_time_before_the_extension(
    make: Callable[..., Any], workdir: Path, name: str, archive: str
) -> None:
    log = workdir / name
    log.write_text("content\n")

    make(log_path=str(log)).rotate_log()

    assert (workdir / archive).is_file()
    assert gzip.decompress((workdir / archive).read_bytes()) == b"content\n"
    assert log.read_text() == ""


@pytest.mark.usefixtures("fixed_now")
def test_a_dot_in_the_directory_is_not_taken_for_an_extension(
    make: Callable[..., Any], workdir: Path
) -> None:
    directory = workdir / "var.log.d"
    directory.mkdir()
    log = directory / "semonitor"
    log.write_text("content\n")

    make(log_path=str(log)).rotate_log()

    assert (directory / f"semonitor-{FIXED_NOW_STAMP}.gz").is_file()


@pytest.mark.usefixtures("fixed_now")
def test_rotating_a_log_that_does_not_exist_is_an_error(
    make: Callable[..., Any], workdir: Path
) -> None:
    with pytest.raises(FileNotFoundError):
        make(log_path=str(workdir / "missing.log")).rotate_log()


# --- run, the reader and the logger threads ----------------------------------


@pytest.fixture
def no_sleep(se: types.ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(se.time, "sleep", lambda _seconds: None)


def test_run_starts_the_reader_and_writer_and_waits_for_them(
    make: Callable[..., Any], messages: Callable[..., Any]
) -> None:
    obj = make()
    names = []

    def record() -> None:
        names.append(threading.current_thread().name)

    obj.reader = obj.writer = record
    obj.shutdown.set()

    obj.run()

    assert sorted(names) == ["reader", "writer"]
    assert "0 lines left in writer queue" in messages()


def test_run_starts_the_logger_only_with_a_log_path(
    make: Callable[..., Any], workdir: Path
) -> None:
    names = []

    def record() -> None:
        names.append(threading.current_thread().name)

    obj = make(log_path=str(workdir / "semonitor.log"))
    obj.reader = obj.writer = obj.logger = record
    obj.shutdown.set()
    obj.run()

    assert sorted(names) == ["logger", "reader", "writer"]


@pytest.mark.usefixtures("no_sleep")
def test_run_shuts_down_when_a_thread_exits(
    make: Callable[..., Any], messages: Callable[..., Any]
) -> None:
    obj = make()
    obj.reader = lambda: None  # exits at once, so the run ends
    obj.writer = obj.shutdown.wait

    obj.run()

    assert obj.shutdown.is_set()
    assert "Thread for reader shut down" in messages(logging.WARNING)


def test_the_reader_passes_each_line_on_to_the_queues(
    make: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "w") as write_end:
        write_end.write('{"a": 1}\n{"b": 2}\n')
    obj = make(log_path="semonitor.log")

    with os.fdopen(read_fd) as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        obj.reader()

    assert obj.writer_queue.get_nowait() == '{"a": 1}\n'
    assert obj.writer_queue.get_nowait() == '{"b": 2}\n'
    assert obj.logger_queue.get_nowait() == '{"a": 1}\n'
    assert obj.logger_queue.get_nowait() == '{"b": 2}\n'


def test_the_reader_returns_at_shutdown_while_stdin_is_quiet(
    make: Callable[..., Any],
    se: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(se, "STDIN_TIMEOUT", 0)
    read_fd, write_fd = os.pipe()
    obj = make()
    obj.shutdown.set()

    with os.fdopen(read_fd) as stdin, os.fdopen(write_fd, "w"):
        monkeypatch.setattr(sys, "stdin", stdin)
        obj.reader()

    assert obj.writer_queue.empty()


class UnreadableStdin:
    def fileno(self) -> int:
        return -1  # select rejects a negative file descriptor


def test_a_read_error_on_stdin_is_logged_and_the_reader_ends(
    make: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    messages: Callable[..., Any],
) -> None:
    monkeypatch.setattr(sys, "stdin", UnreadableStdin())

    make().reader()

    assert any("Error reading from stdin" in m for m in messages(logging.ERROR))


def test_the_logger_keeps_waiting_while_its_queue_is_empty(
    make: Callable[..., Any], workdir: Path
) -> None:
    log = workdir / "semonitor.log"
    obj = make(log_path=str(log))
    calls = []

    def get(timeout: int | None = None) -> str:
        calls.append(timeout)
        if len(calls) == 1:
            raise queue.Empty
        if len(calls) == 2:
            return '{"a": 1}\n'
        obj.shutdown.set()
        raise queue.Empty

    obj.logger_queue = FakeQueue()
    obj.logger_queue.get = get

    obj.logger()

    assert log.read_text() == '{"a": 1}\n'
    assert len(calls) == 3


def test_a_log_that_cannot_be_written_is_logged_and_ends_the_logger(
    make: Callable[..., Any], messages: Callable[..., Any]
) -> None:
    # the write is buffered, and the flush fails on a full disk
    run_logger(make(log_path="/dev/full"), "x\n")

    assert any(
        "Error writing to /dev/full" in m for m in messages(logging.ERROR)
    )


# --- main and the command line -----------------------------------------------


@pytest.fixture
def started(
    se: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[Any], list[Any]]:
    runs = []

    def run(self: Any) -> None:
        runs.append(self)

    monkeypatch.setattr(se.Se2Influx, "run", run)
    configs = []
    monkeypatch.setattr(
        se.logging, "basicConfig", lambda **kwargs: configs.append(kwargs)
    )
    return runs, configs


def test_main_makes_and_runs_the_stream_from_the_command_line(
    se: types.ModuleType, started: tuple[list[Any], list[Any]], workdir: Path
) -> None:
    runs, _configs = started
    log = workdir / "semonitor.log"

    se.main(
        [
            "--host",
            "influx.example",
            "--port",
            "8087",
            "--database",
            "solar",
            "--queue_size",
            "5",
            "--log_path",
            str(log),
            "--max_log_size",
            "99",
            "--local_tz",
            "UTC",
            "--stat_timer_secs",
            "10",
        ]
    )

    (obj,) = runs
    assert obj.influx_params.host == "influx.example"
    assert obj.influx_params.port == 8087
    assert obj.influx_params.database == "solar"
    assert obj.writer_queue.maxsize == 5
    assert obj.log_path == str(log)
    assert obj.max_log_size == 99
    assert obj.stat_timer_secs == 10


def test_main_logs_at_info_unless_debug_is_asked_for(
    se: types.ModuleType, started: tuple[list[Any], list[Any]]
) -> None:
    runs, configs = started

    se.main([])
    se.main(["--debug"])

    assert [config["level"] for config in configs] == [
        logging.INFO,
        logging.DEBUG,
    ]
    assert len(runs) == 2


@pytest.mark.usefixtures("se")
def test_running_the_module_as_a_script_shows_the_help(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["se2influx.py", "--help"])

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(SCRIPT), run_name="__main__")

    assert exit_info.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_the_reader_keeps_waiting_while_stdin_is_quiet(
    make: Callable[..., Any],
    se: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "w") as write_end:
        write_end.write("x\n")
    real_select = select.select
    calls = []

    def quiet_at_first(
        rlist: list[Any], wlist: list[Any], xlist: list[Any], timeout: int
    ) -> tuple[list[Any], list[Any], list[Any]]:
        calls.append(timeout)
        if len(calls) == 1:
            return ([], [], [])  # the timeout passes with no input
        return real_select(rlist, wlist, xlist, timeout)

    monkeypatch.setattr(se.select, "select", quiet_at_first)
    obj = make()  # no log path, so only the writer queue is filled

    with os.fdopen(read_fd) as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        obj.reader()

    assert obj.writer_queue.get_nowait() == "x\n"
    assert len(calls) == 3
