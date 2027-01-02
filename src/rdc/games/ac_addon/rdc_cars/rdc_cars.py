"""Racing Data Center: shows the values of all cars to the recorder on this PC.

Runs inside Assetto Corsa, in the Python 3.3 of the game, so newer syntax doesn't work here.
It only reads from the game. It opens no file and no connection: the values go into shared
memory, where the recorder reads them (spec 013, design 4.6). If anything goes wrong, it says so
once in the game's log and does nothing more.

The layout, little-endian. Places (64) are car numbers of the game.

rdc_ac_cars: 32 bytes, then 64 x 32 bytes
     0  4s   "RDC1"
     4  u16  layout, 1
     6  u16  cars
     8  u32  counter: odd while writing, even when done
    12  u32  process number of the game
    16  f64  clock in s, when reading the cars began. It never goes back, and counts from any time
    24  u16  the driver's own car
  one car:
     0  f32  position on the lap, 0 to 1     not available: NaN
     4  i32  finished laps                   not available: -1
     8  i32  last lap in ms                  not available: -1. 0 is an answer of the game
    12  i32  best lap in ms                  the same
    16  f32  speed in km/h                   not available: NaN
    20  f32  x in m                          not available: NaN
    24  f32  z in m                          not available: NaN
    28  u8   place by the game, as it says   not available: 255
    29  u8   place at the line, as it says   not available: 255
    30  u8   flags: 1 connected, 2 pit box, 4 pit lane, 8 finished. The same four times 16: this
             flag is not available
    31  u8   0

rdc_ac_names: 16 bytes, then 64 x 80 bytes
     0       as above, up to the process number, with a counter of its own
  one car:
     0  32s  name of the driver, UTF-8, filled with 0. Empty: not available
    32  48s  car model, the same

rdc_ac_trial: 4096 bytes, once per second. ONLY FOR THE TRIAL RACE, no other program may need it
     0  4s   "RDCT"
     4  u16  layout, 1
     6  u16  1 running, 2 error, 3 closed
     8  u32  counter, as above
    12  u32  process number of the game
    16  f64  clock in s, as above
    24  u32  counter of rdc_ac_cars that was written just before
    28  i32  the game's clock of the own car's lap in ms, not available: -1
    32  f64  s that the game says have gone by in all its pictures
    40  528  time of every call, see class Times
   568  528  time of the calls that wrote
  1096  u16  length of the text, then the text: lines of "name: value", UTF-8
"""

import mmap
import os
import struct
import sys
import time

import ac
import acsys

# Tests use other names, so that they never touch the memory of a running game.
CARS_AREA = "rdc_ac_cars"
NAMES_AREA = "rdc_ac_names"
TRIAL_AREA = "rdc_ac_trial"

APP = "rdc_cars"
VERSION = "trial 1"
LAYOUT = 1
PLACES = 64
HEADER = struct.Struct("<4sHHIIdH6x")
CAR = struct.Struct("<fiiifffBBBx")
NAMES_HEADER = struct.Struct("<4sHHII")
NAME = struct.Struct("<32s48s")
TRIAL = struct.Struct("<4sHHIIdIid")
COUNTER = struct.Struct("<I")
COUNTER_AT = 8
TEXT_LENGTH = struct.Struct("<H")
TRIAL_SIZE = 4096

RUNNING, ERROR, CLOSED = 1, 2, 3

PERIOD_S = 0.1
TRIAL_EVERY = 10  # writes

# The game's own example reads the driver's values from car 0.
OWN_CAR = 0

NAN = float("nan")
LARGEST_I32 = 0x7FFFFFFF

clock = time.perf_counter

addon = None
window_label = None


