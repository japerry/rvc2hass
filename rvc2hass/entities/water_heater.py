"""Water heater entity command handling.

The Aqua Hot heater is controlled via DGN 0x1FED9 from source 0xFD.  This
writes Firefly virtual registers that govern the 1FE98 heartbeat Firefly
sends to the Aquahot at 1Hz:

  Frame: FF 96 RR 0F VV 00 D1 FF
    byte 0:   0xFF (fixed)
    byte 1:   0x96 (Firefly controller target address)
    byte 2:   register — 0xBE = gas, 0xBF = electric
    byte 3:   0x0F (fixed field selector)
    byte 4:   0x01 = ON, 0x00 = OFF
    bytes 5-7: 0x00 0xD1 0xFF (fixed)

Arbitration ID: priority=6, DGN=0x1FED9, source=0xFD
  = (6 << 26) | (0x1FED9 << 8) | 0xFD = 0x19FED9FD
"""

from __future__ import annotations

# Command DGN: Firefly virtual register write, source 0xFD (mobile gateway address)
WATERHEATER_CMD_ARB_ID = (6 << 26) | (0x1FED9 << 8) | 0xFD  # 0x19FED9FD

# Firefly register numbers for Aquahot elements
_REG_GAS = 0xBE
_REG_ELECTRIC = 0xBF

# Operating mode byte values (used in WATERHEATER_STATUS byte 1)
MODE_OFF = 0
MODE_COMBUSTION = 1
MODE_ELECTRIC = 2
MODE_GAS_ELECTRIC = 3


def _build_register_write(reg: int, value: int) -> tuple[int, bytes]:
    data = bytes([0xFF, 0x96, reg & 0xFF, 0x0F, value & 0xFF, 0x00, 0xD1, 0xFF])
    return WATERHEATER_CMD_ARB_ID, data


def build_waterheater_commands(mode: int) -> list[tuple[int, bytes]]:
    """Build the CAN frames to set the Aquahot to the requested mode.

    Returns a list of (arb_id, data) pairs — send them in order.
    Each frame independently sets one element register; all combinations
    are achieved by combining gas and electric register writes.
    """
    gas_on = mode in (MODE_COMBUSTION, MODE_GAS_ELECTRIC)
    elec_on = mode in (MODE_ELECTRIC, MODE_GAS_ELECTRIC)
    return [
        _build_register_write(_REG_GAS, 0x01 if gas_on else 0x00),
        _build_register_write(_REG_ELECTRIC, 0x01 if elec_on else 0x00),
    ]
