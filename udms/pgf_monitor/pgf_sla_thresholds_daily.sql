-- Daily thresholds shaped like filecoin.filpgf_sla_thresholds: the imported history as it stands, then,
-- for each later day, the registry threshold carried by the readings slot nearest 05:23 UTC, then the
-- rows of pgf_monitor_records.threshold_corrections, the newest created_at winning on each day:
-- withdraw blanks op and value and keeps the row (scripts/withdraw_thresholds.py); set writes op, value
-- and source, and adds the missing days of its range up to the last day of the series
-- (scripts/reinstate_thresholds.py). A null to_date means open-ended; a null metric means any metric.
WITH hist AS (
  SELECT
    CAST(observed_at AS VARCHAR) AS observed_at,
    team,
    function_id,
    metric,
    CAST(threshold_op AS VARCHAR) AS threshold_op,
    CAST(threshold_value AS DOUBLE) AS threshold_value,
    CAST(source AS VARCHAR) AS source
  FROM filecoin.pgf_monitor_records.thresholds_history
),
cutoff AS (
  SELECT max(observed_at) AS last_day FROM hist
),
ranked AS (
  SELECT
    CAST(r.observed_at AS VARCHAR) AS observed_at,
    r.team,
    r.function_id,
    r.metric,
    r.threshold_op,
    r.threshold_value,
    CAST(coalesce(r.threshold_source, 'provisional') AS VARCHAR) AS source,
    row_number() OVER (
      PARTITION BY r.observed_at, r.team, r.function_id
      ORDER BY abs(hour(r.poll_slot) * 60 + minute(r.poll_slot) - 323), r.poll_slot
    ) AS rn
  FROM filecoin.pgf_monitor.pgf_monitor_readings_all AS r
  CROSS JOIN cutoff AS c
  WHERE CAST(r.observed_at AS VARCHAR) > c.last_day
    AND r.metric IS NOT NULL
),
base AS (
  SELECT observed_at, team, function_id, metric, threshold_op, threshold_value, source
  FROM hist
  UNION ALL
  SELECT observed_at, team, function_id, metric, threshold_op, threshold_value, source
  FROM ranked
  WHERE rn = 1
),
corr AS (
  SELECT
    team,
    function_id,
    CAST(nullif(CAST(metric AS VARCHAR), '') AS VARCHAR) AS metric,
    substr(CAST(from_date AS VARCHAR), 1, 10) AS from_day,
    substr(CAST(nullif(CAST(to_date AS VARCHAR), '') AS VARCHAR), 1, 10) AS to_day,
    lower(trim(CAST(action AS VARCHAR))) AS action,
    CAST(nullif(CAST(threshold_op AS VARCHAR), '') AS VARCHAR) AS threshold_op,
    TRY_CAST(threshold_value AS DOUBLE) AS threshold_value,
    CAST(nullif(CAST(source AS VARCHAR), '') AS VARCHAR) AS source,
    CAST(created_at AS VARCHAR) AS created_at
  FROM filecoin.pgf_monitor_records.threshold_corrections
  WHERE lower(trim(CAST(action AS VARCHAR))) IN ('withdraw', 'set')
),
series_end AS (
  SELECT max(observed_at) AS last_day FROM base
),
templates AS (
  SELECT team, function_id, min(metric) AS metric FROM base GROUP BY team, function_id
),
filled AS (
  SELECT DISTINCT
    CAST(d AS VARCHAR) AS observed_at,
    c.team,
    c.function_id,
    coalesce(c.metric, t.metric) AS metric
  FROM corr AS c
  CROSS JOIN series_end AS e
  JOIN templates AS t ON t.team = c.team AND t.function_id = c.function_id
  CROSS JOIN UNNEST(sequence(
    CAST(c.from_day AS DATE),
    least(CAST(coalesce(c.to_day, e.last_day) AS DATE), CAST(e.last_day AS DATE)),
    INTERVAL '1' DAY
  )) AS days (d)
  WHERE c.action = 'set'
    AND c.from_day <= e.last_day
),
rows_all AS (
  SELECT observed_at, team, function_id, metric, threshold_op, threshold_value, source
  FROM base
  UNION ALL
  SELECT
    f.observed_at, f.team, f.function_id, f.metric, CAST(NULL AS VARCHAR), CAST(NULL AS DOUBLE),
    (
      SELECT max_by(c.source, c.created_at) FROM corr AS c
      WHERE c.action = 'set' AND c.team = f.team AND c.function_id = f.function_id
        AND (c.metric IS NULL OR c.metric = f.metric)
        AND f.observed_at >= c.from_day AND (c.to_day IS NULL OR f.observed_at <= c.to_day)
    )
  FROM filled AS f
  WHERE NOT EXISTS (
    SELECT 1 FROM base AS b
    WHERE b.observed_at = f.observed_at AND b.team = f.team AND b.function_id = f.function_id AND b.metric = f.metric
  )
),
hits AS (
  SELECT
    r.observed_at, r.team, r.function_id, r.metric,
    c.action, c.threshold_op AS c_op, c.threshold_value AS c_value, c.source AS c_source,
    row_number() OVER (
      PARTITION BY r.observed_at, r.team, r.function_id, r.metric
      ORDER BY c.created_at DESC
    ) AS rn
  FROM rows_all AS r
  JOIN corr AS c
    ON c.team = r.team
    AND c.function_id = r.function_id
    AND (c.metric IS NULL OR c.metric = r.metric)
    AND r.observed_at >= c.from_day
    AND (c.to_day IS NULL OR r.observed_at <= c.to_day)
)
SELECT
  r.observed_at,
  r.team,
  r.function_id,
  r.metric,
  CASE WHEN h.action = 'withdraw' THEN CAST(NULL AS VARCHAR) WHEN h.action = 'set' THEN h.c_op ELSE r.threshold_op END
    AS threshold_op,
  CASE WHEN h.action = 'withdraw' THEN CAST(NULL AS DOUBLE) WHEN h.action = 'set' THEN h.c_value ELSE r.threshold_value END
    AS threshold_value,
  CASE WHEN h.action = 'set' THEN coalesce(h.c_source, r.source) ELSE r.source END AS source
FROM rows_all AS r
LEFT JOIN hits AS h
  ON h.rn = 1
  AND h.observed_at = r.observed_at
  AND h.team = r.team
  AND h.function_id = r.function_id
  AND h.metric = r.metric
