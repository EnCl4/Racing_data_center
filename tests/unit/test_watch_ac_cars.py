"""The program that saves what the trial add-on shows, and its summary (spec 013, T10)."""

from __future__ import annotations

import io
import os
import struct
import subprocess
import sys
import time

import pytest

if os.name != "nt":
    pytest.skip("needs Windows shared memory", allow_module_level=True)

from tests.ac_addon_game import Game, Race, areas_of, load_addon
from tests.ac_watch_tool import PATH, tool

FRAME = 1 / 60


@pytest.fixture(scope="module")
def race_file(tmp_path_factory):
    """A whole made-up race: written by the add-on, read from the memory, and saved."""
    race = Race()
    game = Game(race, without=("isCarInPitline",))
    addon = load_addon(game, "whole race", clock=lambda: 1000 + race.now)
    path = tmp_path_factory.mktemp("watch") / "race.rdctrial"
    written = []
    with path.open("wb") as file:
        watcher = tool.Watcher(file, areas=areas_of(addon), wall=lambda: 1.8e9 + race.now)
        watcher.look(race.now)
        addon.acMain("1.16")
        frame = 0
        while not all(c.finished or not c.connected for c in race.cars):
            frame += 1
            race.tick(FRAME)
            addon.acUpdate(FRAME)
            content = bytes(addon.addon.cars.memory[: tool.SIZES["cars"]])
            if not written or written[-1] != content:
                written.append(content)
            if frame % 2 == 0:
                line = watcher.look(race.now)
        for _ in range(120):  # the lap times of the last car are compared 1 s after the line
            race.tick(FRAME)
            addon.acUpdate(FRAME)
            watcher.look(race.now)
        addon.acShutdown()
    assert line.startswith("20 cars, ")
    return path, race, written


def test_every_new_state_is_saved_as_it_was(race_file) -> None:
    path, _, written = race_file
    saved = [r.content for r in tool.records(path) if r.kind == "cars"]
    assert saved[: len(written)] == written


def test_the_summary_answers_the_questions(race_file) -> None:
    path, race, _ = race_file
    (run,) = tool.summary(path)
    assert run.pid == os.getpid()
    (part,) = run.parts
    assert set(part.cars) == set(range(20))
    for number, car in part.cars.items():
        true = race.crossings[number]
        # After the finish it drives on, and the summary counts these crossings as well.
        assert car.crossings == pytest.approx(true[: len(car.crossings)], abs=0.05)
        assert len(car.crossings) == len(true)
        if number != 7:
            assert [lap.number for lap in car.laps][:4] == [1, 2, 3, 4]
            assert all(abs(lap.difference_ms) < 50 for lap in car.laps if 1 < lap.number < 4)
    # The place: the made-up game counts the live one from 0, and both fit.
    assert (part.live.from_number, part.line.from_number) == (0, 1)
    assert part.live.same / part.live.compared > 0.98
    assert part.live.longest_s < 1.0
    assert part.line.changes == part.line.changes_at_line > 0
    assert part.live.changes > part.live.changes_at_line
    assert part.speed_factor == pytest.approx(3.6, abs=0.05)
    assert [(name, on) for _, name, on in part.cars[5].flags] == [
        ("connected", True), ("pit lane", True), ("pit box", True), ("pit box", False),
        ("pit lane", False), ("finished", True),
    ]  # fmt: skip
    (_, left) = part.cars[7].flags
    assert left[0] == pytest.approx(60, abs=0.2) and left[1:] == ("connected", False)
    assert run.writes_per_s() == pytest.approx(10, abs=0.1)
    assert run.not_seen() == 0


def test_the_text_has_no_names_unless_asked(race_file) -> None:
    path, *_ = race_file
    text = "\n".join(tool.show(tool.summary(path)))
    assert "Made Up" not in text
    assert "20 of 20 cars have both" in text
    assert "missing: isCarInPitline" in text
    assert "Last state: running" in text  # the memory is gone before the watcher could see "closed"
    assert "99 of 100 in at most" in text
    assert "Made Up 3 · made_up_car" in "\n".join(tool.show(tool.summary(path), names=True))


