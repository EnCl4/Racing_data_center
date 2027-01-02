"""The add-on for Assetto Corsa with a made-up game (spec 013, design 4.6 and 5.7, T10)."""

from __future__ import annotations

import math
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

if os.name != "nt":
    pytest.skip("needs Windows shared memory", allow_module_level=True)

from tests.ac_addon_game import Game, Race, areas_of, load_addon
from tests.ac_watch_tool import tool

FRAME = 1 / 60


class Setup:
    def __init__(self, name: str, **game) -> None:
        self.race = Race()
        self.game = Game(self.race, **game)
        self.addon = load_addon(self.game, name, clock=lambda: self.race.now)
        self.memory = tool.Memory()

    def drive(self, seconds: float) -> None:
        for _ in range(round(seconds / FRAME)):
            self.race.tick(FRAME)
            self.addon.acUpdate(FRAME)

    def read(self, area: str) -> bytes:
        content = self.memory.read(areas_of(self.addon)[area], tool.SIZES[area])
        assert content is not None
        return content


@pytest.fixture
def start(request):
    made: list[Setup] = []

    def begin(main: bool = True, **game) -> Setup:
        setup = Setup(request.node.name, **game)
        made.append(setup)
        if main:
            assert setup.addon.acMain("1.16") == "rdc_cars"
        return setup

    yield begin
    for setup in made:
        setup.addon.acShutdown()


def test_sizes_and_places_are_those_of_the_design(start) -> None:
    s = start()
    a = s.addon
    assert (a.HEADER.size, a.CAR.size, a.PLACES) == (32, 32, 64)
    assert (a.NAMES_HEADER.size, a.NAME.size) == (16, 80)
    s.drive(0.5)
    cars = s.read("cars")
    magic, layout, count, counter, pid = struct.unpack_from("<4sHHII", cars)
    assert (magic, layout, count, pid) == (b"RDC1", 1, 20, os.getpid())
    assert counter % 2 == 0
    assert struct.unpack_from("<d", cars, 16)[0] == pytest.approx(s.race.now, abs=0.1)
    assert cars[24:32] == bytes(8)  # own car 0, rest 0
    assert struct.unpack_from("<4sHHI", s.read("names")) == (b"RDC1", 1, 20, 2)


def test_every_value_arrives(start) -> None:
    s = start()
    s.drive(95)
    s.addon.addon.wait = 0.0  # write with the next picture, so nothing moves in between
    s.addon.acUpdate(0.0)
    content = s.read("cars")
    for car in s.race.cars:
        at = 32 + 32 * car.number
        pos, laps, last, best, speed, x, z = struct.unpack_from("<fiiifff", content, at)
        live, line, flags, rest = content[at + 28 : at + 32]
        assert pos == pytest.approx((car.metres % 2000) / 2000, abs=1e-6)
        assert (laps, last, best) == (car.laps, car.last_ms, car.best_ms)
        assert speed == pytest.approx(car.speed * 3.6, abs=1e-4)
        assert (x, z) == (pytest.approx(car.metres, abs=1e-2), -car.number)
        assert (live, line) == (s.race.place(car.number) - 1, car.line_place)
        assert flags == car.connected | car.box << 1 | car.lane << 2 | car.finished << 3
        assert rest == 0
    assert content[32 + 32 * 20 :] == bytes(32 * 44)
    assert s.race.cars[7].connected == 0


def test_it_writes_ten_times_per_second(start) -> None:
    s = start()
    s.drive(10)
    counter = struct.unpack_from("<I", s.read("cars"), 8)[0]
    assert counter / 2 == pytest.approx(100, abs=2)
    s.addon.acUpdate(3.0)  # a picture that took 3 s is not made up for
    s.drive(0.05)
    assert struct.unpack_from("<I", s.read("cars"), 8)[0] == counter + 2


