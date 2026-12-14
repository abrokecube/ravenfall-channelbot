"""v0.9.8 gates and breaks: what the bot learns from the game's announcements
and the event text and notifications it builds from them."""
import asyncio
import time
import unittest
from collections import deque
from unittest import mock

from async_case import AsyncTestCase
from shared_loc import shared_localization

from bot import eventinfo, ravenfallchannel
from bot.eventinfo import EventInfo, parse_goal
from bot.models import RFChannelEvent, RFChannelSubEvent
from bot.ravenfallchannel import RFChannel

LOC = shared_localization()

GATE_OPEN = "{gate} has opened (floor {floor}): {goal}. Its guardian is {boss}, level {level}. Type !dungeon to join."
GATE_OPEN_CODE = "{gate} has opened (floor {floor}): {goal}. Its guardian is {boss}, level {level}. Type '!dungeon code' to join. Find the code on the stream."
GATE_RED = "It is a red gate: nobody leaves until {boss} falls. Knocked out players get back up inside."
GATE_WAVE = "Wave {wave} of {waves}!"
GATE_GUARDIAN = "{boss} (level {level}) steps out to guard the gate. Bring it down!"
GATE_RACE_LOST = "The race clock ran out. {boss} still waits, but the race's extra treasure is gone."
GATE_RACE_WON = "Raced through in {time}! The race's extra treasure is yours."
GATE_VAULT_DONE = "Every chest in the vault is open! {boss} comes out to guard what is left."
GATE_ESCORT_START = "{name}, a villager from {town}, is lost in the gate. Bring them out alive!"
GATE_ESCORT_DOWN = "{name} fell! The gate goes on, but the rescue is lost."
BREAK_START = "{name} (level {level}) has broken out on {island}! Its horde goes for anyone there. Type !raid to fight it."
BREAK_FROM_GATE = "Nobody went into {gate}. It breaks!"
BREAK_GROWS = "{boss} grows stronger (stage {stage}). The village's bonus stays lost while it stands!"
BREAK_SPREADS = "The break spreads! {boss}'s horde breaks out on {island} too."
BREAK_GONE = "{boss} went back through its gate, and its horde with it."
CLASSIC_DUNGEON = "{dungeonName} is available. Type !dungeon to join."
CLASSIC_RAID = "A level {raidLevel} raid boss has appeared! Help fight him by typing !raid"

GATE = "A red C-rank gate to the Crypt"
WAVES_GOAL = "hold out against 3 waves, then its guardian"
BREAK = "A C-rank break: Jarl Rimebeard"


def feed(info: EventInfo, fmt: str, *args):
    """Runs one game message through the definitions, as the channel does."""
    match = LOC.identify_string(fmt)
    assert match is not None, fmt
    assert match.key in eventinfo.EVENT_INFO_KEYS, match.key
    info.update(match.key, match.extract_args(fmt, list(args)))


def boss(health=0, maxhealth=0, level=0):
    return {"health": health, "maxhealth": maxhealth, "healthpercent": 0, "combatlevel": level}


def dungeon_row(**values):
    row = {
        "started": False, "secondsuntilstart": 80, "name": GATE, "room": 0,
        "players": 13, "playersalive": 13, "enemies": 9, "enemiesalive": 8,
        "elapsed": 0.0, "count": 1, "boss": boss(),
    }
    row.update(values)
    return row


def raid_row(**values):
    row = {"started": True, "players": 12, "timeleft": 840.0, "count": 1, "boss": boss()}
    row.update(values)
    return row


def opened_gate(goal=WAVES_GOAL, red=False) -> EventInfo:
    info = EventInfo()
    feed(info, GATE_OPEN, GATE, "12", goal, "Jarl Rimebeard", "340")
    if red:
        feed(info, GATE_RED, "Jarl Rimebeard")
    return info


class Goals(unittest.TestCase):
    def test_each_goal_text(self):
        self.assertEqual(parse_goal("fight through to its guardian"), ("boss", None, None))
        self.assertEqual(parse_goal(WAVES_GOAL), ("waves", 3, None))
        self.assertEqual(parse_goal("race the clock to its guardian (4:05)"), ("race", None, 245))
        self.assertEqual(parse_goal("a vault: open its chests, then face a small guardian"), ("vault", None, None))
        self.assertEqual(parse_goal("bring a lost villager out alive, then face its guardian"), ("escort", None, None))


