"""Tests for the climate (thermostat) write path and discovery.

Validates THERMOSTAT_COMMAND_1 (DGN 1FEF9) frame building, temperature
encoding (round-tripped against the decoder), and HA climate discovery config
generation.
"""

from pathlib import Path

import pytest
import yaml

from rvc2hass.config import load_profile
from rvc2hass.entities.climate import (
    FAN_ON,
    HA_TO_FAN,
    HA_TO_MODE,
    MODE_COOL,
    MODE_HEAT,
    MODE_OFF,
    THERMOSTAT_COMMAND_1_ARB_ID,
    build_command_from_state,
    build_thermostat_command,
    decode_temp_c,
    encode_temp_c,
    parse_mode_byte,
)
from rvc2hass.entity_manager import EntityManager
from rvc2hass.mqtt_client import STATE_PREFIX, generate_discovery_configs
from rvc2hass.rvc_decoder import RvcSpec, convert_unit


SPEC_PATH = Path(__file__).parent.parent / "specs" / "rvc_spec.yaml"


@pytest.fixture(scope="module")
def spec():
    return RvcSpec(SPEC_PATH)


class TestTempEncoding:
    """encode_temp_c is the exact inverse of the decoder's Deg C / uint16."""

    @pytest.mark.parametrize("celsius", [0.0, 10.0, 18.0, 22.0, 22.5, 29.8, 35.0])
    def test_round_trip_through_decoder(self, celsius):
        raw = encode_temp_c(celsius)
        decoded = convert_unit(raw, "Deg C", "uint16")
        # Decoder rounds to 1 decimal; encoding step is 0.03125 C so within tol.
        assert abs(decoded - celsius) <= 0.05

    def test_known_value_22c(self):
        # 22.0 C → round((22+273)/0.03125) = 9440 = 0x24E0 → LE bytes E0 24
        assert encode_temp_c(22.0) == 9440

    def test_none_is_na_sentinel(self):
        assert encode_temp_c(None) == 0xFFFF

    def test_decode_na(self):
        assert decode_temp_c(0xFFFF) is None

    def test_decode_round_trip(self):
        assert decode_temp_c(encode_temp_c(22.5)) == 22.5

    def test_clamped_to_uint16(self):
        assert 0 <= encode_temp_c(10000.0) <= 0xFFFF
        assert encode_temp_c(-1000.0) == 0


class TestBuildThermostatCommand:
    """THERMOSTAT_COMMAND_1 byte layout."""

    def test_arbitration_id(self):
        arb_id, _ = build_thermostat_command(0, mode=MODE_COOL, cool_c=22.0)
        assert arb_id == 0x19FEF963

    def test_instance_byte(self):
        _, data = build_thermostat_command(2, mode=MODE_HEAT, heat_c=20.0)
        assert data[0] == 2

    def test_mode_byte_cool_fan_auto(self):
        _, data = build_thermostat_command(0, mode=MODE_COOL)
        # bits 0-3 = mode (1), fan auto (0), schedule (0)
        assert data[1] == 0x01

    def test_mode_byte_heat_fan_on(self):
        _, data = build_thermostat_command(0, mode=MODE_HEAT, fan_mode=FAN_ON)
        # mode 2 | fan_on (1<<4 = 0x10) = 0x12
        assert data[1] == 0x12

    def test_fan_speed_na_by_default(self):
        _, data = build_thermostat_command(0, mode=MODE_COOL)
        assert data[2] == 0xFF

    def test_fan_speed_encoded(self):
        _, data = build_thermostat_command(0, mode=MODE_COOL, fan_speed_pct=50)
        assert data[2] == 100  # 50% * 2

    def test_cool_setpoint_le_bytes(self):
        _, data = build_thermostat_command(0, mode=MODE_COOL, cool_c=22.0)
        # heat n/a → FFFF; cool 22.0 → 9440 = 0x24E0 → LE bytes E0 24
        assert data[3] == 0xFF and data[4] == 0xFF
        assert data[5] == 0xE0 and data[6] == 0x24

    def test_heat_setpoint_le_bytes(self):
        _, data = build_thermostat_command(0, mode=MODE_HEAT, heat_c=22.0)
        assert data[3] == 0xE0 and data[4] == 0x24
        assert data[5] == 0xFF and data[6] == 0xFF

    def test_reserved_byte(self):
        _, data = build_thermostat_command(0, mode=MODE_OFF)
        assert data[7] == 0xFF

    def test_decodes_back_via_spec(self, spec):
        from rvc2hass.rvc_decoder import decode
        arb_id, data = build_thermostat_command(0, mode=MODE_COOL, cool_c=22.0)
        decoded = decode("1FEF9", data.hex().upper(), spec)
        assert decoded["name"] == "THERMOSTAT_COMMAND_1"
        assert decoded["instance"] == 0
        assert decoded["setpoint temp cool"] == 22.0
        assert decoded["setpoint temp heat"] == "n/a"


class TestBuildCommandFromState:
    """Stateful full-tuple frame from a zone state dict."""

    def test_returns_single_frame_list(self):
        frames = build_command_from_state(1, {"mode": "cool", "cool_c": 21.0})
        assert isinstance(frames, list) and len(frames) == 1

    def test_cool_mode_writes_cool_setpoint(self, spec):
        from rvc2hass.rvc_decoder import decode
        frames = build_command_from_state(
            1, {"mode": "cool", "fan_mode": "auto", "cool_c": 21.0, "heat_c": None}
        )
        _, data = frames[0]
        decoded = decode("1FEF9", data.hex().upper(), spec)
        assert decoded["setpoint temp cool"] == 21.0

    def test_off_state_defaults(self):
        arb_id, data = build_command_from_state(3, {})[0]
        assert arb_id == 0x19FEF963
        assert data[1] & 0x0F == MODE_OFF


