"""Tests for the device-library loader and value transforms.

These exercise the shipped library's mapping semantics: descriptor resolution,
the coerce -> scale -> offset -> round transform pipeline, binary payload
mapping (including the inverted ``closed`` contact and the ``battery_ok``
percentage), skip-key exclusion, and the user-override merge.
"""

from __future__ import annotations

import json

import pytest
import yaml

from pyrtl_433.library import (
    apply_transform,
    event_driven_field_keys,
    load_library,
    lookup,
    merge_overrides,
    normalize_overrides,
    should_skip,
    validate_user_mappings,
)
from pyrtl_433.normalizer import normalize


@pytest.fixture(scope="module")
def library():
    """Load the shipped device library once for the module."""
    return load_library()


def test_lookup_resolves_representative_descriptors(library):
    """A handful of representative fields resolve to the expected descriptors."""
    registry, _ = library

    temp = lookup("temperature_C", registry=registry)
    assert temp is not None
    assert temp.platform == "sensor"
    assert temp.device_class == "temperature"
    assert temp.unit_of_measurement == "°C"
    assert temp.state_class == "measurement"
    assert temp.object_suffix == "T"

    power = lookup("power_W", registry=registry)
    assert power is not None
    assert power.device_class == "power"
    assert power.unit_of_measurement == "W"

    energy = lookup("energy_kWh", registry=registry)
    assert energy is not None
    assert energy.state_class == "total_increasing"

    # A field that has no mapping returns None.
    assert lookup("totally_unknown_field", registry=registry) is None


def test_device_class_fields_have_no_explicit_name(library):
    """Fields whose name is just the device class ship with ``name=None``.

    A null/omitted ``name`` lets Home Assistant derive (and translate) the
    entity name from ``device_class``. Fields whose label differs from the
    device class keep an explicit name.
    """
    registry, _ = library

    # Auto-named: name omitted so HA names them from device_class.
    for field_key in ("temperature_C", "humidity", "power_W", "wind_avg_m_s"):
        assert lookup(field_key, registry=registry).name is None, field_key

    # Explicit name retained where it carries more than the device class.
    assert lookup("ad_raw", registry=registry).name == "AD raw"
    assert lookup("rssi", registry=registry).name == "RSSI"
    # The gust variants are unified to one label regardless of source field.
    for field_key in ("gust_speed_km_h", "wind_max_km_h", "wind_max_m_s"):
        assert lookup(field_key, registry=registry).name == "Gust speed", field_key


def test_wh51_soil_ad_and_boost_resolve_as_diagnostics(library):
    """The WH51 `ad_raw` and `boost` fields map to integer diagnostic sensors."""
    registry, _ = library

    ad_raw = lookup("ad_raw", registry=registry)
    assert ad_raw is not None
    assert ad_raw.platform == "sensor"
    assert ad_raw.entity_category == "diagnostic"
    assert ad_raw.object_suffix == "ad_raw"
    # Raw ADC count is coerced to a plain int (no unit / device_class).
    assert ad_raw.unit_of_measurement is None
    assert apply_transform(ad_raw, "278") == 278

    boost = lookup("boost", registry=registry)
    assert boost is not None
    assert boost.platform == "sensor"
    assert boost.entity_category == "diagnostic"
    assert boost.object_suffix == "boost"
    assert apply_transform(boost, "7") == 7


def test_event_fields_resolve_to_event_platform(library):
    """The shipped event fields resolve to ``event`` descriptors.

    Each carries the expected ``EventDeviceClass`` value (a plain string on the
    descriptor) and keeps its declared object_suffix. ``motion`` is intentionally
    NOT here: it is now a ``binary_sensor`` (see
    ``test_motion_resolves_to_binary_sensor``).
    """
    registry, _ = library

    expected = {
        "button": "button",
        "secret_knock": "doorbell",
    }
    for field_key, device_class in expected.items():
        descriptor = lookup(field_key, registry=registry)
        assert descriptor is not None, field_key
        assert descriptor.platform == "event", field_key
        assert descriptor.device_class == device_class, field_key
        # Event descriptors stringify the value directly: no transform/payload.
        assert descriptor.value_transform is None, field_key
        assert descriptor.payload is None, field_key
        # The object_suffix is the field key for all three shipped examples.
        assert descriptor.object_suffix == field_key, field_key

    # The doorbell ``secret_knock`` descriptor maps its raw values to the
    # standardized Home Assistant doorbell types so the entity advertises
    # ``ring`` (and stays compliant with the doorbell standard). The plain
    # ``button`` field carries no map (its values stringify verbatim).
    secret_knock = lookup("secret_knock", registry=registry)
    assert secret_knock.event_map == {"0": "ring", "1": "secret_knock"}
    assert lookup("button", registry=registry).event_map is None


def test_event_fields_not_in_skip_set(library):
    """None of the event field keys is excluded by the skip-key set."""
    _, skip_keys = library
    for field_key in ("button", "secret_knock"):
        assert should_skip(field_key, skip_keys) is False, field_key


def test_motion_resolves_to_binary_sensor(library):
    """``motion`` is a detect-only occupancy binary_sensor with a clear delay.

    It moved off the ``event`` platform: it resolves to a ``binary_sensor``
    descriptor with ``device_class == "occupancy"``, only an ``on`` token
    (raw "1"), and a 90s ``clear_delay`` driving the synthesized auto-off.
    """
    registry, skip_keys = library

    motion = lookup("motion", registry=registry)
    assert motion is not None
    assert motion.platform == "binary_sensor"
    assert motion.device_class == "occupancy"
    assert motion.clear_delay == 90
    assert motion.payload == {"on": "1"}
    # Detect-only: raw "1" is on; anything else is unknown (not off).
    assert apply_transform(motion, "1") is True
    assert apply_transform(motion, 1) is True
    assert apply_transform(motion, 0) is None
    # Not skipped.
    assert should_skip("motion", skip_keys) is False


