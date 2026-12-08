"""Carga vehículos simulados para las agencias del GTFS activo."""

from __future__ import annotations

import logging
import random
from datetime import datetime, timezone

from airflow.providers.clickhousedb.hooks.clickhouse import ClickHouseHook
from airflow.sdk import dag, get_current_context, task


LOGGER = logging.getLogger(__name__)
CLICKHOUSE_CONN_ID = "clickhouse_conn_id2"
CLICKHOUSE_DATABASE = "transit"
VEHICULOS_POR_AGENCIA_PREDETERMINADOS = 20
SEMILLA_PREDETERMINADA = 42

DAG_DOC_MD = """
# Padrón inicial de vehículos simulados

```text
feed_info (versión activa)
              |
              v
agency (empresas del feed)
              |
              v
generar IDs y atributos reproducibles
              |
              v
ref_vehicles (solo filas nuevas)
```

El DAG está diseñado para ejecutarse manualmente una vez. Los vehículos son
ficticios y no contienen matrículas reales. El `agency_id` se toma de
`transit.agency.agency_id`; la identidad no depende de una línea.
"""


@dag(
    dag_id="poblar_ref_vehicles",
    description="Genera y carga vehículos simulados desde el GTFS activo",
    schedule=None,
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    tags=["referencias", "vehiculos", "simulacion"],
    params={
        "vehiculos_por_agencia": VEHICULOS_POR_AGENCIA_PREDETERMINADOS,
        "semilla": SEMILLA_PREDETERMINADA,
    },
    doc_md=DAG_DOC_MD,
)
def poblar_ref_vehicles():
    """Define la carga manual e idempotente de vehículos simulados."""

    @task()
    def generar_y_cargar() -> dict[str, int | str]:
        """Lee las agencias activas y agrega vehículos simulados faltantes."""
        contexto = get_current_context()
        parametros = contexto["params"]
        vehiculos_por_agencia = int(
            parametros.get(
                "vehiculos_por_agencia",
                VEHICULOS_POR_AGENCIA_PREDETERMINADOS,
            )
        )
        semilla = int(parametros.get("semilla", SEMILLA_PREDETERMINADA))
        if vehiculos_por_agencia < 1:
            raise ValueError("vehiculos_por_agencia debe ser mayor o igual que 1")

        hook = ClickHouseHook(clickhouse_conn_id=CLICKHOUSE_CONN_ID)
        feed_rows = hook.get_records(
            f"SELECT feed_version FROM {CLICKHOUSE_DATABASE}.feed_info FINAL "
            "WHERE is_active ORDER BY loaded_at DESC LIMIT 2"
        )
        if len(feed_rows) != 1:
            raise RuntimeError(
                "Se requiere exactamente una feed_version activa para cargar "
                "los vehículos"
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
            f"SELECT vehicle_id FROM {CLICKHOUSE_DATABASE}.ref_vehicles FINAL"
        )
        existing_ids = {str(row[0]) for row in existing_rows}
        generador = random.Random(semilla)
        now = datetime.now(timezone.utc)
        rows = []
        for agency_row in agency_rows:
            agency_id = str(agency_row[0])
            for number in range(1, vehiculos_por_agencia + 1):
                vehicle_id = f"{agency_id}_V{number:04d}"
                propulsion_type = generador.choices(
                    ["combustion", "electrico", "hibrido"],
                    weights=[70, 15, 15],
                    k=1,
                )[0]
                service_class = (
                    "diferencial"
                    if propulsion_type != "combustion"
                    else generador.choice(["comun", "diferencial"])
                )
                capacity = generador.randint(20, 45)
                if vehicle_id in existing_ids:
                    continue
                rows.append(
                    (
                        vehicle_id,
                        agency_id,
                        f"Bus simulado {number:04d}",
                        None,
                        propulsion_type,
                        service_class,
                        None,
                        capacity,
                        None,
                        True,
                        now,
                    )
                )

        if rows:
            hook.bulk_insert_rows(
                table=f"{CLICKHOUSE_DATABASE}.ref_vehicles",
                rows=rows,
                column_names=[
                    "vehicle_id",
                    "agency_id",
                    "label",
                    "license_plate",
                    "propulsion_type",
                    "service_class",
                    "model",
                    "capacity",
                    "wheelchair_accessible",
                    "active",
                    "updated_at",
                ],
            )
        LOGGER.info(
            "Feed activa=%s; agencias=%d; vehículos nuevos=%d; por agencia=%d; "
            "semilla=%d",
            feed_version,
            len(agency_rows),
            len(rows),
            vehiculos_por_agencia,
            semilla,
        )
        return {
            "feed_version": feed_version,
            "agencies": len(agency_rows),
            "vehicles_per_agency": vehiculos_por_agencia,
            "vehicles_inserted": len(rows),
        }

    carga = generar_y_cargar()
    carga.operator.doc_md = """
### Generar y cargar vehículos

Consulta la única versión GTFS activa, obtiene sus `agency_id` y genera la
cantidad indicada por `vehiculos_por_agencia` (20 por defecto). La semilla
`semilla` controla la asignación reproducible de propulsión, clase y capacidad.
La tarea omite identificadores ya presentes en `transit.ref_vehicles`.
"""


poblar_ref_vehicles()
