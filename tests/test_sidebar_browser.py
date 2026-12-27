"""Exercise the installed HA frontend with a loopback server and synthetic meters."""

import asyncio
import json
import os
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


CHROMIUM = os.getenv("ENERGY_TEST_CHROMIUM") or shutil.which("chromium")
pytestmark = pytest.mark.skipif(not CHROMIUM, reason="requires Chromium or Edge")


@pytest.fixture
async def sidebar(request, hass, hass_client, hass_access_token, database, sample):
    await hass.config.async_set_time_zone("Africa/Johannesburg")
    domain = "timescale_bridge"
    meters = [
        {"series_id": 2, "label": "Grid B", "parent_id": None},
        {"series_id": 4, "label": "Branch", "parent_id": 1},
        {"series_id": 5, "label": "Leaf", "parent_id": 4},
        {"series_id": 1, "label": "Grid A", "parent_id": None},
    ]
    direct = getattr(request, "param", 0) == "direct"
    meters.extend(
        {"series_id": i, "label": f"Fixture load {i}", "parent_id": 1}
        for i in range(10, 10 + (0 if direct else getattr(request, "param", 0)))
    )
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
            wh = values.get(meter_id, 0)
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
            browser = await driver.chromium.launch(executable_path=CHROMIUM)
            page = await browser.new_page(timezone_id="America/Los_Angeles", has_touch=True)
            # Johannesburg is Nov 18 while both UTC and the browser are Nov 17.
            await page.clock.set_fixed_time(datetime.fromisoformat("2026-11-17T22:00:01+00:00"))
            await page.add_init_script(
                "localStorage.setItem('hassTokens', " + json.dumps(json.dumps(session)) + ")"
            )
            received = []
            page.on("response", lambda response: received.append((response.url, response.status)))
            if direct:
                await page.goto(origin + "/timescale-energy", wait_until="domcontentloaded")
            else:
                await page.goto(origin + "/config", wait_until="domcontentloaded")
                await page.locator('ha-sidebar a[href="/timescale-energy"]').click()
            await playwright.expect(page).to_have_url(origin + "/timescale-energy")
            # Wait for HA to mount the lazily loaded module before testing its controls.
            await page.locator("timescale-energy-panel").wait_for(state="attached")
            yield page, origin, entry, received
            await page.evaluate(
                """() => document.querySelector("home-assistant")?.hass?.connection?.close()"""
            )
            await hass.async_block_till_done()
            await browser.close()


async def choose_date(nav, value):
    await nav.get_by_role("button", name=re.compile("^Choose date")).click()
    dialog = nav.locator(".energy-calendar")
    await dialog.locator("input[type=date]").fill(value)
    await dialog.get_by_role("button", name="Apply").click()
    await playwright.expect(nav.get_by_role("dialog")).not_to_be_visible()


async def pick_option(control, value):
    """Select via the actual HA picker trigger and its slotted dropdown rows."""
    await control.get_by_role("button").first.click()
    item = control.locator("ha-dropdown-item").nth(
        await control.evaluate("(el, value) => el.options.findIndex(o => o.value === value)", value)
    )
    assert await item.evaluate("el => el.value") == value
    await item.click()
    await playwright.expect(control).to_have_js_property("value", value)
    await playwright.expect(control.get_by_role("menu")).not_to_be_visible()


async def choose_period(nav, period):
    await nav.get_by_role("button", name="More period options").click()
    await nav.get_by_role("menuitem", name=period.title(), exact=True).click()
    await playwright.expect(nav.get_by_role("menu")).not_to_be_visible()


async def test_partial_coverage_in_sidebar(sidebar):
    page, _, _, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    nav = panel.get_by_role("navigation", name="Energy period navigation")
    date = nav.locator("input[type=date]")
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-12-01T12:00:00+00:00"))
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(date).to_have_value("2026-12-01")
    await choose_date(nav, "2026-11-18")
    await pick_option(panel.locator(".card-head ha-select"), "2")
    await playwright.expect(panel.locator(".chart-plot svg rect")).to_have_count(32)
    await playwright.expect(panel.locator(".headline")).to_have_text("4.8 kWh · Partial")
    groups = panel.locator(".chart-plot svg > g")
    await playwright.expect(groups.nth(8)).to_have_attribute("aria-label", re.compile("No data$"))
    assert await groups.nth(8).locator("rect, text").count() == 0
    assert await groups.nth(16).locator("rect").count() == 2
    for period, outage_index, total in (("week", 2, "31.2"), ("month", 17, "196.8")):
        await choose_period(nav, period)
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
    await choose_period(nav, "day")
    await choose_date(nav, "2026-11-19")
    await playwright.expect(panel.locator(".headline")).to_have_text("0 kWh")
    await choose_date(nav, "2026-11-20")
    await playwright.expect(panel.locator(".headline")).to_have_text("No data")
    assert await panel.locator(".chart-plot svg rect").count() == 0
    await choose_date(nav, "2026-11-21")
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
    date = nav.locator("input[type=date]")
    await playwright.expect(date).to_have_value("2026-11-18")
    await playwright.expect(nav.get_by_role("button", name="Next period")).to_be_disabled()
    await playwright.expect(panel.locator(".headline")).to_have_text("No data")
    await playwright.expect(panel.locator(".chart-plot svg > g").first).to_have_attribute(
        "aria-label", re.compile("Open interval$")
    )
    assert "0 kWh" not in await panel.locator(".headline").inner_text()
    assert await panel.locator(".chart-plot svg rect").count() == 0
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-11-17T22:35:00+00:00"))
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(panel.locator(".headline")).to_have_text("0.15 kWh")
    await playwright.expect(panel.locator(".chart-plot svg > g").first).to_have_attribute(
        "aria-label", re.compile(r"0\.15 kWh$")
    )
    await playwright.expect(panel.locator(".meter-breakdown")).not_to_contain_text("Partial")
    await pick_option(panel.locator(".card-head ha-select"), "1")
    assert await panel.locator(".chart-plot svg rect").count() == 2

    await choose_date(nav, "2026-11-16")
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
    await playwright.expect(panel.locator(".card-head ha-select")).to_have_js_property("value", "1")
    assert await panel.locator(".chart-plot svg rect").count() == 96
    await playwright.expect(panel.get_by_text("Untracked at grid feeds: 4.32 kWh")).to_be_visible()
    await playwright.expect(
        panel.get_by_role("row", name="Branch Under Grid A 2.88 kWh 2.16 kWh")
    ).to_be_visible()
    await choose_date(nav, "2026-04-01")
    await choose_period(nav, "month")
    await playwright.expect(panel.locator(".headline")).to_have_text("216 kWh")
    assert await panel.locator(".chart-plot svg rect").count() == 60
    await panel.get_by_role("button", name="Previous period").click()
    await playwright.expect(panel.locator("input[type=date]")).to_have_value("2026-03-01")
    await playwright.expect(panel.locator(".headline")).to_have_text("223.2 kWh")
    await playwright.expect(nav.get_by_role("button", name="Previous period")).to_be_focused()
    await page.reload(wait_until="domcontentloaded")
    await playwright.expect(date).to_have_value("2026-03-01")
    await nav.get_by_role("button", name="More period options").click()
    await playwright.expect(nav.get_by_role("menuitem", name="Month")).to_have_attribute(
        "aria-current", "true"
    )
    await page.keyboard.press("Escape")
    await choose_period(nav, "day")
    await playwright.expect(panel.locator(".headline")).to_have_text("7.2 kWh")
    await choose_period(nav, "week")
    await playwright.expect(panel.locator(".headline")).to_have_text("50.4 kWh")
    await page.set_viewport_size({"width": 390, "height": 820})
    await playwright.expect(panel.locator("ha-menu-button")).to_be_visible()
    assert await panel.evaluate("(p) => p.scrollWidth <= p.clientWidth")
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
    await choose_date(nav, "2026-11-16")
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(panel.get_by_text("Electricity usage unavailable")).to_be_visible()
    await playwright.expect(
        panel.locator(".chart-period, svg[data-ceiling], .headline")
    ).to_have_count(0)
    hass.config_entries.async_update_entry(entry, options={"meters": []})
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(panel.get_by_text("No electricity meters configured")).to_be_visible()