def test_existing_fields_keep_original_platform(library):
    """Adding the event mappings did not change existing descriptors' platforms."""
    registry, _ = library

    # A representative sensor and binary_sensor field keep their platform.
    assert lookup("temperature_C", registry=registry).platform == "sensor"
    assert lookup("tamper", registry=registry).platform == "binary_sensor"


def test_security_loop_bits_are_primary_entities(library):
    """The Honeywell/Vivint loop contacts are primary entities, not diagnostics.

    Upstream's ``rtl_433_mqtt_hass.py`` marks ``contact_open``/``reed_open``
    ``entity_category: diagnostic`` with ``device_class: safety``, inherited by
    copy-paste from the adjacent ``tamper`` block in merbanan/rtl_433#2881. On a
    Honeywell 5800 device these bits *are* the primary entity, so the library
    diverges; see the block comment in ``data/binary_states.yaml``. Pinned here
    so a future re-sync with the upstream table cannot silently revert it.
    """
    registry, _ = library

    for field_key in ("contact_open", "reed_open"):
        descriptor = lookup(field_key, registry=registry)
        assert descriptor.entity_category is None, field_key
        assert descriptor.device_class == "opening", field_key
        # Both are emitted by the same device, so neither may derive its name
        # from the shared device class.
        assert descriptor.name is not None, field_key

    # `alarm` is loop 3 here but the primary signal on other decoders.
    assert lookup("alarm", registry=registry).entity_category is None
    # `tamper` is non-primary everywhere and keeps the upstream category.
    assert lookup("tamper", registry=registry).entity_category == "diagnostic"


def test_event_driven_flag_parsed_from_library(library):
    """The ``event_driven`` flag is parsed onto the relevant binary descriptors."""
    registry, _ = library

    # Event-driven state fields carry the flag; diagnostic bits do not.
    assert lookup("motion", registry=registry).event_driven is True
    assert lookup("contact_open", registry=registry).event_driven is True
    assert lookup("closed", registry=registry).event_driven is True
    assert lookup("tamper", registry=registry).event_driven is False
    assert lookup("temperature_C", registry=registry).event_driven is False


def test_event_driven_field_keys_derivation(library):
    """The derived set covers event-platform + flagged fields, excludes diagnostics."""
    registry, _ = library

    keys = event_driven_field_keys(registry)

    # platform: event fields auto-qualify (no flag needed).
    assert {"button", "secret_knock"} <= keys
    # event_driven: true binary_sensors are included.
    assert {"motion", "contact_open", "reed_open", "closed", "alarm"} <= keys
    # Diagnostic bits and periodic measurements are excluded.
    assert keys.isdisjoint({"tamper", "battery_ok", "temperature_C", "humidity"})


def _with_model_overrides(library, models):
    registry, skip_keys = library
    merged, _ = merge_overrides(registry, skip_keys, {"models": models})
    return merged


def test_event_driven_field_keys_includes_model_scoped(library):
    """A model-scoped event-driven descriptor counts for its own model."""
    merged = _with_model_overrides(
        library,
        {
            "Acme-9000": {
                "blip": {
                    "platform": "binary_sensor",
                    "device_class": "motion",
                    "name": "Blip",
                    "object_suffix": "blip",
                    "payload": {"on": "1", "off": "0"},
                    "event_driven": True,
                },
                "ping": {
                    "platform": "event",
                    "device_class": None,
                    "name": "Ping",
                    "object_suffix": "ping",
                },
            }
        },
    )

    keys = event_driven_field_keys(merged, model="Acme-9000")
    assert {"blip", "ping"} <= keys
    # The global set still applies to the scoped model.
    assert {"motion", "contact_open", "button"} <= keys


def test_model_scoped_event_driven_does_not_leak_to_other_models(library):
    """A scoped entry on a generic key must not mark other emitters event-driven.

    Classification used to union every model's scoped keys into one set, so a
    Kerui-only ``water`` entry would have pinned the periodic Acurite probe and
    Vaillant thermostat (which also emit ``water``) to never-expire.
    """
    merged = _with_model_overrides(
        library,
        {
            "Kerui-Security": {
                "water": {
                    "platform": "binary_sensor",
                    "device_class": "moisture",
                    "name": None,
                    "object_suffix": "water",
                    "payload": {"on": "1"},
                    "clear_delay": 90,
                    "event_driven": True,
                }
            }
        },
    )

    assert "water" in event_driven_field_keys(merged, model="Kerui-Security")
    assert "water" not in event_driven_field_keys(merged, model="Acurite-00275rm")
    # No model resolves the global table only, matching ``lookup``.
    assert "water" not in event_driven_field_keys(merged)


def test_model_scoped_entry_can_opt_a_global_key_out(library):
    """A scoped non-event-driven entry overrides a globally event-driven key."""
    merged = _with_model_overrides(
        library,
        {
            "Chatty-Contact": {
                "contact_open": {
                    "platform": "binary_sensor",
                    "device_class": "opening",
                    "name": "Contact open",
                    "object_suffix": "contact_open",
                    "payload": {"on": "1", "off": "0"},
                }
            }
        },
    )

    assert "contact_open" not in event_driven_field_keys(merged, model="Chatty-Contact")
    assert "contact_open" in event_driven_field_keys(merged, model="Other")
    assert "contact_open" in event_driven_field_keys(merged)


