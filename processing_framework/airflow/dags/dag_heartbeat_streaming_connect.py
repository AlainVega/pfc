"""Mantiene y recupera las sesiones fire-and-forget de Spark Connect."""

from __future__ import annotations

import logging
from functools import partial
from collections.abc import Callable
from typing import Any

from pyspark.sql.streaming import StreamingQuery

from airflow.sdk import dag, task
from pendulum import datetime
from pyspark.sql import SparkSession

import asignar_expediciones_stream as expediciones
from configuracion_expediciones import validar_configuracion
import enriquecer_validaciones as transporte
from configuracion_transporte import (
    INTERVALOS_HISTORICOS, preparar_configuracion, preparar_intervalos, validar_offsets_inicio,
)
from gestion_streaming_connect import (
    abrir_sesion_recuperable,
    asegurar_consultas,
    cerrar_cliente,
    guardar_estado,
    leer_estado,
)


LOGGER = logging.getLogger(__name__)
CONTROL_POOL = "spark_stream_control"
JOBS = ("expediciones", "transporte")


def recuperar_iniciador(
    nombre_job: str, estado: dict[str, Any],
) -> tuple[dict[str, Any], set[str], Callable[..., dict[str, StreamingQuery]]]:
    """Restaura rutas, particiones e intervalos registrados por el lanzador."""
    if nombre_job == "transporte":
        rutas = estado.get("checkpoint_paths", transporte.CHECKPOINT_PATHS)
        estado = preparar_configuracion(
            estado, rutas, estado.get("validation_partitions", 200), False,
        )
        estado = preparar_intervalos(estado, estado.get("trigger_intervals", INTERVALOS_HISTORICOS))
        transporte.GPS_CHECKPOINT_PATH = rutas["ubicaciones_clickhouse"]
        transporte.CHECKPOINT_PATH = rutas["validaciones_clickhouse"]
        return estado, set(rutas), partial(
            transporte.iniciar_stream_transporte,
            particiones_validaciones=estado["validation_partitions"],
            offsets_inicio=validar_offsets_inicio(estado.get("starting_offsets", {})),
            intervalos=estado["trigger_intervals"],
            motor_validaciones=estado.get("validation_engine", "join"),
        )
    if nombre_job != "expediciones":
        raise ValueError(f"Job streaming desconocido: {nombre_job}")
    rutas = estado.get("checkpoint_paths", expediciones.CHECKPOINT_PATHS)
    if set(rutas) != {"asignacion_expediciones"}:
        raise ValueError("Checkpoint de expediciones inválido")
    ruta = rutas["asignacion_expediciones"]
    if not ruta.startswith("/tmp/spark-checkpoints/") or ".." in ruta.split("/"):
        raise ValueError("Checkpoint de expediciones fuera de la raíz permitida")
    expediciones.CHECKPOINT_PATH = ruta
    opciones = validar_configuracion(estado.get("configuracion_expediciones"))
    return {**estado, "checkpoint_paths": rutas, "configuracion_expediciones": opciones}, set(rutas), partial(
        expediciones.iniciar_stream_expediciones, configuracion=opciones,
    )


