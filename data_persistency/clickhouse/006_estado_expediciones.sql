-- Estado operacional reciente de cada vehículo.
-- service_runs conserva el historial; esta tabla evita reconstruirlo completo.
ALTER TABLE transit.service_runs
    ADD COLUMN IF NOT EXISTS closure_reason LowCardinality(Nullable(String)) AFTER ended_at;

CREATE TABLE IF NOT EXISTS transit.service_run_state
(
    vehicle_id String,
    driver_id Nullable(String),
    feed_version String,
    route_id String,
    direction_id Nullable(UInt8),
    trip_id Nullable(String),
    run_id Nullable(UUID),
    started_at DateTime64(3, 'UTC'),
    last_event_time DateTime64(3, 'UTC'),
    last_latitude Float64,
    last_longitude Float64,
    last_progress Float64,
    is_active Bool,
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY vehicle_id;

-- Contexto pendiente y activo; los estados históricos se conservan.
ALTER TABLE transit.service_run_state
    ADD COLUMN IF NOT EXISTS position_context String DEFAULT '';
