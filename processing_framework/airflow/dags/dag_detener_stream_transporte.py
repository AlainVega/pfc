"""Detiene por RPC los streams fire-and-forget de transporte."""

import logging

from airflow.sdk import dag, task
from pendulum import datetime
from pyspark.sql import SparkSession

from gestion_streaming_connect import detener_consultas


LOGGER = logging.getLogger(__name__)
NOMBRE_JOB = "transporte"
NOMBRES_CONSULTA = {"ubicaciones_clickhouse", "validaciones_clickhouse"}
CONTROL_POOL = "spark_stream_control"
DAG_DOC_MD = """
# Detener streams de posiciones y validaciones

Detiene por RPC las consultas remotas del job `transporte` y deshabilita su
recuperación automática.

```text
Airflow -> sesión Spark Connect estable -> stop ubicaciones
                                      +-> stop validaciones
                                      +-> conservar checkpoints
```

No elimina offsets, checkpoints ni filas de ClickHouse.
"""


@dag(
    dag_id="detener_stream_transporte",
    description="Detiene de forma cooperativa los streams de transporte",
    schedule=None,
    start_date=datetime(2024, 1, 1),
    catchup=False,
    tags=["spark", "streaming", "operaciones", "transporte"],
    doc_md=DAG_DOC_MD,
)
def detener_stream_transporte():
    """Define la tarea manual de parada desde la UI de Airflow."""

    @task.pyspark(conn_id="spark_connect_conn_id", pool=CONTROL_POOL)
    def solicitar_detencion(spark: SparkSession) -> list[str]:
        """Se reconecta a la sesión fija y detiene sus consultas conocidas."""
        detenidas = detener_consultas(NOMBRE_JOB, NOMBRES_CONSULTA)
        LOGGER.info("Consultas detenidas: %s", detenidas)
        return detenidas

    detener_task = solicitar_detencion()
    detener_task.operator.doc_md = """
### Detener las consultas de transporte

Busca por nombre y por los `query.id` persistidos las consultas de posiciones y
validaciones, marca el job como deshabilitado y ejecuta `stop()` sobre cada una.
Devuelve los identificadores detenidos y conserva ambos checkpoints.
"""


detener_stream_transporte()