class Gates(unittest.TestCase):
    def test_announcement(self):
        info = opened_gate(red=True)
        gate = info.gate
        self.assertEqual(gate.name, GATE)
        self.assertEqual(gate.floor, 12)
        self.assertEqual(gate.goal_kind, "waves")
        self.assertEqual(gate.waves, 3)
        self.assertEqual((gate.guardian, gate.guardian_level), ("Jarl Rimebeard", 340))
        self.assertTrue(gate.red)

    def test_code_announcement(self):
        info = EventInfo()
        feed(info, GATE_OPEN_CODE, GATE, "3", "fight through to its guardian", "Ogre", "50")
        self.assertEqual(info.gate.floor, 3)

    def test_waiting_text(self):
        info = opened_gate(red=True)
        self.assertEqual(
            eventinfo.gate_waiting_text(info.gate, dungeon_row()),
            f"GATE: {GATE} (floor 12) starting in 1m20s – Hold out against 3 waves, then its guardian"
            " – Guardian: Jarl Rimebeard (lvl 340) – Players: 13",
        )

    def test_waves_then_guardian(self):
        info = opened_gate()
        row = dungeon_row(started=True, elapsed=65)
        feed(info, GATE_WAVE, 1, 3)
        feed(info, GATE_WAVE, 2, 3)
        self.assertEqual(
            eventinfo.gate_running_text(info.gate, row, 900),
            f"GATE: {GATE} – Wave 2/3 – Enemies: 8 – Players: 13/13 – Elapsed time: 1m5s – Time limit: 15m0s",
        )
        feed(info, GATE_GUARDIAN, "Jarl Rimebeard", 340)
        self.assertTrue(info.gate.guardian_phase)
        self.assertIn("– Guardian: Jarl Rimebeard –", eventinfo.gate_running_text(info.gate, row, 900))

    def test_red_gate_counts_down(self):
        info = opened_gate(red=True)
        text = eventinfo.gate_running_text(info.gate, dungeon_row(started=True, elapsed=300), 900)
        self.assertTrue(text.endswith("Time left: 10m0s"), text)

    def test_race(self):
        info = opened_gate(goal="race the clock to its guardian (4:00)")
        row = dungeon_row(started=True, elapsed=60)
        text = eventinfo.gate_running_text(info.gate, row, 900)
        self.assertIn("– Clearing the way – Race: 3m0s left –", text)
        feed(info, GATE_RACE_LOST, "Jarl Rimebeard")
        self.assertIn("Race: lost", eventinfo.gate_running_text(info.gate, row, 900))
        info = opened_gate(goal="race the clock to its guardian (4:00)")
        feed(info, GATE_RACE_WON, "3:10")
        self.assertIn("Race: won", eventinfo.gate_running_text(info.gate, row, 900))

    def test_vault(self):
        info = opened_gate(goal="a vault: open its chests, then face a small guardian")
        feed(info, GATE_VAULT_DONE, "Jarl Rimebeard")
        text = eventinfo.gate_running_text(info.gate, dungeon_row(started=True), 900)
        self.assertIn("– Guardian: Jarl Rimebeard – Vault: open –", text)

    def test_escort(self):
        info = opened_gate(goal="bring a lost villager out alive, then face its guardian")
        feed(info, GATE_ESCORT_START, "Bob", "Kyo")
        row = dungeon_row(started=True)
        self.assertIn("Escort: Bob alive", eventinfo.gate_running_text(info.gate, row, 900))
        feed(info, GATE_ESCORT_DOWN, "Bob")
        self.assertIn("Escort: Bob lost", eventinfo.gate_running_text(info.gate, row, 900))

    def test_without_the_announcement(self):
        row = dungeon_row(started=True)
        self.assertTrue(EventInfo().is_gate(row))
        self.assertEqual(
            eventinfo.gate_running_text(None, row, 900),
            f"GATE: {GATE} – Enemies: 8 – Players: 13/13 – Elapsed time: 0s – Time limit: 15m0s",
        )
        info = EventInfo()
        feed(info, GATE_WAVE, 2, 4)
        self.assertIn("– Wave 2/4 –", eventinfo.gate_running_text(info.gate, row, 900))

    def test_classic_dungeon_forgets_the_gate(self):
        info = opened_gate()
        feed(info, CLASSIC_DUNGEON, "Basement")
        self.assertIsNone(info.gate)
        self.assertFalse(info.is_gate(dungeon_row(name="Basement")))

    def test_notifications(self):
        info = opened_gate()
        self.assertEqual(
            eventinfo.gate_start_notification(info.gate, dungeon_row(started=True)),
            f"GATE – {GATE} – Guardian: Jarl Rimebeard (lvl 340) – Enemies: 8 – Players: 13",
        )
        self.assertEqual(
            eventinfo.gate_available_message(info.gate, dungeon_row()),
            f"{GATE} (floor 12) is available! Guardian: Jarl Rimebeard, level 340. Type !dungeon to join."
            " 13 players have joined.",
        )


class Breaks(unittest.TestCase):
    def test_grows_and_spreads(self):
        info = EventInfo()
        feed(info, BREAK_START, BREAK, "340", "Kyo")
        raid = raid_row()
        self.assertTrue(info.is_break(raid))
        self.assertEqual(
            eventinfo.break_running_text(info.brk, raid),
            f"BREAK: {BREAK} (lvl 340) on Kyo – Stage 1 – Players: 12 – Time left: 14m0s",
        )
        feed(info, BREAK_GROWS, "Jarl Rimebeard", 2)
        self.assertEqual(info.brk.stage, 2)
        feed(info, BREAK_SPREADS, "Jarl Rimebeard", "Heim")
        self.assertIn("on Kyo (+Heim) – Stage 3", eventinfo.break_running_text(info.brk, raid))
        feed(info, BREAK_GONE, "Jarl Rimebeard")
        self.assertIsNone(info.brk)

    def test_from_a_gate_either_order(self):
        info = EventInfo()
        feed(info, BREAK_START, BREAK, "340", "Kyo")
        feed(info, BREAK_FROM_GATE, GATE)
        self.assertEqual((info.brk.name, info.brk.from_gate), (BREAK, GATE))
        info = EventInfo()
        feed(info, BREAK_FROM_GATE, GATE)
        feed(info, BREAK_START, BREAK, "340", "Kyo")
        self.assertEqual((info.brk.name, info.brk.from_gate), (BREAK, GATE))

    def test_classic_raid(self):
        info = EventInfo()
        feed(info, BREAK_START, BREAK, "340", "Kyo")
        feed(info, CLASSIC_RAID, "200")
        self.assertIsNone(info.brk)
        self.assertFalse(info.is_break(raid_row(boss=boss(100, 200, 200))))

    def test_notifications(self):
        info = EventInfo()
        feed(info, BREAK_START, BREAK, "340", "Kyo")
        raid = raid_row()
        self.assertEqual(
            eventinfo.break_start_notification(info.brk, raid),
            f"BREAK – {BREAK} (lvl 340) on Kyo – 12 players have joined",
        )
        self.assertEqual(
            eventinfo.break_available_message(info.brk, raid_row(players=0)),
            f"{BREAK} (level 340) has broken out on Kyo! Type !raid to fight it.",
        )
        self.assertEqual(
            eventinfo.break_start_notification(None, raid),
            "BREAK – a break is loose – 12 players have joined",
        )


