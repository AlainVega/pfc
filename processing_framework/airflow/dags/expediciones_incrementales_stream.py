"""Callback durable v3 y ticks para cerrar vehículos que dejan de emitir."""
from __future__ import annotations

import json
import logging
import sys
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path

from pyspark.sql import DataFrame, functions as F
from pyspark.sql.streaming import StreamingQuery
from pyspark.sql.types import StructType

from medicion_expediciones import medir_lote
from lectura_version_gtfs import LectorVersionGTFS
from lotes_expediciones import MAX_GPS_POR_LOTE, grupos_en_disco
from reintentos_lectura_clickhouse import leer_con_reintentos

LOGGER = logging.getLogger(__name__)


def iniciar(ubicaciones: DataFrame, *, checkpoint: str, catalogo: str, database: str,
            ventana_segundos: int, trigger: str, particiones_escritura: int = 1) -> StreamingQuery:
    """Unifica GPS y ticks en una consulta: un solo escritor de estado por vehículo."""
    from asignar_expediciones_stream import COLUMNAS_RUN, _utc, cargar_feed_catalogo

    if (isinstance(particiones_escritura, bool)
            or not isinstance(particiones_escritura, int) or particiones_escritura < 1):
        raise ValueError("La cantidad de escritores debe ser positiva")

    columnas = ["vehicle_id", "driver_id", "route_id", "event_time", "longitude", "latitude",
                "broker_topic", "broker_partition", "broker_offset"]
    gps = ubicaciones.select(*columnas).withColumn("_tick", F.lit(False))
    ticks = ubicaciones.sparkSession.readStream.format("rate").option("rowsPerSecond", 1).option("numPartitions", 1).load()
    ticks = ticks.select(*[F.lit(None).cast(field.dataType).alias(field.name) for field in gps.schema.fields
                          if field.name != "_tick"], F.lit(True).alias("_tick"))
    fuente = gps.unionByName(ticks).withColumn("_evaluated_at", F.current_timestamp())
    detectores = {}
    schemas: dict[tuple[str, tuple[str, ...]], StructType] = {}
    lector_version: LectorVersionGTFS | None = None

    def tabla(nombre: str) -> str:
        return f"{catalogo}.{database}.{nombre}"

    def procesar_filas(gps_filas: list, spark, medicion, *, hasta, activa: str,
                       incluir_vencidos: bool) -> None:
        """Confirma vehículos completos: salidas primero y su estado al final."""
        sys.path.insert(0, str(Path("/opt/airflow/producer")))
        from asignacion_expediciones import DetectorExpediciones, Posicion
        from expediciones_incrementales import Entrada, migrar_contexto, procesar_incremental

        vehiculos = sorted({f.vehicle_id for f in gps_filas})
        with medicion.etapa("leer_estado"):
            # FINAL se ejecuta en ClickHouse antes de seleccionar vencimientos.
            filtro = F.col("next_check_at") <= F.lit(hasta) if incluir_vencidos else F.lit(False)
            if vehiculos:
                filtro = filtro | F.col("vehicle_id").isin(vehiculos)
            filas_estado = leer_con_reintentos(
                lambda: spark.table(tabla("vw_service_run_state_current"))
                    .filter(filtro).limit(MAX_GPS_POR_LOTE + 1).collect(),
                'estado_expediciones')
            if len(filas_estado) > MAX_GPS_POR_LOTE:
                raise ValueError("Demasiados estados en un grupo; no se truncan")
            estados = {f.vehicle_id: f for f in filas_estado}
        por_vehiculo = {v: [] for v in set(vehiculos) | set(estados)}
        for f in gps_filas:
            por_vehiculo[f.vehicle_id].append(f)
        runs, nuevos, rechazados, respaldos = [], [], [], []
        puntos_buffer = 0
        with medicion.etapa("calcular_expediciones"):
            for vehicle_id, filas_gps in por_vehiculo.items():
                previo = estados.get(vehicle_id)
                # El contexto original siempre se interpreta con su feed.
                version = previo.feed_version if previo and previo.position_context else activa
                if filas_gps and version != activa:
                    raise RuntimeError("Cambio de feed con contexto existente: requiere migración explícita")
                if version not in detectores:
                    detectores[version] = DetectorExpediciones(cargar_feed_catalogo(spark, version),
                                                              cache_proyecciones=100000,
                                                              cache_candidatos=4096)
                detector = detectores[version]
                texto = previo.position_context if previo else ""
                if previo and previo.is_active and not texto:
                    raise RuntimeError("Estado activo sin contexto; requiere reconciliación")
                if texto and json.loads(texto)["version"] != 3:
                    migracion = migrar_contexto(detector, texto, hasta=hasta, ventana_segundos=ventana_segundos)
                    respaldos.append((vehicle_id, _utc(previo.updated_at), texto, hasta))
                    for run, eliminado in migracion.cambios:
                        fila = run.como_fila()
                        fila.update(updated_at=hasta, is_deleted=eliminado)
                        runs.append(fila)
                    texto = migracion.contexto
                entradas = [Entrada(Posicion(vehicle_id, f.route_id, _utc(f.event_time), f.longitude,
                                             f.latitude, version, f.driver_id),
                                    f.broker_topic, f.broker_partition, f.broker_offset) for f in filas_gps]
                result = procesar_incremental(detector, entradas, texto, hasta=hasta,
                                              ventana_segundos=ventana_segundos, generacion=checkpoint)
                for run, eliminado in result.cambios:
                    fila = run.como_fila()
                    fila.update(updated_at=hasta, is_deleted=eliminado)
                    runs.append(fila)
                for entrada in result.tardias:
                    rechazados.append((vehicle_id, entrada.topic, entrada.partition, entrada.offset,
                                       entrada.posicion.event_time, "anterior_al_corte", hasta))
                puntos_buffer += result.puntos_buffer
                ultima, run = result.ultima, result.actual
                if ultima is None:
                    continue
                # No seguir escribiendo estados ya evaluados que no cambiaron.
                siguiente = ultima.event_time + detector.inactividad + timedelta(milliseconds=1)
                if siguiente <= hasta:
                    siguiente = None
                if previo and result.contexto == previo.position_context and _utc(previo.next_check_at) == siguiente:
                    continue
                nuevos.append((vehicle_id, ultima.driver_id, ultima.feed_version, ultima.route_id,
                               run.direction_id if run else None, run.trip_id if run else None,
                               run.run_id if run else None, run.started_at if run else ultima.event_time,
                               ultima.event_time, ultima.latitude, ultima.longitude, 0.0,
                               bool(run and run.ended_at is None), hasta, result.contexto, siguiente))
        def escribir(nombre: str, columnas: list[str], datos: list) -> None:
            """Reutiliza schemas estables y confirma cada escritura Arrow.

            Cambios del contrato de columnas requieren reiniciar la query;
            no se conservan filas ni resultados de consultas en esta caché.
            """
            if datos:
                clave = (nombre, tuple(columnas))
                if clave not in schemas:
                    schemas[clave] = leer_con_reintentos(
                        lambda: spark.table(tabla(nombre)).select(*columnas).schema,
                        'schema_' + nombre)
                schema = schemas[clave]
                # Las filas ya están en Python: evitar fragmentar bloques pequeños
                # según los cores disponibles. No afecta particiones del estado.
                bloque = spark.createDataFrame(datos, schema=schema).coalesce(particiones_escritura)
                bloque.writeTo(tabla(nombre)).option("spark.clickhouse.write.format", "arrow").append()

        with medicion.etapa("respaldar_migraciones"):
            escribir("service_run_state_migrations", ["vehicle_id", "source_updated_at", "position_context", "migrated_at"], respaldos)
        with medicion.etapa("escribir_expediciones"):
            columnas_run = [*COLUMNAS_RUN, "is_deleted"]
            # Migración y lote pueden actualizar el mismo UUID: una sola fila.
            runs_unicos = {r["run_id"]: r for r in runs}
            escribir("service_runs", columnas_run, [tuple(r[c] for c in columnas_run) for r in runs_unicos.values()])
        with medicion.etapa("registrar_tardios"):
            escribir("service_run_late_events",
                     ["vehicle_id", "broker_topic", "broker_partition", "broker_offset",
                      "event_time", "reason", "recorded_at"], rechazados)
        with medicion.etapa("escribir_estado"):
            escribir("service_run_state",
                     ["vehicle_id", "driver_id", "feed_version", "route_id", "direction_id", "trip_id",
                      "run_id", "started_at", "last_event_time", "last_latitude", "last_longitude",
                      "last_progress", "is_active", "updated_at", "position_context", "next_check_at"], nuevos)
        # Expulsar referencias no usadas; el estado y las tablas GTFS son durables.
        feeds_usados = {e.feed_version for e in estados.values()} | {activa}
        for version in list(detectores):
            if version not in feeds_usados:
                del detectores[version]
        contadores = dict(vehiculos=len(por_vehiculo), posiciones=len(gps_filas),
                                   estados_escritos=len(nuevos), expediciones=len(runs_unicos),
                                   gps_tardios=len(rechazados), puntos_buffer=puntos_buffer,
                                   contexto_bytes=sum(len(r[-2].encode()) for r in nuevos))
        for nombre, valor in contadores.items():
            medicion.contadores[nombre] = medicion.contadores.get(nombre, 0) + valor

    def procesar(lote: DataFrame, batch_id: int) -> None:
        """Acota la colección normal y recupera lotes antiguos por vehículos enteros."""
        nonlocal lector_version
        with medir_lote(batch_id) as medicion:
            spark = lote.sparkSession
            with medicion.etapa("recoger_posiciones"):
                filas = lote.limit(MAX_GPS_POR_LOTE + 1).collect()
                if not filas:
                    return
                # current_timestamp es constante para todo el microbatch recuperado.
                hasta = _utc(filas[0]._evaluated_at)
            with medicion.etapa("leer_version_gtfs"):
                if lector_version is None:
                    lector_version = LectorVersionGTFS.desde_catalogo(spark, catalogo, "transit")
                activa = lector_version.leer()
            if len(filas) <= MAX_GPS_POR_LOTE:
                procesar_filas([f for f in filas if not f._tick], spark, medicion,
                               hasta=hasta, activa=activa, incluir_vencidos=True)
                return
            del filas
            # La fuente divide incluso el rango pendiente en particiones acotadas.
            # No ordenar ni reunir millones de filas en una partición de Spark.
            with ExitStack() as temporales:
                with medicion.etapa("agrupar_lote_antiguo"):
                    grupos = temporales.enter_context(
                        grupos_en_disco(lote.filter(~F.col("_tick")).toLocalIterator()))
                for numero, grupo in enumerate(grupos, 1):
                    procesar_filas(grupo, spark, medicion, hasta=hasta,
                                   activa=activa, incluir_vencidos=False)
                    LOGGER.info("Recuperación batch=%s grupo=%s GPS=%s", batch_id, numero, len(grupo))
                    medicion.contadores["grupos_recuperacion"] = numero
            # Evaluar el reloj una sola vez, después de todos los GPS del lote.
            procesar_filas([], spark, medicion, hasta=hasta, activa=activa, incluir_vencidos=True)
    return (fuente.writeStream.queryName("asignacion_expediciones").foreachBatch(procesar)
            .option("checkpointLocation", checkpoint).trigger(processingTime=trigger).start())
