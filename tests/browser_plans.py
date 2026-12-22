"""Optional Chromium check with local assets, an in-process bridge and disposable SQLite."""

import asyncio
import os
from urllib.parse import unquote

import pytest
from _events import batch, message
from _loader import PLUGIN_DIR
from test_autonomy_experience import WHEN
from test_sqlite_integration import DM, LATER
from test_sqlite_integration import sqlite_runtime as sqlite_runtime


@pytest.mark.parametrize("locale,width", [("zh", 1280), ("en", 375)])
def test_plans_in_chromium(running, locale, width, tmp_path):
    from playwright.async_api import async_playwright

    async def run():
        async with running(create=True) as plugin, async_playwright() as pw:
            user = batch(message(group=None))
            chinese = locale == "zh"
            await plugin.set_reminder(
                user, "整理实验图表" if chinese else "Prepare figures", WHEN
            )
            await plugin.set_reminder(
                user, "每周复盘" if chinese else "Weekly review", LATER, repeat="weekly"
            )
            await plugin.set_reminder(
                user,
                "模拟答辩" if chinese else "Practice presentation",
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
                headless=True, executable_path=os.getenv("REMINDER_TEST_CHROMIUM")
            )
            page = await browser.new_page(
                viewport={"width": width, "height": 860}, reduced_motion="reduce"
            )
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.expose_function("localRead", get)
            await page.expose_function("localWrite", post)
            await page.add_init_script(
                """window.PluginPageContext={
              ready:async()=>({locale:'LANGUAGE'}),api:{get:path=>window.localRead(path),
              post:(path,payload)=>window.localWrite(path,payload)}}""".replace(
                    "LANGUAGE", locale
                )
            )
            await page.goto((PLUGIN_DIR / "web" / "index.html").as_uri() + "?sid=" + DM)
            await page.locator(".plan-tabs button").last.click()
            await page.locator(".plan-area header .preferred").click()
            await page.locator("#plan-form input[type=text]").fill(
                "准备答辩" if chinese else "Thesis defense"
            )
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
            await page.screenshot(path=tmp_path / f"plans-{locale}.png", full_page=True)
            actions = card.locator("footer button")
            await actions.nth(1).click()
            await submit.click()
            await card.locator(".is-paused").wait_for()
            assert len(plugin._scheduler.get_jobs()) == 1
            await actions.first.click()
            title = page.locator("#plan-form input[type=text]")
            await title.fill("  ")
            assert await submit.is_disabled()
            renamed = "论文答辩" if chinese else "Final defense"
            await title.fill(renamed)
            await submit.click()
            await card.get_by_text(renamed, exact=True).wait_for()
            assert await card.locator("li").count() == 2
            assert len(plugin._scheduler.get_jobs()) == 1
            await actions.first.click()
            await title.fill(renamed + " II")
            await boxes.last.check()
            await submit.click()
            await card.locator("li").nth(2).wait_for()
            await card.get_by_text(renamed + " II", exact=True).wait_for()
            timing = await card.inner_text()
            assert ("每隔 120 分钟" if chinese else "Every 120 minutes") in timing
            assert ("开始" if chinese else "Starts") + " 2099-06-09 14:00" in timing
            assert not plugin._scheduler.get_jobs()
            await actions.nth(1).click()
            await submit.click()
            await card.locator(".plan-time").first.wait_for()
            assert len(plugin._scheduler.get_jobs()) == 3
            await actions.last.click()
            await submit.click()
            await page.locator(".plan-empty").wait_for()
            assert len(plugin._scheduler.get_jobs()) == 3
            await page.locator(".plan-tabs button").first.click()
            await page.locator(".task-card").first.wait_for()
            assert not errors
            await browser.close()

    asyncio.run(run())