def gate_columns(**values):
    """A dungeon row from v0.9.8.3a, which has the gate's columns and its guardian in the boss ones."""
    row = dungeon_row(
        isgate=True, inbossfight=False, progress="Wave 2 of 3",
        boss={"name": "Jarl Rimebeard", "health": 0, "maxhealth": 0, "healthpercent": 0, "combatlevel": 340},
        gate={"rank": "C", "wave": 2, "waves": 3},
    )
    row.update(values)
    return row


def break_columns(**values):
    """A raid row from v0.9.8.3a."""
    row = raid_row(
        isbreak=True,
        boss={"name": "Jarl Rimebeard", "health": 2500, "maxhealth": 10000, "healthpercent": 0.25,
              "combatlevel": 340, "island": "Kyo"},
        **{"break": {"rank": "C", "stage": 1, "calm": False, "spreadisland": "", "elapsed": 60.0}},
    )
    row.update(values)
    return row


class QueryColumns(unittest.TestCase):
    """v0.9.8.3a: the query describes gates and breaks itself."""

    def test_isgate_and_isbreak_decide(self):
        info = EventInfo()
        self.assertTrue(info.is_gate(gate_columns(name="Basement")))
        self.assertFalse(info.is_gate(gate_columns(isgate=False)))  # the name says gate, the column doesn't
        self.assertTrue(info.is_break(break_columns()))
        feed(info, BREAK_START, BREAK, "340", "Kyo")
        self.assertFalse(info.is_break(break_columns(isbreak=False)))
        # A classic raid whose boss isn't up yet is not taken for a break.
        self.assertFalse(EventInfo().is_break(raid_row(isbreak=False)))

    def test_gate_without_the_announcement(self):
        row = gate_columns(started=True)
        self.assertEqual(
            eventinfo.gate_running_text(None, row, 900),
            f"GATE: {GATE} – Wave 2 of 3 – Enemies: 8 – Players: 13/13 – Elapsed time: 0s – Time limit: 15m0s",
        )
        self.assertEqual(
            eventinfo.gate_waiting_text(None, gate_columns()),
            f"GATE: {GATE} starting in 1m20s – Guardian: Jarl Rimebeard (lvl 340) – Players: 13",
        )
        self.assertIn("Guardian: Jarl Rimebeard, level 340.", eventinfo.gate_available_message(None, gate_columns()))

    def test_guardian_health_in_its_fight(self):
        info = opened_gate()
        fighting = gate_columns(started=True, inbossfight=True, boss={
            "name": "Jarl Rimebeard", "health": 1000, "maxhealth": 4000, "healthpercent": 0.25, "combatlevel": 340})
        self.assertIn("– Guardian HP: 1,000/4,000 (25.0%) –", eventinfo.gate_running_text(info.gate, fighting, 900))
        self.assertNotIn("Guardian HP", eventinfo.gate_running_text(info.gate, gate_columns(started=True), 900))

    def test_break_without_the_announcement(self):
        self.assertEqual(
            eventinfo.break_running_text(None, break_columns()),
            "BREAK: Jarl Rimebeard (lvl 340) on Kyo – Stage 2 – Guardian HP: 2,500/10,000 (25.0%)"
            " – Players: 12 – Time left: 14m0s",
        )
        self.assertEqual(
            eventinfo.break_available_message(None, break_columns(players=0)),
            "Jarl Rimebeard (level 340) has broken out on Kyo! Type !raid to fight it.",
        )
        spread = break_columns(**{"break": {"stage": 2, "spreadisland": "Heim"}})
        self.assertIn("on Kyo (+Heim) – Stage 3", eventinfo.break_running_text(None, spread))

    def test_break_with_the_announcement_adds_health(self):
        info = EventInfo()
        feed(info, BREAK_START, BREAK, "340", "Kyo")
        self.assertEqual(
            eventinfo.break_running_text(info.brk, break_columns()),
            f"BREAK: {BREAK} (lvl 340) on Kyo – Stage 1 – Guardian HP: 2,500/10,000 (25.0%) – Players: 12 – Time left: 14m0s",
        )


