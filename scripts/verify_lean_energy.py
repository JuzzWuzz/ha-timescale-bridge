"""Exercise the production guarded reader on an ephemeral physical replica.

Run PYTHONPATH=. <test-python> scripts/verify_lean_energy.py after pulling IMAGE.
This script accepts no DSN. Only the private Docker pair it creates is used.
"""

import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import asyncpg
from verify_disposable_timescale import docker

from custom_components.timescale_bridge.database import Database
from custom_components.timescale_bridge.model import VIEWS, ZONE, BridgeError
from custom_components.timescale_bridge.service import Bridge

IMAGE = "timescale/timescaledb:2.32.3-pg18"
FIXTURE = Path(__file__).parents[1] / "tests/fixtures/lean_energy.sql"
START = datetime(2026, 4, 1, tzinfo=ZONE)
HOUR = timedelta(hours=1)
DAY = HOUR * 24


async def setup(conn):
    await conn.execute(FIXTURE.read_text())
    lower = VIEWS["30m"]
    for level, span in (("1h", "1 hour"), ("1d", "1 day"), ("1mo", "1 month")):
        combine = "array_agg" if level == "1h" else "public.energy_concat"
        await conn.execute(f"""
          CREATE MATERIALIZED VIEW public.{VIEWS[level]}
          WITH (timescaledb.continuous, timescaledb.materialized_only=true) AS
          SELECT time_bucket('{span}',bucket_start,'Africa/Johannesburg') AS bucket_start,
                 device_metric_id, avg(value) AS value, sum(count)::bigint AS count,
                 public.fixture_compact({combine}(energy_summary ORDER BY bucket_start))
                     AS energy_summary
          FROM public.{lower} GROUP BY 1,2 WITH NO DATA
        """)
        lower = VIEWS[level]
    await conn.execute("""
        INSERT INTO devices_metrics
        SELECT i,'test_'||i,CASE WHEN i=3 THEN 'temperature' ELSE 'energy' END,''
        FROM generate_series(1,16) i
    """)
    samples = {
        1: [(0, 1000), (5, 1020), (10, 1018), (15, 1030), (1810, 1090), (1815, 7), (1820, 15)],
        2: [(1790, 1000), (1795, 7), (1800, 1001)],
        4: [(1790, 1000), (1795, 7), (1800, 8)],
        5: [(-1805, 100), (-1800, 99), (-5, 99.7), (0, 99.8), (5, 101)],
        6: [(5, 42)],
        7: [(-10, 1), (0, 5), (10, 6), (1800, 10)],
        8: [(-1200, 0), (5, 20), (10, 21), (1999, 50)],
        # A synthetic 1 Wh dip on a high register. Counting the dip as a
        # restart would produce 1,591,825 Wh within just the first bucket.
        9: [
            (-5, 1591824.622),
            (0, 1591824.622),
            (5, 1591823.622),
            (10, 1591825),
            (900, 1591825),
            (1795, 1591825),
            (1800, 1593470.778),
        ],
        10: [(-5, 10), (0, 10), (300, 10), (900, 10), (1799, 10), (1800, 10)],
        11: [(0, 1000), (5, 7), (10, 1001)],
        12: [(0, 1000), (5, 7), (10, 8)],
        13: [(0, 100), (901, 150), (902, 152)],
    }
    await conn.executemany(
        "INSERT INTO raw_metrics VALUES ($1,$2,$3)",
        [
            (START + timedelta(seconds=t), sid, v)
            for sid, items in samples.items()
            for t, v in items
        ],
    )
    await conn.execute(
        """
        INSERT INTO raw_metrics
        SELECT $1::timestamptz + i*interval '5 seconds',sid,
               CASE WHEN sid=3 THEN 12.5 ELSE i+100 END
        FROM generate_series(-1,17280) i CROSS JOIN (VALUES (3),(14)) a(sid)
    """,
        START,
    )
    # A full run of synthetic five-second samples after the anomalous first half hour.
    await conn.execute(
        """
        INSERT INTO raw_metrics
        SELECT $1::timestamptz + i*interval '5 seconds',9,1593470.778
        FROM generate_series(361,17280) i
    """,
        START,
    )
    # An accepted high behind suppressed low readings at every prefix level.
    # The following report starts on day 2 at 01:30 local time.
    await conn.execute(
        """
        INSERT INTO raw_metrics
        SELECT $1::timestamptz + i*interval '5 minutes',16,
               CASE WHEN i=-1 THEN 100 WHEN i=307 THEN 101 ELSE 99 END
        FROM generate_series(-1,307) i
    """,
        START,
    )
    await refresh(conn)


