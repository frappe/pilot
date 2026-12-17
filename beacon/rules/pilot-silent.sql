-- title: Pilot stopped sending metrics
-- description: Pilot or one of its threads stopped. The Sites SLI has no data for this server.
-- severity: High
-- resource_type: Virtual Machine
-- runbook_url: https://github.com/frappe/pilot/blob/develop/beacon/runbooks/pilot-silent.md
-- interval: 60
-- pending_for: 600
-- resolve_after: 120
-- Pilot sends pilot_info each 5 minutes from its telemetry thread, and pilot_sites after each round of uptime pings. When one stops for 10 minutes, Pilot or one of its threads stopped, and the Sites SLI has no data for the server.
-- Only a VM that Atlas expects to run and that hosts Central sites counts, so a stopped or sleeping VM, or a server where a team runs its own sites, does not alert.
-- One silent server is often a problem of that server, so it is Low. More than 30% of the servers silent at once is a platform problem, so it pages.
-- The query looks back 2 days, the span of samples_recent.
WITH servers AS (
    SELECT resource_id, maxIf(ts, metric = 'pilot_info') AS info_ts, maxIf(ts, metric = 'pilot_sites') AS sites_ts
    FROM datum.samples_recent
    WHERE metric IN ('pilot_info', 'pilot_sites') AND ts > now() - INTERVAL 2 DAY
      AND resource_id IN (
          SELECT labels['machine']
          FROM datum.samples_recent
          WHERE metric = 'atlas_machine' AND resource_id = 'atlas' AND ts > now() - INTERVAL 5 MINUTE
      )
      AND resource_id IN (
          SELECT labels['machine']
          FROM datum.samples_recent
          WHERE metric = 'central_server_sites' AND resource_id = 'central' AND ts > now() - INTERVAL 10 MINUTE
      )
    GROUP BY resource_id
)
SELECT resource_id, '' AS alert_key, value,
       concat('no ', if(info_ts < sites_ts, 'pilot_info', 'pilot_sites'), ' for ', toString(round(value / 60)), ' min (limit 10 min), ',
              toString(round(100 * silent_share)), '% of servers silent (pages over 30%)') AS detail,
       if(silent_share > 0.3, 'High', 'Low') AS severity
FROM (
    SELECT resource_id, info_ts, sites_ts, toFloat64(dateDiff('second', least(info_ts, sites_ts), now())) AS value,
           countIf(least(info_ts, sites_ts) < now() - INTERVAL 10 MINUTE) OVER () / count() OVER () AS silent_share
    FROM servers
)
WHERE value > 600
