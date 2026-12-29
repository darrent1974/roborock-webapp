"""Levels: one saved map per floor of the home.

Segment numbers repeat across levels, so a clean saved for one level must never run on
another. The fake has the same seven numbers on both of its levels, with other names.
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from roborock import RoborockCommand

from roborock_auto.adapters.fake.fake_robot import FakeRobot
from roborock_auto.adapters.roborock_cloud.adapter import RoborockCloudAdapter
from roborock_auto.adapters.sqlite import (
    SqliteCleaningLog,
    SqliteRoomIntervals,
    open_database,
)
from roborock_auto.adapters.sqlite.database import MIGRATIONS, apply_migrations
from roborock_auto.adapters.web.cleaning_context import assistant_evidence
from roborock_auto.adapters.web.server import app
from roborock_auto.application.start_clean import SettingsNotConfirmed
from roborock_auto.application.switch_level import (
    CONFIRM_POLLS,
    CannotSwitchLevel,
    switch_level,
)
from roborock_auto.domain.models import (
    CarpetMode,
    CleaningMode,
    CleaningRun,
    CleanSource,
    DeviceStatus,
    RobotMap,
    Room,
    RoomInterval,
    Sequence,
    Step,
)
from roborock_auto.domain.policies import can_switch_level, on_level

GROUND, UPSTAIRS = 0, 1
WRONG = "These rooms are on a different level from the one the robot is using. Clean not started."
AT = datetime(2026, 8, 20, 9, 0, tzinfo=UTC)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("GATEWAY", "fake")
    monkeypatch.setenv("DATABASE_PATH", ":memory:")
    monkeypatch.setenv("TIMEZONE", "Australia/Sydney")
    monkeypatch.setenv("POLL_INTERVAL_SEC", "0.01")
    with TestClient(app) as c:
        yield c


def _movement(client) -> list[tuple]:
    """Commands that send the robot out or change a setting, level changes aside."""
    return [c for c in client.app.state.gateway.commands if c[0] not in ("connect", "select_map")]


def _switch(client, map_id):
    response = client.post("/map", json={"map_id": map_id})
    assert (response.status_code, response.json()) == (200, {"ok": True})


STEP = {"mode": "vacuum", "carpet": "avoid", "segment_ids": [16], "repeat": 1}
IDLE = DeviceStatus("charging", 80, in_cleaning=False, docked=True, map_id=GROUND)


# --- the rules --------------------------------------------------------------------------

def test_rooms_only_match_their_own_level_and_unknown_is_not_a_match():
    assert on_level(IDLE, GROUND)
    assert on_level(IDLE, None)  # the whole house belongs to no level
    assert not on_level(IDLE, UPSTAIRS)
    assert not on_level(replace(IDLE, map_id=None), GROUND)


@pytest.mark.parametrize("change, allowed", [
    ({}, True),
    ({"docked": False, "state_name": "idle"}, True),  # carried to a level with no dock
    ({"in_cleaning": True}, False),                   # includes a mid-job recharge
    ({"cleaning": True}, False),
    ({"state_name": "paused"}, False),
    ({"state_name": "device_offline"}, False),
])
def test_the_level_can_only_change_with_no_job_under_way(change, allowed):
    assert can_switch_level(replace(IDLE, **change)) is allowed


def test_a_sequence_cannot_span_two_levels():
    def step(map_id):
        return Step(CleaningMode.VACUUM, CarpetMode.AVOID, (16,), map_id=map_id)

    with pytest.raises(ValueError, match="one level"):
        Sequence(1, "Both", (step(GROUND), step(UPSTAIRS)))


# --- switching --------------------------------------------------------------------------

def test_maps_lists_both_levels_with_their_rooms_without_switching(client):
    body = client.get("/maps").json()
    assert [(m["map_id"], m["name"], m["rooms"][0]["segment_id"], m["rooms"][0]["name"])
            for m in body] == [(0, "Ground floor", 16, "Living Room"), (1, "Upstairs", 16, "Main Bedroom")]
    assert client.app.state.gateway.commands == [("connect",)]


def test_switching_changes_status_rooms_and_map(client):
    client.get("/map.png")
    _switch(client, UPSTAIRS)
    assert client.get("/status").json()["map_id"] == UPSTAIRS
    assert client.get("/rooms").json()[0]["name"] == "Main Bedroom"
    assert client.get("/map-data").json()["rooms"][0]["name"] == "Main Bedroom"
    assert client.app.state.run_slot.running is False


def test_an_unknown_level_is_404_and_a_busy_robot_or_run_is_409(client):
    assert client.post("/map", json={"map_id": 7}).status_code == 404
    assert client.app.state.run_slot.acquire()
    assert client.post("/map", json={"map_id": UPSTAIRS}).status_code == 409
    client.app.state.run_slot.release()
    client.post("/start", json={"mode": "vacuum"})
    refused = client.post("/map", json={"map_id": UPSTAIRS})
    assert (refused.status_code, refused.json()["detail"]) == (
        409, "The robot is busy. Wait until it has finished before changing the level."
    )
    assert ("select_map", UPSTAIRS) not in client.app.state.gateway.commands


async def _no_wait(_seconds):
    return None


async def test_switching_waits_for_the_robot_to_report_the_new_level():
    class Slow(FakeRobot):
        reads = 0

        async def get_status(self):
            status = await super().get_status()
            self.reads += 1
            return status if self.reads > 4 else replace(status, map_id=GROUND)

    robot = Slow()
    await switch_level(robot, UPSTAIRS, sleep=_no_wait)
    assert robot.reads == 5


async def test_a_switch_the_robot_never_confirms_is_an_error():
    robot = FakeRobot()
    robot.get_status = AsyncMock(return_value=IDLE)
    with pytest.raises(SettingsNotConfirmed, match="did not confirm the new level"):
        await switch_level(robot, UPSTAIRS, sleep=_no_wait)
    assert robot.get_status.await_count == CONFIRM_POLLS + 1


async def test_a_mid_job_robot_is_never_sent_the_command():
    robot = FakeRobot()
    await robot.start()
    with pytest.raises(CannotSwitchLevel):
        await switch_level(robot, UPSTAIRS, sleep=_no_wait)
    assert robot.commands == [("start",)]


def test_switching_puts_up_next_on_hold(client):
    client.app.state.gateway.set_timeline([(0.0, replace(IDLE, docked=False, state_name="idle"))])
    client.post("/queue", json={"label": "Living Room", "steps": [STEP]})
    client.app.state.gateway._timeline = None
    client.app.state.clean_queue.hold("test setup")
    client.app.state.clean_queue.held = False
    client.post("/map", json={"map_id": UPSTAIRS})
    assert client.app.state.clean_queue.held is True


# --- nothing runs on the wrong level ----------------------------------------------------

def test_a_page_left_on_the_old_level_cannot_start_its_rooms(client):
    _switch(client, UPSTAIRS)
    r = client.post("/clean/segments", json={
        "segment_ids": [16], "mode": "vacuum", "carpet_mode": "rise", "map_id": GROUND,
    })
    assert (r.status_code, r.json()) == (409, {"detail": WRONG})
    assert _movement(client) == []  # not even a setting was changed


def test_two_stage_rooms_from_another_level_are_refused_before_anything_is_sent(client):
    client.post("/clean/two-stage", json={"segment_ids": [16], "map_id": UPSTAIRS})
    for _ in range(200):
        body = client.get("/clean/two-stage/status").json()
        if not body["running"]:
            break
    assert (body["stage"], body["error"]) == ("error", WRONG)
    assert _movement(client) == []


def test_a_saved_sequence_runs_only_on_the_level_it_was_saved_on(client):
    saved = client.post("/sequences", json={"name": "Living room", "steps": [STEP]}).json()
    assert saved["steps"][0]["map_id"] == GROUND
    _switch(client, UPSTAIRS)
    # Editing it from upstairs keeps the level it carries.
    assert client.put("/sequences/1", json=saved).json()["steps"][0]["map_id"] == GROUND
    refused = client.post("/sequences/1/run")
    assert (refused.status_code, refused.json()["detail"]) == (
        409, "its rooms are on a different level"
    )
    assert _movement(client) == []
    assert client.app.state.run_slot.running is False


def test_a_sequence_mixing_levels_is_422(client):
    steps = [{**STEP, "map_id": GROUND}, {**STEP, "map_id": UPSTAIRS}]
    r = client.post("/sequences", json={"name": "Both", "steps": steps})
    assert (r.status_code, r.json()["detail"]) == (
        422, "a Sequence's rooms must all be on one level"
    )


@pytest.mark.parametrize("by_sequence", [False, True])
def test_a_schedule_waits_on_the_wrong_level_and_fires_back_on_its_own(client, by_sequence):
    now = {"at": AT}
    client.app.state.now = lambda: now["at"]
    action = {"type": "clean", "mode": "vacuum", "segment_ids": [16]}
    if by_sequence:
        client.post("/sequences", json={"name": "Living room", "steps": [STEP]})
        action = {"type": "sequence", "sequence_id": 1}
    client.post("/schedules", json={
        "name": "Daily", "action": action,
        "recurrence": {"days": ["friday"], "at": "09:30"},
    })
    _switch(client, UPSTAIRS)
    due = client.get("/occurrences").json()[0]
    now["at"] = datetime.fromisoformat(due["scheduled_for"])
    client.portal.call(client.app.state.scheduler.tick)
    waiting = client.get("/occurrences").json()[0]
    assert (waiting["state"], waiting["attempts"], waiting["blocked_reason"]) == (
        "pending", 0, "its rooms are on a different level"
    )
    assert _movement(client) == []

    _switch(client, GROUND)
    client.portal.call(client.app.state.scheduler.tick)
    assert client.get("/occurrences").json()[0]["state"] in ("claimed", "fired")


def test_a_whole_house_clean_runs_on_any_level(client):
    client.post("/sequences", json={"name": "All", "steps": [{**STEP, "segment_ids": None}]})
    _switch(client, UPSTAIRS)
    assert client.post("/sequences/1/run").json() == {"ok": True}


def test_overdue_cleans_only_the_level_in_use(client):
    for map_id in (GROUND, UPSTAIRS):
        client.post("/intervals", json={"segment_id": 16, "interval_days": 1, "map_id": map_id})
    client.post("/intervals", json={"segment_id": 17, "interval_days": 1, "map_id": GROUND})
    _switch(client, UPSTAIRS)
    assert client.post("/clean/overdue", json={"mode": "vacuum"}).json()["segment_ids"] == [16]
    never = {(e["map_id"], e["segment_id"]): e["never_cleaned"] for e in client.get("/overdue").json()}
    # Upstairs room 16 was cleaned; ground-floor room 16 is another room and was not.
    assert never == {(0, 16): True, (0, 17): True, (1, 16): False}
    runs = asyncio.run(client.app.state.cleaning_log.list_runs())
    assert [run.map_id for run in runs] == [UPSTAIRS]


def test_an_interval_is_removed_from_its_own_level_only(client):
    for map_id in (GROUND, UPSTAIRS):
        client.post("/intervals", json={"segment_id": 16, "interval_days": 1, "map_id": map_id})
    assert client.delete("/intervals/16?map_id=1").json() == {"ok": True}
    assert [i["map_id"] for i in client.get("/intervals").json()] == [GROUND]


def test_the_assistant_is_not_shown_another_levels_requests():
    recent = {"last_record": None, "record_stale": False, "recent_requests": [
        {"segment_ids": [16], "map_id": GROUND}, {"segment_ids": [16], "map_id": UPSTAIRS},
        {"segment_ids": [17], "map_id": None},
    ]}
    assert [e["map_id"] for e in assistant_evidence(recent, UPSTAIRS)] == [UPSTAIRS, None]


# --- the store --------------------------------------------------------------------------

async def test_existing_runs_and_intervals_survive_the_migration(tmp_path):
    path = str(tmp_path / "roborock.db")
    conn = sqlite3.connect(path, autocommit=False)
    apply_migrations(conn, MIGRATIONS[:7])
    conn.execute("INSERT INTO room_intervals VALUES ('d', 16, 3600)")
    conn.execute(
        "INSERT INTO cleaning_runs (device_id, source, mode, segment_ids, started_at)"
        " VALUES ('d', 'app', 'vacuum', '[16]', ?)", (AT.isoformat(),)
    )
    conn.commit()
    conn.close()
    conn = open_database(path)
    assert await SqliteRoomIntervals(conn, "d").list_intervals() == [
        RoomInterval(16, timedelta(hours=1))
    ]
    log = SqliteCleaningLog(conn, "d")
    assert await log.list_runs() == [CleaningRun(CleanSource.APP, CleaningMode.VACUUM, (16,), AT)]
    # A run from before levels were recorded still counts, wherever it was.
    assert await log.last_cleaned([16], UPSTAIRS) == {16: AT}


# --- the live adapter -------------------------------------------------------------------

def _live(current_map, **traits):
    adapter = RoborockCloudAdapter(SimpleNamespace(duid="D"))
    status = SimpleNamespace(
        refresh=AsyncMock(), state=None, in_cleaning=None, error_code=None, battery=50,
        current_map=current_map,
    )
    send = AsyncMock()
    adapter._device = SimpleNamespace(v1_properties=SimpleNamespace(
        status=status, command=SimpleNamespace(send=send), **traits
    ))
    return adapter, status, send


async def test_the_live_adapter_lists_maps_and_loads_one():
    info = [
        SimpleNamespace(map_flag=0, name="Upstairs ", rooms=[SimpleNamespace(id=1, iot_name="Main")]),
        SimpleNamespace(map_flag=1, name="", rooms=None),
    ]
    adapter, _, send = _live(0, maps=SimpleNamespace(refresh=AsyncMock(), map_info=info))
    assert await adapter.list_maps() == [
        RobotMap(0, "Upstairs", (Room(1, "Main"),)), RobotMap(1, "Map 2"),
    ]
    await adapter.select_map(1)
    send.assert_awaited_once_with(RoborockCommand.LOAD_MULTI_MAP, params=[1])


async def test_the_live_adapter_drops_the_old_levels_picture_however_the_level_changed():
    adapter, status, _ = _live(0)
    assert (await adapter.get_status()).map_id == 0
    adapter._map_png, adapter._map_snapshot = b"old", object()
    status.current_map = None  # a momentary gap in reporting is not a change of level
    assert (await adapter.get_status()).map_id is None
    assert adapter._map_png == b"old"
    status.current_map = 1  # switched from the Roborock app
    assert (await adapter.get_status()).map_id == 1
    assert (adapter._map_png, adapter._map_snapshot) == (b"", None)


def _rooms_adapter(level, *, maps):
    mapping = [SimpleNamespace(segment_id=1, name="Master")]
    adapter, _, _ = _live(
        level, maps=maps, rooms=SimpleNamespace(refresh=AsyncMock(), rooms=mapping)
    )
    return adapter


async def test_unnamed_rooms_on_this_level_are_listed_with_distinct_names():
    def saved(*rooms):
        return [SimpleNamespace(id=i, iot_name=name) for i, name in rooms]

    adapter = _rooms_adapter(0, maps=SimpleNamespace(refresh=AsyncMock(), map_info=[
        SimpleNamespace(map_flag=0, name="Up", rooms=saved((1, "x"), (7, "Bedroom"), (16, "Bedroom"))),
        SimpleNamespace(map_flag=1, name="Down", rooms=saved((2, "Entrance"))),
    ]))
    assert await adapter.list_rooms() == [Room(1, "Master")]  # the level is not known yet
    await adapter.get_status()
    assert await adapter.list_rooms() == [
        Room(1, "Master"), Room(7, "Bedroom 7"), Room(16, "Bedroom 16"),
    ]


async def test_named_rooms_are_still_listed_when_the_saved_maps_cannot_be_read(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    maps = SimpleNamespace(refresh=AsyncMock(side_effect=TimeoutError), map_info=None)
    adapter = _rooms_adapter(0, maps=maps)
    await adapter.get_status()
    assert await adapter.list_rooms() == [Room(1, "Master")]