def test_event_driven_field_keys_agrees_with_lookup(library):
    """Per model, membership is exactly "``lookup`` resolves an event-driven entry"."""
    merged = _with_model_overrides(
        library,
        {
            "Acme-9000": {
                "blip": {
                    "platform": "binary_sensor",
                    "device_class": "motion",
                    "name": "Blip",
                    "object_suffix": "blip",
                    "event_driven": True,
                },
                "motion": {
                    "platform": "binary_sensor",
                    "device_class": "occupancy",
                    "name": "Motion",
                    "object_suffix": "motion",
                },
            }
        },
    )
    candidates = set(merged.flat) | set(merged.models["Acme-9000"])

    for model in (None, "Acme-9000", "Unknown-Model"):
        keys = event_driven_field_keys(merged, model=model)
        expected = set()
        for key in candidates:
            desc = lookup(key, model, registry=merged)
            if desc is not None and (desc.platform == "event" or desc.event_driven):
                expected.add(key)
        assert keys == expected, model


def test_invalid_event_driven_value_is_ignored():
    """A non-bool ``event_driven`` is dropped, defaulting the field to periodic."""
    registry, _ = load_library()
    merged, _ = merge_overrides(
        registry,
        set(),
        {
            "wobble": {
                "platform": "binary_sensor",
                "device_class": "motion",
                "name": "Wobble",
                "object_suffix": "wobble",
                "payload": {"on": "1", "off": "0"},
                "event_driven": "yes-please",  # not a bool -> ignored
            }
        },
    )

    assert lookup("wobble", registry=merged).event_driven is False
    assert "wobble" not in event_driven_field_keys(merged)


def test_sensor_transform_pipeline(library):
    """``apply_transform`` rounds, scales, offsets, and coerces as configured."""
    registry, _ = library

    # round: 1
    temp = lookup("temperature_C", registry=registry)
    assert apply_transform(temp, 21.37) == 21.4

    # scale: 3.6, round: 2 -> m/s converted to km/h.
    wind = lookup("wind_avg_m_s", registry=registry)
    assert apply_transform(wind, 3.5) == 12.6

    # int: true forces integer coercion.
    co2 = lookup("co2_ppm", registry=registry)
    assert apply_transform(co2, "812") == 812
    assert isinstance(apply_transform(co2, "812"), int)

    # battery_ok is a *percentage sensor*: scale 99, offset 1, round 0.
    battery = lookup("battery_ok", registry=registry)
    assert battery.platform == "sensor"
    assert apply_transform(battery, 1) == 100
    assert apply_transform(battery, 0) == 1

    # Non-numeric values pass through untouched.
    assert apply_transform(temp, "n/a") == "n/a"
    # None short-circuits to None.
    assert apply_transform(temp, None) is None


def test_binary_payload_mapping(library):
    """Binary descriptors map raw values to bool, honoring inverted payloads."""
    registry, _ = library

    # detect_wet: on == "1".
    wet = lookup("detect_wet", registry=registry)
    assert wet.platform == "binary_sensor"
    assert apply_transform(wet, 1) is True
    assert apply_transform(wet, "1") is True
    assert apply_transform(wet, 0) is False

    # closed: inverted -> on == "0" (0 means the contact is open).
    closed = lookup("closed", registry=registry)
    assert closed.device_class == "opening"
    assert apply_transform(closed, 0) is True
    assert apply_transform(closed, 1) is False

    # A value matching neither token yields None (unknown), not a crash.
    assert apply_transform(wet, "maybe") is None


def test_scm_meter_diagnostic_fields_resolve(library):
    """The SCM-family identity / tamper fields resolve to diagnostic sensors.

    Field names are verbatim from upstream rtl_433 and case-sensitive: SCMplus
    emits CamelCase (``MeterType``), ERT-SCM lower_snake_case (``ert_type``).
    """
    registry, _ = library

    for field_key, suffix in (
        ("MeterType", "metertype"),
        ("ProtocolID", "protocolid"),
        ("EndpointType", "endpointtype"),
        ("Tamper", "tamper_raw"),
        ("ert_type", "erttype"),
        ("physical_tamper", "phytamper"),
        ("encoder_tamper", "enctamper"),
    ):
        descriptor = lookup(field_key, registry=registry)
        assert descriptor is not None, field_key
        assert descriptor.platform == "sensor", field_key
        assert descriptor.entity_category == "diagnostic", field_key
        # Metadata, not measurements: no device_class, unit, or state_class.
        assert descriptor.device_class is None, field_key
        assert descriptor.unit_of_measurement is None, field_key
        assert descriptor.state_class is None, field_key
        assert descriptor.object_suffix == suffix, field_key


def test_meter_type_is_enabled_and_other_meter_diagnostics_are_not(library):
    """``MeterType`` ships enabled; the noisier meter diagnostics do not.

    ``MeterType`` is what distinguishes two otherwise-identical SCMplus meters
    (gas vs water), so it is worth an entity by default.
    """
    registry, _ = library

    assert lookup("MeterType", registry=registry).enabled_by_default is True
    for field_key in (
        "ProtocolID",
        "EndpointType",
        "Tamper",
        "ert_type",
        "physical_tamper",
        "encoder_tamper",
    ):
        descriptor = lookup(field_key, registry=registry)
        assert descriptor.enabled_by_default is False, field_key


def test_scmplus_tamper_does_not_shadow_binary_tamper(library):
    """``Tamper`` (SCMplus, hex string) is distinct from ``tamper`` (boolean).

    Lookup is case-sensitive, so the two coexist. They must not collide on
    ``object_suffix`` either, since that is what the entity unique_id is built
    from and a device emitting both would otherwise lose one entity.
    """
    registry, _ = library

    scmplus = lookup("Tamper", registry=registry)
    binary = lookup("tamper", registry=registry)

    assert scmplus.platform == "sensor"
    assert binary.platform == "binary_sensor"
    assert binary.device_class == "safety"
    assert scmplus.object_suffix != binary.object_suffix


