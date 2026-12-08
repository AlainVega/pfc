-- ------------------------------------------------------------
-- Base de datos
-- ------------------------------------------------------------

CREATE DATABASE IF NOT EXISTS transit;

-- ------------------------------------------------------------
-- Tablas del estándar GTFS Schedule
-- ------------------------------------------------------------
-- Los horarios se almacenan como String porque GTFS permite
-- valores mayores a 24:00:00.

CREATE TABLE IF NOT EXISTS transit.feed_info
(
    feed_publisher_name String,
    feed_publisher_url String,
    feed_lang LowCardinality(String),
    default_lang LowCardinality(Nullable(String)),
    feed_start_date Nullable(Date),
    feed_end_date Nullable(Date),
    feed_version String,
    feed_contact_email Nullable(String),
    feed_contact_url Nullable(String),

    source_sha256 FixedString(64),
    loaded_at DateTime64(3, 'UTC'),
    is_active Bool DEFAULT false
)
ENGINE = ReplacingMergeTree(loaded_at)
ORDER BY feed_version;


CREATE TABLE IF NOT EXISTS transit.agency
(
    feed_version String,
    agency_id String,
    agency_name String,
    agency_url Nullable(String),
    agency_timezone LowCardinality(String),
    agency_lang LowCardinality(Nullable(String)),
    agency_phone Nullable(String),
    agency_fare_url Nullable(String),
    agency_email Nullable(String),
    cemv_support Nullable(UInt8)
)
ENGINE = MergeTree
ORDER BY (feed_version, agency_id);


CREATE TABLE IF NOT EXISTS transit.routes
(
    feed_version String,
    route_id String,
    agency_id String,
    route_short_name Nullable(String),
    route_long_name Nullable(String),
    route_desc Nullable(String),
    route_type UInt16,
    route_url Nullable(String),
    route_color Nullable(FixedString(6)),
    route_text_color Nullable(FixedString(6)),
    route_sort_order Nullable(UInt32),
    continuous_pickup Nullable(UInt8),
    continuous_drop_off Nullable(UInt8),
    network_id Nullable(String),
    cemv_support Nullable(UInt8)
)
ENGINE = MergeTree
ORDER BY (feed_version, agency_id, route_id);


CREATE TABLE IF NOT EXISTS transit.trips
(
    feed_version String,
    route_id String,
    service_id String,
    trip_id String,
    trip_headsign Nullable(String),
    trip_short_name Nullable(String),
    direction_id Nullable(UInt8),
    block_id Nullable(String),
    shape_id Nullable(String),
    wheelchair_accessible Nullable(UInt8),
    bikes_allowed Nullable(UInt8),
    cars_allowed Nullable(UInt8),
    safe_duration_factor Nullable(Float64),
    safe_duration_offset Nullable(Float64)
)
ENGINE = MergeTree
ORDER BY (feed_version, route_id, trip_id);


CREATE TABLE IF NOT EXISTS transit.stop_times
(
    feed_version String,
    trip_id String,
    arrival_time Nullable(String),
    departure_time Nullable(String),
    stop_id Nullable(String),
    location_group_id Nullable(String),
    location_id Nullable(String),
    stop_sequence UInt32,
    stop_headsign Nullable(String),
    start_pickup_drop_off_window Nullable(String),
    end_pickup_drop_off_window Nullable(String),
    pickup_type Nullable(UInt8),
    drop_off_type Nullable(UInt8),
    continuous_pickup Nullable(UInt8),
    continuous_drop_off Nullable(UInt8),
    shape_dist_traveled Nullable(Float64),
    timepoint Nullable(UInt8),
    pickup_booking_rule_id Nullable(String),
    drop_off_booking_rule_id Nullable(String)
)
ENGINE = MergeTree
ORDER BY (feed_version, trip_id, stop_sequence);


CREATE TABLE IF NOT EXISTS transit.stops
(
    feed_version String,
    stop_id String,
    stop_name Nullable(String),
    stop_lat Nullable(Float64),
    stop_lon Nullable(Float64),
    stop_code Nullable(String),
    tts_stop_name Nullable(String),
    stop_desc Nullable(String),
    zone_id Nullable(String),
    stop_url Nullable(String),
    location_type Nullable(UInt8),
    parent_station Nullable(String),
    stop_timezone LowCardinality(Nullable(String)),
    wheelchair_boarding Nullable(UInt8),
    level_id Nullable(String),
    platform_code Nullable(String),
    stop_access Nullable(UInt8)
)
ENGINE = MergeTree
ORDER BY (feed_version, stop_id);


