"""Run: uv run --with playwright python tests/browser/level_switch.py.

All network requests are intercepted; no robot commands leave Chrome. Both levels number
their rooms from 1, as a real robot does, so a wrong level shows up as a wrong name.
"""

import json
import unittest
from urllib.parse import urlsplit

import map_interactions

LEVELS = [
    {"map_id": 0, "name": "Upstairs", "rooms": [
        {"segment_id": 1, "name": "Main Bedroom"}, {"segment_id": 2, "name": "Study"}]},
    {"map_id": 1, "name": "Downstairs", "rooms": [
        {"segment_id": 1, "name": "Guest Room"}, {"segment_id": 2, "name": "Entrance"}]},
]


def step(map_id):
    return {
        "mode": "vacuum", "carpet": "avoid", "segment_ids": [2], "repeat": 1,
        "fan_power": None, "water_mode": None, "mop_route": None, "map_id": map_id,
    }


class LevelSwitch(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = map_interactions.MapInteractions.asyncTearDown

    async def asyncSetUp(self):
        await map_interactions.MapInteractions.asyncSetUp(self)
        self.level, self.levels, self.busy, self.posted = 0, LEVELS, False, []
        self.refuse = None
        self.sequences = [{"id": 1, "name": "Tidy", "steps": [step(0)]}]
        self.rules = [{
            "id": 3, "name": "Daily", "enabled": True, "next_fires_at": None,
            "recurrence": {"days": ["monday"], "at": "09:30"},
            "action": {"type": "clean", "mode": "vacuum", "segment_ids": [2], "map_id": 0},
        }]

        async def api(route):
            request, path = route.request, urlsplit(route.request.url).path
            status, body = 200, {"ok": True}
            if request.method in ("POST", "PUT"):
                self.posted.append((path, request.post_data_json))
                if path == "/map" and self.refuse:
                    status, body = 409, {"detail": self.refuse}
                elif path == "/map":
                    self.level = request.post_data_json["map_id"]
            else:
                body = {
                    "/status": {
                        "state_name": "cleaning" if self.busy else "charging", "battery": 90,
                        "docked": not self.busy, "in_cleaning": self.busy, "cleaning": self.busy,
                        "error": None, "map_ok": True, "setup": {}, "map_id": self.level,
                    },
                    "/rooms": LEVELS[self.level]["rooms"], "/maps": self.levels,
                    "/map-data": {"rooms": []}, "/routines": [], "/consumables": {},
                    "/capabilities": {"model": "Robot", "carpet_modes": ["rise", "avoid"]},
                    "/carpet": {"mode": "rise"}, "/assistant": {"enabled": False},
                    "/auth/status": {"mode": "fake", "connected": True},
                    "/sequences": self.sequences, "/schedules": self.rules,
                    "/intervals": [{"segment_id": 2, "interval_days": 3, "map_id": 0}],
                    "/overdue": [], "/occurrences": [],
                }.get(path)
                if body is None:
                    status, body = 503, {}
            await route.fulfill(
                status=status, content_type="application/json", body=json.dumps(body)
            )

        await self.page.route(lambda url: urlsplit(url).path not in ("/", "/map.png"), api)
        await self.page.reload()

    async def rooms(self, *names):
        await self.page.wait_for_function(
            "names => [...document.querySelectorAll('#rooms .chip')].map(c => c.textContent.trim()).join() === names",
            arg=",".join(names),
        )

    async def test_the_menu_switches_the_robot_and_reloads_that_levels_rooms(self):
        await self.rooms("Main Bedroom", "Study")
        menu = self.page.get_by_label("Level", exact=True)
        self.assertEqual(await menu.locator("option").all_inner_texts(), ["Upstairs", "Downstairs"])
        await self.page.get_by_role("button", name="Rooms", exact=True).click()
        await self.page.locator('#rooms .chip[data-id="2"]').click()
        await menu.select_option("Downstairs")
        await self.rooms("Guest Room", "Entrance")
        self.assertEqual(self.posted, [("/map", {"map_id": 1})])
        self.assertEqual(await menu.input_value(), "1")
        # The Study was picked; the Entrance has the same number and must not be.
        self.assertEqual(await self.page.locator("#rooms .chip.sel").count(), 0)
        self.assertEqual(await self.page.evaluate("cleaningDraft().map_id"), None)
        await self.page.locator('#rooms .chip[data-id="2"]').click()
        self.assertEqual(await self.page.evaluate("cleaningDraft().map_id"), 1)

    async def test_a_level_changed_elsewhere_is_picked_up(self):
        await self.rooms("Main Bedroom", "Study")
        self.level = 1
        await self.page.evaluate("refreshStatus()")
        await self.rooms("Guest Room", "Entrance")
        self.assertEqual(await self.page.get_by_label("Level", exact=True).input_value(), "1")
        self.assertEqual(self.posted, [])

    async def test_a_refused_switch_puts_the_menu_back_and_says_why(self):
        await self.rooms("Main Bedroom", "Study")
        self.refuse = "The robot is busy."
        await self.page.get_by_label("Level", exact=True).select_option("Downstairs")
        await self.page.get_by_text("The robot is busy.").wait_for()
        self.assertEqual(await self.page.get_by_label("Level", exact=True).input_value(), "0")
        await self.rooms("Main Bedroom", "Study")

    async def test_the_menu_is_locked_while_cleaning(self):
        await self.rooms("Main Bedroom", "Study")
        self.busy = True
        await self.page.evaluate("refreshStatus()")
        self.assertTrue(await self.page.locator("#level-select").is_disabled())

    async def test_a_room_missing_from_the_list_never_looks_selected(self):
        await self.rooms("Main Bedroom", "Study")
        await self.page.evaluate("renderMapRegions({rooms:[{segment_id:9,name:'Room 9',bbox:[0,0,.5,.5]}]}, {}); toggleRoom(9)")
        self.assertEqual(await self.page.locator(".map-region.sel").count(), 0)
        await self.page.get_by_text("This room can't be selected yet").wait_for()

    async def test_one_level_shows_no_menu(self):
        self.levels = LEVELS[:1]
        await self.page.reload()
        await self.rooms("Main Bedroom", "Study")
        self.assertFalse(await self.page.locator("#level-row").is_visible())

    async def test_saved_items_keep_their_own_levels_names_and_level(self):
        self.level = 1
        await self.page.reload()
        await self.rooms("Guest Room", "Entrance")
        await self.page.evaluate("Promise.all([refreshSequences(), refreshSchedule()])")
        await self.page.get_by_role("button", name="Sequences", exact=True).click()
        await self.page.get_by_text("Study (Upstairs)").first.wait_for()
        run = self.page.get_by_role("button", name="Switch level to run")
        self.assertTrue(await run.is_disabled())
        await self.page.get_by_title("Edit this Sequence").click()
        self.assertIn("Study", await self.page.locator("#seq-editor").inner_text())
        self.assertNotIn("Entrance", await self.page.locator("#seq-editor").inner_text())
        await self.page.get_by_role("button", name="Save sequence").click()
        await self.page.wait_for_function("document.getElementById('seq-editor').hidden")
        self.assertEqual(self.posted, [("/sequences/1", {"name": "Tidy", "steps": [step(0)]})])


if __name__ == "__main__":
    unittest.main()