def test_meter_tamper_counters_coerce_to_int(library):
    """The ERT-SCM 2-bit tamper counters and ert_type coerce to ``int``."""
    registry, _ = library

    for field_key in ("physical_tamper", "encoder_tamper", "ert_type"):
        descriptor = lookup(field_key, registry=registry)
        value = apply_transform(descriptor, "3")
        assert value == 3, field_key
        assert isinstance(value, int), field_key


def test_scmplus_string_diagnostics_pass_through_unchanged(library):
    """The hex/string meter diagnostics are surfaced verbatim, not coerced."""
    registry, _ = library

    assert apply_transform(lookup("MeterType", registry=registry), "Water") == "Water"
    assert apply_transform(lookup("Tamper", registry=registry), "0x0000") == "0x0000"
    assert apply_transform(lookup("EndpointType", registry=registry), "0x1B") == "0x1B"


def test_should_skip_excludes_skip_keys(library):
    """Identity / transport keys are skipped; measurement keys are not."""
    registry, skip_keys = library

    # Identity / transport keys from the shipped _skip_keys.yaml.
    for key in ("model", "id", "channel", "subtype", "mic", "protocol", "freq1"):
        assert should_skip(key, skip_keys) is True

    # SCMplus duplicate-identity / transport fields: EndpointID repeats ``id``
    # and PacketCRC is the frame checksum. Skipped *and* unmapped, so they
    # neither build an entity nor show up as unmatched in diagnostics.
    for key in ("EndpointID", "PacketCRC"):
        assert should_skip(key, skip_keys) is True
        assert lookup(key, registry=registry) is None, key

    # Measurement keys (and ``time``, which the library maps to a timestamp
    # sensor, and ``freq``, mapped to a diagnostic Frequency sensor) must not be
    # skipped.
    for key in ("temperature_C", "humidity", "power_W", "time", "freq"):
        assert should_skip(key, skip_keys) is False


def test_user_override_merges_and_adds(library):
    """A user-override object overrides an existing field and adds a new one."""
    registry, skip_keys = library

    overrides = {
        # Override the existing temperature_C descriptor.
        "temperature_C": {
            "platform": "sensor",
            "device_class": "temperature",
            "unit_of_measurement": "K",
            "state_class": "measurement",
            "name": "Kelvin Temp",
            "object_suffix": "K",
        },
        # Add a brand-new field not in the shipped library.
        "vendor_special_field": {
            "platform": "sensor",
            "name": "Special",
            "object_suffix": "SPC",
        },
        # Extend the skip-key set.
        "skip_keys": ["vendor_noise"],
    }

    merged, merged_skips = merge_overrides(registry, skip_keys, overrides)

    # Override replaced the shipped descriptor.
    overridden = lookup("temperature_C", registry=merged)
    assert overridden.unit_of_measurement == "K"
    assert overridden.name == "Kelvin Temp"

    # New field is present.
    added = lookup("vendor_special_field", registry=merged)
    assert added is not None
    assert added.object_suffix == "SPC"

    # Skip set was unioned with the override.
    assert "vendor_noise" in merged_skips

    # The base registry is untouched (pure merge).
    assert lookup("temperature_C", registry=registry).unit_of_measurement == "°C"


def test_user_override_absent_is_noop(library):
    """An empty override object means inputs come back unchanged."""
    registry, skip_keys = library
    merged, merged_skips = merge_overrides(registry, skip_keys, {})
    assert merged == registry
    assert merged_skips == skip_keys


def test_merge_overrides_ignores_malformed_entry(library):
    """A malformed override entry is dropped without taking down the merge."""
    registry, skip_keys = library
    merged, _ = merge_overrides(
        registry,
        skip_keys,
        {
            "bad_entry": "not-a-mapping",
            "good_entry": {
                "platform": "sensor",
                "name": "Good",
                "object_suffix": "G",
            },
        },
    )
    assert lookup("bad_entry", registry=merged) is None
    assert lookup("good_entry", registry=merged) is not None


# --------------------------------------------------------------------------- #
# Component A — model-scoped lookup + specificity-first precedence.            #
# --------------------------------------------------------------------------- #
# An illustrative, non-real model string (the shipped library intentionally
# carries no speculative real-meter consumption mapping, so tests synthesize one
# via merge_overrides).
ILLUSTRATIVE_MODEL = "Illustrative-Meter-Example"

# A model-scoped consumption_data descriptor for the illustrative model: a real
# device_class + a convertible base unit + total_increasing + a scale, i.e. the
# Energy-dashboard-eligible shape Component A enables.
_MODEL_CONSUMPTION = {
    "platform": "sensor",
    "device_class": "energy",
    "unit_of_measurement": "kWh",
    "state_class": "total_increasing",
    "name": "Illustrative Consumption",
    "object_suffix": "consumption",
    "value_transform": {"scale": 0.01},
}


