"""Isolated KiraAI logging and plugin lifecycle fixtures."""

import logging
import os
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _loader import PLUGIN_DIR, load_plugin_module

# Support both data/plugins/<id> and sibling checkouts. Keep test logs out of live data.
for root in (PLUGIN_DIR.parent.parent.parent, PLUGIN_DIR.parent / "KiraAI"):
    if (root / "core" / "plugin").is_dir():
        sys.path.append(str(root))
        break
_previous = Path.cwd()
if _previous == PLUGIN_DIR or (_previous / "core/plugin").is_dir():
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
                if isinstance(handler, logging.FileHandler) and Path(
                    handler.baseFilename
                ).is_relative_to(_runtime.name):
                    logger.removeHandler(handler)
                    handler.close()
    os.chdir(_previous)
    _runtime.cleanup()


@pytest.fixture(scope="session")
def reminder_main():
    return load_plugin_module("main")


@pytest.fixture
def running(reminder_main, tmp_path):
    from _events import SID

    @asynccontextmanager
    async def start(*, autonomous=False, folder=tmp_path):
        ctx = SimpleNamespace(
            get_plugin_data_dir=lambda: folder,
            event_bus=SimpleNamespace(publish=AsyncMock()),
            adapter_mgr=SimpleNamespace(
                get_adapter=lambda name: SimpleNamespace(
                    config={"self_id": "bot-1"},
                    info=SimpleNamespace(name=name),
                    supported_elements=["text"],
                )
            ),
        )
        cfg = {"autonomy_enabled": autonomous}
        if autonomous:
            cfg.update(
                autonomy_mode="plan_only",
                allowed_sessions=[SID],
                daily_reflection_enabled=False,
                followup_due_enabled=False,
                random_check_enabled=False,
            )
        plugin = reminder_main.ReminderPlugin(ctx, cfg)

        await plugin.initialize()
        try:
            assert plugin._scheduler.running
            yield plugin
        finally:
            await plugin.terminate()
        assert not plugin._scheduler.running and plugin._health_task is None

    return start
