"""Tests of the plausibility limits of the decoded values."""

import math

import pytest

import se.dataparams as dp

INF = math.inf
NAN = math.nan


def devices(kind, field, value):
    """Return the decoded devices with one device of kind, holding the value."""
    dev = {field: value}
    if kind == "inverter3":
        # 3 phase inverters are told apart by their Vac1 item
        return {"inverters": {"1": {"Vac1": 230.0, field: value}}}
    if kind == "optimizer":
        return {"optimizers": {"1": dev}}
    return {"inverters": {"1": dev}}


def edge_cases():
    for kind, rules in dp.LIMITS.items():
        for field, rule in rules.items():
            if not isinstance(rule, dp.Limit):
                continue
            for value in (rule.lo, rule.hi):
                yield pytest.param(
                    kind, field, value, True, id=f"{kind}-{field}-{value}"
                )
            for value in (rule.lo - 1, rule.hi + 1):
                yield pytest.param(
                    kind, field, value, False, id=f"{kind}-{field}-{value}"
                )


@pytest.mark.parametrize(
    ("kind", "field", "value", "plausible"), list(edge_cases())
)
def test_each_limit_includes_its_bounds_and_excludes_the_values_past_them(
    kind, field, value, plausible
):
    violations = dp.check_values(devices(kind, field, value))

    assert (violations == []) is plausible


@pytest.mark.parametrize(
    ("kind", "field", "sentinel"),
    [
        pytest.param("inverter", "Vdc", dp.FLOAT_SENTINEL, id="float-vdc"),
        pytest.param("inverter3", "Vdc", dp.FLOAT_SENTINEL, id="float-vdc-3ph"),
        pytest.param(
            "inverter3", "CosPhi1", dp.FLOAT_SENTINEL, id="float-power-factor"
        ),
        pytest.param(
            "inverter", "Interval", dp.UINT_SENTINEL, id="uint-interval"
        ),
        pytest.param("inverter", "Pmax", NAN, id="nan-pmax"),
    ],
)
def test_sentinels_are_accepted(kind, field, sentinel):
    assert dp.check_values(devices(kind, field, sentinel)) == []


def test_sentinel_bits_are_the_float_and_uint_of_0xff7fffff():
    assert dp.FLOAT_SENTINEL == -3.4028234663852886e38
    assert dp.UINT_SENTINEL == 0xFF7FFFFF


@pytest.mark.parametrize("value", [NAN, INF, -INF])
def test_nan_and_inf_are_rejected_where_no_sentinel_is_defined(value):
    assert len(dp.check_values(devices("inverter", "Vac", value))) == 1


@pytest.mark.parametrize("value", [INF, -INF])
def test_inf_is_rejected_in_a_field_that_accepts_nan(value):
    assert dp.check_values(devices("inverter", "Pmax", value)) != []


def test_float_sentinel_is_rejected_in_a_field_without_one():
    assert dp.check_values(devices("inverter", "Freq", dp.FLOAT_SENTINEL)) != []


@pytest.mark.parametrize("mode", sorted(dp.MODE_VALUES))
def test_each_mode_is_plausible(mode):
    assert dp.check_values(devices("inverter3", "mode", mode)) == []


@pytest.mark.parametrize("mode", [0, 5, 7, 9, 255])
def test_other_modes_are_rejected(mode):
    assert dp.check_values(devices("inverter3", "mode", mode)) != []


def test_a_typical_recorded_set_of_devices_passes():
    typical = {
        "inverters": {
            "73124CBA": {
                "Date": "2026-01-01",
                "Time": "12:00:00",
                "ID": "73124CBA",
                "Uptime": 123456,
                "Interval": 300,
                "Temp": 35.5,
                "Eday": 4000.0,
                "Eac": 100.0,
                "Vac": 230.0,
                "Iac": 4.5,
                "Freq": 50.0,
                "Vdc": 350.0,
                "Etot": 100000.0,
                "Pmax": 5000.0,
                "Pac": 1000.0,
            },
        },
        "optimizers": {
            "0A": {
                "Vmod": 38.0,
                "Vopt": 37.0,
                "Imod": 8.5,
                "Eday": 120.0,
                "Temp": 40.0,
                "Uptime": 1000,
                "Inverter": "73124CBA",
            },
        },
        "events": {"5": {"Type": 118, "Event1": 0}},
    }

    assert dp.check_values(typical) == []


def test_a_violation_names_the_kind_device_field_and_value():
    violations = dp.check_values(devices("inverter", "Pmax", 6.9513e34))

    assert violations == [("inverter", "1", "Pmax", 6.9513e34)]


def test_the_3_phase_limits_apply_when_the_inverter_has_vac1():
    devs = {"inverters": {"1": {"Vac1": 230.0, "Pmax": 6.9513e34}}}

    assert dp.check_values(devs) == []


def test_the_1_phase_limits_apply_without_vac1():
    devs = {"inverters": {"1": {"Pmax": 60000.0}}}

    assert dp.check_values(devs) == [("inverter", "1", "Pmax", 60000.0)]


def test_each_device_is_judged_on_its_own():
    devs = {
        "inverters": {
            "1": {"Vac1": 230.0, "mode": 4},
            "2": {"Vac1": 230.0, "mode": 5},
            "3": {"Pmax": 5000.0},
        }
    }

    assert dp.check_values(devs) == [("inverter3", "2", "mode", 5)]


def test_events_and_other_devices_are_not_checked():
    devs = {
        "events": {"1": {"Type": 999, "Event1": -5}},
        "other": {"Anything": NAN},
    }

    assert dp.check_values(devs) == []


def test_no_devices_pass():
    assert dp.check_values({"inverters": {}, "optimizers": {}}) == []
