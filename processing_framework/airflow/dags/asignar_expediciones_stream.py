#!/usr/bin/env python3
"""Asigna expediciones desde microbatches GPS de Spark Structured Streaming."""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from pyspark.sql import DataFrame, SparkSession, Window
from pyspark.sql import functions as F
from pyspark.sql.streaming import StreamingQuery

from consumir_validaciones import leer_kafka
from enriquecer_validaciones import deserializar_ubicaciones
from medicion_expediciones import medir_lote
from reintentos_lectura_clickhouse import leer_con_reintentos


LOGGER = logging.getLogger(__name__)
CLICKHOUSE_CATALOG = os.getenv("CLICKHOUSE_CATALOG", "clickhouse")
CLICKHOUSE_DATABASE = os.getenv("CLICKHOUSE_DATABASE", "transit")
GPS_TOPIC = os.getenv("GPS_TOPIC", "ubicaciones_gps_protobuf")
STARTING_OFFSETS = os.getenv("RUN_STARTING_OFFSETS", "latest")
TRIGGER_INTERVAL = os.getenv("RUN_TRIGGER_INTERVAL", "1 second")
CHECKPOINT_PATH = os.getenv(
    "RUN_CHECKPOINT_PATH", "/tmp/spark-checkpoints/expediciones-v2"
)
CHECKPOINT_PATHS = {"asignacion_expediciones": CHECKPOINT_PATH}
PRODUCTOR_PATH = Path("/opt/airflow/producer")
# El lector conserva compatibilidad con v1; las nuevas escrituras usan v2.
CONTEXTO_COMPRIMIDO = True
MAX_CONTEXT_POSITIONS = 10000
MAX_CACHED_PROJECTIONS = 100000
INACTIVITY_MINUTES = 10
COLUMNAS_RUN = [
    "run_id", "vehicle_id", "driver_id", "feed_version", "route_id", "direction_id",
    "trip_id", "service_date", "start_time", "started_at", "ended_at",
    "closure_reason", "assignment_method", "evidence", "updated_at",
]

if TYPE_CHECKING:
    from integracion_gtfs import FeedGTFS


def nombre_tabla(tabla: str) -> str:
    """Construye el identificador completo del catálogo ClickHouse."""
    return f"{CLICKHOUSE_CATALOG}.{CLICKHOUSE_DATABASE}.{tabla}"


def cargar_feed_catalogo(spark: SparkSession, version: str) -> FeedGTFS:
    """Carga una versión GTFS desde el catálogo de Spark hacia memoria Python."""
    from integracion_gtfs import COLUMNAS_GTFS_OPERACIONAL, FeedGTFS

    tablas: dict[str, list[dict[str, object]]] = {}
    for tabla, columnas in COLUMNAS_GTFS_OPERACIONAL.items():
        filas = leer_con_reintentos(lambda: (
            spark.table(nombre_tabla(tabla))
            .filter(F.col("feed_version") == version)
            .select(*columnas)
            .collect()
        ), 'feed_gtfs_' + tabla)
        tablas[tabla] = [fila.asDict(recursive=True) for fila in filas]
    return FeedGTFS.desde_tablas(version, tablas)


def _utc(instante: datetime | None) -> datetime | None:
    """Normaliza instantes provenientes de Spark y ClickHouse."""
    if instante is None:
        return None
    if instante.tzinfo is None:
        return instante.replace(tzinfo=timezone.utc)
    return instante.astimezone(timezone.utc)


