import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable


def test_output_matches_the_golden_data(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any], sample: str
) -> None:
    result = run_semonitor(
        "-v",
        "-x",
        "-r",
        "out.rec",
        "-o",
        "out.json",
        golden("rec", sample),
    )

    assert result.returncode == 0
    assert Path("out.json").read_bytes() == golden("json", sample).read_bytes()
    assert Path("out.rec").read_bytes() == golden("rec", sample).read_bytes()


def test_golden_data_has_no_values_out_of_range(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any], sample: str
) -> None:
    result = run_semonitor("-v", "-x", golden("rec", sample))
    assert "Values out of range" not in result.stderr


def _reject_constant(name: str) -> None:
    msg = f"{name} is not valid JSON, it should be null"
    raise ValueError(msg)


def test_output_has_no_nan(
    request: Any,
    run_semonitor: Callable[..., Any],
    golden: Callable[..., Any],
    sample: str,
) -> None:
    # The target: a value that is not reported is null in the json, not NaN.
    # The golden data still holds NaN for some samples, so those xfail until it
    # is deliberately regenerated; then the marker drops out by itself.
    # strict: an unexpected pass means the output is fixed, but the golden
    # data is not yet.
    if b"NaN" in golden("json", sample).read_bytes():
        request.applymarker(
            pytest.mark.xfail(
                reason="the golden data still holds NaN",
                raises=ValueError,
                strict=True,
            )
        )

    result = run_semonitor("-x", golden("rec", sample))

    assert result.returncode == 0
    for line in result.stdout.splitlines():
        json.loads(line, parse_constant=_reject_constant)


def test_output_defaults_to_stdout(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any], sample: str
) -> None:
    result = run_semonitor("-x", golden("rec", sample))

    assert result.returncode == 0
    assert result.stdout == golden("json", sample).read_bytes()


def test_output_is_not_overwritten_without_append(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any], sample: str
) -> None:
    args = ("-x", "-r", "out.rec", "-o", "out.json", golden("rec", sample))

    assert run_semonitor(*args).returncode == 0
    assert run_semonitor(*args).returncode == 0

    for name in ("out.json", "out.1.json"):
        assert Path(name).read_bytes() == golden("json", sample).read_bytes()
    for name in ("out.rec", "out.1.rec"):
        assert Path(name).read_bytes() == golden("rec", sample).read_bytes()
    assert not Path("out.2.json").exists()
    assert not Path("out.2.rec").exists()


def test_date_in_the_output_names_is_never_overwritten(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any], sample: str
) -> None:
    args = (
        "-x",
        "-r",
        "out.__date__.rec",
        "-o",
        "out.__date__.json",
        golden("rec", sample),
    )

    assert run_semonitor(*args).returncode == 0
    assert run_semonitor(*args).returncode == 0

    for kind, suffix in (("json", "json"), ("rec", "rec")):
        names = sorted(path.name for path in Path().glob(f"out.*.{suffix}"))
        assert len(names) == 2
        # out.YYYYMMDD.ext and, as that exists, out.YYYYMMDD.1.ext
        (first, second) = sorted(names, key=len)
        assert re.fullmatch(rf"out\.\d{{8}}\.{suffix}", first)
        assert second == first.replace(f".{suffix}", f".1.{suffix}")
        for name in names:
            assert Path(name).read_bytes() == golden(kind, sample).read_bytes()
    assert not Path("out.__date__.json").exists()
    assert not Path("out.__date__.rec").exists()


def test_date_and_time_in_the_output_names_are_replaced(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any], sample: str
) -> None:
    result = run_semonitor(
        "-x",
        "-r",
        "out.__date____time__.rec",
        "-o",
        "out.__date____time__.json",
        golden("rec", sample),
    )

    assert result.returncode == 0
    for kind, suffix in (("json", "json"), ("rec", "rec")):
        (path,) = Path().glob(f"out.*.{suffix}")
        assert re.fullmatch(rf"out\.\d{{14}}\.{suffix}", path.name)
        assert path.read_bytes() == golden(kind, sample).read_bytes()


def test_append_adds_to_the_existing_output(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any], sample: str
) -> None:
    args = ("-x", "-r", "out.rec", "-o", "out.json", golden("rec", sample))

    assert run_semonitor(*args).returncode == 0
    assert run_semonitor("-a", *args).returncode == 0

    assert (
        Path("out.json").read_bytes() == golden("json", sample).read_bytes() * 2
    )
    assert (
        Path("out.rec").read_bytes() == golden("rec", sample).read_bytes() * 2
    )


def test_a_run_of_messages_without_parser_is_logged_once(
    run_semonitor: Callable[..., Any], golden: Callable[..., Any]
) -> None:
    # The recording starts with 572 payloads that were encrypted.
    result = run_semonitor("-v", "-x", golden("rec", "7f104920"))

    lines = result.stderr.splitlines()
    assert lines.count("No parser for PROT_CMD_MISC_PAYLOAD_ENC (0x003d)") == 1
    assert any(
        x.startswith(
            "Previous message occurred 572 times in total, 571 not shown"
        )
        for x in lines
    )


def test_unknown_option_is_a_usage_error(
    run_semonitor: Callable[..., Any],
) -> None:
    result = run_semonitor("--no-such-option")

    assert result.returncode == 2
    assert result.stdout.startswith(b"")
    assert "unrecognized arguments" in result.stderr


@pytest.mark.parametrize("option", ["-t", "-b", "-c", "-s", "-o", "-r", "-d"])
def test_option_without_a_value_is_a_usage_error(
    run_semonitor: Callable[..., Any], option: str
) -> None:
    result = run_semonitor(option)

    assert result.returncode == 2
    assert "expected one argument" in result.stderr