def test_model_scoped_lookup_resolves_then_falls_back_to_global(library):
    """A model-scoped entry wins for its model; other models keep the global one.

    Merging a synthetic ``models:`` block for an illustrative model overrides the
    *global* unitless ``consumption_data`` descriptor only for that model; any
    other model still resolves the shipped global descriptor, and a non-meter
    field (``temperature_C``) is unaffected for the matching model.
    """
    registry, skip_keys = library
    merged, _ = merge_overrides(
        registry,
        skip_keys,
        {"models": {ILLUSTRATIVE_MODEL: {"consumption_data": _MODEL_CONSUMPTION}}},
    )

    # Matching model -> the model-scoped descriptor (Energy-dashboard-eligible).
    scoped = lookup("consumption_data", ILLUSTRATIVE_MODEL, merged)
    assert scoped is not None
    assert scoped.device_class == "energy"
    assert scoped.unit_of_measurement == "kWh"
    assert scoped.state_class == "total_increasing"
    assert scoped.value_transform == {"scale": 0.01}

    # A different model -> the shipped global (unitless) descriptor.
    other = lookup("consumption_data", "Some-Other-Model", merged)
    assert other is not None
    assert other.device_class is None
    assert other.unit_of_measurement is None
    assert other.value_transform == {"int": True}

    # No model context -> the global descriptor too.
    assert lookup("consumption_data", registry=merged).device_class is None

    # A non-meter field is unaffected for the matching model (no regression): it
    # still resolves the shipped global temperature descriptor.
    temp = lookup("temperature_C", ILLUSTRATIVE_MODEL, merged)
    assert temp is not None
    assert temp.device_class == "temperature"
    assert temp.unit_of_measurement == "°C"


def test_precedence_specificity_first(library):
    """Specificity-first: user-model > shipped-model > user-global > shipped-global.

    The decisive case is **shipped-model > user-global**: a shipped model-scoped
    entry must outrank a user-override *global* entry for a matching model.
    """
    registry, skip_keys = library
    field = "consumption_data"

    # Build a base registry that already carries a *shipped-equivalent*
    # model-scoped entry for (ILLUSTRATIVE_MODEL, field).
    shipped_model = dict(_MODEL_CONSUMPTION, name="Shipped Model")
    base, base_skips = merge_overrides(
        registry,
        skip_keys,
        {"models": {ILLUSTRATIVE_MODEL: {field: shipped_model}}},
    )

    # User override carries BOTH a user model-scoped entry and a user global entry
    # for the same field.
    user_model = dict(_MODEL_CONSUMPTION, name="User Model", unit_of_measurement="Wh")
    user_global = {
        "platform": "sensor",
        "device_class": "gas",
        "unit_of_measurement": "m³",
        "state_class": "total_increasing",
        "name": "User Global",
        "object_suffix": "consumption",
    }
    with_user, _ = merge_overrides(
        base,
        base_skips,
        {field: user_global, "models": {ILLUSTRATIVE_MODEL: {field: user_model}}},
    )

    # user-model > shipped-model.
    assert lookup(field, ILLUSTRATIVE_MODEL, with_user).name == "User Model"

    # Drop the user model entry: the *shipped* model entry still wins over the
    # user *global* entry for the matching model (the decisive specificity-first
    # case).
    shipped_model_only, _ = merge_overrides(base, base_skips, {field: user_global})
    decided = lookup(field, ILLUSTRATIVE_MODEL, shipped_model_only)
    assert decided.name == "Shipped Model"
    assert decided.device_class == "energy"

    # A non-matching model falls through to the user global entry.
    non_matching = lookup(field, "Some-Other-Model", shipped_model_only)
    assert non_matching.name == "User Global"
    assert non_matching.device_class == "gas"


# --------------------------------------------------------------------------- #
# validate_user_mappings — the UI accept/reject contract.                      #
# --------------------------------------------------------------------------- #
def test_validate_user_mappings_accepts_valid_object():
    """A well-formed override object (flat + skip_keys) returns no problems."""
    data = {
        "temperature_C": {
            "platform": "sensor",
            "name": "Kelvin Temp",
            "object_suffix": "K",
            "unit_of_measurement": "K",
        },
        "skip_keys": ["vendor_noise"],
    }
    assert validate_user_mappings(data) == []
    # ``None`` (an empty mapping) is also valid.
    assert validate_user_mappings(None) == []


def test_validate_user_mappings_flags_missing_platform():
    """An entry missing the required ``platform`` names that field in a problem."""
    problems = validate_user_mappings(
        {"vendor_field": {"name": "X", "object_suffix": "X"}}
    )
    assert any("vendor_field" in p and "platform" in p for p in problems)


def test_validate_user_mappings_flags_bad_skip_keys_type():
    """A non-list ``skip_keys`` produces a problem naming the ``skip_keys`` field."""
    problems = validate_user_mappings({"skip_keys": "not-a-list"})
    assert any(p.startswith("skip_keys") for p in problems)


def test_validate_user_mappings_flags_unknown_platform():
    """An unsupported ``platform`` value is rejected with a field-naming problem."""
    problems = validate_user_mappings(
        {
            "vendor_field": {
                "platform": "switch",
                "name": "X",
                "object_suffix": "X",
            }
        }
    )
    assert any("vendor_field" in p and "switch" in p for p in problems)


def test_validate_user_mappings_rejects_non_mapping_top_level():
    """A non-mapping top level yields a single self-contained problem."""
    problems = validate_user_mappings(["not", "a", "mapping"])
    assert len(problems) == 1
    assert "object" in problems[0]


