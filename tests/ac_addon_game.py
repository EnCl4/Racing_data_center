"""A made-up game for the add-on: the modules ``ac`` and ``acsys``, and a made-up race.

The race runs by its own clock, so 200 s of it take a few seconds. Its rules are simple on
purpose: each car drives with a speed of its own that goes up and down, so cars overtake each
other. Whether the real game answers in the same way is a question for the trial race.

The shared memory gets names of its own, so a running game is never touched.
"""

from __future__ import annotations

import importlib.util
import math
import os
import sys
import types
from dataclasses import dataclass
from pathlib import Path

ADDON = Path(__file__).resolve().parents[1] / "src/rdc/games/ac_addon/rdc_cars/rdc_cars.py"

#: The members in the order of the game, because their numbers are their places in this list.
CS_NAMES = (
    "SpeedMS", "SpeedMPH", "SpeedKMH", "BestLap", "LapCount", "LapTime", "LastLap",
    "NormalizedSplinePosition", "WorldPosition", "RaceFinished",
)  # fmt: skip


@dataclass
class Car:
    number: int
    metres: float
    """Driven since the line of the start. Below 0 on the grid."""
    speed: float = 0.0
    laps: int = 0
    last_ms: int = 0
    best_ms: int = 0
    lap_began: float = 0.0
    connected: int = 1
    box: int = 0
    lane: int = 0
    finished: int = 0
    line_place: int = 0
    stopped_s: float = 0.0
    name: str = ""
    model: str = "made_up_car"


class Race:
    """20 cars. Car 5 stops on its second lap, and car 7 leaves after 60 s."""

    def __init__(self, cars: int = 20, laps: int = 4, length_m: float = 2000.0) -> None:
        self.length = length_m
        self.laps = laps
        self.now = 0.0
        self.crossings: dict[int, list[float]] = {n: [] for n in range(cars)}
        self.cars = [
            Car(n, metres=-10.0 - 8.0 * n, line_place=n + 1, name=f"Made Up {n}")
            for n in range(cars)
        ]

    def tick(self, seconds: float) -> None:
        before = self.now
        self.now += seconds
        for car in self.cars:
            self._drive(car, before, seconds)

    def _drive(self, car: Car, before: float, seconds: float) -> None:
        if car.number == 7 and self.now > 60:
            car.connected = 0
        if not car.connected:
            return
        car.speed = 50.0 + 0.3 * car.number + 4.0 * math.sin(before / 9.0 + car.number)
        at = car.metres % self.length if car.metres >= 0 else 0.0
        if car.number == 5 and car.laps == 1 and car.stopped_s < 8.0:
            car.lane = int(at > 1000)
            car.box = int(at > 1200)
            if car.box:
                car.speed = 0.0
                car.stopped_s += seconds
        elif car.number == 5:
            car.box = 0
            car.lane = int(car.laps == 1 and at < 1400)
        driven = car.speed * seconds
        after = car.metres + driven
        if driven and math.floor(after / self.length) > math.floor(car.metres / self.length):
            into = (math.floor(after / self.length) * self.length - car.metres) / driven
            self._cross(car, before + into * seconds)
        car.metres = after

    def _cross(self, car: Car, at: float) -> None:
        self.crossings[car.number].append(at)
        if len(self.crossings[car.number]) == 1:
            return  # the start: no lap has ended
        if car.finished:
            return
        car.laps += 1
        car.last_ms = round((at - car.lap_began) * 1000)
        car.best_ms = min(car.best_ms or car.last_ms, car.last_ms)
        car.lap_began = at
        car.line_place = self.place(car.number)
        car.finished = int(car.laps >= self.laps)

    def place(self, number: int) -> int:
        """From 1. A car that has finished keeps its place."""
        car = self.cars[number]
        if car.finished:
            return car.line_place
        return 1 + sum(
            (c.finished and c is not car) or c.metres > car.metres for c in self.cars if c.connected
        )


class Game:
    """Gives the two modules. ``calls`` has every function of ``ac`` that was asked for."""

    def __init__(self, race: Race, *, without: tuple[str, ...] = ()) -> None:
        self.race = race
        self.calls: list[str] = []
        self.logged: list[str] = []
        self.label = ""
        self.fail: dict[str, Exception] = {}
        self.instead: dict[str, object] = {}
        cars = race.cars
        functions = {
            "getCarsCount": lambda: len(cars),
            "isConnected": lambda n: cars[n].connected,
            "isCarInPit": lambda n: cars[n].box,
            "isCarInPitline": lambda n: cars[n].lane,
            "isCarInPitlane": lambda n: cars[n].lane,
            "getCarState": self._state,
            "getCarRealTimeLeaderboardPosition": lambda n: race.place(n) - 1,
            "getCarLeaderboardPosition": lambda n: cars[n].line_place,
            "getDriverName": lambda n: cars[n].name,
            "getCarName": lambda n: cars[n].model,
            "newApp": lambda title: 1,
            "setTitle": lambda window, text: 1,
            "setSize": lambda window, wide, high: 1,
            "setPosition": lambda control, x, y: 1,
            "addLabel": lambda window, text: 2,
            "setText": self._text,
            "log": self.logged.append,
        }
        self.ac = types.ModuleType("ac")
        for name, function in functions.items():
            if name not in without:
                setattr(self.ac, name, self._watched(name, function))
        self.acsys = types.ModuleType("acsys")
        self.acsys.CS = type("CS", (), {n: i for i, n in enumerate(CS_NAMES) if n not in without})

    def _watched(self, name: str, function):
        def call(*arguments):
            self.calls.append(name)
            if name in self.fail:
                raise self.fail[name]
            return self.instead[name] if name in self.instead else function(*arguments)

        return call

    def _text(self, label: int, text: str) -> int:
        self.label = text
        return 1

    def _state(self, number: int, what: int, wheel: int = 0):
        car, name = self.race.cars[number], CS_NAMES[what]
        if name in self.instead:
            return self.instead[name]
        return {
            "SpeedKMH": car.speed * 3.6,
            "LapCount": car.laps,
            "LastLap": car.last_ms,
            "BestLap": car.best_ms,
            "LapTime": int((self.race.now - car.lap_began) * 1000),
            "NormalizedSplinePosition": (car.metres % self.race.length) / self.race.length,
            "WorldPosition": (car.metres, 1.0, -float(number)),
            "RaceFinished": car.finished,
        }[name]


def load_addon(game: Game, test: str, *, clock=None) -> types.ModuleType:
    """A fresh copy of the add-on, as the game loads it, with memory of its own names."""
    old = {name: sys.modules.get(name) for name in ("ac", "acsys")}
    sys.modules["ac"], sys.modules["acsys"] = game.ac, game.acsys
    try:
        spec = importlib.util.spec_from_file_location("rdc_cars_under_test", ADDON)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, before in old.items():
            if before is None:
                del sys.modules[name]
            else:
                sys.modules[name] = before
    for area in ("CARS_AREA", "NAMES_AREA", "TRIAL_AREA"):
        setattr(module, area, f"rdc_test_{os.getpid()}_{abs(hash(test))}_{area}")
    if clock is not None:
        module.clock = clock
    return module


def areas_of(addon: types.ModuleType) -> dict[str, str]:
    """The names for ``watch_ac_cars.Watcher``."""
    return {"cars": addon.CARS_AREA, "names": addon.NAMES_AREA, "trial": addon.TRIAL_AREA}
