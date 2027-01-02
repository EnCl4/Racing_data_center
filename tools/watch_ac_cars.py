"""Save what the trial add-on of Assetto Corsa shows, and sum it up after the race (spec 013, T10).

Standard library only. It reads the add-on's shared memory and can't write to it: each area is
opened for reading only, never created, and closed again at once. So nothing stays in the
memory after the game has ended, and a new start of the game finds no old area.

Usage:
    python tools/watch_ac_cars.py [--out <folder>]
    python tools/watch_ac_cars.py --summary <file> [--names]

--out      where the file goes. Standard: C:/RDC-test-data/assetto-corsa/addon-trial
--summary  what the file answers of the questions in design 5.7. Cars have their number
--names    also the names of the drivers, which are personal: not for the repository

Start it at any time, before or during the race, and end it with Ctrl+C.

The file: 8 bytes ``RDCACAD1``, then one record for each new state of an area:
    u8 area (0 note, 1 cars, 2 names, 3 trial), u32 length, f64 ``time.monotonic()`` as the
    recorder uses it, f64 ``time.time()``, then the bytes as they were read.
The layout of the areas is in ``src/rdc/games/ac_addon/rdc_cars/rdc_cars.py``.

To find the same moment in a recording of the recorder: the trial area has the game's lap clock
of the own car, which the recorder saves too. The recorder's own times count from the start of
its drive, so they can't be compared directly.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import math
import struct
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from ctypes import wintypes
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from statistics import median
from typing import BinaryIO, NamedTuple

OUT = Path("C:/RDC-test-data/assetto-corsa/addon-trial")
AREAS = {"cars": "rdc_ac_cars", "names": "rdc_ac_names", "trial": "rdc_ac_trial"}
SIZES = {"cars": 32 + 64 * 32, "names": 16 + 64 * 80, "trial": 4096}
MAGICS = {"cars": b"RDC1", "names": b"RDC1", "trial": b"RDCT"}
LAYOUT = 1

MAGIC = b"RDCACAD1"
RECORD = struct.Struct("<BIdd")
NUMBERS = {"note": 0, "cars": 1, "names": 2, "trial": 3}
KINDS = {number: name for name, number in NUMBERS.items()}

START = struct.Struct("<4sHHII")  # the same in all areas; the third is a state in the trial
COUNTER = struct.Struct("<I")
COUNTER_AT = 8
CARS_HEADER = struct.Struct("<4sHHIIdH6x")
CAR = struct.Struct("<fiiifffBBBx")
NAME = struct.Struct("<32s48s")

READS_PER_S = 30
SAVE_EVERY_S = 0.5
SILENT_AFTER_S = 2.0


# --------------------------------------------------------------------------------------
# Reading the memory
# --------------------------------------------------------------------------------------

FILE_MAP_READ = 0x04
ERROR_FILE_NOT_FOUND = 2


class _MemoryInfo(ctypes.Structure):
    _fields_ = (
        ("base", ctypes.c_void_p),
        ("allocation_base", ctypes.c_void_p),
        ("allocation_protect", wintypes.DWORD),
        ("partition", wintypes.WORD),
        ("region_size", ctypes.c_size_t),
        ("state", wintypes.DWORD),
        ("protect", wintypes.DWORD),
        ("type", wintypes.DWORD),
    )


class View:
    """One open area."""

    def __init__(self, address: int, size: int) -> None:
        self.address, self.size = address, size

    def bytes(self, size: int) -> bytes:
        return ctypes.string_at(self.address, min(size, self.size))

    def counter(self) -> int:
        return COUNTER.unpack(ctypes.string_at(self.address + COUNTER_AT, COUNTER.size))[0]


class Memory:
    """Shared memory by name, for reading only. ``mmap`` would create a name that is missing."""

    def __init__(self) -> None:
        k = self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        k.OpenFileMappingW.restype = wintypes.HANDLE
        k.MapViewOfFile.argtypes = [wintypes.HANDLE, *[wintypes.DWORD] * 3, ctypes.c_size_t]
        k.MapViewOfFile.restype = ctypes.c_void_p
        k.VirtualQuery.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
        k.VirtualQuery.restype = ctypes.c_size_t
        k.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        k.CloseHandle.argtypes = [wintypes.HANDLE]

    @contextlib.contextmanager
    def open(self, name: str) -> Iterator[View | None]:
        """``None`` if nobody has made this area."""
        k = self._k
        handle = k.OpenFileMappingW(FILE_MAP_READ, False, name)
        if not handle:
            error = ctypes.get_last_error()
            if error != ERROR_FILE_NOT_FOUND:
                raise ctypes.WinError(error)
            yield None
            return
        try:
            address = k.MapViewOfFile(handle, FILE_MAP_READ, 0, 0, 0)
            if not address:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                info = _MemoryInfo()
                k.VirtualQuery(address, ctypes.byref(info), ctypes.sizeof(info))
                yield View(address, info.region_size)
            finally:
                k.UnmapViewOfFile(address)
        finally:
            k.CloseHandle(handle)

    def read(self, name: str, size: int) -> bytes | None:
        """A whole state, by the odd/even rule. ``None``: no area. Empty: it was being written."""
        with self.open(name) as view:
            if view is None:
                return None
            for _ in range(5):
                before = view.counter()
                content = view.bytes(size)
                if before % 2 == 0 and view.counter() == before:
                    return content
            return b""


# --------------------------------------------------------------------------------------
# The trial area
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Times:
    """How long the add-on's calls took (see class ``Times`` there)."""

    count: int
    most_ms: float
    total_ms: float
    steps: tuple[int, ...]

    FORMAT = struct.Struct("<IIQ128I")

    @classmethod
    def read(cls, content: bytes, at: int) -> Times:
        count, most, total, *steps = cls.FORMAT.unpack_from(content, at)
        return cls(count, most / 1000, total / 1000, tuple(steps))

    def at_most_ms(self, share: float) -> float:
        """So many of all calls took no longer than this: the upper end of a step."""
        seen = 0
        for i, n in enumerate(self.steps):
            seen += n
            if seen >= share * self.count:
                end = (i + 1) * 0.02 if i < 100 else i - 97.0
                return min(end, self.most_ms) if i < 127 else self.most_ms
        return math.nan


