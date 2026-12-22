-- One row per (day, team, function_id, metric) summarizing every hourly reading of that day.
--
-- The daily series keeps ONE reading a day (the slot nearest 05:23 UTC) and that is what an SLA is
-- judged on. This sits beside it and says what the other slots saw. `readings_missing_bar` is
-- information, NOT a verdict: scoring stays on the daily reading until the signed SLA wording has
-- been checked against a whole-day basis (Carl, 2026-12-21).
--
-- The bar is the day's bar from pgf_sla_thresholds_daily, so a withdrawn or corrected threshold
-- re-judges these counts too. Two kinds of false reading are left out of every value column and
-- counted in `readings_refused`: a day a human voided, and an age clock whose implied last event
-- moved BACKWARD by more than a day (the daily model's age guard, restated so that a run of consecutive
-- stale pages cannot vouch for itself).
WITH readings AS (
  SELECT
    r.observed_at,
    r.poll_slot,
    r.team,
    r.function_id,
    r.metric,
    r.status = 'ok' AND r.value IS NOT NULL AS ok,
    r.value,
    CASE
      WHEN r.derive = 'age_seconds' THEN to_unixtime(r.measured_at) - r.value
      WHEN r.derive = 'age_days' THEN to_unixtime(r.measured_at) - r.value * 86400
    END AS implied_event
  FROM filecoin.pgf_monitor.pgf_monitor_readings_all AS r
  WHERE r.metric IS NOT NULL
),
anchored AS (
  SELECT
    readings.*,
    max(CASE WHEN ok THEN implied_event END) OVER (
      PARTITION BY team, function_id, metric
      ORDER BY poll_slot
      ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
    ) AS latest_event_seen
  FROM readings
),
voided AS (
  SELECT DISTINCT
    substr(CAST(observed_at AS VARCHAR), 1, 10) AS observed_at,
    CAST(team AS VARCHAR) AS team,
    CAST(function_id AS VARCHAR) AS function_id,
    CAST(metric AS VARCHAR) AS metric
  FROM filecoin.pgf_monitor_records.corrections
  WHERE lower(trim(CAST(action AS VARCHAR))) = 'void'
),
judged AS (
  SELECT
    CAST(a.observed_at AS VARCHAR) AS observed_at,
    a.poll_slot,
    a.team,
    a.function_id,
    a.metric,
    a.ok,
    a.ok AND (v.team IS NOT NULL OR coalesce(a.implied_event < a.latest_event_seen - 86400, false)) AS refused,
    a.value,
    t.threshold_op,
    t.threshold_value
  FROM anchored AS a
  LEFT JOIN voided AS v
    ON v.observed_at = CAST(a.observed_at AS VARCHAR)
    AND v.team = a.team
    AND v.function_id = a.function_id
    AND v.metric = a.metric
  LEFT JOIN filecoin.pgf_monitor.pgf_sla_thresholds_daily AS t
    ON t.observed_at = CAST(a.observed_at AS VARCHAR)
    AND t.team = a.team
    AND t.function_id = a.function_id
    AND t.metric = a.metric
),
usable AS (
  SELECT
    judged.*,
    CASE WHEN ok AND NOT refused THEN value END AS v,
    CASE
      WHEN NOT ok OR refused THEN NULL
      WHEN threshold_op = '<' THEN value < threshold_value
      WHEN threshold_op = '<=' THEN value <= threshold_value
      WHEN threshold_op = '>' THEN value > threshold_value
      WHEN threshold_op = '>=' THEN value >= threshold_value
      WHEN threshold_op = '==' THEN value = threshold_value
    END AS meets_bar
  FROM judged
)
SELECT
  observed_at,
  team,
  function_id,
  metric,
  count(*) AS readings,
  count_if(ok) AS readings_ok,
  count_if(NOT ok) AS readings_failed,
  count_if(refused) AS readings_refused,
  CAST(count_if(ok) AS DOUBLE) / count(*) AS fetch_success_ratio,
  min(v) AS value_min,
  max(v) AS value_max,
  avg(v) AS value_avg,
  CASE
    WHEN max(threshold_op) IN ('<', '<=') THEN max(v)
    WHEN max(threshold_op) IN ('>', '>=') THEN min(v)
  END AS value_worst,
  max(threshold_op) AS threshold_op,
  max(threshold_value) AS threshold_value,
  count(meets_bar) AS readings_judged,
  count_if(meets_bar = false) AS readings_missing_bar
FROM usable
GROUP BY observed_at, team, function_id, metric
