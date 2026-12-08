#!/usr/bin/env python3
"""Asocia cada validación con la última posición GPS previa del vehículo."""

from __future__ import annotations

import os
import logging
import time

from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.protobuf.functions import from_protobuf
from pyspark.sql.streaming import StreamingQuery
from pyspark.sql.window import Window


LOGGER = logging.getLogger(__name__)

from consumir_validaciones import deserializar_validaciones, leer_kafka, KAFKA_TOPIC
from configuracion_transporte import iniciar_con_particiones
from lectura_version_gtfs import LectorVersionGTFS
from perfil_microbatch import medir_lote


GPS_TOPIC = os.getenv("GPS_TOPIC", "ubicaciones_gps_protobuf")
GPS_DESC_PATH = os.getenv("GPS_DESC_PATH", "/opt/spark/protos/operation.desc")
GPS_MESSAGE_NAME = "operation.Operation"
STARTING_OFFSETS = os.getenv("STARTING_OFFSETS", "latest")
WATERMARK_DELAY = os.getenv("WATERMARK_DELAY", "30 seconds")
GPS_LOOKBACK_SECONDS = int(os.getenv("GPS_LOOKBACK_SECONDS", "60"))
CHECKPOINT_PATH = os.getenv(
    "CHECKPOINT_PATH", "/tmp/spark-checkpoints/validaciones-enriquecidas-v4"
)
GPS_CHECKPOINT_PATH = os.getenv(
    "GPS_CHECKPOINT_PATH", "/tmp/spark-checkpoints/ubicaciones-v1"
)
CHECKPOINT_PATHS = {
    "ubicaciones_clickhouse": GPS_CHECKPOINT_PATH,
    "validaciones_clickhouse": CHECKPOINT_PATH,
}
TRIGGER_INTERVALS = {
    "ubicaciones_clickhouse": os.getenv("GPS_TRIGGER_INTERVAL", os.getenv("TRIGGER_INTERVAL", "250 milliseconds")),
    "validaciones_clickhouse": os.getenv("VALIDATION_TRIGGER_INTERVAL", os.getenv("TRIGGER_INTERVAL", "250 milliseconds")),
}
KAFKA_ID_COLUMNS = ["broker_topic", "broker_partition", "broker_offset"]
CLICKHOUSE_CATALOG = os.getenv("CLICKHOUSE_CATALOG", "clickhouse")
CLICKHOUSE_DATABASE = os.getenv("CLICKHOUSE_DATABASE", "transit")
UUID_PATTERN = (
    r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12}$"
)


def deserializar_ubicaciones(stream_kafka: DataFrame) -> DataFrame:
    """Deserializa posiciones GPS y normaliza su esquema de persistencia."""
    stream_decodificado = stream_kafka.select(
        from_protobuf(
            F.col("value"),
            GPS_MESSAGE_NAME,
            descFilePath=GPS_DESC_PATH,
            options={"mode": "FAILFAST"},
        ).alias("operation"),
        F.col("topic").alias("broker_topic"),
        F.col("partition").alias("broker_partition"),
        F.col("offset").alias("broker_offset"),
        F.col("timestamp").alias("received_at"),
    )

    return stream_decodificado.select(
        F.col("operation.identidad").alias("device_id"),
        F.col("operation.agency_id").alias("agency_id"),
        F.col("operation.mean_id").alias("vehicle_id"),
        F.col("operation.route_id").alias("route_id"),
        F.col("operation.driver_id").alias("driver_id"),
        F.col("operation.type").alias("operation_status"),
        F.col("operation.accuracy").alias("accuracy"),
        F.col("operation.latitude").alias("latitude"),
        F.col("operation.longitude").alias("longitude"),
        F.col("operation.altitude").alias("altitude"),
        F.col("operation.bearing").alias("bearing"),
        F.col("operation.speed").alias("speed"),
        F.col("operation.datetime").alias("event_time"),
        F.lit(None).cast("string").alias("feed_version"),
        F.col("broker_topic"),
        F.col("broker_partition"),
        F.col("broker_offset"),
        F.col("received_at"),
        F.current_timestamp().alias("processed_at"),
    )