class GateClocks(unittest.TestCase):
    """v0.9.8.3a: the gate's clocks and phase come from the query."""

    def test_loading_gate(self):
        loading = gate_columns(enemies=0, enemiesalive=0, gate={"phase": "Loading"})
        self.assertTrue(eventinfo.gate_loading(loading))
        self.assertFalse(eventinfo.gate_loading(gate_columns(gate={"phase": "Waiting"})))
        self.assertFalse(eventinfo.gate_loading(dungeon_row(enemies=0)))  # an older game
        self.assertEqual(eventinfo.gate_loading_text(None, loading), f"GATE: {GATE} is being prepared...")

    def test_red_clock_from_the_query(self):
        row = gate_columns(started=True, elapsed=300, gate={"red": True, "redsecondsleft": 120.0})
        self.assertTrue(eventinfo.gate_running_text(None, row, 900).endswith("Time left: 2m0s"))
        # The announcement alone still counts down from the elapsed time.
        info = opened_gate(red=True)
        text = eventinfo.gate_running_text(info.gate, dungeon_row(started=True, elapsed=300), 900)
        self.assertTrue(text.endswith("Time left: 10m0s"), text)

    def test_race_clock_from_the_query(self):
        info = opened_gate(goal="race the clock to its guardian (4:00)")
        row = dungeon_row(started=True, elapsed=60, isgate=True, gate={"racesecondsleft": 90.0})
        self.assertIn("Race: 1m30s left", eventinfo.gate_running_text(info.gate, row, 900))
        # The game's progress line has the clock already: it isn't said twice.
        row["progress"] = "Room 2 of 4, 1:30"
        text = eventinfo.gate_running_text(info.gate, row, 900)
        self.assertIn("– Room 2 of 4, 1:30 –", text)
        self.assertNotIn("Race:", text)
        feed(info, GATE_RACE_WON, "3:10")
        self.assertIn("Race: won", eventinfo.gate_running_text(info.gate, row, 900))

    def test_progress_line_beats_the_announced_waves(self):
        info = opened_gate()
        feed(info, GATE_WAVE, 1, 3)
        text = eventinfo.gate_running_text(info.gate, gate_columns(started=True), 900)
        self.assertIn("– Wave 2 of 3 –", text)
        feed(info, GATE_GUARDIAN, "Jarl Rimebeard", 340)
        self.assertIn("– Guardian: Jarl Rimebeard –", eventinfo.gate_running_text(info.gate, gate_columns(started=True), 900))


def tower_row(**values):
    row = {
        "phase": "Open", "floor": 2, "part": 4, "step": 9, "steps": 60, "label": "Floor 2, part 4",
        "name": "", "level": 120, "isfloorboss": False, "allcleared": False, "secondsleft": 0.0,
        "playersonfloors": 5, "playersintown": 3, "town": "Kyo",
        "sigils": {"have": 2, "need": 5},
        "boss": {"name": "Grimtooth", "health": 0, "maxhealth": 0, "healthpercent": 0.0, "combatlevel": 0},
    }
    row.update(values)
    return row


class Tower(unittest.TestCase):
    def test_climbing(self):
        self.assertEqual(
            eventinfo.tower_text(tower_row()),
            "TOWER: Floor 2, part 4 – Next boss: Grimtooth (lvl 120) – Players: 5 on the floors, 3 in town – Sigils: 2/5",
        )
        self.assertNotIn("Sigils", eventinfo.tower_text(tower_row(sigils={"have": 5, "need": 5})))

    def test_countdown_and_fight(self):
        self.assertEqual(
            eventinfo.tower_text(tower_row(phase="Countdown", secondsleft=40.0, playersonfloors=0, isfloorboss=True)),
            "TOWER: Floor 2, part 4 – Floor boss: Grimtooth (lvl 120) – Fight starts in 40s – Players: 0",
        )
        fight = tower_row(phase="Fight", secondsleft=300.0, boss={
            "name": "Grimtooth", "health": 500, "maxhealth": 2000, "healthpercent": 0.25, "combatlevel": 130})
        self.assertEqual(
            eventinfo.tower_text(fight),
            "TOWER: Floor 2, part 4 – Boss: Grimtooth (lvl 130) – Boss HP: 500/2,000 (25.0%)"
            " – Time left: 5m0s – Players: 5",
        )

    def test_nothing_to_say(self):
        self.assertIsNone(eventinfo.tower_text(None))
        self.assertIsNone(eventinfo.tower_text(tower_row(phase="Closed")))
        self.assertEqual(eventinfo.tower_text(tower_row(allcleared=True)), "TOWER: every floor is cleared")

    def test_boss_attempt_holds_a_restart(self):
        self.assertTrue(eventinfo.tower_boss_attempt(tower_row(phase="Countdown", playersonfloors=0)))
        self.assertTrue(eventinfo.tower_boss_attempt(tower_row(phase="Fight")))
        self.assertFalse(eventinfo.tower_boss_attempt(tower_row(phase="Fight", playersonfloors=0)))
        self.assertFalse(eventinfo.tower_boss_attempt(tower_row(phase="Open")))
        self.assertFalse(eventinfo.tower_boss_attempt(None))


class Ravebridge(unittest.TestCase):
    def test_text(self):
        self.assertIsNone(eventinfo.ravebridge_text({"active": False, "players": 0, "hero": "", "secondsleft": -1}))
        self.assertEqual(
            eventinfo.ravebridge_text({"active": True, "players": 8, "hero": "Bob", "secondsleft": 95.0}),
            "RAVEBRIDGE – Hero: Bob – Players: 8 – Time left: 1m35s",
        )


def mangrove_row(pirates=None, treasure=None, **columns):
    """A `mangrove` row (v0.9.8.4a) as the game sends it: no raid or hunt on."""
    row = {
        "bananas": 812, "bananasmost": 1000, "bananamood": "Abundant",
        "pirates": {"running": False, "phase": "", "wave": 0, "waves": 3, "left": 0, "kills": 0,
                    "through": 0, "throughtolose": 8, "secondsleft": 0.0, "hero": ""},
        "treasure": {"running": False, "finder": "", "diggers": 0, "digging": 0, "progress": 0.0},
    }
    row["pirates"].update(pirates or {})
    row["treasure"].update(treasure or {})
    row.update(columns)
    return row


