"""Catalog and historical query contract."""

import asyncio
import math
from datetime import UTC, datetime

from .model import MAX_POINTS, RAW_MINUTES, BridgeError, Query, next_bucket


def iso(value):
    return value.isoformat().replace("+00:00", "Z")


class Bridge:
    def __init__(self, database):
        self.database = database
        self._active = 0

    async def request(self, message, *, now=None):
        # Reject excess work instead of accumulating an unbounded waiting queue.
        if self._active >= 4:
            raise BridgeError("busy", "Too many active bridge requests.")
        self._active += 1
        try:
            async with asyncio.timeout(30):
                if message["type"] == "timescale_bridge/catalog":
                    after, limit = message.get("after_id", 0), message.get("limit", 200)
                    if (
                        type(after) is not int
                        or not 0 <= after < 2**31
                        or type(limit) is not int
                        or not 1 <= limit <= 500
                    ):
                        raise BridgeError("invalid_request", "Invalid catalog pagination.")
                    rows = await self.database.catalog(after, limit)
                    return {
                        "api_version": 1,
                        "series": [dict(r) for r in rows[:limit]],
                        "next_after_id": rows[limit - 1]["id"] if len(rows) > limit else None,
                    }
                query = Query.parse(message)
                buckets = query.buckets()
                series = {r["id"]: dict(r) for r in await self.database.lookup(query.ids)}
                if set(series) != set(query.ids):
                    raise BridgeError("unknown_series", "One or more series IDs do not exist.")
                result = []
                now = now or datetime.now(UTC)
                modes = set()
                for sid in query.ids:
                    rows = await self.database.points(query, series[sid])
                    item = normalize(query, buckets, series[sid], rows, now)
                    if item["metric"] == "energy":
                        modes.add("energy_read" if "energy" in item else "legacy_bucket_delta")
                    result.append(item)
                if len(modes) > 1:
                    raise BridgeError("invalid_data", "Energy schema changed during the request.")
                return {
                    "api_version": 1,
                    "start": iso(query.start),
                    "end": iso(query.end),
                    "timezone": "Africa/Johannesburg",
                    "resolution": query.resolution,
                    "source": "raw" if query.preset in RAW_MINUTES else "rollup",
                    "energy_semantics": next(iter(modes), "legacy_bucket_delta"),
                    "completeness": "unknown",
                    "series": result,
                }
        except TimeoutError:
            raise BridgeError("timeout", "Bridge request timed out.") from None
        finally:
            self._active -= 1


def normalize(query, buckets, series, rows, now):
    """Keep v1 points allocated only. Report gap amounts separately, once per meter."""
    if len(rows) > MAX_POINTS:
        raise BridgeError("too_many_points", "Replica returned too many points.")
    indexed = {r["bucket_start"]: r for r in rows}
    if len(indexed) != len(rows) or not set(indexed).issubset(buckets):
        raise BridgeError("invalid_data", "Replica returned unexpected buckets.")
    lean = bool(rows and "supported" in rows[0])
    points, coverage, held = [], [], []
    leading = None
    for bucket in buckets:
        row = indexed.get(bucket)
        value = row["value"] if row else None
        count = int(row["count"] or 0) if row else 0
        if value is not None and not math.isfinite(value):
            raise BridgeError("invalid_data", "Replica returned a non-finite value.")
        stop = next_bucket(bucket, query.resolution)
        edge = bucket < query.start or stop > query.end
        live = stop > now
        flags = {}
        incomplete = edge or live or value is None
        if lean:
            flags = {k: row[k] for k in ("gap", "reset", "suspect_drop")}
            incomplete |= not row["supported"] or any(flags.values())
            if row["unallocated"] is not None:
                held.append(row["unallocated"])
            # A larger sidebar window may contain the entire gap across a batch
            # boundary. The share belonging to this request alone is unknown.
            if row["prior_time"] is not None:
                leading = {"from": iso(row["prior_time"]), "wh": row["prior_wh"]}
        state = "missing" if not count else "partial" if incomplete else "observed"
        points.append([int(bucket.timestamp() * 1000), value if count else None])
        coverage.append(dict(state=state, sample_count=count, live=live, clipped=edge, **flags))
    item = {**series, "points": points, "coverage": coverage}
    if lean:
        allocated = [v for _, v in points if v is not None]
        if not all(math.isfinite(v) for v in held + ([leading["wh"]] if leading else [])):
            raise BridgeError("invalid_data", "Replica returned a non-finite gap amount.")
        item["energy"] = {
            "observed_wh": math.fsum(allocated + held) if allocated or held else None,
            "unallocated_wh": math.fsum(held) if held else None,
            "leading_gap": leading,
            "partial": any(c["state"] != "observed" for c in coverage),
        }
    return item
