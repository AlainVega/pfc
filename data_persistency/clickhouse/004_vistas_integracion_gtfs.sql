-- Asignaciones explícitas por origen y tiempo del evento, nunca por feed activo.
-- Solo registrar intervalos conocidos con route_id = GeoJSON.id.
-- Los históricos sin evidencia permanecen sin versión. Intervalos [inicio, fin).
CREATE TABLE IF NOT EXISTS transit.gps_feed_bindings
(
    broker_topic String,
    valid_from DateTime64(3, 'UTC'),
    valid_until DateTime64(3, 'UTC'),
    feed_version String,
    evidence String
)
ENGINE = MergeTree
ORDER BY (broker_topic, valid_from, valid_until, feed_version);

CREATE OR REPLACE VIEW transit.vw_vehicle_positions_gtfs AS
WITH bindings AS
(
    SELECT broker_topic,
        groupArray(tuple(valid_from, valid_until, feed_version)) AS intervals
    FROM transit.gps_feed_bindings GROUP BY broker_topic
), resolved AS
(
    SELECT p.*,
        arrayFilter(x -> p.event_time >= x.1 AND p.event_time < x.2, b.intervals) AS candidates,
        if(p.feed_version IS NOT NULL, p.feed_version,
           if(length(candidates) = 1, toNullable(candidates[1].3), NULL)) AS resolved_feed_version,
        multiIf(p.feed_version IS NOT NULL, 'origen', length(candidates) = 1,
                'asignacion_explicita', length(candidates) > 1, 'version_ambigua',
                'sin_version') AS feed_resolution
    FROM transit.fact_vehicle_positions AS p FINAL
    LEFT JOIN bindings b ON p.broker_topic = b.broker_topic
), routes AS
(
    SELECT feed_version, route_id, count() AS route_candidates,
        any(agency_id) AS gtfs_agency_id,
        any(route_short_name) AS route_short_name,
        any(route_long_name) AS route_long_name
    FROM transit.routes
    WHERE feed_version IN (SELECT feed_version FROM transit.feed_info FINAL)
    GROUP BY feed_version, route_id
)
SELECT p.* EXCEPT (candidates, route_id, feed_version, agency_id),
    p.route_id AS route_id, p.feed_version AS feed_version, p.agency_id AS agency_id,
    ifNull(r.route_candidates, 0) AS route_candidates,
    ifNull(r.route_candidates = 1, false) AS gtfs_route_matched,
    if(gtfs_route_matched, p.resolved_feed_version, NULL) AS matched_feed_version,
    if(gtfs_route_matched, toNullable(r.gtfs_agency_id), NULL) AS gtfs_agency_id,
    if(gtfs_route_matched, toNullable(a.agency_name), NULL) AS agency_name,
    if(gtfs_route_matched, r.route_short_name, NULL) AS route_short_name,
    if(gtfs_route_matched, r.route_long_name, NULL) AS route_long_name,
    multiIf(p.resolved_feed_version IS NULL, p.feed_resolution,
            route_candidates = 0, 'ruta_inexistente', route_candidates > 1,
            'ruta_ambigua', 'asociada') AS route_match_status
FROM resolved p
LEFT JOIN routes r ON p.resolved_feed_version = r.feed_version AND p.route_id = r.route_id
LEFT JOIN (SELECT agency_source.feed_version, agency_source.agency_id, any(agency_source.agency_name) AS agency_name
           FROM transit.agency AS agency_source GROUP BY agency_source.feed_version, agency_source.agency_id) a
    ON r.feed_version = a.feed_version AND r.gtfs_agency_id = a.agency_id;

