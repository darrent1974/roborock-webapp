"""Mapping-context port: read-only map and room data. Map-write features (no-go zones,
split/merge) will get a separate MapEditPort when they arrive — writes can destroy the
saved map, so they must not hide inside a read interface."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from roborock_auto.domain.models import MapData, RobotMap, Room


@runtime_checkable
class MapPort(Protocol):
    async def get_map_png(self) -> bytes:
        """Latest real PNG, retained on failure; empty when no map is available yet."""
        ...
    async def get_map_data(self) -> MapData: ...
    async def get_map_text(self) -> str:
        """A compact text/ASCII rendering of the map — rooms, robot position, and driven-path
        coverage — cheap to read (for an agent or a terminal) instead of the PNG."""
        ...

    async def list_rooms(self) -> list[Room]:
        """The rooms on the level the robot is using now."""
        ...

    async def list_maps(self) -> list[RobotMap]:
        """Every saved map, one per level, without switching to any of them."""
        ...

    def map_ok(self) -> bool:
        """False when the latest fetch failed; any retained map must be marked stale."""
        ...


@runtime_checkable
class LevelPort(Protocol):
    """Choosing which saved map the robot uses. Changes no map's contents, but it does
    change what every Segment number means, so it is not part of the read interface."""

    async def select_map(self, map_id: int) -> None:
        """Ask the robot to load a saved map. Returns once the command is accepted; the
        caller confirms the change through get_status."""
        ...
