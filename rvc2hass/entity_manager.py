"""Entity manager — routes decoded RV-C messages to MQTT state updates.

Maps decoded CAN frames to the appropriate entity based on DGN + instance,
then publishes the state update to the correct MQTT topic.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .config import Profile
from .entities.climate import FAN_TO_HA, MODE_TO_HA
from .entities.water_heater import MODE_COMBUSTION, MODE_ELECTRIC, MODE_GAS_ELECTRIC
from .mqtt_client import STATE_PREFIX, slugify

log = logging.getLogger(__name__)

# HA climate hvac_action derived from the operating mode (we don't have direct
# compressor-running telemetry, so this is mode-based and informational).
_CLIMATE_ACTION = {
    "off": "off",
    "cool": "cooling",
    "heat": "heating",
    "auto": "idle",
    "fan_only": "fan",
}


def _default_climate_state() -> dict:
    return {
        "mode": "off",
        "fan_mode": "auto",
        "fan_speed_pct": None,
        "heat_c": None,
        "cool_c": None,
    }


class EntityManager:
    """Routes decoded RV-C data to MQTT state topics."""

    def __init__(self, profile: Profile, publish_fn):
        """
        Args:
            profile: The loaded RV profile.
            publish_fn: Callable(topic, payload, retain=False) for MQTT publishing.
        """
        self.profile = profile
        self.publish = publish_fn
        self._suppressed_lights: set[int] = set()
        self._suppressed_covers: set[str] = set()
        self._suppressed_wh: set[int] = set()
        self._build_lookup()

    def _build_lookup(self):
        """Build lookup tables from profile for fast message routing."""
        # Light instances → LightEntity
        self._lights = {lt.instance: lt for lt in self.profile.lights}
        # Switch instances → SwitchEntity
        self._switches = {sw.instance: sw for sw in self.profile.switches}
        # Water heater switches grouped by instance
        self._wh_switches: dict[int, list] = {}
        for wh in self.profile.water_heater_switches:
            self._wh_switches.setdefault(wh.instance, []).append(wh)
        # Last-known water heater operating mode per instance (seeded to 0=off)
        self._wh_mode: dict[int, int] = {
            wh.instance: 0 for wh in self.profile.water_heater_switches
        }
        # Cover instances → (CoverEntity, "extend"|"retract")
        self._cover_instances: dict[int, tuple] = {}
        for cv in self.profile.covers:
            self._cover_instances[cv.extend_instance] = (cv, "extend")
            self._cover_instances[cv.retract_instance] = (cv, "retract")
        # Cover state tracking — need both instances to determine state
        # slug → {"extend_active": bool, "retract_active": bool, "last_state": str}
        self._cover_state: dict[str, dict] = {}

        # Sensors by (dgn_name, instance) or (dgn_name, None)
        self._sensors: dict[tuple, list] = {}
        for sn in self.profile.sensors:
            key = (sn.dgn, sn.instance)
            self._sensors.setdefault(key, []).append(sn)
        # Binary sensors by (dgn_name, instance) or (dgn_name, None)
        self._binary_sensors: dict[tuple, list] = {}
        for bs in self.profile.binary_sensors:
            key = (bs.dgn, bs.instance)
            self._binary_sensors.setdefault(key, []).append(bs)

        # Climate zones by THERMOSTAT instance and by ambient instance.
        self._climates = {cl.instance: cl for cl in self.profile.climates}
        self._climates_by_ambient: dict[int, list] = {}
        for cl in self.profile.climates:
            self._climates_by_ambient.setdefault(cl.ambient_instance, []).append(cl)
        # Last-known full per-zone state tuple, seeded from THERMOSTAT_STATUS_1.
        # Command handlers read this so a single change re-sends the whole frame.
        self._climate_state: dict[int, dict] = {
            cl.instance: _default_climate_state() for cl in self.profile.climates
        }

    def get_climate_state(self, instance: int) -> dict:
        """Return a copy of the last-known full state tuple for a zone.

        Command handlers read this, mutate the changed field, and re-send the
        whole THERMOSTAT_COMMAND_1 frame (the DGN is stateful).
        """
        return dict(self._climate_state.get(instance, _default_climate_state()))

    def set_climate_state(self, instance: int, state: dict):
        """Store the full state tuple for a zone (after a command is sent)."""
        self._climate_state[instance] = dict(state)

    def get_waterheater_mode(self, instance: int) -> int:
        """Return the last-known WATERHEATER operating mode byte for an instance."""
        return self._wh_mode.get(instance, 0)

    def set_waterheater_mode(self, instance: int, mode: int):
        """Store the operating mode byte after a command is sent."""
        self._wh_mode[instance] = mode

    def suppress_light(self, instance: int):
        """Suppress incoming CAN status updates for a light during a ramp."""
        self._suppressed_lights.add(instance)

    def unsuppress_light(self, instance: int):
        """Resume processing incoming CAN status updates for a light."""
        self._suppressed_lights.discard(instance)

    def suppress_cover(self, slug: str):
        """Suppress incoming CAN status for a cover during a command."""
        self._suppressed_covers.add(slug)

    def unsuppress_cover(self, slug: str):
        """Resume processing incoming CAN status for a cover."""
        self._suppressed_covers.discard(slug)

    def suppress_waterheater(self, instance: int):
        """Suppress incoming WATERHEATER_STATUS updates while a command settles."""
        self._suppressed_wh.add(instance)

    def unsuppress_waterheater(self, instance: int):
        """Resume processing incoming WATERHEATER_STATUS updates."""
        self._suppressed_wh.discard(instance)

    def process_decoded(self, decoded: dict[str, Any]):
        """Process a decoded RV-C message and publish state updates.

        Args:
            decoded: Dictionary from rvc_decoder.decode_frame().
        """
        dgn_name = decoded.get("name", "")
        instance = decoded.get("instance")

        # Route DC_DIMMER_STATUS_3 to lights, switches, covers, and binary sensors
        if dgn_name == "DC_DIMMER_STATUS_3" and instance is not None:
            self._handle_dimmer_status(instance, decoded)

        # Route WATERHEATER_STATUS to water heater switch states (skip if suppressed)
        if dgn_name == "WATERHEATER_STATUS" and instance in self._wh_switches \
                and instance not in self._suppressed_wh:
            self._handle_waterheater_status(instance, decoded)

        # Route thermostat status to climate entities
        if dgn_name == "THERMOSTAT_STATUS_1" and instance in self._climates:
            self._handle_thermostat_status(instance, decoded)
        if dgn_name == "THERMOSTAT_AMBIENT_STATUS" and instance in self._climates_by_ambient:
            self._handle_thermostat_ambient(instance, decoded)

        # Route sensors
        for key in [(dgn_name, instance), (dgn_name, None)]:
            for sensor in self._sensors.get(key, []):
                self._handle_sensor(sensor, decoded)
            for bs in self._binary_sensors.get(key, []):
                self._handle_binary_sensor(bs, decoded)

    def _handle_dimmer_status(self, instance: int, decoded: dict):
        """Handle DC_DIMMER_STATUS_3 for lights, switches, covers."""
        brightness_raw = decoded.get("operating status (brightness)")
        brightness = brightness_raw if brightness_raw != "n/a" else 0

        # Light (skip if suppressed during a brightness ramp)
        if instance in self._lights and instance not in self._suppressed_lights:
            light = self._lights[instance]
            is_on = brightness is not None and brightness > 0
            self.publish(
                f"{STATE_PREFIX}/light/{instance}/state",
                "ON" if is_on else "OFF",
            )
            if light.dimmable and brightness is not None:
                self.publish(
                    f"{STATE_PREFIX}/light/{instance}/brightness/state",
                    str(int(brightness)),
                )

        # Switch
        if instance in self._switches:
            is_on = brightness is not None and brightness > 0
            self.publish(
                f"{STATE_PREFIX}/switch/{instance}/state",
                "ON" if is_on else "OFF",
            )

        # Cover — both extend and retract instances broadcast continuously,
        # so we track both and derive state from the combination.
        # Skip if suppressed during a command (prevents CAN noise from
        # stop+off deactivation from overriding optimistic state).
        if instance in self._cover_instances and \
                slugify(self._cover_instances[instance][0].name) not in self._suppressed_covers:
            cover, direction = self._cover_instances[instance]
            slug = slugify(cover.name)
            is_active = brightness is not None and brightness > 0

            if slug not in self._cover_state:
                self._cover_state[slug] = {
                    "extend_active": False,
                    "retract_active": False,
                    "last_state": None,
                    "last_direction": None,
                }

            cs = self._cover_state[slug]
            if direction == "extend":
                cs["extend_active"] = is_active
            else:
                cs["retract_active"] = is_active

            if cs["extend_active"]:
                state = "opening"
                cs["last_direction"] = "extend"
            elif cs["retract_active"]:
                state = "closing"
                cs["last_direction"] = "retract"
            elif cs["last_direction"] == "retract":
                # Was retracting and stopped — assume fully closed
                state = "closed"
            else:
                # Was extending and stopped, or no prior movement —
                # report "open" so HA keeps both buttons enabled
                state = "open"

            # Only publish when state actually changes
            if state != cs["last_state"]:
                cs["last_state"] = state
                self.publish(f"{STATE_PREFIX}/cover/{slug}/state", state)

    def _handle_waterheater_status(self, instance: int, decoded: dict):
        """Handle WATERHEATER_STATUS → water heater switch ON/OFF states."""
        mode_raw = decoded.get("operating modes")
        if mode_raw is None:
            return
        try:
            mode = int(mode_raw)
        except (ValueError, TypeError):
            return

        self._wh_mode[instance] = mode
        for wh in self._wh_switches.get(instance, []):
            is_on = mode in (wh.mode_on, MODE_GAS_ELECTRIC)
            self.publish(
                f"{STATE_PREFIX}/water_heater_switch/{instance}/{wh.mode_on}/state",
                "ON" if is_on else "OFF",
            )

    def _handle_thermostat_status(self, instance: int, decoded: dict):
        """Handle THERMOSTAT_STATUS_1 → climate mode/target/fan state.

        The decoder leaves the bit-fields as binary strings (e.g. "0001") and
        the operating-mode value-map lookup misses (PyYAML parses the spec keys
        as ints), so we parse the bits directly here.
        """
        def _bits_to_int(v):
            if isinstance(v, str):
                try:
                    return int(v, 2)
                except ValueError:
                    return None
            if isinstance(v, int):
                return v
            return None

        mode_n = _bits_to_int(decoded.get("operating mode"))
        fan_n = _bits_to_int(decoded.get("fan mode"))
        ha_mode = MODE_TO_HA.get(mode_n, "off")
        ha_fan = FAN_TO_HA.get(fan_n, "auto")

        def _temp(v):
            return v if isinstance(v, (int, float)) else None

        heat_c = _temp(decoded.get("setpoint temp heat"))
        cool_c = _temp(decoded.get("setpoint temp cool"))
        fan_speed = decoded.get("fan speed")
        fan_speed = fan_speed if isinstance(fan_speed, (int, float)) else None

        # Seed/refresh the shared state tuple that command handlers read.
        self._climate_state[instance] = {
            "mode": ha_mode,
            "fan_mode": ha_fan,
            "fan_speed_pct": fan_speed,
            "heat_c": heat_c,
            "cool_c": cool_c,
        }

        self.publish(f"{STATE_PREFIX}/climate/{instance}/mode/state", ha_mode)
        self.publish(f"{STATE_PREFIX}/climate/{instance}/fan_mode/state", ha_fan)
        self.publish(
            f"{STATE_PREFIX}/climate/{instance}/action/state",
            _CLIMATE_ACTION.get(ha_mode, "idle"),
        )

        # Single target temp: report the setpoint matching the active mode.
        if ha_mode == "cool":
            target = cool_c
        elif ha_mode == "heat":
            target = heat_c
        else:
            target = cool_c if cool_c is not None else heat_c
        if target is not None:
            self.publish(
                f"{STATE_PREFIX}/climate/{instance}/temperature/state",
                str(target),
            )

    def _handle_thermostat_ambient(self, instance: int, decoded: dict):
        """Handle THERMOSTAT_AMBIENT_STATUS → current_temperature."""
        temp = decoded.get("ambient temp")
        if not isinstance(temp, (int, float)):
            return
        for cl in self._climates_by_ambient.get(instance, []):
            self.publish(
                f"{STATE_PREFIX}/climate/{cl.instance}/current_temperature/state",
                str(temp),
            )

    def _handle_sensor(self, sensor, decoded: dict):
        """Publish a sensor state update."""
        slug = slugify(sensor.name)
        instance_suffix = f"_{sensor.instance}" if sensor.instance is not None else ""

        if sensor.value_template:
            # Template sensors: tanks, runtime conversion, voltage-to-SoC, etc.
            value = self._eval_sensor_template(sensor, decoded)
        elif sensor.field:
            value = decoded.get(sensor.field)
        else:
            value = None

        if value is None:
            return

        # Apply value map if present
        if sensor.value_map and value in sensor.value_map:
            value = sensor.value_map[value]
        elif sensor.value_map:
            # Try string key lookup
            str_value = str(value)
            if str_value in sensor.value_map:
                value = sensor.value_map[str_value]

        topic = f"{STATE_PREFIX}/sensor/{slug}{instance_suffix}/state"

        if sensor.value_template:
            self.publish(topic, json.dumps({"value": value}))
        else:
            self.publish(topic, str(value))

    def _eval_sensor_template(self, sensor, decoded: dict) -> Any:
        """Evaluate a simple sensor value template."""
        template = sensor.value_template
        if not template:
            return None

        if template == "relative_level / resolution * 100":
            rl = decoded.get("relative level")
            res = decoded.get("resolution")
            if rl is not None and res is not None and res != 0:
                return round(rl / res * 100)
            return None

        if template == "value / 60":
            value = decoded.get(sensor.field) if sensor.field else None
            if value is not None:
                return round(value / 60, 1)
            return None

        if template == "voltage_to_soc":
            voltage = decoded.get(sensor.field) if sensor.field else None
            if voltage is not None and voltage != "n/a":
                return self._voltage_to_soc(voltage)
            return None

        return None

    def _voltage_to_soc(self, voltage: float) -> int:
        """Convert lead-acid battery voltage to SoC percentage.

        Uses the same lookup table as the current HA template.
        """
        if voltage >= 12.89:
            return 100
        elif voltage >= 12.78:
            return 90
        elif voltage >= 12.65:
            return 80
        elif voltage >= 12.51:
            return 70
        elif voltage >= 12.41:
            return 60
        elif voltage >= 12.31:
            return 50
        elif voltage >= 12.21:
            return 40
        elif voltage >= 12.11:
            return 30
        elif voltage >= 12.0:
            return 20
        elif voltage >= 11.9:
            return 10
        else:
            return 0

    def _handle_binary_sensor(self, bs, decoded: dict):
        """Publish a binary sensor state update."""
        slug = slugify(bs.name)
        instance_suffix = f"_{bs.instance}" if bs.instance is not None else ""

        value = decoded.get(bs.field) if bs.field else None
        if value is None:
            return

        is_on = (value == bs.on_value)
        topic = f"{STATE_PREFIX}/binary_sensor/{slug}{instance_suffix}/state"
        self.publish(topic, "ON" if is_on else "OFF")