-- El origen directo conserva su contexto; el histórico resuelve GPS persistidos.
-- Los empates de timestamp
-- se detectan antes de ASOF: no se elige arbitrariamente una posición.
-- Acotar antes de agrupar GPS evita resolver todo el histórico para un panel.
-- Se conserva además el último instante anterior al margen de 60 segundos:
-- permite distinguir una posición vencida de un vehículo sin posición previa.
-- Se retienen todas las filas de ese instante para no ocultar ambigüedades.
CREATE OR REPLACE VIEW transit.vw_fare_validations_gtfs_scoped AS
WITH positions AS
(
    SELECT gps.vehicle_id, gps.event_time AS gps_event_time, count() AS position_candidates,
        any(tuple(gps.broker_topic, gps.broker_partition, gps.broker_offset, gps.route_id,
                  gps.matched_feed_version, gps.gtfs_agency_id, gps.route_short_name,
                  gps.route_long_name, gps.latitude, gps.longitude, gps.gtfs_route_matched, gps.agency_name, gps.agency_id)) AS context
    FROM transit.vw_vehicle_positions_gtfs AS gps
    WHERE startsWith(gps.vehicle_id, {vehicle_prefix:String})
      AND ({from_ms:Nullable(Int64)} IS NULL OR gps.event_time >=
           fromUnixTimestamp64Milli(ifNull({from_ms:Nullable(Int64)}, 0)) - INTERVAL 60 SECOND
           OR (gps.vehicle_id, gps.event_time) IN
           (
               SELECT vehicle_id, max(event_time)
               FROM transit.fact_vehicle_positions FINAL
               WHERE startsWith(vehicle_id, {vehicle_prefix:String})
                 AND event_time < fromUnixTimestamp64Milli(ifNull({from_ms:Nullable(Int64)}, 0)) - INTERVAL 60 SECOND
               GROUP BY vehicle_id
           ))
      AND ({to_ms:Nullable(Int64)} IS NULL OR gps.event_time <=
           fromUnixTimestamp64Milli(ifNull({to_ms:Nullable(Int64)}, 0)))
    GROUP BY gps.vehicle_id, gps.event_time
)
SELECT v.* EXCEPT (vehicle_id, feed_version, agency_id, route_id, vehicle_latitude, vehicle_longitude, position_age_seconds),
    v.vehicle_id AS vehicle_id, v.feed_version AS feed_version,
    if(v.position_source = 'evento', v.event_time, p.gps_event_time) AS candidate_position_time,
    if(v.position_source = 'evento', toUInt64(v.vehicle_latitude IS NOT NULL AND v.vehicle_longitude IS NOT NULL AND v.route_id IS NOT NULL AND v.agency_id IS NOT NULL), ifNull(p.position_candidates, 0)) AS position_candidates,
    if(position_candidates > 0,
       if(v.position_source = 'evento', toNullable(0.), toNullable(dateDiff('millisecond', p.gps_event_time, v.event_time) / 1000.)), NULL) AS candidate_age_seconds,
    ifNull(position_candidates = 1 AND candidate_age_seconds BETWEEN 0 AND 60, false) AS position_matched,
    multiIf(v.position_source = 'evento' AND position_candidates = 0, 'sin_ubicacion_origen', position_candidates = 0, 'sin_posicion_previa', candidate_age_seconds > 60,
            'posicion_vencida', position_candidates > 1, 'posicion_ambigua', 'asociada') AS position_match_status,
    if(position_matched, candidate_age_seconds, NULL) AS matched_position_age_seconds,
    if(v.position_source = 'evento', v.agency_id, if(position_matched, toNullable(p.context.13), NULL)) AS agency_id,
    if(v.position_source = 'evento', v.route_id, if(position_matched, toNullable(p.context.4), NULL)) AS route_id,
    if(v.position_source = 'evento', v.vehicle_latitude, if(position_matched, toNullable(p.context.9), NULL)) AS vehicle_latitude,
    if(v.position_source = 'evento', v.vehicle_longitude, if(position_matched, toNullable(p.context.10), NULL)) AS vehicle_longitude,
    if(position_matched, candidate_age_seconds, NULL) AS position_age_seconds,
    if(v.position_source = 'evento', CAST(NULL, 'Nullable(String)'), if(position_matched, toNullable(p.context.1), NULL)) AS gps_broker_topic,
    if(v.position_source = 'evento', CAST(NULL, 'Nullable(UInt16)'), if(position_matched, toNullable(p.context.2), NULL)) AS gps_broker_partition,
    if(v.position_source = 'evento', CAST(NULL, 'Nullable(UInt64)'), if(position_matched, toNullable(p.context.3), NULL)) AS gps_broker_offset,
    if(v.position_source = 'evento', v.route_id, if(position_matched, toNullable(p.context.4), NULL)) AS matched_route_id,
    if(v.position_source = 'evento', if(ifNull(d.route_candidates, 0) = 1, v.feed_version, NULL), if(position_matched, p.context.5, NULL)) AS matched_feed_version,
    if(v.position_source = 'evento', if(ifNull(d.route_candidates, 0) = 1, toNullable(d.agency_id), NULL), if(position_matched, p.context.6, NULL)) AS gtfs_agency_id,
    if(v.position_source = 'evento', if(gtfs_route_matched, toNullable(a.agency_name), NULL), if(position_matched, p.context.12, NULL)) AS agency_name,
    if(v.position_source = 'evento', if(gtfs_route_matched, toNullable(d.route_short_name), NULL), if(position_matched, p.context.7, NULL)) AS route_short_name,
    if(v.position_source = 'evento', if(gtfs_route_matched, toNullable(d.route_long_name), NULL), if(position_matched, p.context.8, NULL)) AS route_long_name,
    if(v.position_source = 'evento', v.vehicle_latitude, if(position_matched, toNullable(p.context.9), NULL)) AS matched_latitude,
    if(v.position_source = 'evento', v.vehicle_longitude, if(position_matched, toNullable(p.context.10), NULL)) AS matched_longitude,
    if(v.position_source = 'evento', ifNull(position_matched AND d.route_candidates = 1 AND d.agency_id = v.agency_id, false), ifNull(position_matched AND p.context.11, false)) AS gtfs_route_matched
