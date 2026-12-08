"""Lanza los streams de transporte mediante Spark Connect."""

import logging
from functools import partial
from pathlib import PurePosixPath

from airflow.sdk import Param, dag, task, get_current_context
from pendulum import datetime
from pyspark.sql import SparkSession

import enriquecer_validaciones as transporte
from configuracion_transporte import (
    INTERVALOS_HISTORICOS, motor_registrado, particiones_registradas, preparar_configuracion, preparar_intervalos, preparar_motor, resolver_intervalo, validar_offsets_inicio,
)
from gestion_streaming_connect import (
    abrir_sesion_recuperable,
    asegurar_consultas,
    cerrar_cliente,
    guardar_estado,
    leer_estado,
    session_id_fijo,
)


LOGGER = logging.getLogger(__name__)
NOMBRE_JOB = "transporte"
NOMBRES_CONSULTA = {"ubicaciones_clickhouse", "validaciones_clickhouse"}
CONTROL_POOL = "spark_stream_control"
DAG_DOC_MD = """
Ante cortes transitorios de ClickHouse, el lector GTFS espera la conmutación
sin reutilizar una versión antigua. El conector de la imagen reintenta el mismo
bloque Arrow con deduplicación asíncrona; no vuelve a ejecutar todo el DataFrame.
Los reintentos son acotados y los errores de datos/permisos se propagan.

`motor_validaciones=directo` procesa eventos con coordenadas, ruta y agencia
en el propio mensaje. `datetime` es el único instante del evento y su ubicación;
la edad se guarda como cero por compatibilidad, no como antigüedad medida.
No consume GPS para enriquecer ni mantiene
estado de join. El contexto ausente o inválido queda nulo; no se descarta el evento.
Es el motor predeterminado para instalaciones nuevas. Migrar un checkpoint histórico requiere una acción explícita.

Cada callback registra `PERFIL_TRANSPORTE` y etiqueta sus jobs por flujo y lote.
El tiempo de `append` incluye cálculo y escritura; no representa únicamente
ClickHouse. El checkpoint se mide con el progreso de la consulta, fuera del callback.

`motor_validaciones=asof_v2` es experimental: busca el GPS previo con índices
por vehículo, agrupando accesos al estado en ocho grupos fijos, y
publica mejoras cuando llegan posiciones atrasadas. Conserva la ventana de 60 s
y el mínimo de los watermarks de ambas fuentes. La ausencia se publica al vencer
el watermark. Los checkpoints históricos conservan su motor; no hay migración automática. Cambiar motor exige job detenido,
migración explícita y checkpoint nuevo; el heartbeat conserva la elección.

Los parámetros `gps_trigger_milisegundos` y `validaciones_trigger_milisegundos`
permiten intervalos inferiores a un segundo. Para cada consulta se acepta una
sola unidad explícita: segundos o milisegundos; indicar ambas se rechaza.
Los valores nulos conservan el intervalo registrado. El heartbeat recupera la
misma cadena de duración. Cambiar el trigger exige detener el job, pero no
requiere un checkpoint nuevo.

Los disparadores de GPS y validaciones se configuran por separado mediante
`gps_trigger_segundos` y `validaciones_trigger_segundos`. Se guardan en el estado
de Airflow para reintentos y recuperación. Sin configuración previa, el perfil
es GPS y validaciones 250 ms, elegido mediante pruebas en SSD; expediciones
mantiene su intervalo independiente. El trigger no garantiza esa latencia:
si un lote tarda más, el siguiente comienza cuando termina el anterior.
Los parámetros nulos reutilizan valores registrados. Un job antiguo activo sin
intervalos registrados conserva 5 s. Para cambiar intervalos detenga el job;
no necesita otro checkpoint si solo cambia el disparador.

Si Spark confirma `INVALID_HANDLE.SESSION_CLOSED`, registra otra sesión antes
de iniciar y recupera los mismos checkpoints. Otros errores se propagan.

# Iniciar streams de posiciones y validaciones

Las escrituras usan Arrow explícitamente: conservan milisegundos UTC en
`DateTime64(3)`, incluidos los cierres nulos. La precisión menor a un milisegundo
se descarta conforme al esquema; no se recuperan fracciones históricas perdidas.

Inicia dos consultas Structured Streaming alojadas en una sesión persistente de
Spark Connect y permite que el task de Airflow termine inmediatamente.
El callback de validaciones usa una sola acción de escritura por lote: evita
recalcular el join mediante comprobaciones previas de vacío. No cambia el
watermark. En el motor `join`, la selección por identidad Kafka devuelve una fila por offset;
no ejecuta otra deduplicación posterior. La ventana de selección incluye el
vehículo junto con la identidad Kafka para reutilizar el particionado del join;
conserva la tolerancia GPS de 60 segundos y la elección del más reciente.
El motor `asof_v2` ya entrega una mejora por offset y lote, por lo que omite
esa selección por ventana antes de escribir.
GPS conserva cada offset recibido sin
una agregación adicional. Esto no sustituye la idempotencia entre reintentos.
La versión GTFS se consulta por HTTP en cada lote GPS y de validaciones directas usando el endpoint y
las credenciales del catálogo Spark. No se cachea la versión activa: se exige
exactamente una y se detectan cambios sin un trabajo distribuido auxiliar.
`particiones_validaciones` permite aplicar el perfil de 8 particiones probado
con 100 vehículos/1 s a un checkpoint nuevo; conserva 200 por defecto para el checkpoint
histórico. GPS conserva la configuración de su sesión. El número elegido se
guarda para reintentos y heartbeat. Los parámetros nulos reutilizan el estado
registrado; en una instalación nueva se usan las rutas configuradas y ocho particiones.
Cambiarlo sobre la misma ruta se rechaza,
incluso con `migrar_checkpoint=true`.

`offsets_inicio` admite tres JSON Kafka explícitos: `gps`, `validaciones` y
`gps_join`. El tercero permite reconstruir la ventana sin volver a insertar
GPS históricos. Se guardan para recuperación; con checkpoint existente Spark
continúa desde sus offsets confirmados. La pérdida por retención falla de forma
explícita (`failOnDataLoss=true`).

Una migración de ruta no copia offsets ni el estado del join: requiere planificar
el corte y la reconstrucción temporal antes de activar productores. Las pruebas
con 8 o 16 particiones no autorizan a reutilizar un checkpoint de otro particionado.

```text
Kafka GPS ----------> ubicaciones_clickhouse ----> ClickHouse
Kafka validaciones -> contexto recibido --------> validaciones_clickhouse
```

El diagrama corresponde al motor directo operativo. El join GPS queda únicamente
para checkpoints históricos y diagnósticos explícitos. La simulación habitual
usa producer-flota de Compose, compartido con la evaluación; no cambia este DAG.

Los identificadores de sesión, consultas y rutas de checkpoint se persisten en
Airflow para evitar duplicados en reintentos. Una diferencia de rutas bloquea el
inicio hasta realizar una migración explícita. El heartbeat mantiene las
consultas y las recupera desde sus checkpoints si dejan de estar activas.
"""


