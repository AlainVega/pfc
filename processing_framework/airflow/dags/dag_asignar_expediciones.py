"""Reconstruye expediciones abiertas y cerradas desde posiciones GPS."""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from airflow.providers.clickhousedb.hooks.clickhouse import ClickHouseHook
from airflow.sdk import dag, task


LOGGER = logging.getLogger(__name__)
CLICKHOUSE_CONN_ID = "clickhouse_conn_id2"
PRODUCTOR_PATH = Path("/opt/airflow/producer")
LOOKBACK_HOURS = 36
INACTIVITY_MINUTES = 10
DAG_DOC_MD = """
# Reconciliación de expediciones operacionales

Reconstruye las expediciones observadas a partir de las últimas 36 horas de GPS
y del GTFS activo almacenado en ClickHouse. Se ejecuta manualmente con el stream detenido para evitar escritores concurrentes.

```text
ClickHouse: GTFS activo + posiciones GPS
                    |
                    v
       detectar expediciones y cambios
                    |
                    v
       ClickHouse: transit.service_runs
```

La ejecución es idempotente: el `run_id` se deriva de los datos de salida y solo
se escriben expediciones nuevas o cuyo cierre/evidencia cambió. No descarga el
ZIP GTFS y no elimina históricos.
"""


@dag(
    dag_id="asignar_expediciones_operacionales",
    description="Asigna run_id, sentido y plantilla GTFS a recorridos GPS",
    start_date=datetime(2026, 1, 1),
    schedule=None,
    catchup=False,
    max_active_runs=1,
    tags=["gtfs", "gps", "expediciones"],
    doc_md=DAG_DOC_MD,
)
def asignar_expediciones_operacionales():
    """Define una tarea idempotente; ``run_id`` depende del evento de salida."""

    @task()
    def detectar() -> dict[str, int | str]:
        """Reconstruye resultados con el stream detenido y compara versiones vigentes."""
        from gestion_streaming_connect import leer_estado
        if leer_estado("expediciones").get("enabled"):
            raise RuntimeError("Detener expediciones streaming antes de reconciliar por batch")
        sys.path.insert(0, str(PRODUCTOR_PATH))
        from asignacion_expediciones import DetectorExpediciones, Posicion
        from integracion_gtfs import cargar_feed_clickhouse

        hook = ClickHouseHook(clickhouse_conn_id=CLICKHOUSE_CONN_ID)
        hook.run(
            "ALTER TABLE transit.service_runs "
            "ADD COLUMN IF NOT EXISTS driver_id Nullable(String) AFTER vehicle_id"
        )
        ahora = datetime.now(timezone.utc)
        desde = ahora - timedelta(hours=LOOKBACK_HOURS)

        version_rows = hook.get_records(
            "SELECT feed_version FROM transit.feed_info FINAL "
            "WHERE is_active ORDER BY loaded_at DESC LIMIT 1"
        )
        if len(version_rows) != 1:
            raise RuntimeError("Se requiere exactamente una versión GTFS activa")
        version_activa = version_rows[0][0]

        feed = cargar_feed_clickhouse(hook, version_activa)

        rows = hook.get_records(
            "SELECT vehicle_id, route_id, event_time, longitude, latitude, matched_feed_version, driver_id "
            "FROM transit.vw_vehicle_positions_gtfs "
            "WHERE gtfs_route_matched "
            "AND matched_feed_version = %(version)s "
            "AND event_time >= %(desde)s AND event_time <= %(hasta)s "
            "ORDER BY vehicle_id, event_time",
            parameters={"version": version_activa, "desde": desde, "hasta": ahora},
        )
        posiciones = [
            Posicion(
                vehicle, route,
                event_time.replace(tzinfo=timezone.utc) if event_time.tzinfo is None else event_time,
                longitude, latitude, version, driver_id,
            )
            for vehicle, route, event_time, longitude, latitude, version, driver_id in rows
        ]
        detector = DetectorExpediciones(
            feed, inactividad=timedelta(minutes=INACTIVITY_MINUTES)
        )
        runs = detector.detectar(posiciones, hasta=ahora)
        columnas = [
            "run_id", "vehicle_id", "driver_id", "feed_version", "route_id", "direction_id",
            "trip_id", "service_date", "start_time", "started_at", "ended_at",
            "closure_reason", "assignment_method", "evidence", "updated_at",
        ]
        estados_rows = hook.get_records(
            "SELECT toString(run_id), ended_at, evidence FROM transit.vw_service_runs_current "
            "WHERE feed_version = %(version)s AND started_at >= %(desde)s",
            parameters={"version": version_activa, "desde": desde},
        )
        def como_utc(instante: datetime | None) -> datetime | None:
            """Normaliza DateTime64 de ClickHouse para comparar estados."""
            if instante is None:
                return None
            if instante.tzinfo is None:
                return instante.replace(tzinfo=timezone.utc)
            return instante.astimezone(timezone.utc)

        estados = {
            run_id: (como_utc(ended_at), evidence)
            for run_id, ended_at, evidence in estados_rows
        }
        runs_cambiados = []
        for run in runs:
            fila = run.como_fila()
            if estados.get(run.run_id) != (fila["ended_at"], fila["evidence"]):
                runs_cambiados.append(fila)
        if runs_cambiados:
            filas = [tuple(run[columna] for columna in columnas) for run in runs_cambiados]
            hook.bulk_insert_rows(
                table="transit.service_runs", rows=filas, column_names=columnas
            )
        ambiguas = sum(
            run.trip_id is None and bool(run.evidence["trip_candidates"])
            for run in runs
        )
        LOGGER.info(
            "Posiciones evaluadas=%d; expediciones=%d; estados escritos=%d; trip ambiguo=%d",
            len(posiciones), len(runs), len(runs_cambiados), ambiguas,
        )
        return {
            "feed_version": version_activa,
            "positions_evaluated": len(posiciones),
            "runs_detected": len(runs),
            "runs_written": len(runs_cambiados),
            "trip_ambiguous": ambiguas,
        }

    detectar_task = detectar()
    detectar_task.operator.doc_md = """
### Detectar y reconciliar expediciones

Exige el job streaming deshabilitado. Consulta solo versiones vigentes y conserva
el motivo de cierre al escribir; las retractaciones físicas no se tratan como
expediciones activas. La ejecución es manual y no resuelve automáticamente las
incidencias registradas fuera de la ventana del motor v3.

1. Obtiene la única versión GTFS activa desde ClickHouse.
2. Carga calendarios, viajes, frecuencias, paradas y trazados desde sus tablas.
3. Ordena las posiciones GPS de las últimas 36 horas por vehículo.
4. Detecta aperturas, cierres, sentido y plantilla GTFS.
5. Inserta únicamente estados nuevos o modificados en `transit.service_runs`.

El resultado informa la versión procesada, posiciones evaluadas, expediciones
detectadas, estados escritos y asignaciones ambiguas de `trip_id`.
"""


asignar_expediciones_operacionales()