FROM
(
    SELECT * FROM transit.fact_fare_validations FINAL
    WHERE startsWith(vehicle_id, {vehicle_prefix:String})
      AND ({from_ms:Nullable(Int64)} IS NULL OR event_time >=
           fromUnixTimestamp64Milli(ifNull({from_ms:Nullable(Int64)}, 0)))
      AND ({to_ms:Nullable(Int64)} IS NULL OR event_time <=
           fromUnixTimestamp64Milli(ifNull({to_ms:Nullable(Int64)}, 0)))
) AS v
ASOF LEFT JOIN positions p ON v.vehicle_id = p.vehicle_id AND v.event_time >= p.gps_event_time
LEFT JOIN
(
    SELECT feed_version, route_id, count() AS route_candidates, any(agency_id) AS agency_id,
           any(route_short_name) AS route_short_name, any(route_long_name) AS route_long_name
    FROM transit.routes GROUP BY feed_version, route_id
) d ON v.feed_version = d.feed_version AND v.route_id = d.route_id
LEFT JOIN
(
    SELECT feed_version, agency_id, any(agency_name) AS agency_name
    FROM transit.agency GROUP BY feed_version, agency_id
) a ON d.feed_version = a.feed_version AND d.agency_id = a.agency_id;


-- Compatibilidad con consultas históricas sin rango.
CREATE OR REPLACE VIEW transit.vw_fare_validations_gtfs AS
SELECT * FROM transit.vw_fare_validations_gtfs_scoped(vehicle_prefix='', from_ms=NULL, to_ms=NULL);

CREATE OR REPLACE VIEW transit.vw_gtfs_route_coverage AS
SELECT r.feed_version, r.route_id, any(r.agency_id) AS agency_id,
    any(r.route_short_name) AS route_short_name, any(r.route_long_name) AS route_long_name,
    countIf(p.gtfs_route_matched) AS position_count,
    uniqExactIf(p.vehicle_id, p.gtfs_route_matched) AS vehicle_count,
    maxOrNullIf(p.event_time, p.gtfs_route_matched) AS last_position_at,
    position_count > 0 AS has_vehicle_positions
FROM transit.routes r
LEFT JOIN transit.vw_vehicle_positions_gtfs p
    ON r.feed_version = p.matched_feed_version AND r.route_id = p.route_id
WHERE r.feed_version IN (SELECT feed_version FROM transit.feed_info FINAL WHERE is_active)
GROUP BY r.feed_version, r.route_id;
