-- Distinguir origen recibido de asociaciones históricas sin reescribir filas.
ALTER TABLE transit.fact_fare_validations ADD COLUMN IF NOT EXISTS position_source LowCardinality(String) DEFAULT 'gps_stream';
ALTER TABLE transit.fact_fare_validations ADD COLUMN IF NOT EXISTS feed_version Nullable(String);

-- Una fila lógica por identidad Kafka. Solo el histórico se recalcula sobre GPS
-- persistidos: stored_at no determina cuál GPS es más reciente en tiempo de evento.
CREATE OR REPLACE VIEW transit.vw_fare_validations_scoped AS
WITH positions AS
(
    SELECT vehicle_id, event_time AS gps_event_time, count() AS candidates,
        any(tuple(agency_id, route_id, latitude, longitude)) AS context
    FROM transit.fact_vehicle_positions FINAL
    WHERE startsWith(vehicle_id, {vehicle_prefix:String})
      AND ({from_ms:Nullable(Int64)} IS NULL OR event_time >=
           fromUnixTimestamp64Milli(ifNull({from_ms:Nullable(Int64)}, 0)) - INTERVAL 60 SECOND)
      AND ({to_ms:Nullable(Int64)} IS NULL OR event_time <=
           fromUnixTimestamp64Milli(ifNull({to_ms:Nullable(Int64)}, 0)))
    GROUP BY vehicle_id, event_time
), resolved AS
(
    SELECT v.* EXCEPT (agency_id, route_id, vehicle_latitude, vehicle_longitude, position_age_seconds),
        p.context AS context,
        tuple(v.agency_id, v.route_id, v.vehicle_latitude, v.vehicle_longitude, v.position_age_seconds) AS original_context,
        ifNull(p.candidates, 0) AS candidates,
        dateDiff('millisecond', p.gps_event_time, v.event_time) / 1000. AS age,
        ifNull(candidates = 1 AND age BETWEEN 0 AND 60, false) AS matched
    FROM
    (
        SELECT * FROM transit.fact_fare_validations FINAL
        WHERE startsWith(vehicle_id, {vehicle_prefix:String})
          AND ({from_ms:Nullable(Int64)} IS NULL OR event_time >=
               fromUnixTimestamp64Milli(ifNull({from_ms:Nullable(Int64)}, 0)))
          AND ({to_ms:Nullable(Int64)} IS NULL OR event_time <=
               fromUnixTimestamp64Milli(ifNull({to_ms:Nullable(Int64)}, 0)))
    ) AS v
    ASOF LEFT JOIN positions AS p
        ON v.vehicle_id = p.vehicle_id AND v.event_time >= p.gps_event_time
)
SELECT * EXCEPT (context, original_context, candidates, age, matched),
    if(position_source = 'evento', original_context.1, if(matched, toNullable(context.1), NULL)) AS agency_id,
    if(position_source = 'evento', original_context.2, if(matched, toNullable(context.2), NULL)) AS route_id,
    if(position_source = 'evento', original_context.3, if(matched, toNullable(context.3), NULL)) AS vehicle_latitude,
    if(position_source = 'evento', original_context.4, if(matched, toNullable(context.4), NULL)) AS vehicle_longitude,
    if(position_source = 'evento', original_context.5, if(matched, toNullable(age), NULL)) AS position_age_seconds
FROM resolved;

-- Compatibilidad para consultas sin alcance. Para paneles y auditoría, pasar
-- rango/prefijo a scoped evita preparar GPS ajenos a los eventos consultados.
CREATE OR REPLACE VIEW transit.vw_fare_validations_current AS
SELECT * FROM transit.vw_fare_validations_scoped(vehicle_prefix='', from_ms=NULL, to_ms=NULL);

-- Vistas de consulta para el dashboard operativo de Grafana.

CREATE OR REPLACE VIEW transit.vw_vehicle_status AS
WITH latest AS
(
    SELECT
        vehicle_id,
        argMax(latitude, tuple(event_time, broker_topic, broker_partition, broker_offset)) AS latitude,
        argMax(longitude, tuple(event_time, broker_topic, broker_partition, broker_offset)) AS longitude,
        argMax(route_id, tuple(event_time, broker_topic, broker_partition, broker_offset)) AS route_id,
        argMax(agency_id, tuple(event_time, broker_topic, broker_partition, broker_offset)) AS agency_id,
        argMax(driver_id, tuple(event_time, broker_topic, broker_partition, broker_offset)) AS driver_id,
        argMax(speed, tuple(event_time, broker_topic, broker_partition, broker_offset)) AS current_speed,
        argMax(accuracy, tuple(event_time, broker_topic, broker_partition, broker_offset)) AS accuracy,
        max(event_time) AS last_event_time
    FROM transit.fact_vehicle_positions
    GROUP BY vehicle_id
)
SELECT
    latest.*,
    dateDiff('second', last_event_time, now()) AS seconds_since_last_event,
    ifNull(validations.validations_total, 0) AS validations_total
FROM latest
LEFT JOIN
(
    SELECT vehicle_id, count() AS validations_total
    -- Contar identidades deduplicadas no requiere resolver su contexto GPS.
    FROM transit.fact_fare_validations FINAL
    GROUP BY vehicle_id
) AS validations USING (vehicle_id);


CREATE OR REPLACE VIEW transit.vw_validation_heatmap AS
SELECT
    round(vehicle_latitude, 3) AS latitude,
    round(vehicle_longitude, 3) AS longitude,
    validation_result,
    count() AS validations
FROM transit.vw_fare_validations_current
WHERE vehicle_latitude IS NOT NULL
  AND vehicle_longitude IS NOT NULL
GROUP BY latitude, longitude, validation_result;
