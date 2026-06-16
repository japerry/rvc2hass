"""Climate (thermostat) entity command handling.

Builds THERMOSTAT_COMMAND_1 CAN frames so Home Assistant can act as a
thermostat for the coach's HVAC zones.  THERMOSTAT_COMMAND_1 (DGN 1FEF9) is a
byte-for-byte alias of THERMOSTAT_STATUS_1 (1FFE2), so we mirror that layout:

CAN frame layout for THERMOSTAT_COMMAND_1 (DGN 1FEF9):
  Byte 0:   Zone instance number
  Byte 1:   bits 0-3 operating mode (0=off, 1=cool, 2=heat, 3=auto, 4=fan only)
            bits 4-5 fan mode (0=auto, 1=on)
            bits 6-7 schedule mode (0=disabled, 1=enabled)
  Byte 2:   Fan speed (uint8, percent * 2; 0xFF = n/a)
  Byte 3-4: Setpoint temp heat (uint16, little-endian, Deg C; 0xFFFF = n/a)
  Byte 5-6: Setpoint temp cool (uint16, little-endian, Deg C; 0xFFFF = n/a)
  Byte 7:   Reserved (0xFF)

The DGN is stateful: every command carries the full tuple (mode + fan + both
setpoints), so callers keep the last-known per-zone state and re-send the whole
frame on any single change.

Arbitration ID: priority=6, DGN=1FEF9, source=0x63 (99) -> 0x19FEF963
  (same source address as the DC_DIMMER_COMMAND_2 frames in light.py).
"""

from __future__ import annotations

THERMOSTAT_COMMAND_1_ARB_ID = 0x19FEF963
SOURCE_ADDRESS = 0x63  # 99 decimal

# Operating mode bit values (spec 1FFE2, byte 1 bits 0-3).
MODE_OFF = 0
MODE_COOL = 1
MODE_HEAT = 2
MODE_AUTO = 3
MODE_FAN_ONLY = 4

# Map between RV-C mode numbers and Home Assistant climate hvac_mode strings.
MODE_TO_HA = {
    MODE_OFF: "off",
    MODE_COOL: "cool",
    MODE_HEAT: "heat",
    MODE_AUTO: "auto",
    MODE_FAN_ONLY: "fan_only",
}
HA_TO_MODE = {v: k for k, v in MODE_TO_HA.items()}

# Fan mode bit values (byte 1 bits 4-5) <-> HA fan_mode strings.
FAN_AUTO = 0
FAN_ON = 1
FAN_TO_HA = {FAN_AUTO: "auto", FAN_ON: "on"}
HA_TO_FAN = {v: k for k, v in FAN_TO_HA.items()}

_TEMP_NA = 0xFFFF


def encode_temp_c(celsius: float | None) -> int:
    """Encode a temperature in Celsius to the RV-C uint16 raw value.

    Inverse of rvc_decoder.convert_unit() for ("Deg C", uint16), which decodes
    as ``raw * 0.03125 - 273``.  ``None`` encodes to the n/a sentinel 0xFFFF.

    Args:
        celsius: Temperature in Celsius, or None for "not applicable".

    Returns:
        16-bit raw value (0..65535).
    """
    if celsius is None:
        return _TEMP_NA
    raw = round((celsius + 273.0) / 0.03125)
    return max(0, min(0xFFFF, raw))


def decode_temp_c(raw: int) -> float | None:
    """Decode an RV-C uint16 raw temperature back to Celsius (None if n/a)."""
    if raw == _TEMP_NA:
        return None
    return round(raw * 0.03125 - 273.0, 1)


def _encode_fan_speed(fan_speed_pct: float | None) -> int:
    """Encode a fan speed percent to the RV-C uint8 byte (pct * 2; 0xFF=n/a)."""
    if fan_speed_pct is None:
        return 0xFF
    return max(0, min(0xC8, round(fan_speed_pct * 2)))


def build_thermostat_command(
    instance: int,
    mode: int = MODE_OFF,
    fan_mode: int = FAN_AUTO,
    fan_speed_pct: float | None = None,
    heat_c: float | None = None,
    cool_c: float | None = None,
    schedule_mode: int = 0,
) -> tuple[int, bytes]:
    """Build a THERMOSTAT_COMMAND_1 CAN frame.

    Args:
        instance: Thermostat zone instance.
        mode: Operating mode bits (MODE_OFF/COOL/HEAT/AUTO/FAN_ONLY).
        fan_mode: Fan mode bits (FAN_AUTO or FAN_ON).
        fan_speed_pct: Fan speed 0-100, or None for n/a.
        heat_c: Heat setpoint in Celsius, or None for n/a.
        cool_c: Cool setpoint in Celsius, or None for n/a.
        schedule_mode: Schedule enable bits (0=disabled, 1=enabled).

    Returns:
        Tuple of (arbitration_id, data_bytes).
    """
    mode_byte = (
        (mode & 0x0F)
        | ((fan_mode & 0x03) << 4)
        | ((schedule_mode & 0x03) << 6)
    )
    heat_raw = encode_temp_c(heat_c)
    cool_raw = encode_temp_c(cool_c)
    data = bytes([
        instance & 0xFF,
        mode_byte,
        _encode_fan_speed(fan_speed_pct),
        heat_raw & 0xFF,
        (heat_raw >> 8) & 0xFF,
        cool_raw & 0xFF,
        (cool_raw >> 8) & 0xFF,
        0xFF,               # reserved
    ])
    return THERMOSTAT_COMMAND_1_ARB_ID, data


def build_command_from_state(instance: int, state: dict) -> list[tuple[int, bytes]]:
    """Build a THERMOSTAT_COMMAND_1 frame from a zone's full state dict.

    The state dict carries the complete stateful tuple so any single change
    (mode/temp/fan) re-sends the whole frame. Expected keys:
        mode: HA hvac_mode string ("off"/"cool"/"heat"/"auto"/"fan_only")
        fan_mode: HA fan_mode string ("auto"/"on")
        fan_speed_pct: float | None
        heat_c: float | None
        cool_c: float | None

    Returns a single-frame list (matches the light builders' list contract).
    """
    mode = HA_TO_MODE.get(state.get("mode", "off"), MODE_OFF)
    fan_mode = HA_TO_FAN.get(state.get("fan_mode", "auto"), FAN_AUTO)
    return [build_thermostat_command(
        instance,
        mode=mode,
        fan_mode=fan_mode,
        fan_speed_pct=state.get("fan_speed_pct"),
        heat_c=state.get("heat_c"),
        cool_c=state.get("cool_c"),
    )]


def parse_mode_byte(mode_byte: int) -> tuple[str, str]:
    """Parse byte 1 of THERMOSTAT_STATUS_1 into (ha_mode, ha_fan_mode).

    The shipped decoder maps the spec's bit-string value keys (e.g. "0001")
    through PyYAML, which parses them as ints, so its "operating mode
    definition" comes back "undefined". We parse the raw bits directly here.
    """
    mode = mode_byte & 0x0F
    fan = (mode_byte >> 4) & 0x03
    return MODE_TO_HA.get(mode, "off"), FAN_TO_HA.get(fan, "auto")