async def refresh(conn):
    for view in VIEWS.values():
        await conn.execute(f"CALL refresh_continuous_aggregate('public.{view}',NULL,NULL)")


async def synced(primary, db):
    mark = await primary.fetchval("SELECT pg_current_wal_insert_lsn()")
    async with asyncio.timeout(30):
        while not (await db.fetch("SELECT pg_last_wal_replay_lsn() >= $1 AS ready", mark))[0][0]:
            await asyncio.sleep(0.05)


async def check(primary, db):
    bridge = Bridge(db)

    async def read(sid, preset="day", start=START, span=HOUR, **kwargs):
        message = dict(
            type="timescale_bridge/query",
            series_ids=[sid],
            preset=preset,
            start=start.isoformat(),
            end=(start + span).isoformat(),
            **kwargs,
        )
        result = await bridge.request(message, now=START + DAY * 40)
        if sid != 3:
            assert result["energy_semantics"] == "energy_read"
        return result["series"][0]

    half = HOUR / 2
    a = await read(1)
    assert a["energy"]["observed_wh"] == 105 and a["energy"]["unallocated_wh"] == 60, a
    assert [v for _, v in a["points"]] == [30, 15]
    assert all(c["gap"] and c["state"] == "partial" for c in a["coverage"])
    assert a["coverage"][1]["reset"]
    for preset in ("1h", "3h", "6h", "12h"):
        a = await read(1, preset)
        assert a["energy"]["observed_wh"] == 105 and a["energy"]["unallocated_wh"] == 60
        assert sum(v for _, v in a["points"] if v is not None) == 45
        assert all(v == 12.5 for _, v in (await read(3, preset))["points"])
        assert (await read(14, preset))["energy"]["observed_wh"] == 720
    assert (await read(3))["points"][0][1] == 12.5
    for sid, flag, expected in [(2, "suspect_drop", None), (4, "reset", 7)]:
        a = await read(sid, span=half)
        assert a["coverage"][0][flag] and a["energy"]["observed_wh"] == expected, a
    assert (await read(11))["energy"]["observed_wh"] == 1
    assert (await read(12))["energy"]["observed_wh"] == 8
    assert (await read(5))["energy"]["observed_wh"] == 1
    assert (await read(5, "1h"))["energy"]["observed_wh"] == 1
    narrow = START + DAY + HOUR + half
    for preset in ("1h", "day"):
        assert (await read(16, preset, narrow, half))["energy"]["observed_wh"] == 1
    assert (await read(16, "week", span=2 * DAY, resolution="1h"))["energy"]["observed_wh"] == 1
    for sid in (2, 4):
        a = await read(sid, "1h", span=half)
        assert a["coverage"][-1]["suspect_drop" if sid == 2 else "reset"]
    a = await read(1, span=half)
    assert a["energy"]["observed_wh"] == 30 and a["energy"]["unallocated_wh"] is None
    assert a["coverage"][0]["gap"]
    a = await read(1, start=START + half, span=half)
    assert a["energy"]["observed_wh"] == 15 and a["energy"]["leading_gap"]["wh"] == 60
    a = await read(6)
    assert a["energy"]["observed_wh"] is None
    assert [c["state"] for c in a["coverage"]] == ["partial", "missing"]
    assert (await read(7, span=half))["energy"]["observed_wh"] == 5
    assert (await read(7, start=START - half, span=half))["energy"]["observed_wh"] is None
    a = await read(8, span=half)
    assert a["energy"]["observed_wh"] == 1 and a["energy"]["unallocated_wh"] is None
    assert a["energy"]["leading_gap"]["wh"] == 20 and a["coverage"][0]["gap"]
    a = await read(10, span=half)
    assert a["energy"]["observed_wh"] == 0 and not a["energy"]["partial"]
    assert (await read(13))["energy"]["unallocated_wh"] == 50
    assert (await read(15))["energy"]["observed_wh"] is None
    a = await read(14, "1h", START + timedelta(seconds=61), timedelta(seconds=61))
    assert a["energy"]["observed_wh"] == 12 and a["coverage"][0]["clipped"]
    a = await read(9, span=half)
    assert abs(a["energy"]["observed_wh"] - 0.378) < 1e-8 and not a["energy"]["partial"]
    for preset, span, kw in [
        ("day", DAY, {}),
        ("week", DAY, {"resolution": "1h"}),
        ("month", DAY, {}),
        ("year", 30 * DAY, {}),
    ]:
        a = await read(9, preset, span=span, **kw)
        assert abs(a["energy"]["observed_wh"] - 1646.156) < 1e-8
        assert all(not c["gap"] and not c["reset"] for c in a["coverage"])
        if preset != "year":
            assert not a["energy"]["partial"]
        a = await read(14, preset, span=span, **kw)
        assert all(not c["gap"] for c in a["coverage"])
        if preset != "year":
            assert a["energy"]["observed_wh"] == 17280 and not a["energy"]["partial"], a
    print("PASS all resolutions, ownership, zero, missing, gaps, dips, resets and gauges")
    await primary.execute(
        "UPDATE raw_metrics SET value=12 WHERE device_metric_id=5 AND time=$1",
        START + timedelta(seconds=5),
    )
    await synced(primary, db)
    assert (await read(5, "1h"))["energy"]["observed_wh"] == 0
    assert (await read(5))["energy"]["observed_wh"] == 1
    await refresh(primary)
    await synced(primary, db)
    assert (await read(5))["energy"]["observed_wh"] == 0
    # Archive one half hour. Its summary supplies baseline only, never fine points.
    await primary.execute(
        "DELETE FROM raw_metrics WHERE device_metric_id=14 AND time<$1", START + half
    )
    await synced(primary, db)
    a = await read(14, "1h")
    assert a["energy"]["observed_wh"] == 360 and a["energy"]["unallocated_wh"] is None
    assert all(v is None for _, v in a["points"][:30])
    assert a["points"][30][1] == 12
    await primary.execute("DELETE FROM raw_metrics WHERE device_metric_id=14")
    await synced(primary, db)
    assert (await read(14, "1h"))["energy"]["observed_wh"] is None
    assert (await read(14))["energy"]["observed_wh"] == 720
    print("PASS same-key correction, refreshed summaries and raw retention boundary")
    for days in (1, 7, 30):
        tick = time.monotonic()
        for i in range(0, days, 7):
            n = min(7, days - i)
            await bridge.request(
                dict(
                    type="timescale_bridge/query",
                    series_ids=[1, 5, 9, 14],
                    start=(START + i * DAY).isoformat(),
                    end=(START + (i + n) * DAY).isoformat(),
                    preset="week",
                    resolution="30m",
                )
            )
        print(
            days,
            "days, four meters:",
            (days + 6) // 7,
            "requests",
            round(time.monotonic() - tick, 3),
            "s",
        )
    await primary.execute(
        "ALTER FUNCTION energy_read(energy_summary[],float8,float8) RENAME TO disabled_reader"
    )
    await synced(primary, db)
    try:
        await read(1)
    except BridgeError as exc:
        assert exc.code == "replica_unavailable"
    else:
        raise AssertionError("Reader failure did not fail closed")