# --------------------------------------------------------------------------- #
# normalize_overrides — JSON-safe, payload-canonical round-trip.               #
# --------------------------------------------------------------------------- #
def test_normalize_overrides_canonicalizes_bare_on_off_and_round_trips(library):
    """A binary payload with bare ``on``/``off`` becomes string keys and resolves.

    Building the input via ``yaml.safe_load`` genuinely yields ``True``/``False``
    dict keys (YAML 1.1 parses unquoted ``on``/``off`` as booleans). After
    ``normalize_overrides`` the keys are the canonical strings ``"on"``/``"off"``,
    so the result is ``json.dumps``-able (no non-string keys), and feeding it
    through ``merge_overrides`` + ``apply_transform`` resolves the binary value.
    """
    registry, skip_keys = library

    parsed = yaml.safe_load(
        "battery_low:\n"
        "  platform: binary_sensor\n"
        "  device_class: battery\n"
        "  name: Battery Low\n"
        "  object_suffix: BL\n"
        "  payload:\n"
        "    on: '0'\n"
        "    off: '1'\n"
    )
    # Sanity: PyYAML really did give us boolean keys we need to canonicalise.
    assert set(parsed["battery_low"]["payload"]) == {True, False}

    normalized = normalize_overrides(parsed)

    # Boolean keys are gone; canonical string keys remain.
    payload = normalized["battery_low"]["payload"]
    assert set(payload) == {"on", "off"}
    assert payload == {"on": "0", "off": "1"}
    # JSON-serialisable (would raise if any non-string keys survived).
    assert json.loads(json.dumps(normalized)) == normalized

    # The original input is untouched (pure).
    assert set(parsed["battery_low"]["payload"]) == {True, False}

    # Merge the normalized override and confirm the binary value resolves: on=='0'.
    merged, _ = merge_overrides(registry, skip_keys, normalized)
    descriptor = lookup("battery_low", registry=merged)
    assert descriptor is not None
    assert descriptor.platform == "binary_sensor"
    assert apply_transform(descriptor, "0") is True
    assert apply_transform(descriptor, "1") is False


def test_normalize_overrides_returns_empty_for_non_mapping():
    """A non-mapping input normalizes to an empty dict (never raises)."""
    assert normalize_overrides("nope") == {}
    assert normalize_overrides(None) == {}


# --------------------------------------------------------------------------- #
# Per-entry isolation — two override dicts produce independent registries.     #
# --------------------------------------------------------------------------- #
def test_per_override_isolation_does_not_cross_contaminate(library):
    """Two distinct override sets yield independent merged registries.

    This is the pure-merge core of the per-hub library wiring: hub A overrides
    temperature to Kelvin, hub B overrides it to Fahrenheit and adds a private
    field. Each merged registry reflects only its own override, the other's
    private field is absent, and the shared base registry is untouched.
    """
    registry, skip_keys = library

    overrides_a = {
        "temperature_C": {
            "platform": "sensor",
            "name": "A Kelvin",
            "object_suffix": "K",
            "unit_of_measurement": "K",
        }
    }
    overrides_b = {
        "temperature_C": {
            "platform": "sensor",
            "name": "B Fahrenheit",
            "object_suffix": "F",
            "unit_of_measurement": "°F",
        },
        "hub_b_only_field": {
            "platform": "sensor",
            "name": "B Only",
            "object_suffix": "BO",
        },
    }

    merged_a, _ = merge_overrides(registry, skip_keys, overrides_a)
    merged_b, _ = merge_overrides(registry, skip_keys, overrides_b)

    # Each hub sees only its own temperature override.
    assert lookup("temperature_C", registry=merged_a).unit_of_measurement == "K"
    assert lookup("temperature_C", registry=merged_b).unit_of_measurement == "°F"

    # Hub B's private field does not leak into hub A.
    assert lookup("hub_b_only_field", registry=merged_a) is None
    assert lookup("hub_b_only_field", registry=merged_b) is not None

    # The shared shipped base is untouched by either merge.
    assert lookup("temperature_C", registry=registry).unit_of_measurement == "°C"


def test_existing_themed_file_loads_identically(library, tmp_path):
    """Regression: an existing themed file loads identically via the loader.

    Re-loading the shipped library from a copy of the existing themed
    ``power_electrical.yaml`` (which carries no ``models:`` block) yields the same
    flat descriptors as the packaged load, with an empty model-scoped table —
    proving the additive ``models:`` parsing did not regress flat parsing.
    """
    from pathlib import Path
    import shutil

    registry, _ = library

    src = Path(__file__).resolve().parents[1] / "pyrtl_433" / "library" / "data"
    shutil.copy(src / "power_electrical.yaml", tmp_path / "power_electrical.yaml")

    reloaded, _ = load_library(tmp_path)
    # The themed file carries no models: block.
    assert reloaded.models == {}
    # Every descriptor it defines matches the packaged registry exactly.
    for field_key in (
        "power_W",
        "energy_kWh",
        "Consumption",
        "consumption_data",
        "ext_power",
    ):
        assert reloaded.flat[field_key] == registry.flat[field_key]


# --------------------------------------------------------------------------- #
# SCMplus `Consumption` is CamelCased to match the wire name.                  #
# --------------------------------------------------------------------------- #
def test_scmplus_consumption_key_is_camelcase(library):
    """``lookup("Consumption")`` resolves the SCMplus utility-meter descriptor.

    rtl_433's SCMplus decoder emits the field as ``Consumption`` (CamelCase,
    alongside ``MeterType`` / ``EndpointID``) and field matching is
    case-sensitive, so the shipped library must key it that way. It previously
    shipped as lowercase ``consumption``, which never matched a real event.
    """
    registry, _ = library

    descriptor = lookup("Consumption")
    assert descriptor is not None
    assert descriptor.field_key == "Consumption"
    assert descriptor.platform == "sensor"
    # Ships unitless; a real device_class/unit comes from a per-device calibration.
    assert descriptor.device_class is None
    assert descriptor.unit_of_measurement is None
    assert descriptor.state_class == "total_increasing"
    # The entity's object id is unchanged by the rename.
    assert descriptor.object_suffix == "consumption"
    assert "Consumption" in registry.flat