@pytest.mark.parametrize("sidebar", [30], indirect=True)
async def test_date_dock_stays_in_view(sidebar):
    page, _, _, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    dock = panel.get_by_role("navigation", name="Energy period navigation")
    first = panel.locator("h1")
    last = panel.locator("tbody tr").last
    await playwright.expect(panel.locator("tbody tr")).to_have_count(34)
    await page.set_viewport_size({"width": 1280, "height": 881})

    async def check_position(width, height, safe_bottom=0):
        await page.locator("ha-panel-custom").evaluate(
            "(host, inset) => host.style.setProperty('--safe-area-inset-bottom', inset + 'px')",
            safe_bottom,
        )
        await page.set_viewport_size({"width": width, "height": height})
        await first.scroll_into_view_if_needed()
        await playwright.expect(first).to_be_in_viewport()
        before = await dock.bounding_box()
        style = await dock.evaluate("""el => {
          const css = getComputedStyle(el);
          return [css.borderRadius, css.borderTopWidth, css.boxShadow,
                  getComputedStyle(el.parentElement).position];
        }""")
        assert style[:2] == ["12px", "1px"] and style[2] != "none" and style[3] == "sticky"
        content = await panel.bounding_box()
        assert abs(before["x"] + before["width"] / 2 - content["x"] - content["width"] / 2) < 2
        assert before["height"] == 56 and before["width"] == min(600, content["width"] - 24)
        assert abs(before["y"] + before["height"] - (height - 24 - max(8, safe_bottom))) < 2
        await playwright.expect(last).not_to_be_in_viewport()
        await page.mouse.move(content["x"] + content["width"] / 2, 240)
        await page.mouse.wheel(0, 12000)
        await playwright.expect(first).not_to_be_in_viewport()
        await playwright.expect(last).to_be_in_viewport(ratio=1)
        after = await dock.bounding_box()
        assert abs(after["y"] - before["y"]) < 1 and abs(after["x"] - before["x"]) < 1
        row = await last.bounding_box()
        assert row["y"] + row["height"] <= after["y"]
        return before["x"]

    await playwright.expect(dock.get_by_role("button", name="Now")).to_be_visible()
    await playwright.expect(dock.locator(".date-title")).to_contain_text("Nov")
    await dock.get_by_role("button", name=re.compile("^Choose date")).click()
    await playwright.expect(dock.get_by_role("dialog")).to_be_visible()
    await page.keyboard.press("Escape")
    await dock.get_by_role("button", name="More period options").click()
    await playwright.expect(dock.get_by_role("menuitem", name="Day")).to_have_attribute(
        "aria-current", "true"
    )
    await page.keyboard.press("Escape")
    initial = await check_position(1280, 881)
    sidebar_toggle = page.locator("ha-sidebar .menu ha-icon-button").first
    await sidebar_toggle.click()
    # Wait for the HA drawer transition before comparing content centers.
    await dock.evaluate(
        """(dock, initial) => new Promise((resolve, reject) => {
      const start = performance.now();
      function settled() {
        const shifted = Math.abs(dock.getBoundingClientRect().x - initial);
        if (shifted >= 95) resolve();
        else if (performance.now() - start > 4000) reject(Error("Sidebar did not resize"));
        else requestAnimationFrame(settled);
      }
      settled();
    })""",
        initial,
    )
    changed = await check_position(1280, 881)
    assert abs(initial - changed) > 60
    await check_position(390, 700, safe_bottom=34)
    await check_position(320, 700)
    await choose_date(dock, "2026-11-16")
    await dock.get_by_role("button", name="More period options").click()
    await dock.get_by_role("menuitem", name="Now").click()
    await playwright.expect(dock.locator("input[type=date]")).to_have_value("2026-11-18")


