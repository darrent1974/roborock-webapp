"""SmartPlan: the robot picks fan power, water flow and mop route, so nothing may send them."""

from unittest.mock import AsyncMock

import pytest

from roborock_auto.adapters.fake import FakeRobot
from roborock_auto.adapters.roborock_cloud.codes import CLEANING_MODE_NAMES
from roborock_auto.adapters.sqlite import SqliteSetupSettings, open_database
from roborock_auto.application.start_clean import SettingsNotConfirmed, start_clean
from roborock_auto.domain.models import (
    CarpetMode,
    CleaningMode,
    CleanSettings,
    CleanSource,
    FanPower,
    MopMode,
    Step,
    WaterMode,
)
from roborock_auto.domain.policies import settings_after_mode_switch

SETUP = CleanSettings(FanPower.TURBO, WaterMode.INTENSE, MopMode.DEEP)


async def _start(gw, segment_ids=None, carpet_mode=None):
    store = SqliteSetupSettings(open_database(":memory:"), device_id="fake")
    await store.save_setup_settings(SETUP)
    log = AsyncMock()
    await start_clean(
        gw, cleaning_log=log, setup_store=store, source=CleanSource.APP,
        mode=CleaningMode.SMART_PLAN, segment_ids=segment_ids, carpet_mode=carpet_mode,
    )
    return log


async def test_whole_floor_smart_plan_leaves_the_setup_choice_unsent():
    gw = FakeRobot()
    log = await _start(gw, carpet_mode=CarpetMode.RISE)
    assert gw.commands == [
        ("set_cleaning_mode", CleaningMode.SMART_PLAN),
        ("set_carpet_mode", CarpetMode.RISE),
        ("start",),
    ]
    status = await gw.get_status()
    assert (status.cleaning_mode, status.fan_power, status.mop_route) == ("smart_mode",) * 3
    assert log.record_run.await_args.args[0].mode is CleaningMode.SMART_PLAN


async def test_chosen_rooms_run_in_smart_plan():
    gw = FakeRobot()
    await _start(gw, segment_ids=[7])
    assert gw.commands == [("set_cleaning_mode", CleaningMode.SMART_PLAN), ("clean_rooms", (7,))]


async def test_never_starts_when_the_robot_does_not_take_smart_plan():
    gw = FakeRobot()
    gw.set_cleaning_mode = AsyncMock()  # accepted, but the robot stays on Vac + Mop
    with pytest.raises(SettingsNotConfirmed, match="smart_mode"):
        await _start(gw)
    assert gw.commands == []


async def test_a_setting_chosen_by_hand_ends_smart_plan():
    gw = FakeRobot()
    await gw.set_cleaning_mode(CleaningMode.SMART_PLAN)
    await gw.set_fan_power(FanPower.TURBO)
    assert (await gw.get_status()).cleaning_mode == "vac_and_mop"


def test_other_modes_still_get_the_setup_choice():
    assert settings_after_mode_switch(CleaningMode.SMART_PLAN, CleanSettings(), SETUP) == (
        CleanSettings()
    )
    assert settings_after_mode_switch(CleaningMode.VAC_AND_MOP, CleanSettings(), SETUP) == SETUP


@pytest.mark.parametrize("settings", [
    CleanSettings(fan_power=FanPower.MAX),
    CleanSettings(water_mode=WaterMode.MILD),
    CleanSettings(mop_route=MopMode.DEEP),
])
def test_a_smart_plan_step_rejects_its_own_settings(settings):
    with pytest.raises(ValueError, match="SmartPlan"):
        Step(CleaningMode.SMART_PLAN, CarpetMode.AVOID, None, settings=settings)


def test_the_library_accepts_every_mode_name_the_robot_reports_back():
    from roborock.data.v1.v1_clean_modes import resolve_cleaning_mode

    for mode in CleaningMode:
        assert resolve_cleaning_mode(CLEANING_MODE_NAMES[mode]).value == mode.value