def iniciar_salida_expediciones(ubicaciones: DataFrame, *, intervalo: str | None = None) -> StreamingQuery:
    """Inicia la asignación; el checkpoint conserva los offsets consumidos."""
    referencia: dict[str, object] = {"version": None, "detector": None}

    def procesar_lote(lote: DataFrame, batch_id: int) -> None:
        """Recalcula y persiste contexto durable; mide lecturas, cálculo y escrituras."""
        with medir_lote(batch_id) as medicion:
            with medicion.etapa("comprobar_lote"):
                if lote.isEmpty():
                    return
            spark = lote.sparkSession
            sys.path.insert(0, str(PRODUCTOR_PATH))
            from asignacion_expediciones import DetectorExpediciones, Posicion
            from estado_expediciones import procesar_contexto

            with medicion.etapa("leer_version_gtfs"):
                versiones = (
                    spark.table(nombre_tabla("feed_info"))
                    .filter(F.col("is_active"))
                    .groupBy("feed_version")
                    .agg(F.max("loaded_at").alias("loaded_at"))
                    .orderBy(F.col("loaded_at").desc())
                    .select("feed_version")
                    .limit(2)
                    .collect()
                )
                if len(versiones) != 1:
                    raise RuntimeError("Se requiere exactamente una versión GTFS activa")
                version = versiones[0].feed_version
            with medicion.etapa("cargar_feed"):
                if referencia["version"] != version:
                    feed = cargar_feed_catalogo(spark, version)
                    detector_nuevo = DetectorExpediciones(
                        feed, inactividad=timedelta(minutes=INACTIVITY_MINUTES),
                        cache_proyecciones=MAX_CACHED_PROJECTIONS,
                    )
                    referencia.update(version=version, detector=detector_nuevo)
                    LOGGER.info("Referencia GTFS actualizada a %s", version)

            with medicion.etapa("recoger_posiciones"):
                filas_lote = lote.select(
                    "vehicle_id", "driver_id", "route_id", "event_time", "longitude", "latitude"
                ).collect()
                vehiculos = sorted({fila.vehicle_id for fila in filas_lote})
                ahora = datetime.now(timezone.utc)
            with medicion.etapa("leer_estado"):
                tabla_estado = spark.table(nombre_tabla("service_run_state"))
                # ReplacingMergeTree puede conservar varias versiones físicas hasta el merge.
                ultima_version = Window.partitionBy("vehicle_id").orderBy(F.col("updated_at").desc())
                estados = (
                    tabla_estado.filter(F.col("vehicle_id").isin(vehiculos))
                    .withColumn("_version", F.row_number().over(ultima_version))
                    .filter(F.col("_version") == 1)
                    .drop("_version")
                    .collect()
                )
            with medicion.etapa("preparar_vehiculos"):
                estado_por_vehiculo = {fila.vehicle_id: fila for fila in estados}
                por_vehiculo = {vehicle_id: [] for vehicle_id in vehiculos}
                for fila in filas_lote:
                    por_vehiculo[fila.vehicle_id].append(Posicion(
                        fila.vehicle_id, fila.route_id, _utc(fila.event_time),
                        fila.longitude, fila.latitude, version, fila.driver_id,
                    ))
                detector = referencia["detector"]
                cache_antes = detector.estadisticas_proyecciones()
                runs = []
                estados_nuevos = []
            with medicion.etapa("calcular_expediciones"):
                for vehicle_id, posiciones in por_vehiculo.items():
                    estado = estado_por_vehiculo.get(vehicle_id)
                    contexto = estado.position_context if estado else ""
                    if estado and estado.is_active and not contexto:
                        raise RuntimeError(
                            f"El vehículo {vehicle_id} tiene un estado activo anterior sin contexto; "
                            "reconciliar su historial antes de continuar, sin borrar el estado."
                        )
                    resultado = procesar_contexto(
                        detector, posiciones, contexto, hasta=ahora,
                        limite_posiciones=MAX_CONTEXT_POSITIONS,
                    )
                    runs.extend(resultado.expediciones)
                    ultima = resultado.posiciones[-1]
                    run = resultado.expediciones[-1] if resultado.expediciones else None
                    if run and (run.route_id != ultima.route_id or run.driver_id != ultima.driver_id):
                        run = None
                    estados_nuevos.append((
                        vehicle_id, ultima.driver_id, ultima.feed_version, ultima.route_id,
                        run.direction_id if run else None, run.trip_id if run else None,
                        run.run_id if run else None,
                        run.started_at if run else resultado.posiciones[0].event_time,
                        ultima.event_time, ultima.latitude, ultima.longitude, 0.0,
                        run is not None and run.ended_at is None, ahora, resultado.serializar(comprimir=CONTEXTO_COMPRIMIDO),
                    ))
            with medicion.etapa("escribir_expediciones"):
                tabla_runs = spark.table(nombre_tabla("service_runs"))
                cambiados = [run.como_fila() for run in runs]
                if cambiados:
                    esquema = tabla_runs.select(*COLUMNAS_RUN).schema
                    filas = [tuple(fila[columna] for columna in COLUMNAS_RUN) for fila in cambiados]
                    spark.createDataFrame(filas, schema=esquema).writeTo(
                        nombre_tabla("service_runs")
                    ).option("spark.clickhouse.write.format", "arrow").append()
            with medicion.etapa("escribir_estado"):
                # Arrow conserva milisegundos; JSON del conector 0.10.0 elimina la fracción.
                # Escribir contexto después de los runs: un reintento conserva sus UUID.
                if estados_nuevos:
                    columnas_estado = [
                        "vehicle_id", "driver_id", "feed_version", "route_id", "direction_id",
                        "trip_id", "run_id", "started_at", "last_event_time", "last_latitude",
                        "last_longitude", "last_progress", "is_active", "updated_at", "position_context",
                    ]
                    esquema_estado = tabla_estado.select(*columnas_estado).schema
                    spark.createDataFrame(estados_nuevos, schema=esquema_estado).writeTo(
                        nombre_tabla("service_run_state")
                    ).option("spark.clickhouse.write.format", "arrow").append()
            cache_despues = detector.estadisticas_proyecciones()
            medicion.contadores.update(
                proyecciones_reutilizadas=cache_despues["hits"] - cache_antes["hits"],
                proyecciones_calculadas=cache_despues["misses"] - cache_antes["misses"],
                proyecciones_en_cache=cache_despues["size"],
                limite_cache_proyecciones=cache_despues["limit"],
            )
            medicion.contadores.update(vehiculos=len(vehiculos), posiciones=len(filas_lote),
                                       estados_leidos=len(estados), expediciones=len(cambiados),
                                       contexto_caracteres=sum(len(r[-1]) for r in estados_nuevos))
            LOGGER.info(
                "Microbatch=%d; vehículos=%d; posiciones=%d; runs=%d; escritos=%d",
                batch_id, len(vehiculos), len(filas_lote), len(runs), len(cambiados),
            )

    return (
        ubicaciones.writeStream.queryName("asignacion_expediciones")
        .outputMode("append")
        .foreachBatch(procesar_lote)
        .option("checkpointLocation", CHECKPOINT_PATH)
        .trigger(processingTime=intervalo or TRIGGER_INTERVAL)
        .start()
    )