async def test_calendar_interactions(sidebar):
    page, _, _, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    picker = panel.get_by_role("button", name=re.compile("^Choose date"))
    date_host = panel.locator(".date-picker")
    calendar = panel.locator("ha-dialog.energy-calendar")
    await picker.focus()
    await page.keyboard.press("Enter")
    await playwright.expect(calendar.get_by_role("dialog")).to_be_visible()
    await playwright.expect(
        calendar.get_by_role("button", name=re.compile("November 18,"))
    ).to_be_focused()
    await page.keyboard.press("ArrowLeft")
    await page.keyboard.press("Enter")
    await playwright.expect(picker).to_be_focused()
    await playwright.expect(date_host).to_have_attribute("data-day", "2026-11-17")
    await picker.click()
    await calendar.get_by_role("button", name="Previous month").click()
    await calendar.get_by_role("button", name=re.compile("October 5,")).click()
    await playwright.expect(page).to_have_url(re.compile(r"date=2026-10-05"))
    await picker.click()
    await calendar.locator("input[type=date]").fill("2026-11-11")
    await page.keyboard.press("Escape")
    await playwright.expect(picker).to_be_focused()
    await playwright.expect(date_host).to_have_attribute("data-day", "2026-10-05")
    await picker.click()
    await page.mouse.click(3, 3)
    await playwright.expect(calendar.get_by_role("dialog")).not_to_be_visible()
    await playwright.expect(picker).to_be_focused()
    await page.set_viewport_size({"width": 320, "height": 700})
    await picker.tap()
    await calendar.get_by_role("button", name="Today").tap()
    await playwright.expect(date_host).to_have_attribute("data-day", "2026-11-18")
    await playwright.expect(page).to_have_url(re.compile(r"/timescale-energy$"))
    # Engines lacking modal dialog support still offer direct date entry.
    await page.evaluate("HTMLDialogElement.prototype.showModal = undefined")
    calendar = panel.locator(".calendar-fallback")
    await picker.tap()
    await playwright.expect(calendar).to_be_in_viewport(ratio=1)
    await calendar.locator("input[type=date]").fill("2026-11-12")
    await calendar.get_by_role("button", name="Apply").tap()
    await playwright.expect(date_host).to_have_attribute("data-day", "2026-11-12")
    await playwright.expect(picker).to_be_focused()


async def test_day_transition_with_delayed_readings(sidebar, database, hass):
    page, _, entry, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    nav = panel.get_by_role("navigation")
    caption = panel.locator(".chart-period")
    svg = panel.locator("svg[data-ceiling]")
    bar = svg.locator('g[data-slot="0"] rect[data-feed="1"]')
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-11-24T12:00:00+00:00"))
    await choose_date(nav, "2026-11-16")
    await playwright.expect(caption).to_have_text(re.compile("^Nov 16"))
    await playwright.expect(svg).to_have_attribute("data-ceiling", "300")
    original = database.points.side_effect
    arrived, release = asyncio.Event(), asyncio.Event()

    async def delayed(query, series):
        rows = await original(query, series)
        if query.start == datetime.fromisoformat("2026-11-17T00:00:00+02:00"):
            arrived.set()
            await release.wait()
            if series["id"] == 1:
                for i, row in enumerate(rows):
                    row["value"] = 40 if i < 2 else 250
        return rows

    database.points.side_effect = delayed
    await bar.evaluate("""bar => {
      window.firstBar = bar;
      window.chartFrames = [];
      const svg = bar.closest("svg");
      const panel = svg.getRootNode();
      function sample() {
        window.chartFrames.push([svg.isConnected && panel.contains(bar),
          Number(bar.getAttribute("height")), Number(svg.dataset.ceiling), performance.now()]);
        if (window.chartFrames.length < 240 && Number(svg.dataset.ceiling) !== 600)
          requestAnimationFrame(sample);
      }
      sample();
    }""")
    await nav.get_by_role("button", name="Next period").click()
    await asyncio.wait_for(arrived.wait(), 5)
    await playwright.expect(caption).to_have_text("Nov 16, 2026")
    await playwright.expect(bar.locator("title")).to_contain_text("Nov 16, 2026")
    await playwright.expect(svg).to_have_attribute("aria-busy", "true")
    await playwright.expect(bar).to_have_attribute("height", "80")
    await playwright.expect(panel.locator(".headline")).to_have_text("7.2 kWh")
    await playwright.expect(panel.locator(".card-head ha-select")).to_have_js_property(
        "disabled", True
    )
    release.set()
    await playwright.expect(svg).to_have_attribute("data-ceiling", "600")
    await playwright.expect(bar).to_have_attribute("height", "16")
    assert await bar.evaluate("el => el === window.firstBar")
    frames = await page.evaluate("window.chartFrames")
    assert all(connected for connected, *_ in frames)
    moving = [t for _, h, scale, t in frames if 16 < h < 80 and 300 < scale < 600]
    assert len(moving) >= 2 and moving[-1] - moving[0] > 200
    await playwright.expect(bar.locator("title")).to_contain_text("Nov 17, 2026")

    # Leave one response in flight, navigate again, then allow the older response to finish.
    await nav.get_by_role("button", name="Previous period").click()
    await playwright.expect(caption).to_have_text(re.compile("^Nov 16"))
    release.clear()
    arrived.clear()
    await nav.get_by_role("button", name="Next period").click()
    await asyncio.wait_for(arrived.wait(), 5)
    await nav.get_by_role("button", name="Next period").click()
    await playwright.expect(caption).to_have_text(re.compile("^Nov 18"))
    release.set()
    await playwright.expect(panel.locator(".headline")).to_have_text("4.8 kWh · Partial")
    await playwright.expect(svg.locator('g[data-slot="16"] rect')).to_have_count(0)
    await page.emulate_media(reduced_motion="reduce")
    await nav.get_by_role("button", name="Previous period").click()
    await playwright.expect(caption).to_have_text(re.compile("^Nov 17"))
    assert await bar.get_attribute("height") == "16"
    assert await svg.get_attribute("data-ceiling") == "600"

    # A new topology must not animate a different feed into an old feed's slot.
    await page.emulate_media(reduced_motion="no-preference")
    await svg.evaluate("svg => { window.previousPlot = svg; }")
    retained = [m for m in entry.options["meters"] if m["series_id"] != 2]
    hass.config_entries.async_update_entry(entry, options={"meters": retained})
    await nav.get_by_role("button", name="Previous period").click()
    await playwright.expect(caption).to_have_text(re.compile("^Nov 16"))
    assert await svg.evaluate("svg => svg !== window.previousPlot")
    await playwright.expect(svg.locator("rect[data-feed='2']")).to_have_count(0)