def seleccionar_ubicaciones_para_join(ubicaciones: DataFrame) -> DataFrame:
    """Selecciona y renombra el contexto GPS requerido por el join temporal."""
    return ubicaciones.select(
        F.col("vehicle_id").alias("gps_vehicle_id"),
        "agency_id",
        "route_id",
        F.col("latitude").alias("vehicle_latitude"),
        F.col("longitude").alias("vehicle_longitude"),
        F.col("event_time").alias("gps_event_time"),
    )


def unir_validaciones_con_ubicaciones(
    validaciones: DataFrame, ubicaciones: DataFrame
) -> DataFrame:
    """Genera posiciones candidatas previas dentro de la tolerancia."""
    validaciones_con_marca = validaciones.withWatermark(
        "event_time", WATERMARK_DELAY
    ).alias("validation")
    ubicaciones_con_marca = ubicaciones.withWatermark(
        "gps_event_time", WATERMARK_DELAY
    ).alias("gps")

    limite_inferior = F.expr(
        f"validation.event_time - INTERVAL {GPS_LOOKBACK_SECONDS} SECONDS"
    )
    condicion = (
        (F.col("validation.vehicle_id") == F.col("gps.gps_vehicle_id"))
        & (F.col("gps.gps_event_time") <= F.col("validation.event_time"))
        & (F.col("gps.gps_event_time") >= limite_inferior)
    )
    candidatos = validaciones_con_marca.join(
        ubicaciones_con_marca, condicion, "leftOuter"
    )

    return candidatos.select(
        *[F.col(f"validation.{campo}") for campo in validaciones.columns],
        F.col("gps.agency_id"),
        F.col("gps.route_id"),
        F.col("gps.vehicle_latitude"),
        F.col("gps.vehicle_longitude"),
        F.col("gps.gps_event_time"),
        F.when(
            F.col("gps.gps_event_time").isNotNull(),
            F.col("event_time").cast("long")
            - F.col("gps.gps_event_time").cast("long"),
        )
        .cast("long")
        .alias("position_age_seconds"),
    )


def nombre_tabla(tabla: str) -> str:
    """Construye el identificador de tabla para el catálogo ClickHouse."""
    return f"{CLICKHOUSE_CATALOG}.{CLICKHOUSE_DATABASE}.{tabla}"


def agregar_fecha_servicio(lote: DataFrame) -> DataFrame:
    """Materializa en Spark el día operacional requerido por el conector."""
    return lote.withColumn(
        "service_date",
        F.to_date(F.from_utc_timestamp("event_time", "America/Asuncion")),
    )


def iniciar_salida_ubicaciones(ubicaciones: DataFrame, *, intervalo: str | None = None) -> StreamingQuery:
    """Persiste GPS con Arrow para conservar milisegundos en DateTime64(3)."""
    lector_version: LectorVersionGTFS | None = None

    def guardar_ubicaciones(lote: DataFrame, batch_id: int) -> None:
        """Escribe el lote con una sola acción; Arrow admite lotes vacíos."""
        nonlocal lector_version
        spark = lote.sparkSession
        with medir_lote(spark, "gps", batch_id) as perfil:
            # Una comprobación previa volvería a ejecutar la lectura y la
            # proyección GPS. El append consume también un resultado vacío.
            if lector_version is None:
                lector_version = LectorVersionGTFS.desde_catalogo(spark, CLICKHOUSE_CATALOG, CLICKHOUSE_DATABASE)
            inicio = time.perf_counter()
            version = lector_version.leer()
            perfil["leer_gtfs_segundos"] = time.perf_counter() - inicio
            # La versión vigente al persistir el evento queda materializada y no
            # cambia cuando posteriormente se active otro feed.
            # La fuente Kafka entrega cada (topic, partition, offset) una vez por
            # lote y esta proyección no multiplica filas. Deduplicar aquí tampoco
            # evitaría reescrituras de un lote tras recuperar su checkpoint.
            lote_con_version = lote.withColumn("feed_version", F.lit(version))
            inicio = time.perf_counter()
            agregar_fecha_servicio(lote_con_version).writeTo(
                nombre_tabla("fact_vehicle_positions")
            ).option("spark.clickhouse.write.format", "arrow").append()
            perfil["accion_append_segundos"] = time.perf_counter() - inicio

    return (
        ubicaciones.writeStream.queryName("ubicaciones_clickhouse")
        .outputMode("append")
        .foreachBatch(guardar_ubicaciones)
        .option("checkpointLocation", GPS_CHECKPOINT_PATH)
        .trigger(processingTime=intervalo or TRIGGER_INTERVALS["ubicaciones_clickhouse"])
        .start()
    )


