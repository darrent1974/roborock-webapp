"""Switching the robot to another level's saved map, confirmed by reading it back.

The robot takes a few seconds to load a map after accepting the command. Until it reports
the new one, Segment numbers still mean rooms on the old level, so this returns only once
the robot confirms.
"""

from __future__ import annotations

import asyncio
from typing import Protocol

from roborock_auto.application.retry import Sleep
from roborock_auto.application.start_clean import SettingsNotConfirmed
from roborock_auto.domain.policies import can_switch_level
from roborock_auto.ports.mapping import LevelPort, MapPort
from roborock_auto.ports.robot import RobotStatusPort

# A real robot took about 12 seconds; the limit leaves room for a slower one.
CONFIRM_POLLS = 20
CONFIRM_INTERVAL_SEC = 1.5


class LevelPorts(RobotStatusPort, MapPort, LevelPort, Protocol):
    """Everything this use case needs from the robot."""


class CannotSwitchLevel(RuntimeError):
    """The robot is in the middle of something a map change would abandon."""


async def switch_level(gw: LevelPorts, map_id: int, *, sleep: Sleep = asyncio.sleep) -> None:
    if map_id not in {saved.map_id for saved in await gw.list_maps()}:
        raise LookupError(f"the robot has no map {map_id}")
    status = await gw.get_status()
    if status.map_id == map_id:
        return
    if not can_switch_level(status):
        raise CannotSwitchLevel(
            "The robot is busy. Wait until it has finished before changing the level."
        )
    await gw.select_map(map_id)
    for _ in range(CONFIRM_POLLS):
        if (await gw.get_status()).map_id == map_id:
            return
        await sleep(CONFIRM_INTERVAL_SEC)
    raise SettingsNotConfirmed(
        "The robot did not confirm the new level. Check the level before cleaning."
    )