DAG_DOC_MD = """
Conserva `validation_engine` (`join` para registros antiguos): nunca cambia el
algoritmo de asociación al recuperar un checkpoint de validaciones.

Transporte recupera `trigger_intervals` por consulta además de las particiones y
los checkpoints. Un registro antiguo sin intervalos conserva 5 segundos; este
DAG nunca migra automáticamente al nuevo valor predeterminado de 250 ms.

Si Spark confirma `INVALID_HANDLE.SESSION_CLOSED`, persiste una sesión nueva
antes de recuperar las consultas desde los mismos checkpoints y configuración.
No renueva identidades ante errores de red ni de procesamiento.

# Heartbeat y recuperación de Spark Connect

Expediciones recupera también motor, base de salida y ventana registrados.
Un estado anterior sin estos parámetros conserva contexto_v2; el heartbeat no
migra a v3 ni cambia las fuentes de un checkpoint histórico.

Cada minuto mantiene activas las sesiones de los jobs streaming habilitados
y recupera consultas ausentes desde sus checkpoints.
La recuperación también depende de la cola de Airflow y del arranque de Spark;
un minuto es la frecuencia de comprobación, no una garantía de recuperación.

```text
estado Airflow -> reconectar session_id -> spark.streams.active
                                             |
                         +-------------------+------------------+
                         |                                      |
                  consulta activa                       consulta ausente
                         |                                      |
                    conservar                    relanzar desde checkpoint
```

La lectura de consultas activas renueva la actividad de la sesión. Las rutas de
checkpoint y las particiones quedan visibles en las Variables de Airflow. La
recuperación usa esas rutas registradas por el lanzador, incluyendo migraciones
explícitas, y restaura el particionado (200 si el registro es anterior).
Conserva también los offsets iniciales del corte; los checkpoints confirmados
tienen prioridad al reanudar. La retención Kafka que impida continuar produce
un error explícito, en lugar de omitir datos.
Los jobs detenidos explícitamente tienen `enabled = false`: no se
conectan a Spark, pero conservan el registro de sus rutas.
"""


@dag(
    dag_id="heartbeat_streaming_connect",
    description="Mantiene sesiones Spark Connect y recupera queries desde checkpoint",
    schedule="* * * * *",
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    tags=["spark", "streaming", "heartbeat"],
    doc_md=DAG_DOC_MD,
)
def heartbeat_streaming_connect_dag():
    """Define un heartbeat no bloqueante para los jobs habilitados."""

    @task.pyspark(conn_id="spark_connect_conn_id", pool=CONTROL_POOL)
    def verificar(spark: SparkSession) -> dict[str, list[str]]:
        """Toca cada sesión y relanza únicamente las consultas ausentes."""
        resultado: dict[str, list[str]] = {}
        for nombre_job in JOBS:
            estado = leer_estado(nombre_job)
            if not estado.get("enabled"):
                LOGGER.info("Job %s no habilitado; se omite", nombre_job)
                continue
            estado, nombres, iniciador = recuperar_iniciador(nombre_job, estado)
            sesion, estado = abrir_sesion_recuperable(nombre_job, estado)
            try:
                consultas = asegurar_consultas(sesion, nombres, iniciador)
                query_ids = sorted(str(consulta.id) for consulta in consultas.values())
                guardar_estado(nombre_job, {**estado, "query_ids": query_ids})
                resultado[nombre_job] = query_ids
            finally:
                cerrar_cliente(sesion)
        return resultado

    verificar_task = verificar()
    verificar_task.operator.doc_md = """
Recupera `validation_engine` junto con las particiones y los intervalos; un
registro antiguo conserva `join`. No migra el formato del estado automáticamente.

Al recuperar transporte restaura los intervalos individuales registrados.
GPS y validaciones a 250 ms se conservan si fueron elegidos en el DAG de inicio;
un estado histórico sin esos campos sigue usando 5 s. No cambia checkpoints ni
particionado como parte del heartbeat.

Recupera la configuración durable de expediciones (motor, base y ventana),
sin aplicar los valores por defecto del lanzador ni migrar checkpoints.

Renueva una sesión únicamente ante `INVALID_HANDLE.SESSION_CLOSED`. Conserva
rutas, particiones y offsets, y registra el nuevo UUID antes de iniciar consultas.
Los jobs deshabilitados no se renuevan.

### Verificar sesiones y recuperar consultas

Se programa cada minuto, sin solapar ejecuciones del DAG. Un fallo de conexión
ClickHouse puede terminar un stream; esta tarea lo relanza desde su checkpoint
cuando el proxy dispone de otra réplica. No corrige un estado replicado atrasado.

Para cada job habilitado, lee su `session_id`, abre la misma sesión remota y
consulta `spark.streams.active`. Antes restaura las rutas, offsets iniciales y
particiones registradas;
reutiliza las consultas presentes, inicia solo las faltantes y actualiza los
`query_ids`. Para jobs deshabilitados conserva el estado sin cambios y omite el acceso a
Spark para respetar una detención operacional.
"""


heartbeat_streaming_connect_dag()
