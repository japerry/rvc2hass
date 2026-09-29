"""Main application loop — ties CAN reading, decoding, MQTT, and commands together.

This is the async main loop that:
1. Connects to MQTT and publishes discovery configs
2. Connects to CAN bus and starts reading frames
3. Decodes each frame and routes to entity manager for state publishing
4. Subscribes to MQTT command topics and sends CAN frames on command
"""

from __future__ import annotations

import asyncio
import logging
import signal
import threading
from pathlib import Path

import can

from .can_bus import CANBusReader
from .config import Profile
from .entity_manager import EntityManager
from .entities.light import build_brightness_ramp, build_brightness_stop, build_off_command, build_on_command
from .entities.switch import build_switch_on, build_switch_off
from .entities.water_heater import (
    build_waterheater_commands,
    MODE_OFF, MODE_COMBUSTION, MODE_ELECTRIC, MODE_GAS_ELECTRIC,
)
from .entities.cover import (
    build_cover_close_activate,
    build_cover_close_deactivate,
    build_cover_open_activate,
    build_cover_open_deactivate,
    build_cover_stop,
)
from .entities.climate import build_command_from_state
from .mqtt_client import STATE_PREFIX, MQTTManager, slugify
from .rvc_decoder import RvcSpec, decode_frame

log = logging.getLogger(__name__)


def run_service(profile: Profile, args):
    """Run the main rvc2hass service."""

    spec_path = args.spec or Path(__file__).parent.parent / "specs" / "rvc_spec.yaml"
    spec = RvcSpec(spec_path)

    mqtt = MQTTManager(profile)
    can_reader = CANBusReader(
        interface=profile.can.interface,
        channel=profile.can.channel,
        bitrate=profile.can.bitrate,
    )

    entity_mgr = EntityManager(profile, mqtt.publish)

    # Connect MQTT and publish discovery
    mqtt.connect()
    import time
    time.sleep(1)  # Wait for MQTT connection
    mqtt.publish_discovery()

    # Set up command subscriptions
    _setup_commands(profile, mqtt, can_reader, entity_mgr)

    # Frame handler
    def on_frame(msg: can.Message):
        data_hex = msg.data.hex().upper().ljust(16, '0')[:16]
        decoded = decode_frame(msg.arbitration_id, data_hex, spec)
        if not decoded["name"].startswith("UNKNOWN"):
            entity_mgr.process_decoded(decoded)

    # Run the main loop
    async def main_loop():
        loop = asyncio.get_event_loop()
        stop_event = asyncio.Event()

        def handle_signal():
            log.info("Shutdown signal received")
            stop_event.set()
            can_reader.stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, handle_signal)

        # Start reading CAN frames
        read_task = asyncio.create_task(can_reader.read_frames(on_frame))

        # Wait for shutdown
        await stop_event.wait()
        read_task.cancel()

        mqtt.disconnect()
        log.info("Service stopped")

    asyncio.run(main_loop())