def test_names_are_written_again_only_when_they_change(start) -> None:
    s = start()
    s.race.cars[3].name = "ç" * 40  # 80 bytes: cut without half a letter
    s.drive(5)
    names = s.read("names")
    assert struct.unpack_from("<I", names, 8)[0] == 2
    assert names[16:96] == b"Made Up 0".ljust(32, b"\0") + b"made_up_car".ljust(48, b"\0")
    assert names[16 + 240 : 16 + 272].decode() == "ç" * 16
    s.race.cars[9].name = "Somebody Else"
    s.drive(2.2)  # one car is looked at with each write
    names = s.read("names")
    assert struct.unpack_from("<I", names, 8)[0] == 4
    assert names[16 + 720 :].startswith(b"Somebody Else\0")


WRITER = """
import sys, time
from tests.ac_addon_game import Game, Race, load_addon
race = Race()
addon = load_addon(Game(race), "writer")
addon.CARS_AREA, addon.NAMES_AREA, addon.TRIAL_AREA = sys.argv[1:]
addon.PERIOD_S = 0.0
addon.acMain("1.16")
n, end = 0, time.monotonic() + 2
while time.monotonic() < end:
    n += 1
    for car in race.cars:
        car.laps = car.last_ms = n
    addon.acUpdate(0.016)
assert addon.addon is not None
"""


def test_a_reader_never_sees_half_a_state() -> None:
    """The writer is another process, as in the game, and writes as often as it can."""
    names = [f"rdc_test_{os.getpid()}_whole_{area}" for area in ("cars", "names", "trial")]
    root = Path(__file__).resolve().parents[2]
    writer = subprocess.Popen([sys.executable, "-c", WRITER, *names], cwd=root)
    memory, seen, busy = tool.Memory(), set(), 0
    try:
        end = time.monotonic() + 30
        while writer.poll() is None and time.monotonic() < end:
            content = memory.read(names[0], tool.SIZES["cars"])
            busy += content == b""
            if not content or content[:4] != b"RDC1":
                continue
            laps = {struct.unpack_from("<ii", content, 36 + 32 * n) for n in range(20)}
            assert len(laps) == 1
            seen |= laps
        assert writer.wait(5) == 0
    finally:
        writer.kill()
        writer.wait()
    assert len(seen) > 100


def test_the_counter_goes_on_in_a_memory_that_is_still_open(start) -> None:
    """A state that a reader knows must not come back with the same number."""
    s = start()
    s.drive(1)
    before = struct.unpack_from("<I", s.read("cars"), 8)[0]
    struct.pack_into("<I", s.addon.addon.cars.memory, 8, before + 1)  # killed while writing
    again = load_addon(s.game, "again")
    for name in ("CARS_AREA", "NAMES_AREA", "TRIAL_AREA"):
        setattr(again, name, getattr(s.addon, name))
    again.acMain("1.16")
    again.acUpdate(FRAME)
    assert struct.unpack_from("<I", s.read("cars"), 8)[0] == before + 4
    again.acShutdown()


def test_an_error_stops_writing_and_is_logged_once(start) -> None:
    s = start()
    s.drive(1)
    assert s.game.label == "running, 20 cars"
    logged = len(s.game.logged)
    s.game.fail["getCarState"] = RuntimeError("made up")
    s.drive(2)
    counter = s.read("cars")[8:12]
    del s.game.fail["getCarState"]
    s.drive(2)
    assert s.read("cars")[8:12] == counter
    assert len(s.game.logged) == logged + 1
    assert "RuntimeError: made up" in s.game.logged[-1]
    assert s.game.label == "error, stopped"
    trial = tool.Trial.read(s.read("trial"))
    assert trial.state == "error"
    assert "RuntimeError: made up" in trial.text["error"]


def test_an_error_at_the_start_or_in_the_log_doesnt_reach_the_game(start) -> None:
    s = start(main=False)
    s.game.fail["newApp"] = RuntimeError("no window")
    s.game.fail["log"] = RuntimeError("no log")
    assert s.addon.acMain("1.16") == "rdc_cars"
    s.drive(1)
    s.addon.acShutdown()
    s.addon.acShutdown()


