"""Detiene por RPC el stream fire-and-forget de expediciones."""

from airflow.sdk import dag, task
from pendulum import datetime
from pyspark.sql import SparkSession

from gestion_streaming_connect import detener_consultas

NOMBRE_JOB = "expediciones"
NOMBRES_CONSULTA = {"asignacion_expediciones"}
CONTROL_POOL = "spark_stream_control"
DAG_DOC_MD = """
# Detener asignación streaming de expediciones

Detiene de forma explícita la consulta remota del job de expediciones.

```text
Airflow -> sesión Spark Connect estable -> stop por RPC
                                      -> checkpoint conservado
```

El job queda deshabilitado para que el heartbeat no lo relance. Un inicio manual
posterior puede continuar desde el checkpoint existente.
"""


@dag(
    dag_id="detener_stream_expediciones",
    description="Detiene la asignación streaming conservando su checkpoint",
    schedule=None,
    start_date=datetime(2026, 1, 1),
    catchup=False,
    tags=["spark", "streaming", "gtfs", "expediciones"],
    doc_md=DAG_DOC_MD,
)
def detener_stream_expediciones_dag():
    """Expone una detención reproducible desde Airflow."""

    @task.pyspark(conn_id="spark_connect_conn_id", pool=CONTROL_POOL)
    def solicitar_detencion(spark: SparkSession) -> list[str]:
        """Se reconecta a la sesión fija y detiene sus consultas conocidas."""
        return detener_consultas(NOMBRE_JOB, NOMBRES_CONSULTA)

    detener_task = solicitar_detencion()
    detener_task.operator.doc_md = """
### Solicitar detención remota

Se reconecta mediante el `session_id` estable, marca el job como deshabilitado y
llama `stop()` sobre la consulta esperada o los identificadores persistidos.
Devuelve la lista de `query.id` que efectivamente fueron detenidos. No elimina
el checkpoint ni los datos ya escritos.
"""


detener_stream_expediciones_dag()