class Mangrove(unittest.TestCase):
    def test_quiet_island(self):
        self.assertEqual(eventinfo.mangrove_texts(mangrove_row()), [])
        self.assertEqual(eventinfo.mangrove_texts(None), [])
        self.assertEqual(eventinfo.mangrove_event(mangrove_row()), "")
        self.assertEqual(eventinfo.mangrove_event(None), "")
        self.assertEqual(eventinfo.bananas_text(mangrove_row()), "812/1,000 (Abundant)")

    def test_pirates_coming(self):
        row = mangrove_row(pirates={"running": True, "phase": "Coming", "secondsleft": 25.4})
        self.assertEqual(
            eventinfo.pirates_text(row),
            "PIRATES: landing on the banana island in 25s – Bananas: 812/1,000 (Abundant)",
        )
        self.assertEqual(eventinfo.mangrove_event(row), eventinfo.MANGROVE_PIRATES)

    def test_pirates_fighting(self):
        row = mangrove_row(pirates={
            "running": True, "phase": "Fighting", "wave": 2, "left": 6, "kills": 14, "through": 3, "hero": "Bob"})
        self.assertEqual(
            eventinfo.pirates_text(row),
            "PIRATES: wave 2/3 – Pirates left: 6 – Fallen: 14 – Got through: 3/8 – Hero: Bob"
            " – Bananas: 812/1,000 (Abundant)",
        )

    def test_pirates_between_waves(self):
        # The row keeps the wave just held; the bar counts the next one.
        row = mangrove_row(pirates={"running": True, "phase": "Breather", "wave": 1, "kills": 5, "secondsleft": 9.0})
        self.assertEqual(
            eventinfo.pirates_text(row),
            "PIRATES: wave 2/3 in 9s – Fallen: 5 – Got through: 0/8 – Bananas: 812/1,000 (Abundant)",
        )

    def test_treasure_hunt(self):
        row = mangrove_row(treasure={"running": True, "finder": "Alice", "diggers": 4, "digging": 3, "progress": 0.456})
        self.assertEqual(
            eventinfo.treasure_text(row),
            "TREASURE HUNT – Map found by Alice – Diggers: 4 (3 at the X) – Dug: 46% – !dig to help",
        )
        self.assertEqual(eventinfo.mangrove_event(row), eventinfo.MANGROVE_TREASURE)
        everyone = mangrove_row(treasure={"running": True, "finder": "Alice", "diggers": 2, "digging": 2, "progress": 1.0})
        self.assertIn("Diggers: 2 – Dug: 100%", eventinfo.treasure_text(everyone))


def make_town(dungeon=None, raid=None, tower=None) -> RFChannel:
    town = RFChannel.__new__(RFChannel)
    town.channel_name = "town"
    town.rfloc = LOC
    town.named_observes = deque()
    town.auto_end_ravebridge = False
    town.ravenfall_loc_strings_path = "strings.yaml"
    town.scroll_uses = deque()
    town.channel_restart_lock = asyncio.Lock()
    town.sub_event = RFChannelSubEvent.NONE
    town.max_dungeon_hp = 0
    town.update_events_routine_first_iteration = False
    town.event_notifications = True
    town.events_answered_at = 0.0
    town.notified_counts = {}
    # The auto join step as just over, so notifications don't wait for it
    town.autojoin_done_at = {"raid": time.monotonic(), "dungeon": time.monotonic()}
    town.send_chat_message = mock.AsyncMock()
    town.rows = {"dungeon": dungeon, "raid": raid, "tower": tower, "ravebridge": None, "mangrove": None}
    town.get_query = mock.AsyncMock(side_effect=lambda q, *a, **k: town.rows[q.rsplit(" ", 1)[1]])
    for name in ("game_event_notification", "game_event_muted_ravenbot_notification",
                 "game_event_wake_ravenbot", "game_event_fetch_auto_raids"):
        setattr(town, name, mock.AsyncMock())
    return town


def system_message(fmt: str, *args):
    return {
        "Identifier": "message",
        "Format": fmt,
        "Args": list(args),
        "CorrelationId": "",
        "Recipent": {"Platform": "system", "PlatformUserName": "", "PlatformId": "", "CharacterId": ""},
    }