async def test_configure_meter_hierarchy(sidebar, sample):
    page, _, entry, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    sample["catalog"].extend(
        [
            dict(id=81, device="Studio_meter", metric="energy", subtype="Import"),
            dict(id=82, device="Workshop", metric="energy", subtype=""),
            dict(id=83, device="Studio_temperature", metric="temperature", subtype=""),
        ]
    )
    opener = panel.get_by_role("button", name="Configure meters")
    await choose_date(panel.get_by_role("navigation"), "2026-11-16")
    await pick_option(panel.locator(".card-head ha-select"), "1")
    await opener.focus()
    await page.keyboard.press("Enter")
    editor = panel.locator("ha-dialog.meter-editor")
    await playwright.expect(editor.get_by_role("button", name="Edit Leaf")).to_be_visible()
    assert await editor.locator(".meter-list .meter-list .meter-list").count() == 1
    shots = os.getenv("ENERGY_EDITOR_SCREENSHOTS")
    light_background = await editor.evaluate(
        "el => getComputedStyle(el).getPropertyValue('--card-background-color')"
    )
    if shots:
        await page.screenshot(path=shots + "/desktop.png", animations="disabled")
    await editor.get_by_role("button", name="Add meter").click()
    await editor.get_by_role("searchbox").fill("STUDIO")
    series = editor.locator("ha-select").first
    assert await series.evaluate("el => el.options.map(o => o.label)") == [
        "Studio Meter",
    ]
    await pick_option(series, "81")
    await pick_option(editor.locator("ha-select").last, "4")
    await editor.get_by_role("button", name="Save meter").click()
    await playwright.expect(editor.get_by_role("button", name="Edit Studio Meter")).to_be_visible()
    assert entry.options["meters"][-1] == {
        "label": "Studio Meter",
        "series_id": 81,
        "parent_id": 4,
        "auto_label": True,
    }

    await page.set_viewport_size({"width": 375, "height": 760})
    await page.emulate_media(color_scheme="dark")
    await editor.get_by_role("button", name="Edit Branch", exact=True).tap()
    parent = editor.locator("ha-select").last
    await playwright.expect(parent).to_be_visible()
    assert await parent.evaluate("el => el.options.map(o => o.value)") == [
        "grid",
        "1",
        "2",
    ]
    assert (
        await editor.evaluate(
            "el => getComputedStyle(el).getPropertyValue('--card-background-color')"
        )
        != light_background
    )
    if shots:
        await page.screenshot(path=shots + "/mobile.png", animations="disabled")
    assert await editor.evaluate("d => d.scrollWidth <= d.clientWidth")
    await playwright.expect(editor.get_by_role("textbox", name="Display name")).to_have_value(
        "Branch"
    )
    await editor.get_by_role("textbox", name="Display name").fill("Supply")
    await pick_option(series, "82")
    await pick_option(parent, "2")
    await editor.get_by_role("button", name="Save meter").tap()
    branch = editor.get_by_role("button", name="Edit Supply")
    await playwright.expect(branch).to_be_visible()
    assert next(m for m in entry.options["meters"] if m["series_id"] == 82)["meter_id"] == 4
    assert all(m["parent_id"] == 82 for m in entry.options["meters"] if m["series_id"] in (5, 81))
    await branch.tap()
    await editor.get_by_role("button", name="Remove meter").tap()
    await playwright.expect(editor.get_by_role("status")).to_contain_text("Move each downstream")
    await editor.get_by_role("button", name="Back to meters").tap()
    await editor.get_by_role("button", name="Edit Leaf").tap()
    await editor.get_by_role("button", name="Remove meter").tap()
    await playwright.expect(
        editor.get_by_text("Its Timescale readings", exact=False)
    ).to_be_visible()
    await editor.get_by_role("button", name="Back to meters").tap()
    await editor.get_by_role("button", name="Edit Leaf").tap()
    await editor.get_by_role("button", name="Remove meter").tap()
    await editor.get_by_role("button", name="Confirm removal").tap()
    await playwright.expect(editor.get_by_role("status")).to_have_text("Meter configuration saved.")
    await playwright.expect(editor.get_by_role("button", name="Edit Leaf")).to_have_count(0)
    await page.keyboard.press("Escape")
    await playwright.expect(opener).to_be_focused()
    await playwright.expect(
        panel.get_by_role("rowheader", name="Supply Under Grid B", exact=True)
    ).to_have_text("Supply")
    await playwright.expect(panel.locator(".card-head ha-select")).to_have_js_property("value", "1")
    await playwright.expect(panel.locator(".date-picker")).to_have_attribute(
        "data-day", "2026-11-16"
    )


async def test_sidebar_promotion_and_stale_edit(sidebar, hass):
    page, _, entry, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    await panel.get_by_role("button", name="Configure meters").click()
    editor = panel.locator("ha-dialog.meter-editor")
    await editor.get_by_role("button", name="Edit Branch").click()
    await pick_option(editor.locator("ha-select").last, "grid")
    await editor.get_by_role("button", name="Save meter").click()
    await playwright.expect(
        editor.get_by_role("heading", name="Count as an independent grid feed?")
    ).to_be_visible()
    assert entry.options["meters"][1]["parent_id"] == 1
    await editor.get_by_role("button", name="Back to meters").click()
    await editor.get_by_role("button", name="Edit Branch").click()
    await pick_option(editor.locator("ha-select").last, "grid")
    await editor.get_by_role("button", name="Save meter").click()
    # A Settings flow changes that branch while the sidebar confirmation is open.
    options = hass.config_entries.options
    flow = await options.async_init(entry.entry_id)
    await options.async_configure(flow["flow_id"], {"next_step_id": "edit"})
    await options.async_configure(flow["flow_id"], {"series": "4"})
    await options.async_configure(
        flow["flow_id"], {"series": "4", "label": "Updated branch", "parent": "1"}
    )
    await editor.get_by_role("button", name="Make independent grid feed").click()
    await playwright.expect(editor.get_by_role("status")).to_contain_text("setup changed")
    assert entry.options["meters"][1]["parent_id"] == 1
    await editor.get_by_role("button", name="Back to meters").click()
    await editor.get_by_role("button", name="Edit Updated branch").click()
    await pick_option(editor.locator("ha-select").last, "grid")
    await editor.get_by_role("button", name="Save meter").click()
    await editor.get_by_role("button", name="Make independent grid feed").click()
    await playwright.expect(editor.get_by_role("status")).to_have_text("Meter configuration saved.")
    assert entry.options["meters"][1]["parent_id"] is None
    assert entry.options["meters"][2]["parent_id"] == 4
    await page.keyboard.press("Escape")
    hass.config_entries.async_update_entry(entry, options={"meters": []})
    await panel.get_by_role("button", name="Configure meters").click()
    await playwright.expect(
        editor.get_by_text("Add an independent grid feed first.", exact=False)
    ).to_be_visible()
    await editor.get_by_role("button", name="Add meter").click()
    await playwright.expect(editor.locator("ha-select").last).to_have_js_property("value", "grid")


