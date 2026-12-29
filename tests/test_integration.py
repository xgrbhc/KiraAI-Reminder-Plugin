"""Offline checks through the KiraAI manager and a real mobile-sized browser."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

from _loader import PLUGIN_DIR


def test_host_lifecycle():
    subprocess.run(
        [sys.executable, str(PLUGIN_DIR / "tests" / "host_smoke.py")],
        check=True,
        timeout=90,
    )


def chromium_path():
    if configured := os.getenv("REMINDER_TEST_CHROMIUM"):
        return configured
    if os.name == "nt":
        chrome = (
            Path(os.environ.get("PROGRAMFILES", "C:/Program Files"))
            / "Google/Chrome/Application/chrome.exe"
        )
        if chrome.is_file():
            return str(chrome)
    return None


def test_plans_in_chromium(running):
    from _events import DM, LATER, WHEN, batch, message
    from playwright.async_api import async_playwright

    async def run():
        async with running() as plugin, async_playwright() as pw:
            user = batch(message(group=None))
            await plugin.set_reminder(user, "整理实验图表", WHEN)
            await plugin.set_reminder(user, "每周复盘", LATER, repeat="weekly")
            await plugin.set_reminder(
                user,
                "模拟答辩",
                "2099-06-09 14:00",
                repeat="interval",
                interval_minutes=120,
            )

            async def get(path):
                if path == "sessions":
                    return await plugin.api_get_sessions()
                name, sid = path.split("/", 1)
                assert unquote(sid) == DM
                return await {
                    "reminders": plugin.api_get_reminders,
                    "deliveries": plugin.api_get_deliveries,
                    "plans": plugin.api_get_plans,
                }[name](DM)

            async def post(path, body):
                assert path.startswith("plans/")
                return await plugin.api_action_plans(path.split("/")[1], body)

            browser = await pw.chromium.launch(
                headless=True, executable_path=chromium_path()
            )
            page = await browser.new_page(
                viewport={"width": 375, "height": 860}, reduced_motion="reduce"
            )
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.expose_function("localRead", get)
            await page.expose_function("localWrite", post)
            await page.add_init_script(
                """window.PluginPageContext={
              ready:async()=>({locale:'zh'}),api:{get:path=>window.localRead(path),
              post:(path,payload)=>window.localWrite(path,payload)}}"""
            )
            await page.goto((PLUGIN_DIR / "web" / "index.html").as_uri() + "?sid=" + DM)
            await page.locator(".plan-tabs button").last.click()
            await page.locator(".plan-area header .preferred").click()
            await page.locator("#plan-form input[type=text]").fill("准备答辩")
            boxes = page.locator(".plan-options input")
            await boxes.nth(0).check()
            await boxes.nth(1).check()
            submit = page.locator("#plan-form button[type=submit]")
            await submit.click()
            card = page.locator(".plan-card")
            await card.wait_for()
            await page.locator(".plan-saved").wait_for()
            assert "UTC" in await page.locator(".plan-area header").inner_text()
            assert not await page.locator("[data-toast]").count()
            assert await card.locator("li").count() == 2
            assert WHEN in await card.locator(".plan-next").inner_text()
            assert await page.evaluate(
                "document.documentElement.scrollWidth <= innerWidth"
            )
            actions = card.locator("footer button")
            await actions.nth(1).click()
            await submit.click()
            await card.locator(".is-paused").wait_for()
            assert len(plugin._scheduler.get_jobs()) == 1

            await actions.first.click()
            await page.locator("#plan-form input[type=text]").fill("论文答辩")
            await submit.click()
            await card.get_by_text("论文答辩", exact=True).wait_for()
            assert await card.locator("li").count() == 2
            assert len(plugin._scheduler.get_jobs()) == 1
            assert not errors
            await browser.close()

    asyncio.run(run())