class TestParseModeByte:
    def test_cool_auto(self):
        assert parse_mode_byte(0x01) == ("cool", "auto")

    def test_heat_fan_on(self):
        assert parse_mode_byte(0x12) == ("heat", "on")

    def test_off(self):
        assert parse_mode_byte(0x00) == ("off", "auto")


CLIMATE_PROFILE = {
    "profile": {"name": "Climate RV", "manufacturer": "M", "model": "X", "year": 2024},
    "mqtt": {"broker": "localhost", "port": 1883},
    "can": {"interface": "socketcan", "channel": "can0", "bitrate": 250000},
    "climates": [
        {"instance": 0, "name": "Front", "modes": ["off", "cool", "heat", "fan_only"]},
        {"instance": 2, "name": "Cargo", "modes": ["off", "heat"],
         "ambient_instance": 2, "has_fan": False},
    ],
}


@pytest.fixture
def climate_profile(tmp_path):
    p = tmp_path / "climate.yaml"
    p.write_text(yaml.dump(CLIMATE_PROFILE))
    return load_profile(p)


class TestClimateDiscovery:
    def test_two_climate_configs(self, climate_profile):
        configs = generate_discovery_configs(climate_profile)
        climate_cfgs = [c for t, c in configs if "/climate/" in t]
        assert len(climate_cfgs) == 2

    def test_front_config_topics(self, climate_profile):
        configs = dict(generate_discovery_configs(climate_profile))
        topic = "homeassistant/climate/rvc_front/config"
        assert topic in configs
        cfg = configs[topic]
        assert cfg["mode_command_topic"] == "rvc2hass/climate/0/mode/set"
        assert cfg["temperature_command_topic"] == "rvc2hass/climate/0/temperature/set"
        assert cfg["current_temperature_topic"] == "rvc2hass/climate/0/current_temperature/state"
        assert cfg["fan_mode_command_topic"] == "rvc2hass/climate/0/fan_mode/set"
        assert cfg["temperature_unit"] == "C"
        assert cfg["modes"] == ["off", "cool", "heat", "fan_only"]
        assert cfg["unique_id"] == "rvc_climate_front_0"

    def test_cargo_heat_only(self, climate_profile):
        configs = dict(generate_discovery_configs(climate_profile))
        cfg = configs["homeassistant/climate/rvc_cargo/config"]
        assert cfg["modes"] == ["off", "heat"]

    def test_cargo_has_no_fan_topics(self, climate_profile):
        configs = dict(generate_discovery_configs(climate_profile))
        cfg = configs["homeassistant/climate/rvc_cargo/config"]
        assert "fan_modes" not in cfg
        assert "fan_mode_command_topic" not in cfg

    def test_front_has_fan_topics(self, climate_profile):
        configs = dict(generate_discovery_configs(climate_profile))
        cfg = configs["homeassistant/climate/rvc_front/config"]
        assert cfg["fan_modes"] == ["auto", "on"]
        assert cfg["fan_mode_command_topic"] == "rvc2hass/climate/0/fan_mode/set"


class TestClimateStatusRouting:
    """EntityManager routes THERMOSTAT_STATUS_1 / AMBIENT to climate topics."""

    def _mgr(self, climate_profile):
        published = []
        mgr = EntityManager(
            climate_profile,
            lambda topic, payload, **kw: published.append((topic, payload)),
        )
        return mgr, published

    def test_status_publishes_mode_and_target(self, climate_profile):
        mgr, published = self._mgr(climate_profile)
        # operating mode bits "0001" = cool; cool setpoint 22.0
        mgr.process_decoded({
            "name": "THERMOSTAT_STATUS_1",
            "instance": 0,
            "operating mode": "0001",
            "fan mode": "00",
            "fan speed": 0,
            "setpoint temp heat": "n/a",
            "setpoint temp cool": 22.0,
        })
        states = {t: p for t, p in published}
        assert states[f"{STATE_PREFIX}/climate/0/mode/state"] == "cool"
        assert states[f"{STATE_PREFIX}/climate/0/fan_mode/state"] == "auto"
        assert states[f"{STATE_PREFIX}/climate/0/temperature/state"] == "22.0"
        assert states[f"{STATE_PREFIX}/climate/0/action/state"] == "cooling"

    def test_status_seeds_shared_state(self, climate_profile):
        mgr, _ = self._mgr(climate_profile)
        mgr.process_decoded({
            "name": "THERMOSTAT_STATUS_1",
            "instance": 0,
            "operating mode": "0010",
            "fan mode": "01",
            "fan speed": 50,
            "setpoint temp heat": 20.0,
            "setpoint temp cool": "n/a",
        })
        state = mgr.get_climate_state(0)
        assert state["mode"] == "heat"
        assert state["fan_mode"] == "on"
        assert state["heat_c"] == 20.0
        assert state["cool_c"] is None

    def test_ambient_publishes_current_temperature(self, climate_profile):
        mgr, published = self._mgr(climate_profile)
        mgr.process_decoded({
            "name": "THERMOSTAT_AMBIENT_STATUS",
            "instance": 2,
            "ambient temp": 23.6,
        })
        states = {t: p for t, p in published}
        assert states[f"{STATE_PREFIX}/climate/2/current_temperature/state"] == "23.6"

    def test_unknown_instance_ignored(self, climate_profile):
        mgr, published = self._mgr(climate_profile)
        mgr.process_decoded({
            "name": "THERMOSTAT_STATUS_1",
            "instance": 7,
            "operating mode": "0001",
            "fan mode": "00",
            "setpoint temp cool": 22.0,
        })
        assert not [t for t, _ in published if "/climate/7/" in t]