def seleccionar_validaciones_lote(lote: DataFrame) -> DataFrame:
    """Selecciona la posición por identidad Kafka sin ejecutar acciones.

    Dos reenvíos con el mismo UUID y distinto offset son entradas diferentes.
    Agrupar por UUID descartaría una entrada según el límite del microbatch.
    Una identidad Kafka determina un único vehículo. Incluirlo en la ventana
    permite reutilizar el particionado del join y evita otro shuffle.
    """
    por_validacion = Window.partitionBy("vehicle_id", *KAFKA_ID_COLUMNS).orderBy(
        F.col("gps_event_time").desc_nulls_last()
    )
    enriquecidas = (
        lote.withColumn("orden_posicion", F.row_number().over(por_validacion))
        .filter(F.col("orden_posicion") == 1)
        .drop("orden_posicion", "gps_event_time")
    )
    # row_number=1 ya garantiza una fila por identidad Kafka dentro del lote.
    # Mantener offsets distintos aunque compartan UUID de validación.
    return enriquecidas.filter(F.col("validation_id").rlike(UUID_PATTERN))


def iniciar_salida_validaciones(validaciones: DataFrame, *, intervalo: str | None = None,
                               asociadas: bool = False, contexto_directo: bool = False) -> StreamingQuery:
    """Persiste validaciones con Arrow, conservando milisegundos y fechas nulas."""

    lector_version: LectorVersionGTFS | None = None

    def guardar_validaciones(lote: DataFrame, batch_id: int) -> None:
        """Selecciona la posición y escribe con una sola acción sobre el join.

        No usar isEmpty/count antes de append: sin persistencia esas acciones
        vuelven a evaluar el join con estado. Arrow admite el resultado vacío
        y la escritura consume el lote completo, incluso si no hay candidatos.
        """
        nonlocal lector_version
        with medir_lote(lote.sparkSession, "validaciones", batch_id) as perfil:
            enriquecidas = (lote.drop('gps_event_time').filter(F.col('validation_id').rlike(UUID_PATTERN))
                            if asociadas else seleccionar_validaciones_lote(lote))
            if contexto_directo:
                if lector_version is None:
                    lector_version = LectorVersionGTFS.desde_catalogo(lote.sparkSession, CLICKHOUSE_CATALOG, CLICKHOUSE_DATABASE)
                enriquecidas = enriquecidas.withColumn("feed_version", F.lit(lector_version.leer()))
            else:
                enriquecidas = enriquecidas.withColumn("position_source", F.lit("gps_stream")).withColumn("feed_version", F.lit(None).cast("string"))
            inicio = time.perf_counter()
            agregar_fecha_servicio(enriquecidas).writeTo(
                nombre_tabla("fact_fare_validations")
            ).option("spark.clickhouse.write.format", "arrow").append()
            perfil["accion_append_segundos"] = time.perf_counter() - inicio

    return (
        validaciones.writeStream.queryName("validaciones_clickhouse")
        .outputMode("append")
        .foreachBatch(guardar_validaciones)
        .option("checkpointLocation", CHECKPOINT_PATH)
        .trigger(processingTime=intervalo or TRIGGER_INTERVALS["validaciones_clickhouse"])
        .start()
    )


