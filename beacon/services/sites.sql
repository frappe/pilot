-- title: Sites
-- description: Sites answer requests on the servers that run them.
-- scope: Region
-- slo_target: 99.9
-- sla_target: 99.5
-- sort_order: 1
-- show_on_status_page: 0
-- Hidden from the status page: a fault of the customer's own app counts as down, and the platform does not control it. Beacon still measures it.
-- Pilot pings /api/method/ping on each site once a minute and sends pilot_sites by state. A ping that app code failed is app_error, and the SLI leaves it out: only up and down count.
-- Only a server whose sites are all Central sites counts: Pilot has as many sites as central_server_sites names. A team that runs its own sites on a server runs them as it wants, so their downtime is no platform fault. pilot_sites does not say which site is down, so a server with the team's own sites is left out.
-- A sample more than 1 minute in the future comes from a wrong clock, and must not stay the newest value.
WITH central AS (
    SELECT labels['machine'] AS machine, argMax(value, ts) AS sites
    FROM datum.samples_recent
    WHERE metric = 'central_server_sites' AND resource_id = 'central' AND ts > now() - INTERVAL 10 MINUTE
    GROUP BY machine
)
SELECT resource_id, good, valid, last_ts
FROM (
    SELECT resource_id,
           toInt64(argMaxIf(value, ts, labels['state'] = 'up')) AS good,
           toInt64(good + argMaxIf(value, ts, labels['state'] = 'down')) AS valid,
           good + argMaxIf(value, ts, labels['state'] = 'down') + argMaxIf(value, ts, labels['state'] = 'app_error')
               + argMaxIf(value, ts, labels['state'] = 'maintenance') AS sites,
           max(ts) AS last_ts
    FROM datum.samples_recent
    WHERE metric = 'pilot_sites' AND ts > now() - INTERVAL 30 MINUTE AND ts <= now() + INTERVAL 1 MINUTE
      AND resource_id IN (SELECT machine FROM central)
    GROUP BY resource_id
) AS pilot
INNER JOIN central ON central.machine = pilot.resource_id
WHERE pilot.sites = central.sites