def test_neptune_r900_bare_consumption_ships():
    """Bare lowercase ``consumption`` ships for Neptune-R900 flow meters.

    rtl_433's Neptune-R900 decoder emits its counter as ``consumption`` (no
    suffix), distinct from ERT-SCM's ``consumption_data`` and SCMplus's
    CamelCase ``Consumption``. Lookup is case-sensitive, so all three must
    ship as separate keys that share the same unitless-counter shape and
    ``object_suffix`` (entity ids line up across meter families).
    """
    descriptor = lookup("consumption")
    assert descriptor is not None
    assert descriptor.field_key == "consumption"
    assert descriptor.platform == "sensor"
    # Ships unitless; a real device_class/unit comes from a per-device calibration.
    assert descriptor.device_class is None
    assert descriptor.unit_of_measurement is None
    assert descriptor.state_class == "total_increasing"
    assert descriptor.object_suffix == "consumption"
    # The two sibling spellings keep their own wire names.
    assert lookup("Consumption") is not None
    assert lookup("consumption_data") is not None


# --------------------------------------------------------------------------- #
# The packaged data directory ships and is what a bare load_library() finds.   #
# --------------------------------------------------------------------------- #
def test_load_library_defaults_to_the_packaged_data_directory(library):
    """A no-argument ``load_library()`` reads ``pyrtl_433/library/data``.

    The YAML is package data, not source, so it only reaches an installed wheel
    via ``[tool.setuptools.package-data]``. If that wiring breaks, ``_LIBRARY_DIR``
    resolves to a directory that does not exist and ``load_library()`` returns an
    empty registry with no skip keys and no error — every field silently unmapped.
    This pins the default to the real packaged directory and to a full load.
    """
    from pathlib import Path

    import pyrtl_433.library
    from pyrtl_433.library._loader import _LIBRARY_DIR

    package_dir = Path(pyrtl_433.library.__file__).resolve().parent
    assert _LIBRARY_DIR.resolve() == package_dir / "data"
    assert _LIBRARY_DIR.is_dir()

    yaml_files = sorted(path.name for path in _LIBRARY_DIR.glob("*.yaml"))
    assert yaml_files == [
        "_skip_keys.yaml",
        "air_quality.yaml",
        "binary_states.yaml",
        "events.yaml",
        "humidity_moisture.yaml",
        "light_uv.yaml",
        "misc.yaml",
        "power_electrical.yaml",
        "pressure.yaml",
        "rain.yaml",
        "security.yaml",
        "temperature.yaml",
        "wind.yaml",
    ]

    registry, skip_keys = library

    # Descriptor count cross-checked against an independent parse of the same
    # files, so this stays true as mappings are added but still fails loudly if
    # a file stops being read (or is read twice).
    expected_keys: set[str] = set()
    for path in _LIBRARY_DIR.glob("*.yaml"):
        if path.name.startswith("_"):
            continue
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        expected_keys |= set(data) - {"models"}
    assert set(registry.flat) == expected_keys
    assert len(registry.flat) == len(expected_keys) >= 60

    # The shipped skip list is identity/transport data, plus `extradata` for
    # privacy (SimpliSafe keypad PIN), and is stable.
    assert skip_keys == {
        "EndpointID",
        "PacketCRC",
        "channel",
        "exception",
        "extradata",
        "freq1",
        "freq2",
        "id",
        "message_type",
        "mic",
        "mod",
        "model",
        "protocol",
        "raw_message",
        "raw_msg",
        "seq",
        "sequence_num",
        "subtype",
        "type",
    }


# --------------------------------------------------------------------------- #
# Security decoders: Kerui, Interlogix, Yale, SimpliSafe (data/security.yaml). #
# Emitted values are from rtl_433 a1794a042eef0d723c298ec95139687cb61f3e06.    #
# --------------------------------------------------------------------------- #


def test_kerui_opened_is_a_two_state_contact(library):
    """Kerui emits ``opened`` = 1 on cmd 0xe and ``opened`` = 0 on cmd 0x7."""
    registry, _ = library

    opened = lookup("opened", "Kerui-Security", registry=registry)
    assert opened is not None
    assert opened.platform == "binary_sensor"
    assert opened.device_class == "opening"
    assert opened.object_suffix == "opened"
    assert opened.event_driven is True
    assert opened.clear_delay is None
    assert apply_transform(opened, 1) is True
    assert apply_transform(opened, 0) is False
    # Global: Kerui is its only emitter, so any model resolves the same entry.
    assert lookup("opened", registry=registry) is opened


def test_kerui_water_is_detect_only_and_model_scoped(library):
    """``water`` is only ever emitted as 1, so the off is synthesized."""
    registry, _ = library

    water = lookup("water", "Kerui-Security", registry=registry)
    assert water is not None
    assert water.platform == "binary_sensor"
    assert water.device_class == "moisture"
    assert water.payload == {"on": "1"}
    assert water.clear_delay == 90
    assert water.object_suffix == "water"
    assert apply_transform(water, 1) is True
    assert apply_transform(water, 0) is None
    # Vaillant emits "ON"/"off" and Acurite a 0/1 probe reading under the same
    # key, so there must be no global entry for them to fall back to.
    assert lookup("water", registry=registry) is None
    assert lookup("water", "Vaillant-VRT340f", registry=registry) is None


def test_kerui_command_fields_are_diagnostics(library):
    """``state`` / ``cmd`` describe the command; neither leaks globally."""
    registry, _ = library

    state = lookup("state", "Kerui-Security", registry=registry)
    assert state.platform == "sensor"
    assert state.name == "Last command"
    assert state.entity_category == "diagnostic"
    assert state.enabled_by_default is True
    assert state.force_update is True
    assert apply_transform(state, "tamper") == "tamper"

    cmd = lookup("cmd", "Kerui-Security", registry=registry)
    assert cmd.platform == "sensor"
    assert cmd.entity_category == "diagnostic"
    assert cmd.enabled_by_default is False
    assert apply_transform(cmd, 14) == 14

    # Generic names: other decoders' `state` / `cmd` stay unmapped.
    for field_key in ("state", "cmd"):
        assert lookup(field_key, registry=registry) is None, field_key
        assert lookup(field_key, "Honeywell-Security", registry=registry) is None