@dataclass(frozen=True)
class Trial:
    state: str
    pid: int
    clock: float
    cars_counter: int
    lap_clock_ms: int
    game_time: float
    calls: Times
    writes: Times
    text: dict[str, str]

    HEAD = struct.Struct("<4sHHIIdIid")
    STATES = ("unknown", "running", "error", "closed")

    @classmethod
    def read(cls, content: bytes) -> Trial:
        _, _, state, _, pid, clock, cars, lap_clock, game_time = cls.HEAD.unpack_from(content)
        at = cls.HEAD.size
        calls = Times.read(content, at)
        writes = Times.read(content, at + Times.FORMAT.size)
        at += 2 * Times.FORMAT.size
        length = struct.unpack_from("<H", content, at)[0]
        text = content[at + 2 : at + 2 + length].decode("utf-8", "replace")
        return cls(
            cls.STATES[state] if state < len(cls.STATES) else "unknown",
            pid, clock, cars, lap_clock, game_time, calls, writes,
            dict(line.split(": ", 1) for line in text.split("\n") if ": " in line),
        )  # fmt: skip


# --------------------------------------------------------------------------------------
# Saving
# --------------------------------------------------------------------------------------


class Watcher:
    """Looks at the areas and saves each state that it hasn't saved yet."""

    def __init__(
        self,
        out: BinaryIO,
        *,
        areas: dict[str, str] = AREAS,
        memory: Memory | None = None,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.out = out
        self.areas = areas
        self.memory = memory or Memory()
        self.wall = wall
        self.saved = 0
        self._last: dict[str, tuple[int, int]] = {}
        self._new_at = -math.inf
        self._flushed_at = -math.inf
        self._there = False
        out.write(MAGIC)

    def note(self, now: float, **what: object) -> None:
        self._save("note", json.dumps(what).encode(), now)

    def _save(self, area: str, content: bytes, now: float) -> None:
        self.out.write(RECORD.pack(NUMBERS[area], len(content), now, self.wall()) + content)

    def look(self, now: float) -> str:
        """One look at all areas. *now* is ``time.monotonic()``. Returns the line to show."""
        found, strange = {}, ""
        for area, name in self.areas.items():
            try:
                content = self.memory.read(name, SIZES[area])
            except OSError as error:
                strange = f"Windows doesn't let me read the add-on: {error.strerror}"
                continue
            if content is None:
                continue
            if content and not self._check(area, content):
                # All zeros: made this moment, and nothing written yet.
                if any(content):
                    strange = f"{name} has a layout that I don't know"
                continue
            found[area] = content
            if content:
                self._keep(area, content, now)
        self._say_coming_and_going(bool(found), now)
        if now - self._flushed_at >= SAVE_EVERY_S:
            self.out.flush()
            self._flushed_at = now
        return strange or self._line(found, now)

    @staticmethod
    def _check(area: str, content: bytes) -> bool:
        magic, layout, *_ = START.unpack_from(content)
        return len(content) == SIZES[area] and magic == MAGICS[area] and layout == LAYOUT

    def _keep(self, area: str, content: bytes, now: float) -> None:
        *_, counter, pid = START.unpack_from(content)
        if self._last.get(area) == (pid, counter):
            return
        self._last[area] = (pid, counter)
        self._save(area, content, now)
        self.saved += 1
        if area == "cars":
            self._new_at = now

    def _say_coming_and_going(self, there: bool, now: float) -> None:
        if there != self._there:
            self._there = there
            self.note(now, event="add-on is there" if there else "add-on has gone")

    def _line(self, found: dict[str, bytes], now: float) -> str:
        saved = f"{self.saved} records saved"
        if not found:
            return f"waiting for the add-on, {saved}"
        if found.get("trial"):
            trial = Trial.read(found["trial"])
            if trial.state == "error":
                return f"add-on error: {trial.text.get('error', '?')}, {saved}"
        if now - self._new_at > SILENT_AFTER_S:
            return f"add-on silent, {saved}"
        cars = START.unpack_from(found["cars"])[2] if found.get("cars") else "?"
        return f"{cars} cars, {saved}"


def watch(out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    path = out / time.strftime("addon-%Y%m%d-%H%M%S.rdctrial")
    print(f"Saving to {path}. Ctrl+C ends it.")
    shown, shown_at = "", -math.inf
    with path.open("xb") as file:
        watcher = Watcher(file)
        watcher.note(time.monotonic(), event="start", python=sys.version, layout=LAYOUT)
        try:
            while True:
                now = time.monotonic()
                line = watcher.look(now)
                # Only a terminal can change its line; a file would get thousands of them.
                kind = line if sys.stdout.isatty() else line.rpartition(", ")[0]
                if kind != shown and (now - shown_at >= 0.5 or not shown):
                    end = "" if sys.stdout.isatty() else "\n"
                    print(f"\r{line[:110]:<110}" if not end else line, end=end, flush=True)
                    shown, shown_at = kind, now
                time.sleep(1 / READS_PER_S)
        except KeyboardInterrupt:
            watcher.note(time.monotonic(), event="end")
    print(f"\n{watcher.saved} records saved. Now: python {sys.argv[0]} --summary {path}")
    return path


# --------------------------------------------------------------------------------------
# Summing up
# --------------------------------------------------------------------------------------


class Record(NamedTuple):
    kind: str
    at: float
    wall: float
    content: bytes


def records(path: Path) -> Iterator[Record]:
    """Up to the last whole one: the end is torn if the watcher was killed."""
    with path.open("rb") as file:
        if file.read(len(MAGIC)) != MAGIC:
            raise SystemExit(f"{path} wasn't made by this program")
        while len(head := file.read(RECORD.size)) == RECORD.size:
            area, size, at, wall = RECORD.unpack(head)
            content = file.read(size)
            if len(content) < size:
                return
            yield Record(KINDS.get(area, "unknown"), at, wall, content)


#: Flags of a car, in the order of their bits.
FLAGS = ("connected", "pit box", "pit lane", "finished")
VALUES = (
    "position", "laps", "last lap", "best lap", "speed", "x", "z", "live place", "line place",
)  # fmt: skip

#: A car that seems to have gone further than this between two looks was moved by the game.
MAX_STEP = 0.05
MAX_GAP_S = 0.5
#: The values at the line are compared this long after it, when all of them have changed.
SETTLED_S = 1.0


class Look(NamedTuple):
    """One car in one record."""

    at: float
    position: float
    laps: int
    last_ms: int
    best_ms: int
    speed: float
    x: float
    z: float
    live: int
    line: int
    flags: int


class State(NamedTuple):
    """One record of all cars."""

    at: float
    counter: int
    cars: list[Look]


def read_state(content: bytes) -> State:
    _, _, count, counter, _, clock, _ = CARS_HEADER.unpack_from(content)
    size = CARS_HEADER.size
    return State(
        clock,
        counter,
        [Look(clock, *CAR.unpack_from(content, size + n * CAR.size)) for n in range(count)],
    )


def unavailable(look: Look) -> Iterator[str]:
    if math.isnan(look.position):
        yield "position"
    for name, value in zip(VALUES[1:4], look[2:5], strict=True):
        if value < 0:
            yield name
    for name, number in zip(VALUES[4:7], look[5:8], strict=True):
        if math.isnan(number):
            yield name
    for name, value in zip(VALUES[7:], look[8:10], strict=True):
        if value == 255:
            yield name
    for bit, name in enumerate(FLAGS):
        if look.flags >> (bit + 4) & 1:
            yield name


def on(look: Look, flag: str) -> bool:
    return bool(look.flags >> FLAGS.index(flag) & 1)


@dataclass
class Lap:
    number: int
    by_game_ms: int
    by_line_ms: float

    @property
    def difference_ms(self) -> float:
        return self.by_game_ms - self.by_line_ms


@dataclass
class CarSum:
    records: int = 0
    crossings: list[float] = field(default_factory=list)
    laps: list[Lap] = field(default_factory=list)
    flags: list[tuple[float, str, bool]] = field(default_factory=list)
    laps_after_line_s: list[float] = field(default_factory=list)
    last_after_line_s: list[float] = field(default_factory=list)


@dataclass
class PlaceSum:
    """How one of the game's two places fits the calculated one."""

    from_number: int | None = None
    """What the game calls the first place: 0 or 1."""
    compared: int = 0
    same: int = 0
    longest_s: float = 0.0
    longest_car: int | None = None
    changes: int = 0
    changes_at_line: int = 0


@dataclass
class Part:
    """From one start to the next: a race, a practice."""

    began: float
    ended: float
    records: int
    cars: dict[int, CarSum]
    live: PlaceSum
    line: PlaceSum
    speed_factor: float | None


@dataclass
class Run:
    """One process of the game."""

    pid: int
    states: list[State] = field(default_factory=list)
    trials: list[tuple[Record, Trial]] = field(default_factory=list)
    names: list[bytes] = field(default_factory=list)
    delays: list[float] = field(default_factory=list)
    parts: list[Part] = field(default_factory=list)
    missing: Counter = field(default_factory=Counter)

    def writes_per_s(self) -> float | None:
        if len(self.states) < 2 or self.states[-1].at <= self.states[0].at:
            return None
        first, last = self.states[0], self.states[-1]
        return (last.counter - first.counter) / 2 / (last.at - first.at)

    def not_seen(self) -> int:
        """Writes that came and went between two looks of the watcher."""
        pairs = pairwise(self.states)
        return sum(max(0, (b.counter - a.counter) // 2 - 1) for a, b in pairs)

    def longest_pause_s(self) -> float:
        return max((b.at - a.at for a, b in pairwise(self.states)), default=0.0)


def summary(path: Path) -> list[Run]:
    runs: dict[int, Run] = {}
    for record in records(path):
        if record.kind not in AREAS:
            continue
        pid = START.unpack_from(record.content)[4]
        run = runs.setdefault(pid, Run(pid))
        if record.kind == "cars":
            state = read_state(record.content)
            run.states.append(state)
            run.delays.append(record.at - state.at)
            for look in state.cars:
                run.missing.update(unavailable(look))
        elif record.kind == "names":
            run.names.append(record.content)
        else:
            run.trials.append((record, Trial.read(record.content)))
    for run in runs.values():
        run.parts = [sum_up(states) for states in split(run.states)]
    return list(runs.values())


def split(states: list[State]) -> list[list[State]]:
    """A new part begins when half of the cars go back: the race started again, or a new one."""
    parts: list[list[State]] = []
    before: State | None = None
    for state in states:
        if before is not None:
            pairs = [
                (a, b)
                for a, b in zip(before.cars, state.cars, strict=False)
                if on(a, "connected") and on(b, "connected")
            ]
            back = sum(
                b.laps < a.laps or (b.laps == a.laps and MAX_STEP < a.position - b.position < 0.5)
                for a, b in pairs
            )
            if back and 2 * back >= len(pairs):
                before = None
        if before is None:
            parts.append([])
        parts[-1].append(state)
        before = state
    return parts


def sum_up(states: list[State]) -> Part:
    began = states[0].at
    tracks: dict[int, list[Look]] = defaultdict(list)
    for state in states:
        for number, look in enumerate(state.cars):
            if on(look, "connected"):
                tracks[number].append(look)
    cars = {number: one_car(looks, began) for number, looks in sorted(tracks.items())}
    for number in cars:
        cars[number].flags = flag_changes(states, number)
    places = calculated_places(states)
    return Part(
        began=began,
        ended=states[-1].at,
        records=len(states),
        cars=cars,
        live=compare_places(states, places, cars, 8),
        line=compare_places(states, places, cars, 9),
        speed_factor=speed_factor(tracks.values()),
    )


def one_car(looks: list[Look], began: float) -> CarSum:
    """The line crossings of a car, and its lap times by them and by the game."""
    result = CarSum(records=len(looks))
    before_line: float | None = None
    for i, (a, b) in enumerate(pairwise(looks), start=1):
        if a.position - b.position <= 0.5:
            continue
        to_line, after_line = 1 - a.position, b.position
        if b.at - a.at > MAX_GAP_S or to_line + after_line > MAX_STEP:
            before_line = None  # moved by the game, or a gap: nobody knows when it crossed
            continue
        share = to_line / (to_line + after_line) if to_line + after_line else 0.0
        at = a.at + (b.at - a.at) * share
        result.crossings.append(at - began)
        near = [look for look in looks[max(0, i - 20) : i + 20] if abs(look.at - at) < 2]
        for index, delays in ((2, result.laps_after_line_s), (3, result.last_after_line_s)):
            changed = [q.at for p, q in pairwise(near) if p[index] != q[index]]
            if changed:
                delays.append(min(changed, key=lambda t: abs(t - at)) - at)
        settled = next((look for look in looks[i:] if look.at >= at + SETTLED_S), looks[-1])
        if before_line is not None and settled.laps > 0 and settled.last_ms > 0:
            result.laps.append(Lap(settled.laps, settled.last_ms, (at - before_line) * 1000))
        before_line = at
    return result


def flag_changes(states: list[State], number: int) -> list[tuple[float, str, bool]]:
    """From the first record on, so the flags that were set at the start are there as well."""
    changes, before = [], 0
    for state in states:
        flags = state.cars[number].flags & 15 if number < len(state.cars) else 0
        for bit, name in enumerate(FLAGS):
            if (flags ^ before) >> bit & 1:
                changes.append((state.at - states[0].at, name, bool(flags >> bit & 1)))
        before = flags
    return changes


def calculated_places(states: list[State]) -> list[dict[int, int]]:
    """Design 5.7: the order of finished laps + position. A car that finished keeps its place."""
    crossed: set[int] = set()
    kept: dict[int, int] = {}
    result = []
    for state in states:
        progress = {}
        for number, look in enumerate(state.cars):
            known = look.laps >= 0 and not math.isnan(look.position)
            if not known or not on(look, "connected"):
                continue
            if look.laps > 0 or look.position < 0.5:
                crossed.add(number)
            progress[number] = look.laps + look.position - (number not in crossed)
        free = iter(sorted(set(range(1, len(state.cars) + 1)) - set(kept.values())))
        places = {n: place for n, place in kept.items() if n in progress}
        for number in sorted(progress.keys() - kept.keys(), key=lambda n: -progress[n]):
            places[number] = next(free)
        for number in progress.keys() - kept.keys():
            if on(state.cars[number], "finished"):
                kept[number] = places[number]
        result.append(places)
    return result


def compare_places(
    states: list[State], places: list[dict[int, int]], cars: dict[int, CarSum], index: int
) -> PlaceSum:
    result = PlaceSum()
    fits = Counter()
    for state, place in zip(states, places, strict=True):
        for number, calculated in place.items():
            shown = state.cars[number][index]
            if shown != 255:
                result.compared += 1
                fits[calculated - shown] += 1
    if not result.compared:
        return result
    result.from_number = 0 if fits[1] > fits[0] else 1
    shift = 1 - result.from_number
    result.same = fits[shift]
    began = states[0].at
    wrong_since: dict[int, float] = {}
    before: dict[int, int] = {}
    for state, place in zip(states, places, strict=True):
        for number, calculated in place.items():
            shown = state.cars[number][index]
            if shown == 255 or shown + shift == calculated:
                wrong_since.pop(number, None)
            else:
                lasts = state.at - wrong_since.setdefault(number, state.at)
                if lasts > result.longest_s:
                    result.longest_s, result.longest_car = lasts, number
            if before.setdefault(number, shown) != shown:
                result.changes += 1
                near = (abs(state.at - began - at) <= SETTLED_S for at in cars[number].crossings)
                result.changes_at_line += any(near)
            before[number] = shown
    return result


def speed_factor(tracks) -> float | None:
    """Speed by the game ÷ speed by x and z: about 3.6 if it is km/h, 1 if it is m/s."""
    factors = []
    for looks in tracks:
        for a, b in zip(looks[::10], looks[10::10], strict=False):
            way, seconds = math.hypot(b.x - a.x, b.z - a.z), b.at - a.at
            if seconds < 2 and way > 5 * seconds > 0 and not math.isnan(a.speed + b.speed):
                factors.append((a.speed + b.speed) / 2 / (way / seconds))
    return median(factors) if factors else None


def span(values: list[float]) -> str:
    return f"{min(values):+.2f} to {max(values):+.2f} s" if values else "never seen"


def show_part(part: Part, number: int) -> Iterator[str]:
    yield f"\nPart {number}: {part.ended - part.began:.0f} s, {part.records} records"
    yield "  car  records  crossings  laps compared  largest difference  median"
    counted: list[float] = []
    first: list[str] = []
    for n, car in part.cars.items():
        full = [abs(lap.difference_ms) for lap in car.laps if lap.number > 1]
        counted += full
        first += [f"{n}: {lap.difference_ms:+.0f}" for lap in car.laps if lap.number == 1]
        numbers = f"{max(full):>15.0f} ms {median(full):>5.0f} ms" if full else f"{'-':>18}"
        yield f"  {n:>3}  {car.records:>7}  {len(car.crossings):>9}  {len(full):>13} {numbers}"
    good = sum(d <= 100 for d in counted)
    yield f"  Lap times within 0.1 s of the line crossings: {good} of {len(counted)}"
    if first:
        yield "  Lap 1 apart, because its time may begin before the line. Difference in ms: " + (
            ", ".join(first)
        )
    cars = part.cars.values()
    yield "  The number of laps changes after the crossing by " + span(
        [s for car in cars for s in car.laps_after_line_s]
    )
    yield "  The last lap changes after the crossing by " + span(
        [s for car in cars for s in car.last_after_line_s]
    )
    for name, place in (("live place", part.live), ("place at the line", part.line)):
        if not place.compared:
            yield f"  The game's {name}: not available"
            continue
        yield (
            f"  The game's {name} counts from {place.from_number}. Same as calculated: "
            f"{100 * place.same / place.compared:.1f} % of {place.compared}"
        )
        if place.longest_car is not None:
            yield f"    longest difference {place.longest_s:.1f} s, car {place.longest_car}"
        yield (
            f"    it changed {place.changes} times, {place.changes_at_line} of them within "
            f"{SETTLED_S:.0f} s of this car's line crossing"
        )
    if part.speed_factor is not None:
        yield f"  Speed by the game / speed by x and z: {part.speed_factor:.2f} (km/h: 3.60)"
    yield "  Flags, in s from the start of this part:"
    for n, car in part.cars.items():
        text = ", ".join(f"{at:.1f} {name} {'on' if to else 'off'}" for at, name, to in car.flags)
        yield f"    {n:>3}: {text or 'none'}"


def show_times(name: str, times: Times) -> str:
    if not times.count:
        return f"  {name}: none"
    return (
        f"  {name}: {times.count}, 99 of 100 in at most {times.at_most_ms(0.99):.2f} ms, "
        f"longest {times.most_ms:.2f} ms, average {times.total_ms / times.count:.3f} ms"
    )


def show_names(content: bytes) -> Iterator[str]:
    for n in range(START.unpack_from(content)[2]):
        name, model = (
            part.rstrip(b"\0").decode("utf-8", "replace")
            for part in NAME.unpack_from(content, START.size + n * NAME.size)
        )
        yield f"    {n:>3}: {name or '-'} · {model or '-'}"


def show(runs: list[Run], *, names: bool = False) -> Iterator[str]:
    if not runs:
        yield "No record of the add-on in this file."
    for run in runs:
        yield f"\n=== Game with process number {run.pid}: {len(run.states)} records of the cars"
        if run.trials:
            last = run.trials[-1][1]
            yield f"  Last state: {last.state}"
            for key in ("error", "missing", "odd", "pit lane", "python", "ctypes", "socket"):
                yield f"  {key}: {last.text.get(key) or 'none'}"
            yield show_times("All calls", last.calls)
            yield show_times("Calls that wrote", last.writes)
            clocks = [(r, t) for r, t in run.trials if t.lap_clock_ms >= 0]
            for word, (record, trial) in zip(
                ("first", "last"), (clocks[0], clocks[-1]) if clocks else (), strict=False
            ):
                yield (
                    f"  Own lap clock at the {word} look: {trial.lap_clock_ms / 1000:.3f} s, at "
                    + time.strftime("%H:%M:%S", time.localtime(record.wall))
                    + f", clock {trial.clock:.3f} s"
                )
        rate = run.writes_per_s()
        if rate is not None:
            yield (
                f"  Writes per second: {rate:.2f}, longest pause {run.longest_pause_s():.2f} s, "
                f"not seen by the watcher: {run.not_seen()}"
            )
            late = [d - min(run.delays) for d in run.delays]
            yield f"  Read after it was written: at most {max(late) * 1000:.0f} ms more than the fastest"
        all_looks = sum(len(state.cars) for state in run.states)
        yield "  Not available, of all values: " + (
            ", ".join(f"{k} {100 * n / all_looks:.1f} %" for k, n in run.missing.items()) or "none"
        )
        filled = [list(show_names(content)) for content in run.names]
        if filled:
            whole = sum("-" not in line.split(": ", 1)[1].split(" · ") for line in filled[-1])
            yield (
                f"  Names and car models: {whole} of {len(filled[-1])} cars have both, "
                f"written {len(filled)} times"
            )
            if names:
                yield from filled[-1]
        for number, part in enumerate(run.parts, start=1):
            yield from show_part(part, number)


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--summary", type=Path, metavar="FILE")
    parser.add_argument("--names", action="store_true")
    options = parser.parse_args()
    if options.summary is None:
        watch(options.out)
        return
    # A name can have letters that this terminal doesn't know.
    sys.stdout.reconfigure(errors="replace")
    for line in show(summary(options.summary), names=options.names):
        print(line)


if __name__ == "__main__":
    main()