class Area:
    """One shared memory. The system gives it back when nobody has it open any more."""

    def __init__(self, name, size):
        self.memory = mmap.mmap(-1, size, tagname=name)
        # A reader may have kept the memory of an add-on that ended before. Going on from its
        # counter makes sure that a new state never has the number of an old one.
        old = COUNTER.unpack_from(self.memory, COUNTER_AT)[0]
        self.counter = old + old % 2

    def write(self, content):
        """*content* is a bytearray with room for the counter at its place."""
        writing = (self.counter + 1) & 0xFFFFFFFF
        COUNTER.pack_into(content, COUNTER_AT, writing)
        COUNTER.pack_into(self.memory, COUNTER_AT, writing)
        self.memory[: len(content)] = bytes(content)
        self.counter = (writing + 1) & 0xFFFFFFFF
        COUNTER.pack_into(self.memory, COUNTER_AT, self.counter)

    def close(self):
        self.memory.close()


class Times:
    """How long calls took, in fixed steps, because keeping every time would cost more.

    u32 how many, u32 the longest in microseconds, u64 all together in microseconds, then 128
    numbers (u32): 100 steps of 20 microseconds, 27 steps of 1 ms from 2 ms on, and all above.
    """

    FORMAT = struct.Struct("<IIQ128I")

    def __init__(self):
        self.count = 0
        self.most = 0
        self.total = 0
        self.steps = [0] * 128

    def add(self, seconds):
        us = int(seconds * 1000000)
        self.count += 1
        self.total += us
        if us > self.most:
            self.most = us
        self.steps[us // 20 if us < 2000 else min(98 + us // 1000, 127)] += 1

    def pack_into(self, content, at):
        self.FORMAT.pack_into(content, at, self.count, self.most, self.total, *self.steps)


def _nothing(*_arguments):
    """Stands for a function that the game doesn't have."""
    return None


class AddOn:
    def __init__(self, game_version):
        self.pid = os.getpid()
        self.missing = []
        self.odd = {}
        self.error = ""
        self.game_version = game_version
        self.calls = Times()
        self.writes = Times()
        self.wait = 0.0
        self.game_time = 0.0
        self.written = 0
        self.names = []
        self.news = True  # something for the text of the trial
        self.label = ""
        self.trial = self.cars = self.name_list = None

    def open(self):
        # The trial first: if anything after it fails, it says why.
        self.trial = Area(TRIAL_AREA, TRIAL_SIZE)
        self.cars = Area(CARS_AREA, HEADER.size + PLACES * CAR.size)
        self.name_list = Area(NAMES_AREA, NAMES_HEADER.size + PLACES * NAME.size)
        self.get_count = self._function("getCarsCount")
        self.get_state = self._function("getCarState")
        self.get_driver = self._function("getDriverName")
        self.get_model = self._function("getCarName")
        self.get_connected = self._function("isConnected")
        self.get_box = self._function("isCarInPit")
        # The game has both spellings. Its list of changes names only the first one.
        self.get_lane = self._function("isCarInPitline")
        self.lane_function = "isCarInPitline"
        other = self._function("isCarInPitlane")
        if self.get_lane is _nothing and other is not _nothing:
            self.get_lane = other
            self.lane_function = "isCarInPitlane"
        self.get_live_place = self._function("getCarRealTimeLeaderboardPosition")
        self.get_line_place = self._function("getCarLeaderboardPosition")
        self.position = self._number_of("NormalizedSplinePosition")
        self.laps = self._number_of("LapCount")
        self.last = self._number_of("LastLap")
        self.best = self._number_of("BestLap")
        self.speed = self._number_of("SpeedKMH")
        self.world = self._number_of("WorldPosition")
        self.finished = self._number_of("RaceFinished")
        self.lap_time = self._number_of("LapTime")

    def _function(self, name):
        found = getattr(ac, name, None)
        if found is None:
            self.missing.append(name)
            return _nothing
        return found

    def _number_of(self, name):
        found = getattr(acsys.CS, name, None)
        if found is None:
            self.missing.append("CS." + name)
        return found

    # ------------------------------------------------------------------ one value

    def _state(self, car, what):
        return None if what is None else self.get_state(car, what)

    def _strange(self, name, value):
        """The first strange answer of each kind is kept for the trial, as it was."""
        if value is not None and name not in self.odd:
            self.odd[name] = repr(value)[:60]
            self.news = True

    def _real(self, name, value):
        if isinstance(value, (int, float)) and -1e9 < value < 1e9:
            return value
        self._strange(name, value)
        return NAN

    def _whole(self, name, value, most, otherwise):
        if isinstance(value, (int, float)) and 0 <= value <= most:
            return int(value)
        self._strange(name, value)
        return otherwise

    def _flags(self, car):
        flags = 0
        bit = 1
        for name, value in (
            ("isConnected", self.get_connected(car)),
            ("isCarInPit", self.get_box(car)),
            (self.lane_function, self.get_lane(car)),
            ("RaceFinished", self._state(car, self.finished)),
        ):
            if value == 1:
                flags |= bit
            elif value != 0:
                flags |= bit << 4
                self._strange(name, value)
            bit <<= 1
        return flags

    def _text(self, name, value, size):
        """At most *size* bytes, without half a letter at the end."""
        if not isinstance(value, str):
            self._strange(name, value)
            return b""
        cut = value.encode("utf-8", "replace")[:size]
        return cut.decode("utf-8", "ignore").encode("utf-8")

    # ------------------------------------------------------------------ writing

    def update(self, seconds):
        """Return whether something was written."""
        if seconds > 0:
            self.game_time += seconds
            self.wait -= seconds
        if self.wait > 0:
            return False
        # What is left over keeps the average. After a long picture, nothing is made up for.
        self.wait += PERIOD_S
        if self.wait <= 0:
            self.wait = PERIOD_S
        answer = self.get_count()
        count = self._whole("getCarsCount", answer, PLACES, 0)
        if isinstance(answer, int) and answer > PLACES:
            count = PLACES
        now = clock()
        self._write_cars(count, now)
        self._check_names(count)
        self.written += 1
        if self.news or self.written % TRIAL_EVERY == 0:
            self.write_trial(RUNNING, now)
        label = "running, {} cars".format(count)
        if label != self.label:
            self.label = label
            show(label)
        return True

    def _write_cars(self, count, now):
        content = bytearray(HEADER.size + PLACES * CAR.size)
        HEADER.pack_into(content, 0, b"RDC1", LAYOUT, count, 0, self.pid, now, OWN_CAR)
        at = HEADER.size
        for car in range(count):
            world = self._state(car, self.world)
            if not isinstance(world, (tuple, list)) or len(world) != 3:
                self._strange("WorldPosition", world)
                world = (None, None, None)
            CAR.pack_into(
                content,
                at,
                self._real("NormalizedSplinePosition", self._state(car, self.position)),
                self._whole("LapCount", self._state(car, self.laps), LARGEST_I32, -1),
                self._whole("LastLap", self._state(car, self.last), LARGEST_I32, -1),
                self._whole("BestLap", self._state(car, self.best), LARGEST_I32, -1),
                self._real("SpeedKMH", self._state(car, self.speed)),
                self._real("WorldPosition", world[0]),
                self._real("WorldPosition", world[2]),
                self._whole(
                    "getCarRealTimeLeaderboardPosition", self.get_live_place(car), 254, 255
                ),
                self._whole("getCarLeaderboardPosition", self.get_line_place(car), 254, 255),
                self._flags(car),
            )
            at += CAR.size
        self.cars.write(content)

    def _name(self, car):
        return (
            self._text("getDriverName", self.get_driver(car), 32),
            self._text("getCarName", self.get_model(car), 48),
        )

    def _check_names(self, count):
        """One car with each write, so this costs almost nothing."""
        if len(self.names) != count:
            self.names = [self._name(car) for car in range(count)]
        elif count:
            car = self.written % count
            name = self._name(car)
            if name == self.names[car]:
                return
            self.names[car] = name
        else:
            return
        content = bytearray(NAMES_HEADER.size + PLACES * NAME.size)
        NAMES_HEADER.pack_into(content, 0, b"RDC1", LAYOUT, count, 0, self.pid)
        for car in range(count):
            at = NAMES_HEADER.size + car * NAME.size
            NAME.pack_into(content, at, self.names[car][0], self.names[car][1])
        self.name_list.write(content)

    def write_trial(self, state, now):
        content = bytearray(TRIAL_SIZE)
        lap_time = -1
        if state == RUNNING:
            lap_time = self._whole("LapTime", self._state(OWN_CAR, self.lap_time), LARGEST_I32, -1)
        TRIAL.pack_into(
            content,
            0,
            b"RDCT",
            LAYOUT,
            state,
            0,
            self.pid,
            now,
            self.cars.counter if self.cars else 0,
            lap_time,
            self.game_time,
        )
        at = TRIAL.size
        for times in (self.calls, self.writes):
            times.pack_into(content, at)
            at += Times.FORMAT.size
        text = self._report()[: TRIAL_SIZE - at - TEXT_LENGTH.size]
        TEXT_LENGTH.pack_into(content, at, len(text))
        at += TEXT_LENGTH.size
        content[at : at + len(text)] = text
        self.trial.write(content)
        self.news = False

    def _report(self):
        modules = sys.builtin_module_names
        lines = (
            ("add-on", VERSION),
            ("game", self.game_version),
            ("python", sys.version),
            ("ctypes", "yes" if "_ctypes" in modules else "no"),
            ("socket", "yes" if "_socket" in modules else "no"),
            ("pit lane", self.lane_function),
            ("missing", ", ".join(self.missing)),
            ("error", self.error),
            ("odd", ", ".join(k + "=" + self.odd[k] for k in sorted(self.odd))),
        )
        text = "\n".join("{}: {}".format(k, str(v).replace("\n", " ")) for k, v in lines)
        return text.encode("utf-8", "replace")

    def close(self):
        for area in (self.cars, self.name_list, self.trial):
            if area is not None:
                area.close()


def show(text):
    if window_label is not None:
        ac.setText(window_label, text)


def _make_window():
    global window_label
    window = ac.newApp(APP)
    ac.setSize(window, 220, 60)
    window_label = ac.addLabel(window, "starting")
    ac.setPosition(window_label, 10, 32)


def _describe(error):
    """What went wrong and on which lines, without opening the file as ``traceback`` does."""
    lines = []
    step = error.__traceback__
    while step is not None:
        lines.append(str(step.tb_lineno))
        step = step.tb_next
    return "{}: {} (lines {})".format(type(error).__name__, error, ", ".join(lines))


def _stop(error):
    """Nothing is written any more. Each part is tried alone, because any of them can be broken."""
    global addon
    stopped, addon = addon, None
    text = _describe(error)
    try:
        ac.log("rdc_cars: stopped. " + text)
    except Exception:
        pass
    try:
        show("error, stopped")
    except Exception:
        pass
    try:
        if stopped is not None:
            _keep.append(stopped)  # the memory stays, so that a reader can see the error
            stopped.error = text
            stopped.write_trial(ERROR, clock())
    except Exception:
        pass


_keep = []


def _close_all():
    global addon
    last, addon = addon, None
    try:
        if last is not None:
            _keep.append(last)
            last.write_trial(CLOSED, clock())
    except Exception:
        pass
    while _keep:
        try:
            _keep.pop().close()
        except Exception:
            pass


def acMain(ac_version):
    global addon
    _close_all()
    try:
        _make_window()
        addon = AddOn(ac_version)
        addon.open()
        ac.log("rdc_cars: " + VERSION + " started")
    except Exception as error:
        _stop(error)
    return APP


def acUpdate(deltaT):
    if addon is None:
        return
    try:
        begin = clock()
        used = addon
        wrote = used.update(deltaT)
        took = clock() - begin
        used.calls.add(took)
        if wrote:
            used.writes.add(took)
    except Exception as error:
        _stop(error)


def acShutdown(*_arguments):
    _close_all()