def test_kerui_detect_only_globals_still_resolve(library):
    """Kerui's other conditional fields fall through to the global entries."""
    registry, _ = library

    for field_key in ("motion", "tamper", "battery_ok"):
        assert lookup(field_key, "Kerui-Security", registry=registry) is lookup(
            field_key, registry=registry
        ), field_key


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5])
def test_interlogix_switches_are_text_sensors(library, n):
    """Latch polarity varies by subtype, so ``switchN`` passes the string through."""
    registry, _ = library
    field_key = f"switch{n}"

    switch = lookup(field_key, "Interlogix-Security", registry=registry)
    assert switch is not None
    assert switch.platform == "sensor"
    assert switch.device_class is None
    assert switch.entity_category is None
    assert switch.enabled_by_default is True
    assert switch.payload is None
    assert switch.name == f"Switch {n}"
    assert switch.object_suffix == field_key
    assert apply_transform(switch, "OPEN") == "OPEN"
    assert apply_transform(switch, "CLOSED") == "CLOSED"
    assert lookup(field_key, registry=registry) is None


def test_interlogix_raw_message_and_subtype_are_not_entities(library):
    """``raw_message`` is transport noise; ``subtype`` is device identity."""
    _, skip_keys = library
    event = {
        "model": "Interlogix-Security",
        "subtype": "contact",
        "id": "a7106d",
        "switch1": "OPEN",
        "raw_message": "cd15b8",
    }

    normalized = normalize(event, skip_keys)
    assert normalized.device_key == "Interlogix-Security-a7106d-stcontact"
    assert set(normalized.fields) == {"switch1"}


def test_yale_hsa_fields_are_raw_sensors(library):
    """The Yale bytes are guessed upstream, so they ship as raw int sensors."""
    registry, _ = library

    event = lookup("event", "Yale-HSA", registry=registry)
    assert event.platform == "sensor"
    assert event.name == "Last event"
    assert event.entity_category is None
    assert event.force_update is True
    assert apply_transform(event, 1) == 1

    state = lookup("state", "Yale-HSA", registry=registry)
    assert state.entity_category == "diagnostic"
    assert state.enabled_by_default is True

    stype = lookup("stype", "Yale-HSA", registry=registry)
    assert stype.entity_category == "diagnostic"
    assert stype.enabled_by_default is False

    # Honeywell's `event` is its loop byte; no global entry may catch it.
    for field_key in ("event", "stype"):
        assert lookup(field_key, registry=registry) is None, field_key


def test_generic_security_fields_do_not_mark_devices_event_driven(library):
    """No generic security field is event-driven in the global table.

    A global ``event_driven`` / ``platform: event`` entry on a generic key would
    pin every emitter of that key (TPMS ``state``, Acurite and Vaillant
    ``water``, Govee ``event``) to never-expire. Only ``opened``, whose sole
    emitter is Kerui, may join the set.
    """
    registry, _ = library
    keys = event_driven_field_keys(registry)

    assert "opened" in keys
    for field_key in (
        "water",
        "state",
        "cmd",
        "event",
        "stype",
        "switch1",
        "switch2",
        "switch3",
        "switch4",
        "switch5",
    ):
        assert field_key not in keys, field_key


def test_simplisafe_state_is_a_two_state_contact(library):
    """SimpliSafe ``state`` is 1 = open, 2 = closed; anything else is unknown."""
    registry, _ = library

    state = lookup("state", "SimpliSafe-Sensor", registry=registry)
    assert state is not None
    assert state.platform == "binary_sensor"
    assert state.device_class == "opening"
    assert state.entity_category is None
    assert state.object_suffix == "opening"
    assert state.force_update is True
    assert state.clear_delay is None
    assert apply_transform(state, 1) is True
    assert apply_transform(state, 2) is False
    # 3 is the key fob's "alarm off"; 0 must not be taken for "off".
    assert apply_transform(state, 3) is None
    assert apply_transform(state, 0) is None


def test_simplisafe_contact_is_event_driven_for_its_model_only(library):
    """The scoped ``state`` flag must not leak to periodic ``state`` emitters."""
    registry, _ = library

    assert "state" in event_driven_field_keys(registry, model="SimpliSafe-Sensor")
    for model in ("Yale-HSA", "Kerui-Security", "Honeywell-CM921"):
        assert "state" not in event_driven_field_keys(registry, model=model), model


def test_simplisafe_keypad_pin_never_reaches_fields(library, load_fixture):
    """The skip list drops the keypad's plain-text disarm PIN from ``fields``."""
    registry, skip_keys = library
    keypad = [
        event
        for event in load_fixture("simplisafe.json")
        if event["model"] == "SimpliSafe-Keypad"
    ]
    # Guard against a vacuous pass: the capture must contain the PIN message.
    assert any("Disarm Pin" in event["extradata"] for event in keypad)

    for event in keypad:
        assert set(normalize(event, skip_keys).fields) == {"time"}
    assert lookup("extradata", "SimpliSafe-Keypad", registry=registry) is None

    # A user override that maps the field does not bring it back.
    override = {"extradata": {"platform": "sensor", "object_suffix": "extradata"}}
    _, merged_skips = merge_overrides(registry, skip_keys, override)
    for event in keypad:
        assert set(normalize(event, merged_skips).fields) == {"time"}