def iniciar_stream_transporte(
    spark: SparkSession, faltantes: set[str] | None = None,
    *, particiones_validaciones: int | None = None,
    offsets_inicio: dict[str, str] | None = None,
    intervalos: dict[str, str] | None = None,
    motor_validaciones: str = 'directo',
) -> dict[str, StreamingQuery]:
    """Inicia las consultas faltantes y retorna inmediatamente sus handles."""
    LOGGER.info("Iniciando streams de ubicaciones y validaciones")
    faltantes = faltantes or {"ubicaciones_clickhouse", "validaciones_clickhouse"}
    offsets = offsets_inicio or {}
    intervalos = intervalos or TRIGGER_INTERVALS
    validaciones = deserializar_validaciones(
        leer_kafka(spark, KAFKA_TOPIC, offsets.get("validaciones", STARTING_OFFSETS)),
        contexto_directo=motor_validaciones == "directo",
    )
    ubicaciones = deserializar_ubicaciones(
        leer_kafka(spark, GPS_TOPIC, offsets.get("gps", STARTING_OFFSETS))
    )
    gps_join = ubicaciones
    if offsets.get("gps_join", STARTING_OFFSETS) != offsets.get("gps", STARTING_OFFSETS):
        gps_join = deserializar_ubicaciones(
            leer_kafka(spark, GPS_TOPIC, offsets["gps_join"])
        )
    if motor_validaciones == 'directo':
        from validaciones_directas import seleccionar_contexto_directo
        enriquecidas = seleccionar_contexto_directo(validaciones)
    elif motor_validaciones == 'asof_v2':
        from asociacion_validaciones_asof import iniciar_asof
        enriquecidas = iniciar_asof(validaciones, seleccionar_ubicaciones_para_join(gps_join),
            ventana_segundos=GPS_LOOKBACK_SECONDS, watermark=WATERMARK_DELAY,
            grupos_estado=8, api_estado='pandas_agrupado')
    elif motor_validaciones == 'join':
        enriquecidas = unir_validaciones_con_ubicaciones(
            validaciones, seleccionar_ubicaciones_para_join(gps_join))
    else:
        raise ValueError('Motor de validaciones desconocido')
    consultas: dict[str, StreamingQuery] = {}
    if "ubicaciones_clickhouse" in faltantes:
        consultas["ubicaciones_clickhouse"] = iniciar_salida_ubicaciones(
            ubicaciones, intervalo=intervalos["ubicaciones_clickhouse"],
        )
    if "validaciones_clickhouse" in faltantes:
        if particiones_validaciones is None:
            consultas["validaciones_clickhouse"] = iniciar_salida_validaciones(
                enriquecidas, intervalo=intervalos["validaciones_clickhouse"],
                asociadas=motor_validaciones in {'asof_v2', 'directo'}, contexto_directo=motor_validaciones == 'directo',
            )
        else:
            consultas["validaciones_clickhouse"] = iniciar_con_particiones(
                spark, particiones_validaciones,
                lambda: iniciar_salida_validaciones(enriquecidas, intervalo=intervalos["validaciones_clickhouse"],
                                                   asociadas=motor_validaciones in {'asof_v2', 'directo'}, contexto_directo=motor_validaciones == 'directo'),
            )
    LOGGER.info(
        "Consultas iniciadas: %s",
        {nombre: str(consulta.id) for nombre, consulta in consultas.items()},
    )
    return consultas


def main() -> None:
    """Ejecuta el stream creando una sesión Spark local."""
    iniciar_stream_transporte(
        SparkSession.builder.appName("validaciones-con-ubicacion").getOrCreate()
    )


if __name__ == "__main__":
    main()
