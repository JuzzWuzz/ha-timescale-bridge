-- Only for scripts/verify_lean_energy.py's fresh, disposable TimescaleDB.
CREATE TYPE public.energy_summary AS (
  first_time timestamptz, first_value float8, second_time timestamptz, second_value float8,
  last_time timestamptz, last_value float8, max_gap_seconds float8,
  replay_times timestamptz[], replay_values float8[]
);

-- Contract fixture for the writer. Keep every anomalous reading and store
-- the first, second and last observations of continuous monotone runs.
CREATE FUNCTION public.energy_bucket_summary(t timestamptz[], v float8[])
RETURNS public.energy_summary LANGUAGE sql IMMUTABLE STRICT AS $$
  WITH stats AS (
    SELECT max(extract(epoch FROM t[i] - t[i-1]))::float8 AS gap,
           bool_or(v[i] < v[i-1] OR t[i] - t[i-1] > interval '15 minutes') AS replay
    FROM generate_subscripts(t, 1) i
  )
  SELECT t[1], v[1], t[2], v[2], t[cardinality(t)], v[cardinality(v)], gap,
         CASE WHEN replay THEN t END, CASE WHEN replay THEN v END
  FROM stats
$$;
CREATE AGGREGATE public.energy_concat(public.energy_summary[]) (
  SFUNC = array_cat, STYPE = public.energy_summary[], INITCOND = '{}'
);

-- Installed reader contract, reproduced for testing only.
CREATE OR REPLACE FUNCTION public.energy_read(
  p_parts public.energy_summary[],
  p_noise_wh double precision DEFAULT 2.0,
  p_reset_fraction double precision DEFAULT 0.10
)
RETURNS TABLE (
  from_time timestamptz,
  to_time timestamptz,
  wh double precision,
  kind text,
  is_gap boolean
)
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
DECLARE
  s record;
  previous_time timestamptz;
  accepted_value double precision;
BEGIN
  IF p_noise_wh < 0 OR p_reset_fraction <= 0 OR p_reset_fraction >= 1 THEN
    RAISE EXCEPTION 'Invalid energy reset settings';
  END IF;

  FOR s IN
    WITH readings AS (
      SELECT r.ts, r.v,
             p.replay_times IS NULL AND r.ord > 1 AS compact_interval
      FROM unnest(p_parts) AS p
      CROSS JOIN LATERAL unnest(
        COALESCE(p.replay_times, ARRAY[
          p.first_time,
          p.second_time,
          CASE WHEN p.last_time IS DISTINCT FROM p.first_time
                 AND p.last_time IS DISTINCT FROM p.second_time
               THEN p.last_time END
        ]),
        COALESCE(p.replay_values, ARRAY[
          p.first_value, p.second_value, p.last_value
        ])
      ) WITH ORDINALITY AS r(ts, v, ord)
      WHERE r.ts IS NOT NULL
        AND r.v >= 0 AND r.v < 'Infinity'::double precision
    )
    SELECT ts, v, compact_interval,
           LEAD(v) OVER (ORDER BY ts) AS next_v
    FROM readings
    ORDER BY ts
  LOOP
    IF previous_time IS NULL THEN
      previous_time := s.ts;
      accepted_value := s.v;
      CONTINUE;
    END IF;

    from_time := previous_time;
    to_time := s.ts;
    previous_time := s.ts;
    is_gap := NOT s.compact_interval
              AND to_time - from_time > INTERVAL '15 minutes';

    IF s.v >= accepted_value THEN
      wh := s.v - accepted_value;
      kind := 'normal';
      accepted_value := s.v;
    ELSIF accepted_value - s.v <= p_noise_wh THEN
      wh := 0;
      kind := 'small_dip';
    ELSIF accepted_value > 0
      AND (accepted_value - s.v) / accepted_value >= p_reset_fraction
      AND s.next_v IS NOT NULL
      AND s.next_v >= s.v - p_noise_wh
      AND accepted_value - s.next_v > p_noise_wh
      AND (accepted_value - s.next_v) / accepted_value >= p_reset_fraction
    THEN
      wh := s.v;
      kind := 'reset';
      accepted_value := s.v;
    ELSE
      wh := 0;
      kind := 'suspect_drop';
    END IF;
    RETURN NEXT;
  END LOOP;
END;
$$;

CREATE TABLE public.devices_metrics(id int PRIMARY KEY, device text, metric text, subtype text);
CREATE TABLE public.raw_metrics(
  time timestamptz, device_metric_id int, value float8, PRIMARY KEY(device_metric_id,time)
);
SELECT create_hypertable('public.raw_metrics','time');
CREATE MATERIALIZED VIEW public.cagg_metrics_thirty_mins
WITH (timescaledb.continuous, timescaledb.materialized_only=true) AS
SELECT time_bucket('30 minutes',time,'Africa/Johannesburg') AS bucket_start, device_metric_id,
       CASE WHEN device_metric_id = 3 THEN round(avg(value)::numeric,3)::float8 END AS value,
       count(*) AS count,
       CASE WHEN device_metric_id <> 3 THEN public.energy_bucket_summary(
           array_agg(time ORDER BY time),array_agg(value ORDER BY time)) END AS energy_summary
FROM public.raw_metrics GROUP BY 1,2 WITH NO DATA;

-- Exercise higher-level compaction for fully monotone arrays. Mixed arrays
-- stay separated. This fixture does not implement the production rollup.
CREATE FUNCTION public.fixture_compact(parts public.energy_summary[])
RETURNS public.energy_summary[] IMMUTABLE LANGUAGE plpgsql AS $$
DECLARE
  first_part public.energy_summary := parts[1];
  last_part public.energy_summary := parts[cardinality(parts)];
  gap float8;
  ok boolean;
BEGIN
  IF cardinality(parts) < 2 OR first_part.second_time IS NULL THEN
    RETURN parts;
  END IF;
  SELECT max(greatest(max_gap_seconds, seam)),
         bool_and(replay_times IS NULL AND coalesce(seam <= 900 AND rising, true))
    INTO gap, ok
    FROM (SELECT replay_times, max_gap_seconds,
                 extract(epoch FROM first_time - lag(last_time) OVER w) AS seam,
                 first_value >= lag(last_value) OVER w AS rising
          FROM unnest(parts) WINDOW w AS (ORDER BY first_time)) x;
  IF NOT ok THEN RETURN parts; END IF;
  first_part.last_time := last_part.last_time;
  first_part.last_value := last_part.last_value;
  first_part.max_gap_seconds := gap;
  RETURN ARRAY[first_part];
END
$$;
