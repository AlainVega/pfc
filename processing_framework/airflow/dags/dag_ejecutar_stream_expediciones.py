"""Inicia la asignación streaming de expediciones mediante Spark Connect."""

import logging
from functools import partial

from configuracion_expediciones import validar_configuracion

from airflow.sdk import Param, dag, task, get_current_context
from pendulum import datetime
from pyspark.sql import SparkSession

import asignar_expediciones_stream as expediciones
from gestion_streaming_connect import (
    abrir_sesion_recuperable,
    asegurar_consultas,
    cerrar_cliente,
    guardar_estado,
    leer_estado,
    session_id_fijo,
    validar_rutas_checkpoint,
)


LOGGER = logging.getLogger(__name__)
NOMBRE_JOB = "expediciones"
NOMBRES_CONSULTA = {"asignacion_expediciones"}
CONTROL_POOL = "spark_stream_control"
DAG_DOC_MD = """
Las lecturas GTFS/estado toleran cortes transitorios con reintentos acotados.
El conector Spark conserva el mismo bloque Arrow al reintentar una escritura
y habilita deduplicación asíncrona. No recalcula ni vuelve a ejecutar todo el
callback: las salidas se confirman antes de avanzar su estado.
Esto no elimina la ventana de atraso de la replicación asíncrona.

La versión GTFS activa se consulta en cada lote por HTTP con el mismo catálogo
ClickHouse, sin cachear su valor. El motor v3 reutiliza los schemas de escritura
durante la vida de la query; un cambio del contrato de columnas requiere
reiniciarla. Conserva el orden de confirmación de salidas y estado.
Cada bloque pequeño de salida utiliza un escritor, evitando dividir las filas
según los cores disponibles. Las escrituras siguen confirmándose antes de
avanzar el estado y el checkpoint.

La fuente v3 admite hasta 10.000 GPS nuevos por microbatch y divide la lectura
Kafka en particiones de hasta 10.000 registros. No cambia los offsets de un
lote pendiente. Para recuperar un lote antiguo mayor, el callback agrupa en
disco temporal y procesa vehículos completos en bloques de hasta 10.000 GPS.
Se conserva el mismo reloj del lote y se confirman salidas antes del estado;
Spark confirma el checkpoint solo cuando terminan todos los bloques.
Si un lote antiguo contiene más de 10.000 GPS de un único vehículo se rechaza
antes de escribir, sin truncarlo. Las nuevas lecturas acotadas evitan ese caso.

# Iniciar expediciones

El motor incremental v3 conserva acumuladores por sentido y una ventana de GPS
fuera de orden (60 segundos por defecto). Publica resultados provisionales sin
esperar la ventana y registra eventos anteriores al corte para reconciliación.
Los puntos históricos permanecen en las tablas GPS.

```text
Kafka GPS + ticks -> Spark -> expediciones / retractaciones
                         -> incidencias y respaldo de migración
                         -> estado durable v3 en ClickHouse
```

Los ticks evalúan la inactividad aunque no lleguen GPS. Las escrituras guardan
salidas antes de estado y conservan offsets por vehículo para los reintentos.
Las consultas deben usar vw_service_runs_current para excluir retractaciones.

El contexto v1/v2 se convierte mediante reproducción verificada y se respalda
antes de escribir v3. No se puede volver a un lector v2 sobre el estado v3.
Aplicar 007_expediciones_incrementales.sql antes de usar este motor.

Cambiar motor, base o ventana exige detener el job y una ruta de checkpoint
nueva con migrar_checkpoint=true. Se conservan las rutas y datos anteriores.
El heartbeat recupera la configuración registrada, no los valores por defecto.
`trigger_segundos` permite cambiar la frecuencia con el job detenido, sin migrar
el checkpoint; vacío conserva el intervalo registrado o el valor de entorno.
Sin ambos, usa 1 s. Es una frecuencia solicitada, no una garantía de latencia:
si el lote demora más, el siguiente espera su finalización.
Para un ensayo se puede elegir otra base previamente preparada. El feed GTFS
se lee de transit, conservando la versión original de los vehículos existentes.

El motor contexto_v2 permanece disponible para checkpoints anteriores. Una
sesión cerrada se sustituye conservando su configuración. Los fallos inciertos
no crean sesiones adicionales. Las métricas EXPEDICIONES_PERFIL permiten revisar
cálculo, escritura, bytes de contexto, búfer y eventos tardíos.
"""



