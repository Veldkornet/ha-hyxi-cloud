"""The HALO's stored time-of-use schedules, holding registers 4178 onwards.

HYXI's document lists the first block of the first schedule only; the rest of
the layout rests on a hardware report (see docs/modbus-provenance.md).
Home Assistant imports are deliberately absent, as in client.py.
"""

from __future__ import annotations

from modbus_connection import ModbusUnit
from modbus_connection.decode import decode_int32

from .registers import LOW_WORD_FIRST

SCHEDULE_COUNT = 4178
FIRST_SCHEDULE = 4179
MAX_SCHEDULES = 7
MAX_BLOCKS = 10
# A schedule is its day mask, its block count and MAX_BLOCKS blocks.
BLOCK_SIZE = 8
SCHEDULE_SIZE = 2 + MAX_BLOCKS * BLOCK_SIZE

# Bit 0 of the day mask first.
DAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
MODES = {1: "self_use", 3: "grid_backup", 21: "custom"}


def _clock(minutes: int) -> str | None:
    """Minutes after midnight as HH:MM, None past the end of the day."""
    if minutes > 24 * 60:
        return None
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}"


def _power(words: list[int]) -> int | None:
    """A signed 32-bit power, low word first. All bits set means none."""
    value = decode_int32(words, word_order=LOW_WORD_FIRST)
    return None if value == -1 else value


def _block(words: list[int]) -> dict:
    start, end, mode = words[:3]
    return {
        "start": _clock(start),
        "end": _clock(end),
        "mode": MODES.get(mode, mode),
        "power": _power(words[3:5]),
        # Kept so the decoding can be checked, and the words after the power
        # identified.
        "registers": words,
    }


def _schedule(words: list[int]) -> dict:
    mask, blocks = words[0], words[1]
    if blocks > MAX_BLOCKS:
        raise ValueError(f"a schedule reports {blocks} blocks")
    return {
        "days": [day for bit, day in enumerate(DAYS) if mask & 1 << bit],
        # Kept so that bits beyond the seven days aren't lost.
        "day_mask": mask,
        "blocks": [
            _block(words[start : start + BLOCK_SIZE])
            for start in range(2, 2 + blocks * BLOCK_SIZE, BLOCK_SIZE)
        ],
    }


async def read_schedules(unit: ModbusUnit) -> list[dict]:
    """The schedules the device counts as in use. Blocks and schedules beyond
    the counts hold old data and are left out."""
    (count,) = await unit.read_holding_registers(SCHEDULE_COUNT, 1)
    if count > MAX_SCHEDULES:
        raise ValueError(f"the device reports {count} schedules")
    return [
        _schedule(
            await unit.read_holding_registers(
                FIRST_SCHEDULE + index * SCHEDULE_SIZE, SCHEDULE_SIZE
            )
        )
        for index in range(count)
    ]