async def test_read_only_user_can_view_but_cannot_open_editor(sidebar, hass_read_only_access_token):
    page, origin, _, _ = sidebar
    reader = await page.context.browser.new_context()
    try:
        await reader.add_init_script(
            "localStorage.setItem('hassTokens', "
            + json.dumps(
                json.dumps(
                    dict(
                        access_token=hass_read_only_access_token,
                        expires=time.time() * 1000 + 300000,
                        hassUrl=origin,
                        clientId=origin + "/",
                        token_type="Bearer",
                    )
                )
            )
            + ")"
        )
        view = await reader.new_page()
        await view.goto(origin + "/timescale-energy?date=2026-11-16")
        panel = view.locator("timescale-energy-panel")
        await panel.wait_for(state="attached")
        await playwright.expect(panel.locator(".headline")).to_have_text("7.2 kWh")
        await playwright.expect(panel.get_by_role("button", name="Configure meters")).to_have_count(
            0
        )
        await view.evaluate("document.querySelector('home-assistant').hass.connection.close()")
    finally:
        await reader.close()


async def test_day_grouping_and_coverage_layout(sidebar):
    page, origin, _, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    group = panel.locator(".card-head ha-select")
    nav = panel.get_by_role("navigation")
    # Re-establish the test clock after direct URL navigation.
    await page.goto(origin + "/timescale-energy?date=2026-11-18&period=day&group=day")
    await playwright.expect(group).to_have_js_property("value", "2")
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-12-19T12:00:00+00:00"))
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(panel.locator(".headline")).to_have_text("4.8 kWh · Partial")
    assert "group=day" not in page.url
    assert await group.evaluate("el => el.options.map(o => o.label)") == ["Half hour", "Hour"]
    await playwright.expect(
        panel.get_by_role("row", name=re.compile(r"Grid A Grid feed 3.2 kWh · Partial"))
    ).to_be_visible()
    await playwright.expect(panel.locator(".chart-plot svg > g").nth(8)).to_have_attribute(
        "aria-label", re.compile("No data$")
    )
    await playwright.expect(
        panel.locator(".chart-plot svg > g").nth(8).locator("rect")
    ).to_have_count(0)

    summary = panel.locator("ha-card:has(.headline)")
    chart = panel.locator("ha-card:has(.chart-period)")
    for section in [summary, chart]:
        await playwright.expect(section.locator("p:not(.chart-period)")).to_have_count(0)
    before = await chart.bounding_box()

    await choose_date(nav, "2026-12-18")
    await playwright.expect(panel.locator(".chart-period")).to_have_text("Dec 18, 2026")
    await playwright.expect(panel.locator(".headline")).to_have_text("7.2 kWh")
    await playwright.expect(panel.get_by_text("Partial", exact=False)).to_have_count(0)
    await playwright.expect(panel.locator(".chart-plot svg rect")).to_have_count(48)
    after = await chart.bounding_box()
    assert (before["y"], before["height"]) == (after["y"], after["height"])

    for period in ["week", "month"]:
        await choose_period(nav, period)
        await playwright.expect(group).to_have_js_property("value", "48")
        assert await group.evaluate("el => el.options.map(o => o.label)") == [
            "Half hour",
            "Hour",
            "Day",
        ]
    await choose_period(nav, "day")
    await playwright.expect(group).to_have_js_property("value", "2")
    assert await group.evaluate("el => el.options.map(o => o.label)") == ["Half hour", "Hour"]
    await pick_option(group, "1")
    await page.reload()
    await playwright.expect(group).to_have_js_property("value", "1")
    await choose_period(nav, "week")
    await playwright.expect(group).to_have_js_property("value", "48")
    await choose_period(nav, "day")
    await playwright.expect(group).to_have_js_property("value", "1")


async def test_meter_name_defaults_and_overrides(sidebar, sample):
    page, _, entry, _ = sidebar
    sample["catalog"].extend(
        [
            dict(id=81, device="garden__path_lights", metric="energy", subtype=""),
            dict(id=82, device="utility-room_LED", metric="energy", subtype="import"),
            dict(id=83, device="solar_pump", metric="energy", subtype="channel_a"),
            dict(id=84, device="solar_pump", metric="energy", subtype="channel_b"),
        ]
    )
    panel = page.locator("timescale-energy-panel")
    await panel.get_by_role("button", name="Configure meters").click()
    editor = panel.locator("ha-dialog.meter-editor")
    await editor.get_by_role("button", name="Add meter").click()
    label = editor.get_by_role("textbox", name="Display name")
    series = editor.locator("ha-select").first
    search = editor.get_by_role("searchbox")
    save = editor.get_by_role("button", name="Save meter")
    await playwright.expect(series.locator("ha-dropdown-item .content")).to_have_text(
        [
            "Garden Path Lights",
            "Solar Pump · Channel A (#83)",
            "Solar Pump · Channel B (#84)",
            "Utility Room LED",
        ]
    )
    await search.fill("garden_path")
    await pick_option(series, "81")
    await playwright.expect(label).to_have_value("Garden Path Lights")
    await label.focus()

    # Compare against the active theme on the actual inner text input.
    async def check_name_color(token):
        expected = await editor.evaluate(
            """(el, token) => {
          const sample = document.createElement("span");
          sample.style.color = "var(--" + token + "-text-color)";
          el.append(sample);
          const color = getComputedStyle(sample).color;
          sample.remove();
          return color;
        }""",
            token,
        )
        await playwright.expect(label).to_have_css("color", expected)

    await check_name_color("secondary")
    await search.fill("")
    await pick_option(series, "82")
    await playwright.expect(label).to_have_value("Utility Room LED")
    await pick_option(editor.locator("ha-select").last, "1")
    await save.click()
    await editor.get_by_role("button", name="Edit Utility Room LED").click()
    await playwright.expect(label).to_have_value("Utility Room LED")
    assert entry.options["meters"][-1]["auto_label"] is True
    await page.emulate_media(color_scheme="dark")
    await search.fill("#83")
    await pick_option(series, "83")
    await playwright.expect(label).to_have_value("Solar Pump")
    await check_name_color("secondary")
    await label.press("End")
    await label.press_sequentially(" A")
    await playwright.expect(label).to_have_value("Solar Pump A")
    await check_name_color("primary")
    await search.fill("")
    await pick_option(series, "84")
    await playwright.expect(label).to_have_value("Solar Pump A")
    await save.click()
    await editor.get_by_role("button", name="Edit Solar Pump A").click()
    assert "auto_label" not in entry.options["meters"][-1]
    await pick_option(series, "81")
    await playwright.expect(label).to_have_value("Solar Pump A")
    await label.fill("")
    await label.blur()
    await playwright.expect(label).to_have_value("Garden Path Lights")
    await save.click()
    await playwright.expect(
        editor.get_by_role("button", name="Edit Garden Path Lights")
    ).to_be_visible()
    assert entry.options["meters"][-1]["auto_label"] is True
    assert entry.options["meters"][-1]["parent_id"] == 1


