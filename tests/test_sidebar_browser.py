"""Exercise the installed HA frontend with a loopback server and synthetic meters."""

import json
import re
import shutil
import time
from datetime import datetime
from unittest.mock import patch

import pytest

ha_test = pytest.importorskip("pytest_homeassistant.common")
playwright = pytest.importorskip("playwright.async_api")


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir):
    return hass_tmp_config_dir


pytestmark = pytest.mark.skipif(not shutil.which("chromium"), reason="requires Chromium")


@pytest.fixture
async def sidebar(hass, hass_client, hass_access_token, database, sample):
    await hass.config.async_set_time_zone("Africa/Johannesburg")
    domain = "timescale_bridge"
    meters = [
        {"series_id": 2, "label": "Grid B", "parent_id": None},
        {"series_id": 4, "label": "Branch", "parent_id": 1},
        {"series_id": 5, "label": "Leaf", "parent_id": 4},
        {"series_id": 1, "label": "Grid A", "parent_id": None},
    ]
    sample["catalog"] = [
        dict(id=m["series_id"], device=f"fixture_{i}", metric="energy", subtype="")
        for i, m in enumerate(meters)
    ]
    values = {1: 100, 2: 50, 4: 60, 5: 15}
    outage_start = datetime.fromisoformat("2026-11-18T08:00:00+02:00")
    outage_end = datetime.fromisoformat("2026-11-18T16:00:00+02:00")

    async def points(query, series):
        rows = []
        meter_id = series["id"]
        for t in query.buckets():
            local = t.astimezone(outage_start.tzinfo)
            if outage_start <= t < outage_end:
                continue
            wh = values[meter_id]
            if local.year == 2026 and local.month == 11:
                if local.day == 19:
                    wh = 0
                if local.day == 20:
                    continue
                if local.day == 21:
                    # Grid B continues throughout. Grid A and its direct child
                    # report in opposite halves of the day, so no residual exists.
                    if (meter_id == 1 and local.hour >= 12) or (meter_id == 4 and local.hour < 12):
                        continue
            rows.append(dict(bucket_start=t, value=wh, count=1))
        return rows

    database.points.side_effect = points
    entry = ha_test.MockConfigEntry(domain=domain, data={}, options={"meters": meters})
    entry.add_to_hass(hass)
    with (
        patch("custom_components.timescale_bridge.Database.open", return_value=database),
        patch("homeassistant.components.onboarding.async_is_onboarded", return_value=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        client = await hass_client()
        origin = str(client.make_url("/")).rstrip("/")
        # The isolated HA fixture issues a fresh session for this browser only.
        session = dict(
            access_token=hass_access_token,
            expires=time.time() * 1000 + 300000,
            hassUrl=origin,
            clientId=origin + "/",
            token_type="Bearer",
        )
        async with playwright.async_playwright() as driver:
            browser = await driver.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(timezone_id="America/Los_Angeles")
            # Johannesburg is Nov 18 while both UTC and the browser are Nov 17.
            await page.clock.set_fixed_time(datetime.fromisoformat("2026-11-17T22:00:01+00:00"))
            await page.add_init_script(
                "localStorage.setItem('hassTokens', " + json.dumps(json.dumps(session)) + ")"
            )
            received = []
            page.on("response", lambda response: received.append((response.url, response.status)))
            await page.goto(origin + "/config", wait_until="domcontentloaded")
            await page.locator('ha-sidebar a[href="/timescale-energy"]').click(timeout=12000)
            await playwright.expect(page).to_have_url(origin + "/timescale-energy")
            yield page, origin, entry, received
            await browser.close()


async def test_partial_coverage_in_sidebar(sidebar):
    page, _, _, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    nav = panel.get_by_role("navigation", name="Energy period navigation")
    date = nav.get_by_label("Date", exact=True)
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-12-01T12:00:00+00:00"))
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(date).to_have_value("2026-12-01")
    await date.fill("2026-11-18")
    await panel.get_by_label("Group by").select_option("2")
    await playwright.expect(panel.locator("svg rect")).to_have_count(32)
    await playwright.expect(panel.locator(".headline")).to_have_text("4.8 kWh · Partial")
    groups = panel.locator("svg > g")
    await playwright.expect(groups.nth(8)).to_have_attribute("aria-label", re.compile("No data$"))
    assert await groups.nth(8).locator("rect, text").count() == 0
    assert await groups.nth(16).locator("rect").count() == 2
    for period, outage_index, total in (("week", 2, "31.2"), ("month", 17, "196.8")):
        await nav.get_by_label("Period", exact=True).select_option(period)
        await playwright.expect(panel.locator(".headline")).to_have_text(total + " kWh · Partial")
        outage = groups.nth(outage_index)
        await playwright.expect(outage).to_have_attribute(
            "aria-label", re.compile(r"4\.8 kWh · Partial$")
        )
        assert await outage.locator("rect").count() == 2
        await playwright.expect(outage.locator("text")).to_have_text("*")
        assert sorted(await outage.locator("rect title").all_text_contents()) == [
            "Grid A · Nov 18, 2026 00:00 · 3.2 kWh · Partial",
            "Grid B · Nov 18, 2026 00:00 · 1.6 kWh · Partial",
        ]
        zero, absent = groups.nth(outage_index + 1), groups.nth(outage_index + 2)
        await playwright.expect(zero.locator("text")).to_have_text("0")
        await playwright.expect(absent.locator("text")).to_have_text("×")
        assert await absent.locator("rect").count() == 0
    await nav.get_by_label("Period", exact=True).select_option("day")
    await date.fill("2026-11-19")
    await playwright.expect(panel.locator(".headline")).to_have_text("0 kWh")
    await date.fill("2026-11-20")
    await playwright.expect(panel.locator(".headline")).to_have_text("No data")
    assert await panel.locator("svg rect").count() == 0
    await date.fill("2026-11-21")
    await playwright.expect(panel.locator(".headline")).to_have_text("4.8 kWh · Partial")
    await playwright.expect(groups.nth(12)).to_have_attribute(
        "aria-label", re.compile(r"0\.1 kWh · Partial$")
    )
    assert await groups.nth(12).locator("rect").count() == 1
    await playwright.expect(
        panel.get_by_role("row", name="Grid A Grid feed 2.4 kWh · Partial No data")
    ).to_be_visible()
    await playwright.expect(
        panel.get_by_text("Untracked at grid feeds: 2.4 kWh · Partial")
    ).to_be_visible()


async def test_electricity_sidebar(sidebar, hass, database):
    page, origin, entry, received = sidebar
    panel = page.locator("timescale-energy-panel")
    nav = panel.get_by_role("navigation", name="Energy period navigation")
    date = nav.get_by_label("Date", exact=True)
    await playwright.expect(date).to_have_value("2026-11-18")
    await playwright.expect(nav.get_by_role("button", name="Next period")).to_be_disabled()
    await playwright.expect(
        panel.get_by_text("Waiting for the first interval", exact=False)
    ).to_be_visible()
    assert "0 kWh" not in await panel.locator(".headline").inner_text()
    assert await panel.locator("svg rect").count() == 0
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-11-17T22:35:00+00:00"))
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(panel.locator(".headline")).to_contain_text("0.15 kWh")
    await panel.get_by_label("Group by").select_option("1")
    assert await panel.locator("svg rect").count() == 2

    await date.fill("2026-11-16")
    await panel.get_by_role("button", name="Refresh").click()
    await page.reload(wait_until="domcontentloaded")
    await playwright.expect(date).to_have_value("2026-11-16")
    await playwright.expect(panel.locator(".headline")).to_have_text("7.2 kWh", timeout=25000)
    assert any(
        status == 200
        and re.fullmatch(
            re.escape(origin)
            + r"/timescale_bridge_static/[^/]+-[0-9a-f]{12}/timescale-energy-panel\.js",
            url,
        )
        for url, status in received
    )
    assert await panel.locator("svg rect").count() == 48
    await playwright.expect(panel.get_by_text("Untracked at grid feeds: 4.32 kWh")).to_be_visible()
    await playwright.expect(
        panel.get_by_role("row", name="Branch Under Grid A 2.88 kWh 2.16 kWh")
    ).to_be_visible()
    await panel.get_by_label("Date", exact=True).fill("2026-04-01")
    await panel.get_by_label("Period", exact=True).select_option("month")
    await playwright.expect(panel.locator(".headline")).to_have_text("216 kWh")
    assert await panel.locator("svg rect").count() == 60
    await panel.get_by_role("button", name="Previous period").click()
    await playwright.expect(panel.get_by_label("Date", exact=True)).to_have_value("2026-03-01")
    await playwright.expect(panel.locator(".headline")).to_have_text("223.2 kWh")
    await playwright.expect(nav.get_by_role("button", name="Previous period")).to_be_focused()
    await page.reload(wait_until="domcontentloaded")
    await playwright.expect(date).to_have_value("2026-03-01")
    await playwright.expect(nav.get_by_label("Period", exact=True)).to_have_value("month")
    await panel.get_by_label("Period", exact=True).select_option("day")
    await playwright.expect(panel.locator(".headline")).to_have_text("7.2 kWh")
    await panel.get_by_label("Period", exact=True).select_option("week")
    await playwright.expect(panel.locator(".headline")).to_have_text("50.4 kWh")
    await page.set_viewport_size({"width": 390, "height": 820})
    await playwright.expect(panel.locator("ha-menu-button")).to_be_visible()
    assert await panel.evaluate("(p) => p.scrollWidth <= p.clientWidth")
    for width in (1280, 390, 320):
        await page.set_viewport_size({"width": width, "height": 700})
        await panel.locator("main").evaluate("(m) => { m.scrollTop = m.scrollHeight; }")
        bar = await nav.bounding_box()
        viewport = await panel.bounding_box()
        last = await panel.locator("main section:last-child").bounding_box()
        assert abs(bar["x"] + bar["width"] / 2 - viewport["x"] - viewport["width"] / 2) < 2
        assert 0 <= viewport["y"] + viewport["height"] - bar["y"] - bar["height"] <= 32
        assert last["y"] + last["height"] <= bar["y"]
        for control in ("input", "select", "button:first-of-type", "button:last-of-type"):
            box = await nav.locator(control).bounding_box()
            assert box["height"] >= 44 and 0 <= box["x"] <= width - box["width"]
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-11-17T21:59:59+00:00"))
    await page.goto(origin + "/timescale-energy", wait_until="domcontentloaded")
    await playwright.expect(date).to_have_value("2026-11-17")
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-11-17T22:00:01+00:00"))
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(date).to_have_value("2026-11-18")
    await panel.evaluate("(p) => p.style.setProperty('--safe-area-inset-bottom', '34px')")
    bounds = await nav.bounding_box()
    panel_bounds = await panel.bounding_box()
    clear = panel_bounds["y"] + panel_bounds["height"] - bounds["y"] - bounds["height"]
    assert clear >= 34
    # The site timezone controls the initial date even when it differs
    # from the bridge's Johannesburg bucket boundaries and the browser zone.
    await hass.config.async_set_time_zone("Asia/Tokyo")
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-11-18T15:01:00+00:00"))
    await page.goto(origin + "/timescale-energy", wait_until="domcontentloaded")
    await playwright.expect(date).to_have_value("2026-11-19")
    database.lookup.side_effect = TimeoutError()
    await date.fill("2026-11-16")
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(panel.get_by_text("Electricity usage unavailable")).to_be_visible()
    hass.config_entries.async_update_entry(entry, options={"meters": []})
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(panel.get_by_text("No electricity meters configured")).to_be_visible()
