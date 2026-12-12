"""Shared fixtures for the reminder plugin contract tests."""

import os
import tempfile
import sys
from pathlib import Path

import pytest

from _loader import PLUGIN_DIR, load_plugin_module


# Support both data/plugins/<id> and sibling checkouts. Keep test logs out of live data.
for root in (PLUGIN_DIR.parent.parent.parent, PLUGIN_DIR.parent / "KiraAI"):
    if (root / "core" / "plugin").is_dir():
        sys.path.append(str(root))
        break
if Path.cwd() == PLUGIN_DIR:
    _runtime = tempfile.TemporaryDirectory(prefix="reminder-tests-")
    Path(_runtime.name, "data").mkdir()
    os.chdir(_runtime.name)


@pytest.fixture(scope="session")
def reminder_main():
    return load_plugin_module("main")


def attach_delivery(plugin, reminder_main, tmp_path: Path):
    plugin._delivery_storage = reminder_main.ReminderStorage(tmp_path / "delivery_state.json")
    plugin._delivery = reminder_main.DeliveryTracker(plugin._delivery_storage, plugin._storage)
    return plugin