class Channel(AsyncTestCase):
    async def tick(self, town):
        await town.update_events_routine._coro(town)

    async def test_announcement_is_read_and_still_blocked(self):
        town = make_town()
        out = await town.process_ravenfall_message(
            system_message(GATE_OPEN, GATE, "12", WAVES_GOAL, "Jarl Rimebeard", "340"), None)
        self.assertEqual(out, {"block": True})
        self.assertEqual(town.event_info.gate.guardian, "Jarl Rimebeard")
        out = await town.process_ravenfall_message(system_message(BREAK_START, BREAK, "340", "Kyo"), None)
        self.assertEqual(out, {"block": True})
        self.assertEqual(town.event_info.brk.island, "Kyo")

    async def test_loot_event_follows_the_query_and_outlasts_the_event(self):
        # The loot log names a dungeon victory line from the last event seen,
        # here with no announcement (the bot restarted during the gate).
        town = make_town(gate_columns(started=True))
        await self.tick(town)
        self.assertEqual(town.loot_event, "gate")
        town.rows["dungeon"] = None
        await self.tick(town)
        self.assertEqual(town.loot_event, "gate")  # the victory comes after the event ends

        town.rows["raid"] = break_columns()
        await self.tick(town)
        self.assertEqual(town.loot_event, "break")
        town.rows["raid"] = raid_row(isbreak=False)
        await self.tick(town)
        self.assertEqual(town.loot_event, "raid")
        town.rows["raid"] = None
        town.rows["dungeon"] = gate_columns(isgate=False, name="The Basement", started=True)
        await self.tick(town)
        self.assertEqual(town.loot_event, "dungeon")

    async def test_gate_sub_events_follow_the_guardian(self):
        town = make_town(dungeon_row())
        await town.process_ravenfall_message(
            system_message(GATE_OPEN, GATE, "12", WAVES_GOAL, "Jarl Rimebeard", "340"), None)
        await self.tick(town)
        self.assertEqual(town.sub_event, RFChannelSubEvent.DUNGEON_READY)
        self.assertTrue(town.event_text.startswith(f"GATE: {GATE} (floor 12) starting in"))

        # Between waves nothing is alive, but the guardian isn't out yet.
        town.rows["dungeon"] = dungeon_row(started=True, enemiesalive=0)
        await self.tick(town)
        self.assertEqual(town.sub_event, RFChannelSubEvent.DUNGEON_STARTED)

        await town.process_ravenfall_message(system_message(GATE_GUARDIAN, "Jarl Rimebeard", 340), None)
        await self.tick(town)
        self.assertEqual(town.sub_event, RFChannelSubEvent.DUNGEON_BOSS)

        town.rows["dungeon"] = dungeon_row(enemies=0, name="")
        await self.tick(town)
        self.assertEqual(town.event_text, "No active event.")
        self.assertIsNone(town.event_info.gate)

    async def test_gate_guardian_from_the_query(self):
        # v0.9.8.3a: inbossfight says when the guardian's fight begins, even
        # when the bot missed the announcements.
        town = make_town(gate_columns(started=True, enemiesalive=0))
        await self.tick(town)
        self.assertEqual(town.sub_event, RFChannelSubEvent.DUNGEON_STARTED)
        town.rows["dungeon"] = gate_columns(started=True, enemiesalive=0, inbossfight=True)
        await self.tick(town)
        self.assertEqual(town.sub_event, RFChannelSubEvent.DUNGEON_BOSS)

    async def test_loading_gate_is_being_prepared(self):
        # v0.9.8.3a: a loading gate has no enemies yet, and is still an event.
        town = make_town(gate_columns(enemies=0, enemiesalive=0, gate={"phase": "Loading"}))
        await self.tick(town)
        self.assertEqual(town.event, RFChannelEvent.DUNGEON)
        self.assertEqual(town.sub_event, RFChannelSubEvent.DUNGEON_PREPARE)
        self.assertEqual(town.event_text, f"GATE: {GATE} is being prepared...")

    async def test_tower_is_read_on_new_games_only(self):
        town = make_town(gate_columns(), tower=tower_row(phase="Fight"))
        await self.tick(town)
        self.assertTrue(town.has_new_query_tables)
        self.assertTrue(town.tower_boss_attempt())
        self.assertEqual(await town.get_extra_event_texts(), [eventinfo.tower_text(tower_row(phase="Fight"))])
        town = make_town(dungeon_row(), tower=tower_row(phase="Fight"))
        await self.tick(town)
        self.assertFalse(town.has_new_query_tables)
        self.assertIsNone(town.tower)
        self.assertNotIn("select * from tower", [c.args[0] for c in town.get_query.await_args_list])

    async def test_mangrove_is_read_on_v0984_games_only(self):
        town = make_town()
        town.rows["mangrove"] = mangrove_row(pirates={"running": True, "phase": "Fighting", "wave": 1, "left": 4})
        for version in (None, "0.9.8.3a"):
            town.game_version = version
            self.assertFalse(town.has_mangrove_table)
            self.assertEqual(await town.mangrove_event(), "")
            self.assertEqual(await town.get_extra_event_texts(), [])
        self.assertNotIn("select * from mangrove", [c.args[0] for c in town.get_query.await_args_list])

        town.game_version = "0.9.8.4a"
        self.assertTrue(town.has_mangrove_table)
        self.assertEqual(await town.mangrove_event(), eventinfo.MANGROVE_PIRATES)
        self.assertEqual(await town.get_extra_event_texts(), eventinfo.mangrove_texts(town.rows["mangrove"]))

        town.rows["mangrove"] = mangrove_row(treasure={"running": True, "finder": "Alice", "diggers": 1, "digging": 1})
        self.assertEqual(await town.mangrove_event(), eventinfo.MANGROVE_TREASURE)
        town.rows["mangrove"] = None  # the query failed
        self.assertEqual(await town.mangrove_event(), "")

    async def test_mangrove_isnt_asked_while_restarting(self):
        town = make_town()
        town.game_version = "0.9.8.4a"
        town.rows["mangrove"] = mangrove_row(pirates={"running": True, "phase": "Coming"})
        async with town.channel_restart_lock:
            self.assertEqual(await town.mangrove_event(), "")
        self.assertNotIn("select * from mangrove", [c.args[0] for c in town.get_query.await_args_list])

    async def test_a_tower_boss_rush_holds_off_restarts_between_its_fights(self):
        # v0.9.8.4a: the tower table doesn't show a rush, and between its fights
        # the tower is open, so the rush's chat lines keep it on
        town = make_town()
        town.tower = tower_row(phase="Open")
        self.assertFalse(town.tower_boss_attempt())
        await town.process_ravenfall_message(system_message(
            "Boss rush! {count} bosses from floor {fromfloor}, part {frompart} to floor {tofloor}, part {topart}, "
            "about {minutes} min. The group goes to each part in turn, and !tower takes you to the rush from anywhere.",
            "4", "1", "1", "1", "4", "12"), None)
        self.assertTrue(town.tower_boss_attempt())
        await town.process_ravenfall_message(system_message(
            "Rush {index}/{count}: {boss} falls in {time} with {players} player(s). Each got {coins} coins, and the "
            "chest held {items} item(s). Next: {next}.", "1", "4", "Gobbo", "1m 2s", "5", "1,000", "3",
            "floor 1, part 2, Mossy Mire"), None)
        town.tower_rush_seen_at -= eventinfo.TOWER_RUSH_IDLE_SECONDS - 5
        self.assertTrue(town.tower_boss_attempt())
        town.tower_rush_seen_at -= 10
        self.assertFalse(town.tower_boss_attempt())

        await town.process_ravenfall_message(system_message(
            "Rush {index}/{count}: floor {floor}, part {part}, {boss}. The fight starts in {seconds} seconds: "
            "!tower to join.", "2", "4", "1", "2", "Bog Witch", "20"), None)
        self.assertTrue(town.tower_boss_attempt())
        await town.process_ravenfall_message(system_message(
            "Boss rush complete! {wins} bosses in {time}.", "4", "9m 30s"), None)
        self.assertFalse(town.tower_boss_attempt())

    async def test_classic_raid_before_its_boss_is_up(self):
        town = make_town(raid=raid_row(isbreak=False))
        await self.tick(town)
        self.assertEqual(town.event_text, "RAID – Boss HP: 0/0 (0.0%) – Players: 12 – Time left: 14m0s")

    async def test_break_is_forgotten_when_it_ends(self):
        town = make_town(raid=raid_row())
        await town.process_ravenfall_message(system_message(BREAK_START, BREAK, "340", "Kyo"), None)
        await self.tick(town)
        self.assertEqual(town.event_text, f"BREAK: {BREAK} (lvl 340) on Kyo – Stage 1 – Players: 12 – Time left: 14m0s")
        town.rows["raid"] = raid_row(started=False)
        await self.tick(town)
        self.assertIsNone(town.event_info.brk)

    async def test_classic_dungeon_and_raid_are_unchanged(self):
        town = make_town(dungeon_row(name="Basement", started=True, enemiesalive=0, boss=boss(500, 1000)))
        town.max_dungeon_hp = 1000
        await self.tick(town)
        self.assertEqual(
            town.event_text,
            "DUNGEON: Basement – Boss HP: 500/1,000 (50.0%) – Enemies: 0/9 – Players: 13/13"
            " – Elapsed time: 0s – Time limit: 15m0s",
        )
        town = make_town(raid=raid_row(boss=boss(100, 200, 200)))
        await self.tick(town)
        self.assertEqual(town.event_text, "RAID – Boss HP: 100/200 (50.0%) – Players: 12 – Time left: 14m0s")

    async def test_start_notifications(self):
        town = make_town(dungeon_row(started=True))
        town.dungeon = town.rows["dungeon"]
        await town.process_ravenfall_message(
            system_message(GATE_OPEN, GATE, "12", WAVES_GOAL, "Jarl Rimebeard", "340"), None)
        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            await RFChannel.game_event_notification(
                town, RFChannelSubEvent.DUNGEON_STARTED, RFChannelSubEvent.DUNGEON_READY)
        town.send_chat_message.assert_awaited_once_with(
            f"GATE – {GATE} – Guardian: Jarl Rimebeard (lvl 340) – Enemies: 8 – Players: 13")


    async def test_unanswered_queries_keep_the_gate(self):
        # The game freezes while it fills a gate's wave: the queries it doesn't
        # answer don't end the gate, so it isn't announced again afterwards.
        town = make_town(gate_columns(started=True), raid=raid_row(started=False))
        await town.process_ravenfall_message(
            system_message(GATE_OPEN, GATE, "12", WAVES_GOAL, "Jarl Rimebeard", "340"), None)
        await self.tick(town)
        self.assertEqual(town.sub_event, RFChannelSubEvent.DUNGEON_STARTED)
        text, row = town.event_text, town.dungeon
        town.game_event_notification.reset_mock()

        answered = town.rows["dungeon"]
        town.rows["dungeon"] = None
        await self.tick(town)
        self.assertFalse(town.events_known)
        self.assertEqual(town.sub_event, RFChannelSubEvent.DUNGEON_STARTED)
        self.assertEqual(town.event_text, text)
        self.assertIs(town.dungeon, row)
        self.assertEqual(town.event_info.gate.guardian_level, 340)

        town.rows["dungeon"] = answered
        await self.tick(town)
        self.assertTrue(town.events_known)
        town.game_event_notification.assert_not_awaited()

    async def test_a_long_silence_ends_the_event(self):
        town = make_town(gate_columns(started=True), raid=raid_row(started=False))
        await self.tick(town)
        town.rows["dungeon"] = None
        with mock.patch("bot.ravenfallchannel.time.monotonic",
                        return_value=town.events_answered_at + ravenfallchannel.EVENT_UNKNOWN_GRACE_SECONDS):
            await self.tick(town)
        self.assertEqual(town.sub_event, RFChannelSubEvent.NONE)
        self.assertIsNone(town.dungeon)
        town.rows["dungeon"] = gate_columns(started=True)
        await self.tick(town)
        self.assertEqual(town.sub_event, RFChannelSubEvent.DUNGEON_STARTED)

    async def test_an_event_is_announced_once(self):
        town = make_town(gate_columns(started=True, count=4), raid=raid_row(count=2))
        town.dungeon, town.raid = town.rows["dungeon"], town.rows["raid"]

        async def notify(sub_event, old_sub_event):
            await RFChannel.game_event_notification(town, sub_event, old_sub_event)
            await RFChannel.game_event_muted_ravenbot_notification(town, sub_event, old_sub_event)

        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            for _ in range(2):
                await notify(RFChannelSubEvent.DUNGEON_STARTED, RFChannelSubEvent.NONE)
                await notify(RFChannelSubEvent.RAID, RFChannelSubEvent.NONE)
            self.assertEqual(town.send_chat_message.await_count, 2)  # the gate and the break
            town.dungeon = town.rows["dungeon"] = gate_columns(started=True, count=5)
            await notify(RFChannelSubEvent.DUNGEON_STARTED, RFChannelSubEvent.NONE)
            self.assertEqual(town.send_chat_message.await_count, 3)
            # The game's first dungeon is count 0, and still announced once.
            town.notified_counts.clear()
            town.dungeon = gate_columns(started=True, count=0)
            await notify(RFChannelSubEvent.DUNGEON_STARTED, RFChannelSubEvent.NONE)
            await notify(RFChannelSubEvent.DUNGEON_STARTED, RFChannelSubEvent.NONE)
            self.assertEqual(town.send_chat_message.await_count, 4)

    async def notify_break_after_auto_join(self, town, old_raid, joined_raid):
        """The break notification, with the game's auto join announced while it waits."""
        town.raid = town.rows["raid"] = old_raid
        town.autojoin_done_at = {}
        real_sleep = asyncio.sleep

        async def no_wait(_seconds):
            await real_sleep(0)

        with mock.patch("asyncio.sleep", no_wait):
            task = asyncio.create_task(RFChannel.game_event_notification(
                town, RFChannelSubEvent.RAID, RFChannelSubEvent.NONE))
            for _ in range(20):
                await real_sleep(0)
            town.send_chat_message.assert_not_awaited()  # still waiting for the auto joiners
            town.rows["raid"] = joined_raid
            await town.process_ravenfall_message(
                system_message("{playerCount} players have automatically joined the raid!", "73"), None)
            await asyncio.wait_for(task, 1)

    async def test_break_notification_counts_the_auto_joiners(self):
        # The game opens a break with its scroll user alone, and adds the auto
        # joiners after a RavenNest call.
        town = make_town()
        await self.notify_break_after_auto_join(town, break_columns(players=1), break_columns(players=74))
        town.send_chat_message.assert_awaited_once()
        self.assertTrue(town.send_chat_message.await_args.args[0].endswith("– 74 players have joined"))

    async def test_break_notification_ignores_a_later_event_row(self):
        town = make_town()
        await self.notify_break_after_auto_join(
            town, break_columns(players=1), break_columns(players=74, count=2))
        self.assertTrue(town.send_chat_message.await_args.args[0].endswith("– 1 player has joined"))