def _setup_commands(profile, mqtt, can_reader, entity_mgr):
    """Subscribe to MQTT command topics and wire up CAN frame sending."""

    def send_frames(frames: list[tuple[int, bytes]]):
        """Send a list of CAN frames with a small delay between them."""
        for arb_id, data in frames:
            can_reader.send(arb_id, data)

    # Track pending brightness ramp timers per instance so we can cancel
    # them when an OFF command arrives (or a new brightness command replaces
    # the previous one).
    _ramp_timers: dict[int, threading.Timer] = {}

    def _cancel_ramp_timer(instance: int):
        timer = _ramp_timers.pop(instance, None)
        if timer is not None:
            timer.cancel()
        entity_mgr.unsuppress_light(instance)

    # Light commands
    for light in profile.lights:
        inst = light.instance
        # On/off
        def make_light_handler(lt):
            def handler(topic, payload):
                if payload == "ON":
                    send_frames(build_on_command(lt.instance))
                    mqtt.publish(f"{STATE_PREFIX}/light/{lt.instance}/state", "ON")
                elif payload == "OFF":
                    _cancel_ramp_timer(lt.instance)
                    send_frames(build_off_command(lt.instance))
                    mqtt.publish(f"{STATE_PREFIX}/light/{lt.instance}/state", "OFF")
                    if lt.dimmable:
                        mqtt.publish(f"{STATE_PREFIX}/light/{lt.instance}/brightness/state", "0")
            return handler
        mqtt.subscribe_command(
            f"{STATE_PREFIX}/light/{inst}/set",
            make_light_handler(light),
        )

        # Brightness (dimmable only)
        if light.dimmable:
            def make_brightness_handler(lt):
                def handler(topic, payload):
                    try:
                        brightness = int(float(payload))
                        # Cancel any existing ramp timer for this instance
                        _cancel_ramp_timer(lt.instance)
                        # Suppress incoming CAN status during ramp so stale
                        # brightness values don't override the optimistic state
                        entity_mgr.suppress_light(lt.instance)
                        # Send ramp command, then after 5s send stop+lock
                        # (Firefly needs time to ramp to target brightness)
                        arb_id, data = build_brightness_ramp(lt.instance, brightness)
                        can_reader.send(arb_id, data)
                        mqtt.publish(f"{STATE_PREFIX}/light/{lt.instance}/brightness/state", str(brightness))
                        if brightness > 0:
                            mqtt.publish(f"{STATE_PREFIX}/light/{lt.instance}/state", "ON")
                        def send_stop():
                            _ramp_timers.pop(lt.instance, None)
                            entity_mgr.unsuppress_light(lt.instance)
                            for arb_id, data in build_brightness_stop(lt.instance):
                                can_reader.send(arb_id, data)
                        timer = threading.Timer(5.0, send_stop)
                        _ramp_timers[lt.instance] = timer
                        timer.start()
                    except Exception:
                        log.exception("Error handling brightness command: %s", payload)
                return handler
            mqtt.subscribe_command(
                f"{STATE_PREFIX}/light/{inst}/brightness/set",
                make_brightness_handler(light),
            )

    # Switch commands
    for switch in profile.switches:
        def make_switch_handler(sw):
            def handler(topic, payload):
                if payload == "ON":
                    send_frames(build_switch_on(sw.instance, sw.payload_on))
                    mqtt.publish(f"{STATE_PREFIX}/switch/{sw.instance}/state", "ON")
                elif payload == "OFF":
                    send_frames(build_switch_off(sw.instance, sw.payload_off))
                    mqtt.publish(f"{STATE_PREFIX}/switch/{sw.instance}/state", "OFF")
            return handler
        mqtt.subscribe_command(
            f"{STATE_PREFIX}/switch/{switch.instance}/set",
            make_switch_handler(switch),
        )

    # Cover commands
    # After Firefly auto-stops a motor (e.g. awning fully retracted), the
    # instance may remain in an engaged/locked state.  If we send
    # deactivate + activate back-to-back, Firefly doesn't process the
    # deactivate in time and the interlock blocks the activate.  Inserting
    # a short delay (250ms) between deactivation and activation gives
    # Firefly time to clear the interlock.
    COVER_DEACTIVATE_DELAY = 0.25  # seconds
    _cover_timers = {}  # type: dict[str, threading.Timer]

    def _cancel_cover_timer(slug: str):
        timer = _cover_timers.pop(slug, None)
        if timer is not None:
            timer.cancel()
        entity_mgr.unsuppress_cover(slug)

    for cover in profile.covers:
        slug = slugify(cover.name)

        def make_cover_handler(cv, cv_slug):
            def handler(topic, payload):
                _cancel_cover_timer(cv_slug)
                if payload == "OPEN":
                    entity_mgr.suppress_cover(cv_slug)
                    send_frames(build_cover_open_deactivate(cv.extend_instance, cv.retract_instance))
                    mqtt.publish(f"{STATE_PREFIX}/cover/{cv_slug}/state", "opening")
                    def activate_open():
                        _cover_timers.pop(cv_slug, None)
                        entity_mgr.unsuppress_cover(cv_slug)
                        send_frames(build_cover_open_activate(cv.extend_instance))
                    timer = threading.Timer(COVER_DEACTIVATE_DELAY, activate_open)
                    _cover_timers[cv_slug] = timer
                    timer.start()
                elif payload == "CLOSE":
                    entity_mgr.suppress_cover(cv_slug)
                    send_frames(build_cover_close_deactivate(cv.extend_instance, cv.retract_instance))
                    mqtt.publish(f"{STATE_PREFIX}/cover/{cv_slug}/state", "closing")
                    def activate_close():
                        _cover_timers.pop(cv_slug, None)
                        entity_mgr.unsuppress_cover(cv_slug)
                        send_frames(build_cover_close_activate(cv.retract_instance))
                    timer = threading.Timer(COVER_DEACTIVATE_DELAY, activate_close)
                    _cover_timers[cv_slug] = timer
                    timer.start()
                elif payload == "STOP":
                    send_frames(build_cover_stop(cv.extend_instance, cv.retract_instance))
                    mqtt.publish(f"{STATE_PREFIX}/cover/{cv_slug}/state", "open")
            return handler
        mqtt.subscribe_command(
            f"{STATE_PREFIX}/cover/{slug}/set",
            make_cover_handler(cover, slug),
        )

    # Climate (thermostat) commands.
    # THERMOSTAT_COMMAND_1 is stateful — every command carries the full tuple
    # (mode + fan + both setpoints), so each handler reads the entity_manager's
    # last-known per-zone state (seeded from THERMOSTAT_STATUS_1), mutates the
    # one field that changed, re-sends the whole frame, and publishes optimistic
    # state back (the thermostat node will also echo an updated STATUS_1).
    _CLIMATE_ACTION = {
        "off": "off", "cool": "cooling", "heat": "heating",
        "auto": "idle", "fan_only": "fan",
    }

    def _send_climate(cl, state):
        send_frames(build_command_from_state(cl.instance, state))
        entity_mgr.set_climate_state(cl.instance, state)
        inst = cl.instance
        mqtt.publish(f"{STATE_PREFIX}/climate/{inst}/mode/state", state["mode"])
        mqtt.publish(f"{STATE_PREFIX}/climate/{inst}/fan_mode/state", state["fan_mode"])
        mqtt.publish(
            f"{STATE_PREFIX}/climate/{inst}/action/state",
            _CLIMATE_ACTION.get(state["mode"], "idle"),
        )
        # Single target temp: surface the setpoint matching the active mode.
        if state["mode"] == "cool":
            target = state.get("cool_c")
        elif state["mode"] == "heat":
            target = state.get("heat_c")
        else:
            target = state.get("cool_c") or state.get("heat_c")
        if target is not None:
            mqtt.publish(f"{STATE_PREFIX}/climate/{inst}/temperature/state", str(target))

    for climate in profile.climates:
        inst = climate.instance

        def make_climate_mode_handler(cl):
            def handler(topic, payload):
                mode = payload.strip()
                if mode not in cl.modes:
                    log.warning("Ignoring unsupported mode %r for %s", mode, cl.name)
                    return
                state = entity_mgr.get_climate_state(cl.instance)
                state["mode"] = mode
                _send_climate(cl, state)
            return handler

        def make_climate_temp_handler(cl):
            def handler(topic, payload):
                try:
                    temp = float(payload)
                except ValueError:
                    log.warning("Bad temperature payload %r for %s", payload, cl.name)
                    return
                temp = max(cl.min_temp, min(cl.max_temp, temp))
                state = entity_mgr.get_climate_state(cl.instance)
                # Single target temp: write the setpoint for the active mode.
                # In heat (or heat-only zones) write heat; otherwise write cool.
                if state["mode"] == "heat" or cl.modes == ["off", "heat"] \
                        or (state["mode"] == "off" and "cool" not in cl.modes):
                    state["heat_c"] = temp
                else:
                    state["cool_c"] = temp
                _send_climate(cl, state)
            return handler

        def make_climate_fan_handler(cl):
            def handler(topic, payload):
                fan = payload.strip()
                if fan not in cl.fan_modes:
                    log.warning("Ignoring unsupported fan_mode %r for %s", fan, cl.name)
                    return
                state = entity_mgr.get_climate_state(cl.instance)
                state["fan_mode"] = fan
                _send_climate(cl, state)
            return handler

        mqtt.subscribe_command(
            f"{STATE_PREFIX}/climate/{inst}/mode/set",
            make_climate_mode_handler(climate),
        )
        mqtt.subscribe_command(
            f"{STATE_PREFIX}/climate/{inst}/temperature/set",
            make_climate_temp_handler(climate),
        )
        mqtt.subscribe_command(
            f"{STATE_PREFIX}/climate/{inst}/fan_mode/set",
            make_climate_fan_handler(climate),
        )

    # Water heater switch commands.
    # The Aquahot responds to DGN 0x1FED9 (source 0xFD) — a Firefly virtual
    # register write that updates the 1Hz 1FE98 heartbeat Firefly sends to the
    # Aquahot.  Register 0xBE = gas, 0xBF = electric; value 0x01 = ON, 0x00 = OFF.
    # A single frame per element is sufficient; no repeating heartbeat needed.
    _wh_suppress_timers: dict[int, threading.Timer] = {}
    WH_SUPPRESS_SECS = 8.0

    def _publish_wh_states(inst, mode):
        for sw in profile.water_heater_switches:
            if sw.instance != inst:
                continue
            is_on = mode in (sw.mode_on, MODE_GAS_ELECTRIC)
            mqtt.publish(
                f"{STATE_PREFIX}/water_heater_switch/{inst}/{sw.mode_on}/state",
                "ON" if is_on else "OFF",
            )

    def _cancel_wh_suppress(inst: int):
        t = _wh_suppress_timers.pop(inst, None)
        if t is not None:
            t.cancel()
        entity_mgr.unsuppress_waterheater(inst)

    for wh in profile.water_heater_switches:
        def make_wh_handler(wh_sw):
            def handler(topic, payload):
                inst = wh_sw.instance
                mode_on = wh_sw.mode_on
                current = entity_mgr.get_waterheater_mode(inst)

                if payload == "ON":
                    if mode_on == MODE_COMBUSTION and current == MODE_ELECTRIC:
                        new_mode = MODE_GAS_ELECTRIC
                    elif mode_on == MODE_ELECTRIC and current == MODE_COMBUSTION:
                        new_mode = MODE_GAS_ELECTRIC
                    else:
                        new_mode = mode_on
                elif payload == "OFF":
                    if mode_on == MODE_COMBUSTION:
                        if current == MODE_GAS_ELECTRIC:
                            new_mode = MODE_ELECTRIC
                        elif current == MODE_COMBUSTION:
                            new_mode = MODE_OFF
                        else:
                            new_mode = current
                    else:  # MODE_ELECTRIC
                        if current == MODE_GAS_ELECTRIC:
                            new_mode = MODE_COMBUSTION
                        elif current == MODE_ELECTRIC:
                            new_mode = MODE_OFF
                        else:
                            new_mode = current
                else:
                    return

                entity_mgr.set_waterheater_mode(inst, new_mode)
                send_frames(build_waterheater_commands(new_mode))

                # Suppress incoming WATERHEATER_STATUS briefly so the
                # optimistic state isn't overwritten before Firefly responds.
                _cancel_wh_suppress(inst)
                entity_mgr.suppress_waterheater(inst)
                _publish_wh_states(inst, new_mode)

                def unsuppress(i=inst):
                    _wh_suppress_timers.pop(i, None)
                    entity_mgr.unsuppress_waterheater(i)
                t = threading.Timer(WH_SUPPRESS_SECS, unsuppress)
                _wh_suppress_timers[inst] = t
                t.start()

            return handler

        mqtt.subscribe_command(
            f"{STATE_PREFIX}/water_heater_switch/{wh.instance}/{wh.mode_on}/set",
            make_wh_handler(wh),
        )
