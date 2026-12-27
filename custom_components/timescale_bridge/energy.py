"""Read the canonical energy summaries in one ordered pass per meter and window."""

from datetime import timedelta

from .model import RAW_MINUTES, VIEWS, bucket_start

# Probe inside the guarded read transaction. Staging tables and the mere presence
# of a function/type during a rebuild must not change the active read path.
SCHEMA_SQL = """
SELECT CASE
    WHEN count(*) <> 4 THEN 'incomplete'
    WHEN count(a.attname) = 0 THEN 'legacy'
    WHEN count(a.attname) = 4 THEN 'lean'
    ELSE 'incomplete' END
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
    AND a.attname = 'energy_summary' AND NOT a.attisdropped
WHERE n.nspname = 'public' AND c.relname = ANY($1::text[])
"""

# The complete months, days, hours and half hours before the window are
# disjoint. Even a very old suppressed drop can affect the accepted baseline.
_PREFIX = """
SELECT 1 AS pos, public.energy_concat(energy_summary ORDER BY bucket_start) AS parts
FROM public.cagg_metrics_monthly
WHERE device_metric_id = $1 AND bucket_start < $5
UNION ALL
SELECT 2, public.energy_concat(energy_summary ORDER BY bucket_start)
FROM public.cagg_metrics_daily
WHERE device_metric_id = $1 AND bucket_start >= $5 AND bucket_start < $6
UNION ALL
SELECT 3, public.energy_concat(energy_summary ORDER BY bucket_start)
FROM public.cagg_metrics_hourly
WHERE device_metric_id = $1 AND bucket_start >= $6 AND bucket_start < $7
UNION ALL
SELECT 4, array_agg(energy_summary ORDER BY bucket_start)
FROM public.cagg_metrics_thirty_mins
WHERE device_metric_id = $1 AND bucket_start >= $7 AND bucket_start < $8
"""

# Raw reads split at both exact report boundaries. Slot 0 warms up the
# fractional half hour. The slot beyond the last bin supplies lookahead.
_RAW = """
samples AS MATERIALIZED (
    SELECT time, value, time_bucket('30 minutes', time, 'Africa/Johannesburg') AS half_hour,
           CASE WHEN time < $2 THEN 0
                WHEN time >= $3 THEN cardinality($4::timestamptz[]) + 1
                ELSE width_bucket(time, $4::timestamptz[]) END AS slot
    FROM public.raw_metrics
    WHERE device_metric_id = $1 AND time >= $8 AND time < $9
),
archived AS MATERIALIZED (
    -- A retained summary can establish continuity for subsequent raw samples.
    -- Never project it into finer bins when raw retention has removed readings.
    SELECT bucket_start, energy_summary
    FROM public.cagg_metrics_thirty_mins c
    LEFT JOIN (SELECT half_hour, count(*) AS n FROM samples GROUP BY half_hour) raw
           ON raw.half_hour = c.bucket_start
    WHERE c.device_metric_id = $1 AND c.bucket_start >= $8 AND c.bucket_start < $9
      AND c.count > coalesce(raw.n, 0)
),
report AS MATERIALIZED (
    SELECT slot, count(*) AS count, min(time) AS stamp,
           public.energy_bucket_summary(array_agg(time ORDER BY time),
                                        array_agg(value::float8 ORDER BY time)) AS s
    FROM samples
    WHERE NOT EXISTS (SELECT FROM archived WHERE bucket_start = half_hour)
    GROUP BY slot
    UNION ALL
    SELECT NULL, NULL, bucket_start, energy_summary FROM archived
),
"""

# Each output slot uses the original summary at the requested resolution.
# Concatenation preserves the boundary between adjacent chart buckets.
_ROLLUP = """
report AS MATERIALIZED (
    SELECT width_bucket(bucket_start, $4::timestamptz[]) AS slot,
           count, bucket_start AS stamp, energy_summary AS s
    FROM public.{view}
    WHERE device_metric_id = $1 AND bucket_start >= $2 AND bucket_start < $3
),
"""