@dag(
    dag_id="ejecutar_stream_transporte",
    description="Inicia los streams Kafka de transporte en Spark Connect",
    schedule=None,
    start_date=datetime(2024, 1, 1),
    catchup=False,
    max_active_runs=1,
    tags=["spark", "streaming", "transporte"],
    doc_md=DAG_DOC_MD,
    params={
        "gps_checkpoint": Param(None, type=["null", "string"]),
        "validaciones_checkpoint": Param(None, type=["null", "string"]),
        "migrar_checkpoint": Param(False, type="boolean"),
        "offsets_inicio": Param(None, type=["null", "object"]),
        "particiones_validaciones": Param(None, type=["null", "integer"], minimum=1),
        "motor_validaciones": Param(None, type=["null", "string"], enum=[None, "join", "asof_v2", "directo"]),
        "gps_trigger_milisegundos": Param(None, type=["null", "integer"], minimum=1),
        "validaciones_trigger_milisegundos": Param(None, type=["null", "integer"], minimum=1),
        "gps_trigger_segundos": Param(None, type=["null", "integer"], minimum=1),
        "validaciones_trigger_segundos": Param(None, type=["null", "integer"], minimum=1),
    },
)
def ejecutar_stream_transporte():
    """Define la tarea manual para iniciar el stream desde la UI de Airflow."""

    @task.pyspark(conn_id="spark_connect_conn_id", retries=2, pool=CONTROL_POOL)
    def iniciar(spark: SparkSession, task_state_store=None) -> dict[str, object]:
        """Inicia o recupera las queries y retorna sin bloquear Airflow."""
        from airflow.sdk.execution_time.context import NEVER_EXPIRE

        parametros = get_current_context()["params"]
        estado = leer_estado(NOMBRE_JOB)
        registradas = {
            nombre: str(PurePosixPath(ruta))
            for nombre, ruta in estado.get("checkpoint_paths", transporte.CHECKPOINT_PATHS).items()
        }
        checkpoint_paths = {
            "ubicaciones_clickhouse": parametros["gps_checkpoint"] or registradas["ubicaciones_clickhouse"],
            "validaciones_clickhouse": parametros["validaciones_checkpoint"] or registradas["validaciones_clickhouse"],
        }
        checkpoint_paths = {nombre: str(PurePosixPath(ruta)) for nombre, ruta in checkpoint_paths.items()}
        offsets = validar_offsets_inicio(
            parametros.get("offsets_inicio") if parametros.get("offsets_inicio") is not None
            else estado.get("starting_offsets", {})
        )
        if offsets != estado.get("starting_offsets", {}) and estado.get("checkpoint_paths"):
            if not parametros["migrar_checkpoint"] or estado.get("enabled"):
                raise ValueError("Cambiar offsets de inicio requiere migración con el job detenido")
            if any(checkpoint_paths[n] == registradas[n] for n in checkpoint_paths):
                raise ValueError("Cambiar el corte requiere nuevos checkpoints de ambas salidas")
        if any(not path.startswith("/tmp/spark-checkpoints/") for path in checkpoint_paths.values()):
            raise ValueError("Los checkpoints deben estar bajo /tmp/spark-checkpoints/")
        transporte.GPS_CHECKPOINT_PATH = checkpoint_paths["ubicaciones_clickhouse"]
        transporte.CHECKPOINT_PATH = checkpoint_paths["validaciones_clickhouse"]
        transporte.CHECKPOINT_PATHS = checkpoint_paths
        session_id = estado.get("session_id") or task_state_store.get("session_id") or session_id_fijo(NOMBRE_JOB)
        estado = preparar_motor(estado, parametros["motor_validaciones"] or motor_registrado(estado),
                                checkpoint_paths, parametros["migrar_checkpoint"])
        estado = preparar_configuracion(
            estado, checkpoint_paths, parametros["particiones_validaciones"] or particiones_registradas(estado),
            parametros["migrar_checkpoint"],
        )
        estado = {**estado, "starting_offsets": offsets}
        predeterminados = INTERVALOS_HISTORICOS if estado.get("enabled") else transporte.TRIGGER_INTERVALS
        intervalos = dict(estado.get("trigger_intervals", predeterminados))
        for consulta, prefijo in (
            ("ubicaciones_clickhouse", "gps"),
            ("validaciones_clickhouse", "validaciones"),
        ):
            intervalos[consulta] = resolver_intervalo(
                segundos=parametros[f"{prefijo}_trigger_segundos"],
                milisegundos=parametros[f"{prefijo}_trigger_milisegundos"],
                actual=intervalos[consulta],
            )
        estado = preparar_intervalos(estado, intervalos)
        # Registrar antes de iniciar: un reintento debe usar el mismo contrato.
        guardar_estado(NOMBRE_JOB, estado)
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
                sesion, NOMBRES_CONSULTA, partial(
                    transporte.iniciar_stream_transporte,
                    particiones_validaciones=estado["validation_partitions"],
                    offsets_inicio=offsets,
                    intervalos=estado["trigger_intervals"],
                    motor_validaciones=estado["validation_engine"],
                )
            )
            query_ids = sorted(str(consulta.id) for consulta in consultas.values())
            task_state_store.set("query_ids", query_ids, retention=NEVER_EXPIRE)
            guardar_estado(NOMBRE_JOB, {
                **estado,
                "enabled": True,
                "session_id": session_id,
                "query_ids": query_ids,
                "checkpoint_paths": checkpoint_paths,
            })
            LOGGER.info("Streaming alojado en Spark Connect: %s", query_ids)
            return {"session_id": session_id, "query_ids": query_ids}
        finally:
            cerrar_cliente(sesion)

    iniciar_task = iniciar()
    iniciar_task.operator.doc_md = """
Las lecturas GTFS toleran cortes de red acotados. Las escrituras usan el conector
corregido de la imagen Spark: conserva el bloque serializado durante el reintento
y habilita su deduplicación. Si se agota el margen, el error sigue siendo visible
y Airflow conserva la recuperación desde checkpoint como respaldo.

Las consultas registran tiempos del callback y etiquetas `perfil:flujo:lote`
para correlacionar sus jobs con las etapas de Spark, sin acciones adicionales.

Registra `validation_engine`, incluido `directo` para contexto recibido en origen. Cambiar entre `join`, `asof_v2` y `directo` exige detener el
job y elegir un checkpoint nuevo; no interpreta estado de un operador como otro.

Registra `trigger_intervals` por consulta junto con particiones y checkpoints.
Sin intervalos registrados ni variables de entorno, usa 250 ms para ambos flujos.
También admite `gps_trigger_milisegundos` y `validaciones_trigger_milisegundos`.
No se pueden especificar ambas unidades para una misma consulta. Los intervalos
se guardan antes de iniciar y se conservan al recuperar con heartbeat.

Los parámetros `gps_trigger_segundos` y `validaciones_trigger_segundos` permiten
ajustarlos cuando el job está detenido, sin migrar el checkpoint. El heartbeat
debe recuperar exactamente los intervalos registrados, no los valores por defecto.

Una sesión confirmada cerrada se sustituye conservando checkpoints y configuración.
Se actualiza el UUID compartido antes de iniciar y el del task antes de retornar.
Los fallos de red no provocan sustitución de sesión.

La persistencia usa Arrow para evitar el formato JSON sin decimales del conector.
No reconstruye las fechas ya truncadas. Registra `validation_partitions` junto
con las rutas; cambiar particiones exige otro checkpoint y migración explícita.
El perfil de 100 vehículos/1 s probado es 8; el checkpoint histórico mantiene 200. Parámetros nulos
reutilizan configuración y corte registrados. `offsets_inicio` solo interviene
al crear el checkpoint; no desplaza offsets de un checkpoint existente. La configuración
SQL de la sesión se restaura después de iniciar la query de validaciones.

### Iniciar o recuperar ambos streams

Se reconecta a la sesión fija del job `transporte`, reutiliza las consultas
activas e inicia solamente las faltantes. Guarda `session_id`, `query_ids` y
`checkpoint_paths`; rechaza cambios silenciosos de ruta, habilita la recuperación
automática, cierra solo el canal gRPC del cliente y retorna. Nunca llama a
`awaitTermination()`. El sink de validaciones consume cada lote con una única
acción; un lote vacío se escribe sin filas y permite confirmar el progreso.
Seleccionar la primera fila por identidad Kafka evita una deduplicación extra;
dos mensajes con igual UUID y distinto offset se conservan por separado.
GPS no agrega una deduplicación a su lectura Kafka, que no multiplica filas.
Escribe con una sola acción `append`, sin ejecutar antes `isEmpty()`; el conector
Arrow admite lotes vacíos. La versión GTFS se consulta antes de escribir.
Cada lote no vacío consulta directamente la versión GTFS activa en ClickHouse;
un error o más de una versión activa detienen la escritura, sin reutilizar un
valor anterior. No cambia el endpoint ni la autenticación del catálogo.
"""


ejecutar_stream_transporte()
