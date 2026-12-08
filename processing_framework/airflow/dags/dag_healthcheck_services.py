"""
DAG para realizar healthchecks de los servicios definidos en docker-compose.yaml.
Verifica el estado de endpoints HTTP y puertos TCP expuestos por los servicios.
"""
from airflow.sdk import dag, task, task_group
from airflow.providers.standard.operators.python import PythonOperator
from pendulum import datetime
import requests
import socket


def check_http_health(url, timeout=5):
    try:
        response = requests.get(url, timeout=timeout)
        response.raise_for_status()
        return f"OK: {url} ({response.status_code if response.text == '' else response})"
    except Exception as e:
        raise Exception(f"FAILED: {url} ({e})")

def check_tcp_health(host, port, timeout=5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return f"OK: {host}:{port}"
    except Exception as e:
        raise Exception(f"FAILED: {host}:{port} ({e})")

@dag(
    dag_id="healthcheck_services",
    description="Healthcheck de servicios docker-compose",
    schedule="*/10 * * * *",
    start_date=datetime(2024, 1, 1),
    catchup=False,
    tags=["healthcheck", "infra"],
    doc_md=""" 
    ## Healthcheck de Servicios
    # Este DAG realiza healthchecks periódicos de los servicios definidos en docker-compose.yaml.
    # Verifica endpoints HTTP y puertos TCP para asegurar que los servicios estén operativos.
    El grupo Spark consulta el master y ambos workers por sus nombres Docker;
    los enlaces de navegación para el navegador se publican por localhost.
    """
)
def healthcheck_services():

    @task_group(group_id='airflow')
    def airflow_healthcheck() -> str:
        web_server = PythonOperator(
            task_id='airflow_webserver_healthcheck',
            python_callable=check_http_health,
            op_kwargs={"url": "http://airflow-api-server:8080/api/v2/monitor/health"},
            doc_md="Comprueba el endpoint de salud de Airflow API Server desde la red de Compose.",
        )
        scheduler = PythonOperator(
            task_id='airflow_scheduler_healthcheck',
            python_callable=check_http_health,
            op_kwargs={"url": "http://airflow-scheduler:8974/health"},
            doc_md="Comprueba el servidor de salud del scheduler en el mismo puerto usado por Compose.",
        )
        # scheduler = check_http_health("http://localhost:8974/health") # localexecutor
        # return f"Airflow Webserver: {web_server}, Airflow Scheduler: {scheduler}"
        return f"Airflow Webserver: {web_server}, Airflow Scheduler: {scheduler}"

    @task(doc_md="Comprueba acceso TCP al broker `kafka-broker-1:9092`; no verifica por sí solo la replicación.")
    def kafka_healthcheck():
        """Comprueba el puerto de cliente del primer broker Kafka."""
        return check_tcp_health("kafka-broker-1", 9092)

    @task()
    def prometheus_healthcheck():
        return check_http_health("http://prometheus:9090/-/healthy")

    @task()
    def grafana_healthcheck():
        return check_http_health("http://grafana:3000/api/health")

    @task()
    def loki_healthcheck():
        return check_http_health("http://loki:3100/ready")

    @task()
    def node_exporter_healthcheck():
        return check_http_health("http://node-exporter:9100/metrics")

    @task()
    def cadvisor_healthcheck():
        return check_http_health("http://cadvisor:8080/healthz")

    @task(doc_md="Comprueba el puerto PostgreSQL de los metadatos de Airflow en `airflow-postgresql:5432`.")
    def database_healthcheck():
        """Comprueba que la base de metadatos acepte conexiones TCP."""
        return check_tcp_health("airflow-postgresql", 5432)

    @task(doc_md="Comprueba que el exportador de PostgreSQL responda en `/metrics`.")
    def postgres_exporter_healthcheck():
        """Comprueba acceso al exportador de métricas de la base de Airflow."""
        return check_http_health("http://airflow-postgresql-exporter:9187/metrics")

    @task_group(group_id='spark')
    def spark_healthcheck() -> None:
        """Comprueba las interfaces web internas del master y de ambos workers."""
        @task()
        def comprobar_ui(url: str) -> str:
            """Verifica que la interfaz web indicada responda sin error HTTP."""
            return check_http_health(url)

        for name, url in [
            ("master", "http://spark-master:8088/"),
            ("worker_1", "http://spark-worker-1:8089/"),
            ("worker_2", "http://spark-worker-2:8090/"),
        ]:
            comprobar_ui.override(
                task_id=f"spark_{name}_healthcheck",
                doc_md=f"Comprueba la interfaz de **Spark {name}** mediante `{url}` "
                       "desde la red Docker. Un HTTP correcto valida acceso web; "
                       "no acredita por sí solo que un stream esté procesando eventos.",
            )(url)

    @task(doc_md="Comprueba el endpoint Prometheus del receptor de métricas StatsD de Airflow.")
    def statsd_exporter_healthcheck():
        """Comprueba acceso al exportador StatsD de Airflow."""
        return check_http_health("http://airflow-statsd-exporter:9102/metrics")

    # Llama a todas las tareas (independientes)
    airflow_healthcheck()
    kafka_healthcheck()
    prometheus_healthcheck()
    grafana_healthcheck()
    loki_healthcheck()
    node_exporter_healthcheck()
    cadvisor_healthcheck()
    database_healthcheck()
    postgres_exporter_healthcheck()
    spark_healthcheck()
    statsd_exporter_healthcheck()

healthcheck_services()