# Read the first later segment even across an outage. The reader needs it
# for LEAD. Its own energy never belongs to this report.
_READ = """
successor AS (
    SELECT ARRAY[energy_summary] AS parts FROM public.cagg_metrics_thirty_mins
    WHERE device_metric_id = $1 AND bucket_start >= $9 AND energy_summary IS DISTINCT FROM NULL
    ORDER BY bucket_start LIMIT 1
),
chunks AS (
    {prefix}
    UNION ALL
    SELECT 5, {combine}(s ORDER BY stamp) FROM report WHERE s IS DISTINCT FROM NULL
    UNION ALL
    SELECT 6, parts FROM successor
),
events AS MATERIALIZED (
    SELECT e.*, width_bucket(e.to_time, $4::timestamptz[]) AS slot
    FROM (SELECT public.energy_concat(parts ORDER BY pos) AS parts
          FROM chunks WHERE parts IS NOT NULL) history
    CROSS JOIN LATERAL public.energy_read(history.parts) e
    WHERE e.to_time >= $2 AND e.from_time < $3
),
bounds AS (
    SELECT min(from_time) AS first_seen, max(to_time) AS last_seen FROM events
),
gaps AS MATERIALIZED (
    SELECT from_time, to_time FROM events WHERE is_gap
),
usage AS (
    SELECT slot,
           sum(wh) FILTER (WHERE NOT is_gap AND kind <> 'suspect_drop') AS value,
           sum(wh) FILTER (WHERE is_gap AND from_time >= $2
                           AND kind <> 'suspect_drop') AS unallocated,
           min(from_time) FILTER (WHERE is_gap AND from_time < $2
                                  AND kind <> 'suspect_drop') AS prior_time,
           max(wh) FILTER (WHERE is_gap AND from_time < $2
                           AND kind <> 'suspect_drop') AS prior_wh,
           bool_or(kind = 'reset') AS reset,
           bool_or(kind = 'suspect_drop') AS suspect_drop
    FROM events WHERE to_time < $3 GROUP BY slot
),
bins AS (
    SELECT bucket_start, slot,
           lead(bucket_start, 1, $3::timestamptz) OVER (ORDER BY slot) AS stop
    FROM unnest($4::timestamptz[]) WITH ORDINALITY b(bucket_start, slot)
)
SELECT b.bucket_start, r.count, u.value, u.unallocated, u.prior_time, u.prior_wh,
       coalesce(u.reset, false) AS reset, coalesce(u.suspect_drop, false) AS suspect_drop,
       EXISTS (SELECT FROM gaps g WHERE g.to_time > greatest(b.bucket_start, $2)
                                     AND g.from_time < b.stop) AS gap,
       coalesce(first_seen <= greatest(b.bucket_start, $2) AND last_seen >= b.stop,
                false) AS supported
FROM bins b CROSS JOIN bounds
LEFT JOIN report r USING (slot)
LEFT JOIN usage u ON u.slot = r.slot
ORDER BY b.slot
"""


def energy_query(query, sid):
    """Bind calendar boundaries and choose only internal, allowlisted SQL fragments."""
    raw = query.preset in RAW_MINUTES
    start, end = query.start, query.end
    prefix = [bucket_start(start, res) for res in ("1mo", "1d", "1h", "30m")]
    # One full extra half hour at most, then use summary lookahead.
    tail = bucket_start(end, "30m") + timedelta(minutes=30) if raw else end
    aggregate = "array_agg" if raw or query.resolution == "30m" else "public.energy_concat"
    source = _RAW if raw else _ROLLUP.format(view=VIEWS[query.resolution])
    sql = "WITH " + source + _READ.format(prefix=_PREFIX, combine=aggregate)
    return sql, (sid, start, end, query.buckets(), *prefix, tail)
