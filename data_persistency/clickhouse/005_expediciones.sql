-- Una ejecución de un vehículo en un sentido. No una línea ni un redondo.
-- Los intervalos son [started_at, ended_at); un cambio de sentido abre otro run.
CREATE TABLE IF NOT EXISTS transit.service_runs
(
    run_id UUID,
    vehicle_id String,
    driver_id Nullable(String),
    feed_version Nullable(String),
    route_id String,
    direction_id Nullable(UInt8),
    trip_id Nullable(String),
    service_date Date,
    start_time Nullable(String),
    started_at DateTime64(3, 'UTC'),
    ended_at Nullable(DateTime64(3, 'UTC')),
    closure_reason LowCardinality(Nullable(String)),
    assignment_method LowCardinality(String),
    evidence String,
    is_deleted Bool DEFAULT false,
    updated_at DateTime64(3, 'UTC'),
    CONSTRAINT valid_interval CHECK ended_at IS NULL OR ended_at > started_at,
    CONSTRAINT valid_direction CHECK direction_id IS NULL OR direction_id IN (0, 1)
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY run_id;

-- También aplica sobre instalaciones anteriores sin eliminar ninguna versión.
ALTER TABLE transit.service_runs ADD COLUMN IF NOT EXISTS is_deleted Bool DEFAULT false;
CREATE OR REPLACE VIEW transit.vw_service_runs_current AS
SELECT * EXCEPT (is_deleted) FROM transit.service_runs FINAL WHERE NOT is_deleted;

CREATE OR REPLACE VIEW transit.vw_vehicle_positions_runs_scoped AS
WITH runs AS
(
    SELECT vehicle_id,
        groupArray(tuple(started_at, ended_at, run_id, feed_version, route_id,
                         direction_id, trip_id, service_date, start_time, assignment_method,
                         driver_id)) AS intervals
    FROM transit.vw_service_runs_current
    WHERE startsWith(vehicle_id, {vehicle_prefix:String})
    GROUP BY vehicle_id
), candidates AS
(
    SELECT p.*,
        arrayFilter(x -> p.event_time >= x.1 AND (x.2 IS NULL OR p.event_time < x.2),
                    r.intervals) AS run_candidates
    FROM transit.vw_vehicle_positions_gtfs p
    LEFT JOIN runs r ON p.vehicle_id = r.vehicle_id
    WHERE startsWith(p.vehicle_id, {vehicle_prefix:String})
      AND ({from_ms:Nullable(Int64)} IS NULL OR p.event_time >=
           fromUnixTimestamp64Milli(ifNull({from_ms:Nullable(Int64)}, 0)) - INTERVAL 60 SECOND)
      AND ({to_ms:Nullable(Int64)} IS NULL OR p.event_time <=
           fromUnixTimestamp64Milli(ifNull({to_ms:Nullable(Int64)}, 0)))
)
SELECT * EXCEPT (run_candidates), length(run_candidates) AS run_candidate_count,
    ifNull(run_candidate_count = 1 AND gtfs_route_matched
        AND run_candidates[1].4 = matched_feed_version
        AND run_candidates[1].5 = route_id, false) AS run_matched,
    if(run_matched, toNullable(run_candidates[1].3), NULL) AS run_id,
    if(run_matched, run_candidates[1].6, NULL) AS direction_id,
    if(run_matched, run_candidates[1].7, NULL) AS trip_id,
    if(run_matched, toNullable(run_candidates[1].8), NULL) AS run_service_date,
    if(run_matched, run_candidates[1].9, NULL) AS start_time,
    if(run_matched, run_candidates[1].11, NULL) AS driver_id,
    if(run_matched, toNullable(run_candidates[1].2), NULL) AS run_ended_at
FROM candidates;

CREATE OR REPLACE VIEW transit.vw_vehicle_positions_runs AS
SELECT * FROM transit.vw_vehicle_positions_runs_scoped(vehicle_prefix='', from_ms=NULL, to_ms=NULL);

-- Contexto directo: expedición única por vehículo, intervalo, ruta y versión.
-- Históricos: conservar la herencia del GPS y sus límites temporales.
CREATE OR REPLACE VIEW transit.vw_fare_validations_runs_scoped AS
WITH runs AS
(
    SELECT vehicle_id, groupArray(tuple(started_at, ended_at, run_id, feed_version,
        route_id, direction_id, trip_id, service_date, start_time, driver_id)) AS intervals
    FROM transit.vw_service_runs_current
    WHERE startsWith(vehicle_id, {vehicle_prefix:String})
    GROUP BY vehicle_id
), validations AS
(
    SELECT v.* EXCEPT (vehicle_id), v.vehicle_id AS vehicle_id, arrayFilter(x -> v.event_time >= x.1 AND (x.2 IS NULL OR v.event_time < x.2), r.intervals) AS direct_runs
    FROM transit.vw_fare_validations_gtfs_scoped(
        vehicle_prefix={vehicle_prefix:String}, from_ms={from_ms:Nullable(Int64)}, to_ms={to_ms:Nullable(Int64)}) v
    LEFT JOIN runs r ON v.vehicle_id = r.vehicle_id
)
SELECT v.* EXCEPT (direct_runs, vehicle_id), v.vehicle_id AS vehicle_id,
    if(v.position_source = 'evento',
       ifNull(length(v.direct_runs) = 1 AND v.gtfs_route_matched AND v.direct_runs[1].4 = v.matched_feed_version AND v.direct_runs[1].5 = v.route_id, false),
       p.run_id IS NOT NULL AND (p.run_ended_at IS NULL OR v.event_time < p.run_ended_at)) AS run_valid,
    if(run_valid, if(v.position_source = 'evento', toNullable(v.direct_runs[1].3), p.run_id), NULL) AS run_id,
    if(run_valid, if(v.position_source = 'evento', toNullable(v.direct_runs[1].6), p.direction_id), NULL) AS direction_id,
    if(run_valid, if(v.position_source = 'evento', toNullable(v.direct_runs[1].7), p.trip_id), NULL) AS trip_id,
    if(run_valid, if(v.position_source = 'evento', toNullable(v.direct_runs[1].8), p.run_service_date), NULL) AS run_service_date,
    if(run_valid, if(v.position_source = 'evento', toNullable(v.direct_runs[1].9), p.start_time), NULL) AS start_time,
    if(run_valid, if(v.position_source = 'evento', toNullable(v.direct_runs[1].10), p.driver_id), NULL) AS driver_id
FROM validations v
LEFT JOIN transit.vw_vehicle_positions_runs_scoped(
    vehicle_prefix={vehicle_prefix:String}, from_ms={from_ms:Nullable(Int64)}, to_ms={to_ms:Nullable(Int64)}) p
    ON v.gps_broker_topic = p.broker_topic
    AND v.gps_broker_partition = p.broker_partition
    AND v.gps_broker_offset = p.broker_offset;

CREATE OR REPLACE VIEW transit.vw_fare_validations_runs AS
SELECT * FROM transit.vw_fare_validations_runs_scoped(vehicle_prefix='', from_ms=NULL, to_ms=NULL);