async def test_week_month_inspection_and_drilldown(sidebar, database):
    page, origin, _, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    nav = panel.get_by_role("navigation")
    group = panel.locator(".card-head ha-select")
    detail = panel.locator("ha-dialog.reading-detail")
    bars = panel.locator('svg > g[role="button"]')
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-12-19T12:00:00+00:00"))
    await choose_date(nav, "2026-11-18")
    await pick_option(group, "1")
    await choose_period(nav, "week")
    await playwright.expect(bars).to_have_count(7)
    assert await panel.locator(".slot-label").all_text_contents() == [
        "Mon",
        "16",
        "Tue",
        "17",
        "Wed",
        "18",
        "Thu",
        "19",
        "Fri",
        "20",
        "Sat",
        "21",
        "Sun",
        "22",
    ]
    await bars.first.focus()
    await page.keyboard.press("ArrowRight")
    await page.keyboard.press("ArrowRight")
    await page.keyboard.press("Enter")
    await playwright.expect(detail.locator("strong")).to_have_text("4.8 kWh · Partial")
    await playwright.expect(detail.locator("li span:last-child")).to_have_text(
        ["1.6 kWh · Partial", "3.2 kWh · Partial"]
    )
    await page.keyboard.press("ArrowRight")
    await playwright.expect(detail.locator("strong")).to_have_text("0 kWh")
    await detail.get_by_role("button", name="Next reading").click()
    await playwright.expect(detail.locator("strong")).to_have_text("No data")
    await page.keyboard.press("Escape")
    await playwright.expect(bars.nth(4)).to_be_focused()

    await page.set_viewport_size({"width": 375, "height": 820})
    await choose_period(nav, "month")
    await playwright.expect(bars).to_have_count(30)
    plot = panel.locator(".chart-plot")
    assert await plot.evaluate("""p => p.scrollWidth === p.clientWidth &&
        [...p.querySelectorAll('.slot-label')].every(t => {
          const b = t.getBoundingClientRect(), r = p.getBoundingClientRect();
          return b.left >= r.left && b.right <= r.right;
        })""")
    await bars.nth(17).tap()
    await playwright.expect(detail.locator("h2")).to_contain_text("Nov 18, 2026")
    await detail.get_by_role("button", name="Open day").tap()
    await playwright.expect(group).to_have_js_property("value", "1")
    await playwright.expect(panel.locator(".headline")).to_have_text("4.8 kWh · Partial")
    await playwright.expect(page).to_have_url(
        origin + "/timescale-energy?date=2026-11-18&group=half-hour"
    )
    await playwright.expect(
        panel.locator(".chart-plot svg > g").nth(16).locator("rect")
    ).to_have_count(0)

    await choose_period(nav, "month")
    await playwright.expect(bars).to_have_count(30)
    database.lookup.reset_mock()
    for size, slots in (("2", 24), ("1", 48)):
        await pick_option(group, size)
        await playwright.expect(bars).to_have_count(30 * slots)
        assert await panel.evaluate("p => p.scrollWidth <= p.clientWidth")
        assert await plot.evaluate("p => p.scrollWidth > p.clientWidth && p.scrollLeft > 0")
        assert (await plot.locator("rect").first.bounding_box())["width"] > 8
        await playwright.expect(panel.locator(".headline")).to_have_text("196.8 kWh · Partial")
    await choose_date(nav, "2026-11-21")
    await playwright.expect(bars.nth(20 * 48 + 24)).to_be_in_viewport()
    await bars.nth(20 * 48 + 24).tap()
    await playwright.expect(detail.locator("h2")).to_contain_text("Nov 21, 2026 · 12:00")
    await playwright.expect(detail.locator("strong")).to_have_text("0.05 kWh · Partial")
    await playwright.expect(detail.locator("li span:last-child")).to_have_text(
        ["0.05 kWh", "No data"]
    )
    await detail.get_by_role("button", name="Close").click()
    database.lookup.assert_not_awaited()
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(group).to_have_js_property("disabled", False)
    assert database.lookup.await_count == 5


async def test_calendar_edges_for_week_and_month(sidebar):
    page, _, _, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    nav = panel.get_by_role("navigation")
    groups = panel.locator(".chart-plot svg > g")
    await choose_period(nav, "week")
    await playwright.expect(groups).to_have_count(7)
    await playwright.expect(groups.nth(2)).to_have_attribute(
        "aria-label", re.compile("Open interval$")
    )
    assert await groups.nth(2).get_attribute("role") == "group"
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-11-17T22:35:00+00:00"))
    await choose_date(nav, "2026-11-18")
    await playwright.expect(groups.nth(2)).to_have_attribute("role", "button")
    await playwright.expect(groups.nth(2)).to_have_attribute(
        "aria-label", re.compile(r"0\.15 kWh$")
    )
    await playwright.expect(panel.locator(".headline")).to_have_text("14.55 kWh")
    await playwright.expect(groups.nth(2).locator("text")).to_have_count(0)
    await groups.nth(2).click()
    detail = panel.locator("ha-dialog.reading-detail")
    await playwright.expect(detail.get_by_role("button", name="Next reading")).to_be_disabled()
    await page.keyboard.press("Escape")
    await choose_date(nav, "2024-03-01")
    await playwright.expect(groups.nth(3)).to_have_attribute(
        "aria-label", re.compile("Feb 29, 2024")
    )
    await groups.nth(3).click()
    await detail.get_by_role("button", name="Open day").click()
    await playwright.expect(nav.locator("input[type=date]")).to_have_value("2024-02-29")
    await choose_period(nav, "month")
    await playwright.expect(groups).to_have_count(29)
    await playwright.expect(panel.locator(".headline")).to_have_text("208.8 kWh")