@dag(
    dag_id="ejecutar_stream_expediciones",
    description="Inicia la asignación operacional de expediciones en streaming",
    schedule=None,
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    tags=["spark", "streaming", "gtfs", "expediciones"],
    doc_md=DAG_DOC_MD,
    params={
        "expediciones_checkpoint": Param(None, type=["null", "string"], description="Vacío reutiliza la ruta registrada"),
        "migrar_checkpoint": Param(False, type="boolean"),
        "motor": Param("incremental_v3", enum=["contexto_v2", "incremental_v3"]),
        "database": Param("transit", type="string", pattern="^[a-zA-Z_][a-zA-Z0-9_]*$"),
        "trigger_segundos": Param(None, type=["null", "integer"], minimum=1, maximum=600, description="Intervalo de microbatch; vacío conserva el registrado"),
        "ventana_segundos": Param(60, type="integer", minimum=1, maximum=600),
    },
)
def ejecutar_stream_expediciones_dag():
    """Define una tarea Spark de larga duración iniciada manualmente."""

    @task.pyspark(conn_id="spark_connect_conn_id", retries=2, pool=CONTROL_POOL)
    def iniciar(spark: SparkSession, task_state_store=None) -> dict[str, object]:
        """Inicia o recupera la query y retorna sin esperar su terminación."""
        from airflow.sdk.execution_time.context import NEVER_EXPIRE

        parametros = get_current_context()["params"]
        estado = leer_estado(NOMBRE_JOB)
        checkpoint_paths = {"asignacion_expediciones": parametros["expediciones_checkpoint"] or
                            estado.get("checkpoint_paths", {}).get("asignacion_expediciones",
                                                                   "/tmp/spark-checkpoints/expediciones-incremental-v3")}
        if not checkpoint_paths["asignacion_expediciones"].startswith("/tmp/spark-checkpoints/"):
            raise ValueError("El checkpoint debe estar bajo /tmp/spark-checkpoints/")
        expediciones.CHECKPOINT_PATH = checkpoint_paths["asignacion_expediciones"]
        expediciones.CHECKPOINT_PATHS = checkpoint_paths
        configuracion = validar_configuracion({k: parametros[k] for k in ("motor", "database", "ventana_segundos")})
        anterior = validar_configuracion(estado.get("configuracion_expediciones"))
        trigger = parametros["trigger_segundos"]
        if trigger is None:
            trigger = anterior.get("trigger_segundos")
        configuracion = validar_configuracion({**configuracion, "trigger_segundos": trigger})
        if configuracion != anterior and estado.get("enabled", False):
            raise ValueError("Detenga expediciones antes de cambiar su configuración")
        if any(configuracion[k] != anterior[k] for k in ("motor", "database", "ventana_segundos")) and estado.get("checkpoint_paths"):
            if (not parametros["migrar_checkpoint"]
                    or checkpoint_paths == estado["checkpoint_paths"]):
                raise ValueError("Cambiar motor/base/ventana requiere migración y checkpoint nuevo")
        session_id = estado.get("session_id") or task_state_store.get("session_id") or session_id_fijo(NOMBRE_JOB)
        if parametros["migrar_checkpoint"]:
            if estado.get("enabled", False):
                raise RuntimeError(
                    "No se puede migrar el checkpoint mientras el job expediciones está habilitado. "
                    "Detenga primero la consulta activa."
                )
            estado = {**estado, "enabled": False, "checkpoint_paths": checkpoint_paths,
                      "configuracion_expediciones": configuracion}
            guardar_estado(NOMBRE_JOB, estado)
        else:
            validar_rutas_checkpoint(NOMBRE_JOB, estado, checkpoint_paths)
        task_state_store.set("session_id", session_id, retention=NEVER_EXPIRE)
        task_state_store.set(
            "checkpoint_paths", checkpoint_paths, retention=NEVER_EXPIRE
        )
        sesion, estado = abrir_sesion_recuperable(
            NOMBRE_JOB, {**estado, "session_id": session_id},
        )
        session_id = estado["session_id"]
        try:
            task_state_store.set("session_id", session_id, retention=NEVER_EXPIRE)
            consultas = asegurar_consultas(
                sesion, NOMBRES_CONSULTA, partial(expediciones.iniciar_stream_expediciones, configuracion=configuracion)
            )
            query_ids = sorted(str(consulta.id) for consulta in consultas.values())
            task_state_store.set("query_ids", query_ids, retention=NEVER_EXPIRE)
            guardar_estado(NOMBRE_JOB, {
                "enabled": True,
                "session_id": session_id,
                "query_ids": query_ids,
                "checkpoint_paths": checkpoint_paths,
                "configuracion_expediciones": configuracion,
            })
            LOGGER.info("Streaming alojado en Spark Connect: %s", query_ids)
            return {"session_id": session_id, "query_ids": query_ids}
        finally:
            cerrar_cliente(sesion)

    iniciar_task = iniciar()
    iniciar_task.operator.doc_md = """
La conmutación de ClickHouse se atiende durante la lectura o la escritura del
bloque. Los reintentos no cambian el reloj del lote, sus offsets ni el orden de
publicación. El plazo acotado no oculta errores SQL, datos inválidos ni permisos.

En el motor v3, cada lote verifica la versión GTFS activa sin lanzar un trabajo
Spark auxiliar; los errores y versiones ambiguas se propagan. Se reutilizan solo
los schemas estables de escritura, nunca la versión activa ni los datos del lote.

Valida motor, base, ventana y checkpoint antes de iniciar. Una configuración
distinta requiere una migración explícita con el job detenido y una ruta nueva.
Persiste motor e intervalo de microbatch para su recuperación por heartbeat.
Sin intervalo previo ni variable de entorno, el valor predeterminado es 1 s.
Cambiar únicamente `trigger_segundos` exige detener el job, pero no migrar el checkpoint.

En v3 la consulta combina GPS y ticks; escribe primero expediciones, incidencias
y respaldo de contexto anterior, y después el estado compacto. Los offsets por
vehículo impiden doble acumulación después de un fallo. Arrow conserva milisegundos.
Las retractaciones se excluyen con vw_service_runs_current.

El límite de lectura es 10.000 GPS por lote/partición. La recuperación de un
lote anterior mayor usa disco temporal y vehículos completos; no modifica su
rango de offsets ni el checkpoint. Los ticks se evalúan después de sus GPS.
Un vehículo con más de 10.000 GPS en ese lote antiguo exige revisión y no se trunca.

Reutiliza una consulta existente de la sesión o inicia la que falta y retorna
sin esperar su finalización. Cierra solo el cliente. EXPEDICIONES_PERFIL registra
tiempos y contadores agregados, sin coordenadas ni datos de pasajeros.
"""


ejecutar_stream_expediciones_dag()
