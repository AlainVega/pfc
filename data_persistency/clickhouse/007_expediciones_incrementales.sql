-- Migración aditiva: no elimina versiones ni modifica los contextos anteriores.
ALTER TABLE transit.service_runs ADD COLUMN IF NOT EXISTS is_deleted Bool DEFAULT false;
CREATE OR REPLACE VIEW transit.vw_service_runs_current AS
SELECT * EXCEPT (is_deleted) FROM transit.service_runs FINAL WHERE NOT is_deleted;

ALTER TABLE transit.service_run_state
    ADD COLUMN IF NOT EXISTS next_check_at Nullable(DateTime64(3, 'UTC')) DEFAULT NULL;
CREATE OR REPLACE VIEW transit.vw_service_run_state_current AS
SELECT * FROM transit.service_run_state FINAL;

-- GPS que no puede modificar el prefijo consolidado. El evento original sigue
-- en fact_vehicle_positions; esta tabla permite reconciliarlo explícitamente.
CREATE TABLE IF NOT EXISTS transit.service_run_late_events
(
    vehicle_id String,
    broker_topic String,
    broker_partition Int32,
    broker_offset Int64,
    event_time DateTime64(3, 'UTC'),
    reason LowCardinality(String),
    recorded_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(recorded_at)
ORDER BY (broker_topic, broker_partition, broker_offset);

-- Respaldo v1/v2 antes de convertir un vehículo, sin sobreescribir su historial.
CREATE TABLE IF NOT EXISTS transit.service_run_state_migrations
(
    vehicle_id String,
    source_updated_at DateTime64(3, 'UTC'),
    position_context String,
    migrated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(migrated_at)
ORDER BY (vehicle_id, source_updated_at);
