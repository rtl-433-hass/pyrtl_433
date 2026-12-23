"""Unit-variant and model-scoped mappings added from upstream decoder analysis.

rtl_433 can rename a field before it ever reaches a consumer: ``-C customary``
and ``-C si`` (``convert`` in a config file) rewrite the *key* as well as the
value, so ``temperature_1_C`` arrives as ``temperature_1_F`` and
``pressure_kPa`` as ``pressure_PSI``. A library that maps only one spelling
silently loses the sensor for every user of the other conversion mode. The
closure test below keeps the two spellings in step.

The rules are a transcription of ``data_acquired_handler`` in rtl_433's
``src/r_api.c`` (first matching suffix wins):
https://github.com/merbanan/rtl_433/blob/c7b4bc9a4bd333b304b8cf8f92625f74a63ae9de/src/r_api.c#L806-L944
"""

from __future__ import annotations

import pytest

from pyrtl_433.library import load_library, lookup

# (suffix rtl_433 matches, suffix it is renamed to, unit the renamed key carries)
_CUSTOMARY_RULES = (
    ("_C", "_F", "°F"),
    ("_km_h", "_mi_h", "mph"),
    ("_m_s", "_mi_h", "mph"),
    ("_mm", "_in", "in"),
    ("_mm_h", "_in_h", "in/h"),
    ("_hPa", "_inHg", "inHg"),
    ("_kPa", "_PSI", "psi"),
)
_SI_RULES = (
    ("_F", "_C", "°C"),
    ("_mi_h", "_km_h", "km/h"),
    ("_in", "_mm", "mm"),
    ("_in_h", "_mm_h", "mm/h"),
    ("_inHg", "_hPa", "hPa"),
    ("_PSI", "_kPa", "kPa"),
)

# Keys inherited from the upstream Home Assistant script that no rtl_433 decoder
# emits any more (checked against every ``data_make`` call at the commit above),
# so rtl_433 never has one to convert.
_NEVER_EMITTED = frozenset(
    {"gust_speed_km_h", "gust_speed_m_s", "wind_speed_km_h", "wind_speed_m_s"}
)


def _converted(field_key: str, rules) -> tuple[str, str] | None:
    """Return ``(renamed key, expected unit)`` for a key rtl_433 would convert."""
    for old, new, unit in rules:
        if field_key.endswith(old):
            return field_key.replace(old, new), unit
    return None


def _conversion_cases() -> list[tuple[str, str, str]]:
    registry, _ = load_library()
    cases = []
    for rules in (_CUSTOMARY_RULES, _SI_RULES):
        for field_key in sorted(set(registry.flat) - _NEVER_EMITTED):
            converted = _converted(field_key, rules)
            if converted is not None:
                cases.append((field_key, *converted))
    return cases


@pytest.fixture(scope="module")
def library():
    """Load the shipped device library once for the module."""
    return load_library()


def test_conversion_cases_cover_both_directions():
    """Guard the parametrization: an empty case list would pass vacuously."""
    sources = {source for source, _, _ in _conversion_cases()}
    assert {"temperature_C", "temperature_F", "pressure_kPa", "pressure_PSI"} <= sources


@pytest.mark.parametrize(("source", "target", "unit"), _conversion_cases())
def test_unit_converted_key_is_mapped_like_its_source(library, source, target, unit):
    """A key rtl_433 renames under ``-C`` maps to the same kind of entity."""
    registry, _ = library
    original = registry.flat[source]

    converted = registry.flat.get(target)
    assert converted is not None, (
        f"{source} is mapped, but rtl_433's unit conversion renames it to "
        f"{target}, which is not: add {target} next to it"
    )
    assert converted.platform == original.platform
    assert converted.device_class == original.device_class
    assert converted.name == original.name
    assert converted.unit_of_measurement == unit


def test_bare_temperature_is_scoped_to_oria(library):
    """Only Oria-WA150KM is known to mean Celsius by a bare ``temperature``."""
    registry, _ = library

    scoped = lookup("temperature", "Oria-WA150KM", registry=registry)
    assert scoped is not None
    assert (scoped.device_class, scoped.unit_of_measurement) == ("temperature", "°C")
    assert lookup("temperature", registry=registry) is None
    assert lookup("temperature", "Acurite-Tower", registry=registry) is None


def test_battery_voltage_is_a_diagnostic_except_on_a_battery_monitor(library):
    """``battery_V`` is the sensor's own cell, except where it is the reading."""
    registry, _ = library

    own_cell = lookup("battery_V", "EcoWitt-WH40", registry=registry)
    assert own_cell is not None
    assert own_cell.entity_category == "diagnostic"
    assert own_cell.name == "Battery voltage"

    monitored = lookup("battery_V", "BM5-v2", registry=registry)
    assert monitored is not None
    assert monitored.entity_category is None
    assert (monitored.device_class, monitored.unit_of_measurement) == ("voltage", "V")
    # Same suffix either way, so the unique id does not depend on the scoping.
    assert monitored.object_suffix == own_cell.object_suffix

    # The BM5-only percentage keys name no subject, so they stay model-scoped.
    for field_key in ("charge_pct", "health_pct", "starting_V"):
        assert lookup(field_key, "BM5-v2", registry=registry) is not None
        assert lookup(field_key, registry=registry) is None