async def run(name):
    ports = json.loads(docker("inspect", name))[0]["NetworkSettings"]["Ports"]

    def port(n):
        return int(ports[f"{n}/tcp"][0]["HostPort"])

    async with asyncio.timeout(90):
        while True:
            try:
                conn = await asyncpg.connect(
                    host="127.0.0.1",
                    port=port(5432),
                    user="postgres",
                    database="postgres",
                    ssl=False,
                    timeout=2,
                )
                break
            except (OSError, asyncpg.PostgresError):
                await asyncio.sleep(1)
    try:
        print(
            await conn.fetchrow(
                "SELECT version(),extversion FROM pg_extension WHERE extname='timescaledb'"
            )
        )
        await setup(conn)
        docker(
            "exec",
            "-u",
            "postgres",
            name,
            "pg_basebackup",
            "-h",
            "127.0.0.1",
            "-U",
            "postgres",
            "-D",
            "/tmp/replica",
            "-R",
            "-X",
            "stream",
            "-c",
            "fast",
        )
        docker(
            "exec",
            "-u",
            "postgres",
            name,
            "pg_ctl",
            "-D",
            "/tmp/replica",
            "-l",
            "/tmp/standby.log",
            "-o",
            "-p 5433",
            "-w",
            "start",
        )
        db = await Database.open(
            dict(
                host="127.0.0.1",
                port=port(5433),
                database="postgres",
                username="postgres",
                password="",
                sslmode="disable",
            )
        )
        try:
            await synced(conn, db)
            await check(conn, db)
        finally:
            await db.close()
    finally:
        await conn.close()


if __name__ == "__main__":
    name = "bridge-lean-" + uuid.uuid4().hex[:12]
    docker(
        "run",
        "--pull=never",
        "--rm",
        "-d",
        "--name",
        name,
        "-e",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "-p",
        "127.0.0.1::5432",
        "-p",
        "127.0.0.1::5433",
        IMAGE,
    )
    try:
        asyncio.run(run(name))
    finally:
        docker("rm", "-f", "-v", name)