def test_a_torn_end_is_left_out(race_file, tmp_path) -> None:
    path, *_ = race_file
    content = path.read_bytes()
    torn = tmp_path / "torn"
    torn.write_bytes(content[: len(content) // 2])
    whole = sum(1 for _ in tool.records(path))
    assert 0 < sum(1 for _ in tool.records(torn)) < whole
    assert tool.summary(torn)


def test_start_later_end_error_and_a_new_start(tmp_path) -> None:
    race = Race()
    game = Game(race)
    addon = load_addon(game, "restart")
    out = io.BytesIO()
    watcher = tool.Watcher(out, areas=areas_of(addon))
    assert watcher.look(0.0) == "waiting for the add-on, 0 records saved"
    addon.acMain("1.16")  # the reader has made no area of its own, so this one has its size
    assert len(addon.addon.cars.memory) == tool.SIZES["cars"]
    addon.acUpdate(FRAME)
    assert watcher.look(1.0) == "20 cars, 3 records saved"
    assert watcher.look(2.0) == "20 cars, 3 records saved"  # nothing new, nothing saved
    assert watcher.look(3.5) == "add-on silent, 3 records saved"
    addon.acShutdown()
    assert watcher.look(4.0) == "waiting for the add-on, 3 records saved"

    addon.os = type("os", (), {"getpid": staticmethod(lambda: 4711)})
    addon.acMain("1.16")
    addon.acUpdate(FRAME)
    assert watcher.look(5.0) == "20 cars, 6 records saved"
    game.fail["isConnected"] = RuntimeError("made up")
    addon.acUpdate(1.0)
    assert watcher.look(6.0).startswith("add-on error: RuntimeError: made up")
    addon.acShutdown()

    path = tmp_path / "file"
    path.write_bytes(out.getvalue())
    assert [run.pid for run in tool.summary(path)] == [os.getpid(), 4711]
    notes = [r.content for r in tool.records(path) if r.kind == "note"]
    assert len(notes) == 3


def test_an_area_of_somebody_else_is_said_and_not_saved() -> None:
    from tests.ac_game import SharedArea

    name = f"rdc_test_{os.getpid()}_strange"
    area = SharedArea(name, 4096)
    try:
        watcher = tool.Watcher(io.BytesIO(), areas={"cars": name})
        assert watcher.look(0.0).startswith("waiting")  # all zeros: nothing written yet
        area.write(b"RDC1" + struct.pack("<H", 2))
        assert watcher.look(1.0) == f"{name} has a layout that I don't know"
        assert watcher.saved == 0
    finally:
        area.close()


def test_a_new_race_is_a_part_of_its_own() -> None:
    def state(at: float, laps: int, position: float) -> tool.State:
        look = tool.Look(at, position, laps, 0, 0, 0.0, 0.0, 0.0, 0, 1, 1)
        return tool.State(at, int(at * 20), [look, look])

    states = [state(0, 0, 0.99), state(0.1, 0, 0.01), state(0.2, 1, 0.2), state(0.3, 0, 0.99)]
    assert [len(part) for part in tool.split(states)] == [3, 1]


def test_a_forced_end_keeps_what_was_saved(tmp_path) -> None:
    """As a process of its own. The names are those of the game, so it may see a running add-on."""
    process = subprocess.Popen(
        [sys.executable, str(PATH), "--out", str(tmp_path / "new folder")],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().startswith("Saving to ")
        process.stdout.readline()
        time.sleep(1.0)
    finally:
        process.kill()
        process.communicate()
    (path,) = (tmp_path / "new folder").iterdir()
    first = next(tool.records(path))
    assert first.kind == "note" and b'"start"' in first.content
    assert abs(first.at - time.monotonic()) < 30


def test_only_the_standard_library() -> None:
    import ast

    tree = ast.parse(PATH.read_text(encoding="utf-8"))
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert {name.split(".")[0] for name in names} <= sys.stdlib_module_names
    # Reading only: 4 is FILE_MAP_READ, and nothing here can create or write an area.
    assert tool.FILE_MAP_READ == 4
    assert "mmap" not in names
    source = PATH.read_text(encoding="utf-8")
    assert not any(w in source for w in ("CreateFileMapping", "memmove", "MAP_WRITE"))
