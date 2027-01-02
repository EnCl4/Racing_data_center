"""The add-on only reads from the game, sends nothing, and runs in Python 3.3 (013, R5.5)."""

from __future__ import annotations

import ast
import io
import tokenize
from importlib.resources import files

import pytest

from tests.ac_addon_game import ADDON, Game, Race, load_addon

SOURCE = ADDON.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE, filename=str(ADDON))

#: Functions of the game that give a value and change nothing.
READS = {
    "getCarsCount", "getCarState", "getCarName", "getDriverName", "isConnected", "isCarInPit",
    "isCarInPitline", "isCarInPitlane", "getCarRealTimeLeaderboardPosition",
    "getCarLeaderboardPosition",
}  # fmt: skip
#: Its own window, and the game's log.
WINDOW = {"newApp", "setTitle", "setSize", "setPosition", "addLabel", "setText", "log"}
#: mmap with a name is memory only. The add-on has no file behind it (see below).
MODULES = {"ac", "acsys", "mmap", "os", "struct", "sys", "time"}


def nodes(kind):
    return [node for node in ast.walk(TREE) if isinstance(node, kind)]


def attributes_of(module: str) -> set[str]:
    return {
        node.attr
        for node in nodes(ast.Attribute)
        if isinstance(node.value, ast.Name) and node.value.id == module
    }


def test_only_known_modules_are_imported() -> None:
    imported = {alias.name for node in nodes(ast.Import) for alias in node.names}
    assert not nodes(ast.ImportFrom)
    assert imported <= MODULES
    assert all(alias.asname is None for node in nodes(ast.Import) for alias in node.names)


def test_only_reading_functions_of_the_game_are_named() -> None:
    assert attributes_of("ac") <= WINDOW
    # The reading functions are looked up by name, so that a missing one can be reported.
    looked_up = [
        node
        for node in nodes(ast.Call)
        if isinstance(node.func, ast.Name) and node.func.id == "getattr"
    ]
    assert len(looked_up) == 2  # one for functions, one for the numbers of acsys.CS
    asked = [
        node.args[0]
        for node in nodes(ast.Call)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "_function"
    ]
    assert all(isinstance(name, ast.Constant) for name in asked)
    assert {name.value for name in asked} == READS
    # Nobody hands the module itself to something else.
    anywhere = [n for n in nodes(ast.Name) if n.id == "ac"]
    as_part = [n for n in nodes(ast.Attribute) if getattr(n.value, "id", "") == "ac"]
    assert len(anywhere) == len(as_part) + 1  # and the one look-up


def test_no_file_no_network_no_other_program() -> None:
    names = {node.id for node in nodes(ast.Name)}
    assert not names & {"open", "exec", "eval", "compile", "__import__", "input", "globals"}
    assert attributes_of("os") == {"getpid"}
    assert attributes_of("sys") <= {"version", "builtin_module_names"}
    assert attributes_of("time") == {"perf_counter"}
    assert attributes_of("mmap") == {"mmap"}
    opened = [
        node
        for node in nodes(ast.Call)
        if isinstance(node.func, ast.Attribute) and ast.unparse(node.func) == "mmap.mmap"
    ]
    assert [ast.unparse(node.args[0]) for node in opened] == ["-1"]  # -1: no file


def test_what_it_really_calls_is_allowed() -> None:
    race = Race(laps=1)
    game = Game(race)
    addon = load_addon(game, "allowed")
    addon.acMain("1.16")
    for _ in range(3000):
        race.tick(1 / 60)
        addon.acUpdate(1 / 60)
    addon.acShutdown()
    assert set(game.calls) <= READS | WINDOW


def test_syntax_of_python_3_3() -> None:
    ast.parse(SOURCE, feature_version=(3, 4))  # the oldest that the parser still knows
    newer = (
        ast.JoinedStr, ast.AnnAssign, ast.NamedExpr, ast.AsyncFunctionDef, ast.Await,
        ast.AsyncFor, ast.AsyncWith, ast.MatMult, ast.Match, ast.TryStar,
    )  # fmt: skip
    assert not nodes(newer)
    for node in nodes(ast.arguments):
        assert not node.posonlyargs
    for node in nodes(ast.Dict):
        assert None not in node.keys
    for node in nodes((ast.List, ast.Tuple, ast.Set)):
        if not isinstance(getattr(node, "ctx", None), ast.Store):
            assert not any(isinstance(e, ast.Starred) for e in node.elts)
    for node in nodes(ast.Call):
        stars = [i for i, a in enumerate(node.args) if isinstance(a, ast.Starred)]
        assert stars in ([], [len(node.args) - 1]), ast.unparse(node)
        assert sum(k.arg is None for k in node.keywords) <= 1
    tokens = list(tokenize.generate_tokens(io.StringIO(SOURCE).readline))
    assert not [t for t in tokens if t.type == tokenize.NUMBER and "_" in t.string]


def test_no_trailing_comma_after_a_star() -> None:
    """Python 3.3 refuses it, and the formatter adds it when it splits such a call."""
    tokens = [
        t
        for t in tokenize.generate_tokens(io.StringIO(SOURCE).readline)
        if t.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT)
    ]
    for star, name, comma, closing in zip(tokens, tokens[1:], tokens[2:], tokens[3:], strict=False):
        if star.string in ("*", "**") and name.type == tokenize.NAME and comma.string == ",":
            assert closing.string != ")", closing.start


@pytest.mark.parametrize("name", ["rdc_cars.py"])
def test_the_folder_comes_with_the_package(name: str) -> None:
    folder = files("rdc.games.ac_addon") / "rdc_cars"
    assert (folder / name).is_file()
    # The game's folder gets a copy of everything here, so nothing else may lie in it.
    assert {f.name for f in folder.iterdir()} - {"__pycache__"} == {name}