@pytest.mark.parametrize("sidebar", [5], indirect=True)
async def test_month_batches_meter_groups_and_stops_at_closed_boundary(sidebar, database):
    """Nine meters require two batches per window, even for a partly elapsed month."""
    page, _, _, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    nav = panel.get_by_role("navigation")
    # Finish the initial midnight view before changing the clock. Otherwise its
    # Day query can overlap the explicit refresh and inflate the Month count.
    await playwright.expect(panel.locator(".headline")).to_have_text("No data")
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-11-18T12:35:00+02:00"))
    await panel.get_by_role("button", name="Refresh").click()
    await playwright.expect(panel.locator(".headline")).to_have_text("2.4 kWh · Partial")
    await playwright.expect(panel.locator(".card-head ha-select")).to_have_js_property(
        "disabled", False
    )
    database.lookup.reset_mock()
    database.points.reset_mock()
    await choose_period(nav, "month")
    await playwright.expect(panel.locator(".headline")).to_have_text("124.8 kWh · Partial")
    assert database.lookup.await_count == 6
    assert database.points.await_count == 27
    edges = [datetime.fromisoformat(f"2026-11-{day:02d}T00:00:00+02:00") for day in (1, 8, 15)] + [
        datetime.fromisoformat("2026-11-18T12:30:00+02:00")
    ]
    for i, call in enumerate(database.points.await_args_list):
        query, meter = call.args
        assert query.resolution == "30m"
        assert (query.start, query.end) == (edges[i // 9], edges[i // 9 + 1])
        assert len(query.ids) == (8 if i % 9 < 8 else 1)
        assert meter["id"] in query.ids
    readings = await panel.evaluate("p => p.data.tree.meters.map(m => m.values.length)")
    assert readings == [17 * 48 + 25] * 9
    await playwright.expect(panel.locator(".chart-plot svg > g").nth(18)).to_have_attribute(
        "aria-label", re.compile("Open interval$")
    )


@pytest.mark.parametrize("sidebar", ["direct"], indirect=True)
async def test_native_period_controls_on_fresh_load(sidebar):
    page, _, _, received = sidebar
    page.set_default_timeout(5000)
    panel = page.locator("timescale-energy-panel")
    nav = panel.get_by_role("navigation")
    await playwright.expect(panel.locator(".headline")).to_have_text("No data")
    assert not any(url.endswith("/energy") for url, _ in received)
    tags = [
        "ha-button",
        "ha-icon-button",
        "ha-dropdown",
        "ha-dropdown-item",
        "ha-select",
        "ha-input",
        "ha-dialog",
        "ha-card",
    ]
    assert await panel.evaluate(
        """(p, tags) => tags.every(tag => {
        const el = p.shadowRoot.querySelector(tag);
        return customElements.get(tag) && el instanceof customElements.get(tag) && el.shadowRoot;
    })""",
        tags,
    )
    trigger = nav.get_by_role("button", name="More period options")
    menu = nav.get_by_role("menu")
    week = nav.get_by_role("menuitem", name="Week")
    # The menu can be visible before Web Awesome finishes moving keyboard focus.
    dropdown = nav.locator(".more")
    await dropdown.evaluate("""el => {
        el.addEventListener("wa-after-show", () => el.dataset.shown = "true");
        el.addEventListener("wa-after-hide", () => el.dataset.shown = "false");
    }""")
    await trigger.click()
    await playwright.expect(dropdown).to_have_attribute("data-shown", "true")
    await playwright.expect(week).to_be_visible()
    if shots := os.getenv("ENERGY_MENU_SCREENSHOTS"):
        await page.screenshot(path=shots + "/menu-light.png", animations="disabled")
    await nav.get_by_text("Week", exact=True).click()
    await playwright.expect(dropdown).to_have_attribute("data-shown", "false")
    await playwright.expect(menu).not_to_be_visible()
    await playwright.expect(panel.locator(".chart-plot svg > g")).to_have_count(7)
    await trigger.focus()
    await page.keyboard.press("Enter")
    await playwright.expect(week).to_have_attribute("aria-current", "true")
    await playwright.expect(dropdown).to_have_attribute("data-shown", "true")
    await playwright.expect(menu).to_be_visible()
    await page.keyboard.press("End")
    await playwright.expect(nav.get_by_role("menuitem", name="Month")).to_be_focused()
    await page.keyboard.press("ArrowUp")
    await playwright.expect(week).to_be_focused()
    await page.keyboard.press("ArrowDown")
    await playwright.expect(nav.get_by_role("menuitem", name="Month")).to_be_focused()
    await page.keyboard.press("Enter")
    await playwright.expect(panel.locator(".chart-plot svg > g")).to_have_count(30)
    await playwright.expect(dropdown).to_have_attribute("data-shown", "false")
    await playwright.expect(menu).not_to_be_visible()
    await playwright.expect(trigger).to_be_focused()
    await trigger.click()
    await playwright.expect(dropdown).to_have_attribute("data-shown", "true")
    await playwright.expect(menu).to_be_visible()
    await page.keyboard.press("Escape")
    await playwright.expect(dropdown).to_have_attribute("data-shown", "false")
    await playwright.expect(menu).not_to_be_visible()
    await playwright.expect(trigger).to_be_focused()
    await page.set_viewport_size({"width": 360, "height": 760})
    await page.emulate_media(color_scheme="dark")
    await trigger.tap()
    day = nav.get_by_role("menuitem", name="Day")
    await playwright.expect(day).to_be_in_viewport(ratio=1)
    await playwright.expect(nav.get_by_role("menuitem", name="Now")).to_be_visible()
    if shots:
        await page.screenshot(path=shots + "/menu-dark-mobile.png", animations="disabled")
    box = await day.bounding_box()
    await day.tap(position={"x": box["width"] - 6, "y": box["height"] / 2})
    await playwright.expect(panel.locator(".chart-plot svg > g")).to_have_count(24)
    await nav.get_by_role("button", name="Previous period").tap()
    await playwright.expect(nav.locator(".date-picker")).to_have_attribute("data-day", "2026-11-17")
    await nav.get_by_role("button", name="Next period").tap()
    await playwright.expect(nav.locator(".date-picker")).to_have_attribute("data-day", "2026-11-18")


@pytest.mark.parametrize("sidebar", [2], indirect=True)
async def test_compact_meter_tree_and_elapsed_coverage(sidebar, database):
    page, _, _, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    nav = panel.get_by_role("navigation")
    total = panel.locator(".headline")
    table = panel.locator(".meter-breakdown")
    groups = panel.locator(".chart-plot svg > g")
    await playwright.expect(total).to_have_text("No data")
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-12-10T10:42:00+02:00"))
    refresh = panel.get_by_role("button", name="Refresh")
    await refresh.click()
    await playwright.expect(total).to_have_text("3.15 kWh")
    await playwright.expect(panel.get_by_text("Partial", exact=False)).to_have_count(0)
    await playwright.expect(groups.nth(10)).to_have_attribute(
        "aria-label", re.compile(r"0\.15 kWh$")
    )
    await playwright.expect(groups.nth(11)).to_have_attribute(
        "aria-label", re.compile("Open interval$")
    )
    await playwright.expect(groups.nth(11).locator("rect, text")).to_have_count(0)
    await playwright.expect(table.locator("tbody th")).to_have_text(
        ["Grid B", "Grid A", "Branch", "Leaf", "Fixture load 10", "Fixture load 11"]
    )
    await playwright.expect(table.locator("small")).to_have_count(0)
    await playwright.expect(table.locator("ha-icon.grid-feed-icon")).to_have_count(2)
    leaf = table.get_by_role("rowheader", name="Leaf Under Branch", exact=True)
    await playwright.expect(leaf.locator(".meter-guide")).to_have_count(2)
    await playwright.expect(leaf.locator(".elbow.end")).to_have_count(1)
    await playwright.expect(table.locator("tbody th").last.locator(".elbow.end")).to_have_count(1)
    await playwright.expect(table.locator("tbody th").nth(2).locator(".end")).to_have_count(0)
    shots = os.getenv("ENERGY_TREE_SCREENSHOTS")
    if shots:
        await table.screenshot(path=shots + "/desktop.png")
    assert (await leaf.bounding_box())["height"] < 40

    # One closed half hour is absent on just one feed. Keep the other feed,
    # and exclude that interval from residuals that require the missing feed.
    original = database.points.side_effect
    gap = datetime.fromisoformat("2026-12-10T09:00:00+02:00")

    async def missed_reading(query, series):
        rows = await original(query, series)
        if series["id"] == 1:
            return [row for row in rows if row["bucket_start"] != gap]
        return rows

    await choose_period(nav, "month")
    await playwright.expect(total).to_have_text("67.95 kWh")
    await playwright.expect(groups.nth(9)).to_have_attribute(
        "aria-label", re.compile(r"3\.15 kWh$")
    )
    await playwright.expect(groups.nth(9).locator("text")).to_have_count(0)
    database.points.side_effect = missed_reading
    await refresh.click()
    await playwright.expect(total).to_have_text("67.85 kWh · Partial")
    await playwright.expect(groups.nth(9).locator("text")).to_have_text("*")
    await choose_period(nav, "day")
    await playwright.expect(total).to_have_text("3.05 kWh · Partial")
    await playwright.expect(groups.nth(9).locator("text")).to_have_text("*")
    await playwright.expect(table.locator("tbody tr").nth(1).locator("td")).to_have_text(
        ["2 kWh · Partial", "0.8 kWh · Partial"]
    )
    await playwright.expect(table.locator("tbody tr").first.locator("td")).to_have_text(
        ["1.05 kWh", "1.05 kWh"]
    )
    await page.emulate_media(color_scheme="dark")
    await page.set_viewport_size({"width": 320, "height": 740})
    assert await panel.evaluate("p => p.scrollWidth <= p.clientWidth")
    assert await table.evaluate("t => t.scrollWidth <= t.clientWidth")
    if shots:
        await table.screenshot(path=shots + "/mobile.png")


async def test_lean_sidebar_gap_across_batches(sidebar, database):
    """A seam gap is only held once in the containing calendar report."""
    from datetime import timedelta

    page, _, _, _ = sidebar
    panel = page.locator("timescale-energy-panel")
    nav = panel.get_by_role("navigation")
    total = panel.locator(".headline")
    await playwright.expect(total).to_have_text("No data")
    await page.clock.set_fixed_time(datetime.fromisoformat("2026-12-05T12:00:00+02:00"))
    seam = datetime.fromisoformat("2026-11-08T00:00:00+02:00")

    async def points(query, series):
        rows = []
        for t in query.buckets():
            root = series["id"] == 1
            gap = root and t in (seam - timedelta(minutes=30), seam)
            row = dict(
                bucket_start=t,
                count=10,
                value=0,
                supported=True,
                reset=False,
                gap=gap,
                suspect_drop=False,
                prior_time=None,
                prior_wh=None,
                unallocated=None,
            )
            if gap and t == seam:
                row.update(value=15, reset=True)
                if query.start == seam:
                    row.update(prior_time=t - timedelta(minutes=20), prior_wh=60)
                else:
                    row.update(unallocated=60)
            if gap and t < seam:
                row.update(value=30)
            rows.append(row)
        return rows

    database.points.side_effect = points
    await choose_date(nav, "2026-11-08")
    await playwright.expect(total).to_have_text("0.015 kWh · Partial")
    await playwright.expect(panel.get_by_text("Counter reset", exact=False)).to_be_visible()
    await playwright.expect(panel.get_by_text("unallocated", exact=False)).to_have_count(0)
    await choose_period(nav, "week")
    await playwright.expect(total).to_have_text("0.105 kWh · Partial")
    # Synthetic adapter supplies the gap as a leading event only at batch seams.
    await page.set_viewport_size({"width": 360, "height": 740})
    await page.emulate_media(color_scheme="dark")
    await choose_period(nav, "month")
    await playwright.expect(total).to_have_text("0.105 kWh · Partial")
    await playwright.expect(panel.get_by_text("0.06 kWh unallocated", exact=False)).to_be_visible()
    bars = panel.locator(".chart-plot svg > g")
    await playwright.expect(bars.nth(7)).to_have_attribute(
        "aria-label", re.compile("0.015 kWh · Partial$")
    )
    await pick_option(panel.locator(".card-head ha-select"), "1")
    await playwright.expect(total).to_have_text("0.105 kWh · Partial")
    assert await panel.evaluate("p => p.scrollWidth <= p.clientWidth")
