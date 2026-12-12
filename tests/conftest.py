"""Shared fixtures for the reminder plugin contract tests."""

import logging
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


def pytest_unconfigure(config):
    if "_runtime" not in globals():
        return
    # Release only log files opened inside this test runtime on Windows.
    for logger in [logging.root, *logging.root.manager.loggerDict.copy().values()]:
        if isinstance(logger, logging.Logger):
            for handler in logger.handlers[:]:
                if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).is_relative_to(_runtime.name):
                    logger.removeHandler(handler)
                    handler.close()
    os.chdir(PLUGIN_DIR)
    _runtime.cleanup()


@pytest.fixture(scope="session")
def reminder_main():
    return load_plugin_module("main")


def attach_delivery(plugin, reminder_main, tmp_path: Path):
    plugin._delivery_storage = reminder_main.ReminderStorage(tmp_path / "delivery_state.json")
    plugin._delivery = reminder_main.DeliveryTracker(plugin._delivery_storage, plugin._storage)
    return plugin