class TowerRushStarts(unittest.TestCase):
    """Which `!tower` commands start or vote for a boss rush, from anywhere."""

    def test_starts_and_votes(self):
        for arguments in ("rush", "rush 2", "rush all", "bossrush 3-1 4-10", "vote rush", "  RUSH  1 "):
            with self.subTest(arguments=arguments):
                self.assertTrue(eventinfo.tower_rush_starts(arguments))

    def test_other_commands(self):
        for arguments in ("rush stop", "rush end", "rush skip", "rush info", "bossrush status", "", "part 7", "rushing"):
            with self.subTest(arguments=arguments):
                self.assertFalse(eventinfo.tower_rush_starts(arguments))


class TowerRushFromFloorOne(unittest.TestCase):
    """Which `!tower rush` forms start a boss rush on floor 1 (TowerRush.TryParseRange)."""

    PAST_3_1 = {"step": 22, "allcleared": False}
    ON_3_1 = {"step": 21, "allcleared": False}

    def starts(self, arguments, tower=PAST_3_1):
        return eventinfo.tower_rush_starts_on_floor_one(arguments, tower)

    def test_ranges_on_floor_one(self):
        for arguments in (
            "rush 1", "rush 1-1", "rush 1-5", "rush floor 1", "rush f 1", "rush all", "RUSH ALL",
            "bossrush 1", "vote rush 1", "rush 1-3 2-10", "rush 3-1 to 1-4", "rush 2-1, 1-10",
            "rush 1 .. 3",
        ):
            with self.subTest(arguments=arguments):
                self.assertTrue(self.starts(arguments))

    def test_ranges_from_floor_two(self):
        for arguments in (
            "rush 2", "rush 2-1", "rush 3-1 4-10", "rush floor 3", "rush 2-1 to 3-10", "rush 10",
            "rush 11", "rush 12-1",
        ):
            with self.subTest(arguments=arguments):
                self.assertFalse(self.starts(arguments))

    def test_rush_words_that_start_nothing(self):
        for arguments in ("rush stop", "rush skip", "rush info", "rush status", "rush time", "bossrush end"):
            with self.subTest(arguments=arguments):
                self.assertFalse(self.starts(arguments))

    def test_other_tower_commands(self):
        for arguments in ("", "1", "part 1", "floor 1", "all part 1", "1-3", "rushing 1"):
            with self.subTest(arguments=arguments):
                self.assertFalse(self.starts(arguments))

    def test_bare_rush_follows_the_climb(self):
        self.assertTrue(self.starts("rush", self.ON_3_1))
        self.assertTrue(self.starts("  vote  rush ", {"step": 5}))
        self.assertFalse(self.starts("rush", self.PAST_3_1))
        self.assertFalse(self.starts("rush", {"step": 30, "allcleared": True}))
        self.assertFalse(self.starts("rush", None))
        self.assertFalse(self.starts("rush", {}))


if __name__ == "__main__":
    unittest.main()
