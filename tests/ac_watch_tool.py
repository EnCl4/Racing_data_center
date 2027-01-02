"""``tools/watch_ac_cars.py`` as a module. ``tools/`` is no package."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "tools" / "watch_ac_cars.py"

spec = importlib.util.spec_from_file_location("watch_ac_cars", PATH)
tool = importlib.util.module_from_spec(spec)
sys.modules["watch_ac_cars"] = tool  # dataclasses look their module up
spec.loader.exec_module(tool)