def test_missing_functions_are_reported_and_their_values_not_available(start) -> None:
    s = start(
        without=(
            "isCarInPitline", "isCarInPit", "getCarRealTimeLeaderboardPosition",
            "RaceFinished", "WorldPosition",
        )
    )  # fmt: skip
    s.drive(1.5)
    content = s.read("cars")
    x, z, live, line, flags = struct.unpack_from("<ffBBB", content, 32 + 20)
    assert math.isnan(x) and math.isnan(z)
    assert (live, line) == (255, 1)
    assert flags == 0b1010_0001  # connected; box and finished aren't available
    trial = tool.Trial.read(s.read("trial"))
    assert trial.state == "running"
    assert set(trial.text["missing"].split(", ")) == {
        "isCarInPitline", "isCarInPit", "getCarRealTimeLeaderboardPosition",
        "CS.RaceFinished", "CS.WorldPosition",
    }  # fmt: skip
    assert trial.text["pit lane"] == "isCarInPitlane"


def test_strange_answers_are_not_available_and_reported(start) -> None:
    s = start()
    s.game.instead.update(
        LastLap=-1, NormalizedSplinePosition=float("nan"), WorldPosition=0, SpeedKMH=1e300,
        LapCount=None, getCarLeaderboardPosition=-1, getDriverName=-1, isConnected=-1,
    )  # fmt: skip
    s.drive(1.5)
    content = s.read("cars")
    pos, laps, last, best, speed, x, _ = struct.unpack_from("<fiiifff", content, 32)
    assert all(math.isnan(v) for v in (pos, speed, x))
    assert (laps, last, best) == (-1, -1, 0)
    assert content[32 + 29 : 32 + 31] == bytes([255, 0b0001_0000])
    assert s.read("names")[16:48] == bytes(32)
    odd = tool.Trial.read(s.read("trial")).text["odd"]
    assert "getCarLeaderboardPosition=-1" in odd and "LastLap=-1" in odd


def test_more_cars_than_places(start) -> None:
    s = start(main=False)
    s.race.cars.extend(Race(cars=70).cars[20:])
    s.addon.acMain("1.16")
    s.drive(0.5)
    assert struct.unpack_from("<H", s.read("cars"), 6)[0] == 64
    assert "getCarsCount=70" in tool.Trial.read(s.read("trial")).text["odd"]


def test_it_measures_its_own_time(start) -> None:
    s = start()
    ticks = iter(x * 0.00015 for x in range(10**6))
    s.addon.clock = lambda: next(ticks)
    s.drive(20)
    trial = tool.Trial.read(s.read("trial"))
    assert trial.calls.count == pytest.approx(1200, abs=70)
    assert trial.writes.count == pytest.approx(200, abs=12)
    assert trial.calls.at_most_ms(0.99) == pytest.approx(0.3, abs=0.05)
    assert trial.writes.most_ms == pytest.approx(0.3, abs=0.01)
    assert trial.text["python"].startswith("3.")
    assert set(trial.text) >= {"ctypes", "socket", "game"}


def test_the_end_is_said(start) -> None:
    s = start()
    s.drive(1)
    # Somebody still looks at it, as the watcher may do at this moment.
    with s.memory.open(s.addon.TRIAL_AREA) as view:
        s.addon.acShutdown()
        assert tool.Trial.read(view.bytes(tool.SIZES["trial"])).state == "closed"
    assert s.memory.read(s.addon.CARS_AREA, 32) is None


def test_time_with_20_cars_is_plausible(start) -> None:
    """Only an indication: the game's own functions aren't measured here (Q5 is, in the trial)."""
    s = start()
    s.addon.clock = time.perf_counter
    s.drive(30)
    trial = tool.Trial.read(s.read("trial"))
    print(f"99 %: {trial.calls.at_most_ms(0.99)} ms, writing: {trial.writes.at_most_ms(0.99)} ms")
    assert trial.calls.at_most_ms(0.5) <= 1.0  # the middle, so a busy PC doesn't fail it