def iniciar_stream_expediciones(
    spark: SparkSession, faltantes: set[str] | None = None,
    *, configuracion: dict | None = None,
) -> dict[str, StreamingQuery]:
    """Inicia y retorna la consulta sin bloquear al cliente de Spark Connect."""
    nombre = "asignacion_expediciones"
    if faltantes is not None and nombre not in faltantes:
        return {}
    from configuracion_expediciones import validar_configuracion
    from lotes_expediciones import MAX_GPS_POR_LOTE, MAX_REGISTROS_POR_PARTICION
    opciones = validar_configuracion(configuracion)
    limites = (dict(max_offsets_per_trigger=MAX_GPS_POR_LOTE,
                    max_records_per_partition=MAX_REGISTROS_POR_PARTICION)
               if opciones["motor"] == "incremental_v3" else {})
    ubicaciones = deserializar_ubicaciones(
        leer_kafka(spark, GPS_TOPIC, STARTING_OFFSETS, **limites)
    )
    intervalo = f"{opciones['trigger_segundos']} seconds" if "trigger_segundos" in opciones else TRIGGER_INTERVAL
    if opciones["motor"] == "incremental_v3":
        from expediciones_incrementales_stream import iniciar
        consulta = iniciar(ubicaciones, checkpoint=CHECKPOINT_PATH, catalogo=CLICKHOUSE_CATALOG,
                           database=opciones["database"], ventana_segundos=opciones["ventana_segundos"],
                           trigger=intervalo)
    else:
        consulta = iniciar_salida_expediciones(ubicaciones, intervalo=intervalo)
    LOGGER.info("Consulta iniciada: nombre=%s id=%s", consulta.name, consulta.id)
    return {nombre: consulta}
