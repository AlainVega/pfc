"""Carga conductores simulados para las agencias del GTFS activo."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from airflow.providers.clickhousedb.hooks.clickhouse import ClickHouseHook
from airflow.sdk import dag, get_current_context, task


LOGGER = logging.getLogger(__name__)
CLICKHOUSE_CONN_ID = "clickhouse_conn_id2"
CLICKHOUSE_DATABASE = "transit"
CONDUCTORES_POR_AGENCIA_PREDETERMINADOS = 20

DAG_DOC_MD = """
# Padrón inicial de conductores simulados

```text
feed_info (versión activa)
              |
              v
agency (empresas del feed)
              |
              v
generar IDs deterministas
              |
              v
ref_drivers (solo filas nuevas)
```

El DAG está diseñado para ejecutarse manualmente una vez. Los conductores son
ficticios y no contienen datos personales. El `agency_id` se toma de
`transit.agency.agency_id`.
"""


@dag(
    dag_id="poblar_ref_drivers",
    description="Genera y carga conductores simulados desde el GTFS activo",
    schedule=None,
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    tags=["referencias", "conductores", "simulacion"],
    params={
        "conductores_por_agencia": CONDUCTORES_POR_AGENCIA_PREDETERMINADOS,
    },
    doc_md=DAG_DOC_MD,
)
def poblar_ref_drivers():
    """Define la carga manual e idempotente de conductores simulados."""

    @task()
    def generar_y_cargar() -> dict[str, int | str]:
        """Lee las agencias activas y agrega conductores simulados faltantes."""
        contexto = get_current_context()
        conductores_por_agencia = int(
            contexto["params"].get(
                "conductores_por_agencia",
                CONDUCTORES_POR_AGENCIA_PREDETERMINADOS,
            )
        )
        if conductores_por_agencia < 1:
            raise ValueError("conductores_por_agencia debe ser mayor o igual que 1")
        hook = ClickHouseHook(clickhouse_conn_id=CLICKHOUSE_CONN_ID)

        feed_rows = hook.get_records(
            f"SELECT feed_version FROM {CLICKHOUSE_DATABASE}.feed_info FINAL "
            "WHERE is_active ORDER BY loaded_at DESC LIMIT 2"
        )
        if len(feed_rows) != 1:
            raise RuntimeError(
                "Se requiere exactamente una feed_version activa para cargar "
                "los conductores"
            )
        feed_version = str(feed_rows[0][0])

        agency_rows = hook.get_records(
            f"SELECT DISTINCT agency_id FROM {CLICKHOUSE_DATABASE}.agency "
            "WHERE feed_version = %(feed_version)s AND agency_id != '' "
            "ORDER BY agency_id",
            parameters={"feed_version": feed_version},
        )
        if not agency_rows:
            raise RuntimeError(
                f"La versión GTFS activa {feed_version!r} no contiene agencias"
            )

        existing_rows = hook.get_records(
            f"SELECT driver_id FROM {CLICKHOUSE_DATABASE}.ref_drivers FINAL"
        )
        existing_ids = {str(row[0]) for row in existing_rows}
        now = datetime.now(timezone.utc)
        rows = []
        for agency_row in agency_rows:
            agency_id = str(agency_row[0])
            for number in range(1, conductores_por_agencia + 1):
                driver_id = f"SIM-DRIVER-{agency_id}-{number:03d}"
                if driver_id in existing_ids:
                    continue
                rows.append(
                    (
                        driver_id,
                        agency_id,
                        f"Conductor simulado {agency_id}-{number:03d}",
                        True,
                        now,
                    )
                )

        if rows:
            hook.bulk_insert_rows(
                table=f"{CLICKHOUSE_DATABASE}.ref_drivers",
                rows=rows,
                column_names=[
                    "driver_id",
                    "agency_id",
                    "display_name",
                    "active",
                    "updated_at",
                ],
            )
        LOGGER.info(
            "Feed activa=%s; agencias=%d; conductores nuevos=%d",
            feed_version,
            len(agency_rows),
            len(rows),
        )
        return {
            "feed_version": feed_version,
            "agencies": len(agency_rows),
            "drivers_per_agency": conductores_por_agencia,
            "drivers_inserted": len(rows),
        }

    carga = generar_y_cargar()
    carga.operator.doc_md = """
### Generar y cargar conductores

Consulta la única versión GTFS activa, obtiene sus `agency_id` y genera la
cantidad de conductores indicada por el parámetro `conductores_por_agencia`
(20 por defecto). La tarea omite identificadores ya presentes en
`transit.ref_drivers`, por lo que puede reintentarse sin duplicar el padrón.
"""


poblar_ref_drivers()