CREATE TABLE IF NOT EXISTS transit.calendar
(
    feed_version String,
    service_id String,
    monday UInt8,
    tuesday UInt8,
    wednesday UInt8,
    thursday UInt8,
    friday UInt8,
    saturday UInt8,
    sunday UInt8,
    start_date Date,
    end_date Date
)
ENGINE = MergeTree
ORDER BY (feed_version, service_id);


CREATE TABLE IF NOT EXISTS transit.calendar_dates
(
    feed_version String,
    service_id String,
    date Date,
    exception_type UInt8
)
ENGINE = MergeTree
ORDER BY (feed_version, service_id, date);


CREATE TABLE IF NOT EXISTS transit.shapes
(
    feed_version String,
    shape_id String,
    shape_pt_lat Float64,
    shape_pt_lon Float64,
    shape_pt_sequence UInt32,
    shape_dist_traveled Nullable(Float64)
)
ENGINE = MergeTree
ORDER BY (feed_version, shape_id, shape_pt_sequence);


CREATE TABLE IF NOT EXISTS transit.frequencies
(
    feed_version String,
    trip_id String,
    start_time String,
    end_time String,
    headway_secs UInt32,
    exact_times Nullable(UInt8)
)
ENGINE = MergeTree
ORDER BY (feed_version, trip_id, start_time);

-- ------------------------------------------------------------
-- Tablas de referencia
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS transit.ref_vehicles
(
    vehicle_id String,
    agency_id String,
    label Nullable(String),
    license_plate Nullable(String),
    propulsion_type LowCardinality(Nullable(String)),
    service_class LowCardinality(Nullable(String)),
    model Nullable(String),
    capacity Nullable(UInt16),
    wheelchair_accessible Nullable(Bool),
    active Bool DEFAULT true,
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (agency_id, vehicle_id);


CREATE TABLE IF NOT EXISTS transit.ref_drivers
(
    driver_id String,
    agency_id String,
    display_name Nullable(String),
    active Bool DEFAULT true,
    updated_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (agency_id, driver_id);

-- ------------------------------------------------------------
-- Tablas de hechos
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS transit.fact_vehicle_positions
(
    -- operation.proto
    device_id Int32,
    agency_id LowCardinality(String),
    vehicle_id String,
    route_id LowCardinality(String),
    driver_id Nullable(String),
    operation_status LowCardinality(String),

    accuracy Int32,
    latitude Float64,
    longitude Float64,
    altitude Float32,
    bearing Float32,
    speed Float32,

    event_time DateTime64(3, 'UTC'),

    -- Versión GTFS utilizada
    feed_version Nullable(String),

    -- Trazabilidad Kafka
    broker_topic LowCardinality(String),
    broker_partition UInt16,
    broker_offset UInt64,

    -- Tiempos del pipeline
    received_at DateTime64(3, 'UTC'),
    processed_at DateTime64(3, 'UTC'),
    stored_at DateTime64(3, 'UTC') DEFAULT now64(3),

    -- Día operacional en Paraguay
    service_date Date MATERIALIZED
        toDate(toTimeZone(event_time, 'America/Asuncion'))
)
ENGINE = ReplacingMergeTree(stored_at)
PARTITION BY toYYYYMM(service_date)
ORDER BY
(
    broker_topic,
    broker_partition,
    broker_offset
);


CREATE TABLE IF NOT EXISTS transit.fact_fare_validations
(
    -- validation.proto
    validation_id UUID,
    card_id String,
    card_type LowCardinality(String),
    device_id Int32,
    vehicle_id String,
    validation_result LowCardinality(String),
    event_time DateTime64(3, 'UTC'),

    -- Contexto agregado por Spark
    agency_id LowCardinality(Nullable(String)),
    route_id LowCardinality(Nullable(String)),
    vehicle_latitude Nullable(Float64),
    vehicle_longitude Nullable(Float64),
    position_age_seconds Nullable(UInt32),
    position_source LowCardinality(String) DEFAULT 'gps_stream',
    feed_version Nullable(String),

    -- Trazabilidad Kafka
    broker_topic LowCardinality(String),
    broker_partition UInt16,
    broker_offset UInt64,

    -- Tiempos del pipeline
    received_at DateTime64(3, 'UTC'),
    processed_at DateTime64(3, 'UTC'),
    stored_at DateTime64(3, 'UTC') DEFAULT now64(3),

    -- Día operacional en Paraguay
    service_date Date MATERIALIZED
        toDate(toTimeZone(event_time, 'America/Asuncion'))
)
ENGINE = ReplacingMergeTree(stored_at)
PARTITION BY toYYYYMM(service_date)
ORDER BY
(
    broker_topic,
    broker_partition,
    broker_offset
);
