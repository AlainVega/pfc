"""Descarga, valida estructuralmente y carga una versión GTFS en ClickHouse."""

import csv
import hashlib
import logging
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from airflow.providers.clickhousedb.hooks.clickhouse import ClickHouseHook
from airflow.sdk import Variable, dag, task

log = logging.getLogger(__name__)

GTFS_URL = "http://producer-gtfs:80/gtfs-st.zip"
CLICKHOUSE_CONN_ID = "clickhouse_conn_id2"
CLICKHOUSE_DATABASE = "transit"
CLICKHOUSE_DDL_PATH = "/opt/airflow/clickhouse/001_tablas_base.sql"
DOWNLOAD_DIR = "/tmp/gtfs_downloads"
EXTRACT_DIR = "/tmp/gtfs_extracted"
INSERT_BATCH_SIZE = 10_000

GTFS_SCHEMA = {
    "agency": [
        "agency_id", "agency_name", "agency_url", "agency_timezone",
        "agency_lang", "agency_phone", "agency_fare_url", "agency_email",
        "cemv_support",
    ],
    "routes": [
        "route_id", "agency_id", "route_short_name", "route_long_name",
        "route_desc", "route_type", "route_url", "route_color",
        "route_text_color", "route_sort_order", "continuous_pickup",
        "continuous_drop_off", "network_id", "cemv_support",
    ],
    "stops": [
        "stop_id", "stop_name", "stop_lat", "stop_lon", "stop_code",
        "tts_stop_name", "stop_desc", "zone_id", "stop_url",
        "location_type", "parent_station", "stop_timezone",
        "wheelchair_boarding", "level_id", "platform_code", "stop_access",
    ],
    "trips": [
        "route_id", "service_id", "trip_id", "trip_headsign",
        "trip_short_name", "direction_id", "block_id", "shape_id",
        "wheelchair_accessible", "bikes_allowed", "cars_allowed",
        "safe_duration_factor", "safe_duration_offset",
    ],
    "stop_times": [
        "trip_id", "arrival_time", "departure_time", "stop_id",
        "location_group_id", "location_id", "stop_sequence", "stop_headsign",
        "start_pickup_drop_off_window", "end_pickup_drop_off_window",
        "pickup_type", "drop_off_type", "continuous_pickup",
        "continuous_drop_off", "shape_dist_traveled", "timepoint",
        "pickup_booking_rule_id", "drop_off_booking_rule_id",
    ],
    "calendar": [
        "service_id", "monday", "tuesday", "wednesday", "thursday",
        "friday", "saturday", "sunday", "start_date", "end_date",
    ],
    "calendar_dates": ["service_id", "date", "exception_type"],
    "shapes": [
        "shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence",
        "shape_dist_traveled",
    ],
    "frequencies": [
        "trip_id", "start_time", "end_time", "headway_secs", "exact_times",
    ],
}

FEED_INFO_COLUMNS = [
    "feed_publisher_name", "feed_publisher_url", "feed_lang", "default_lang",
    "feed_start_date", "feed_end_date", "feed_version",
    "feed_contact_email", "feed_contact_url", "source_sha256", "loaded_at",
    "is_active",
]

INTEGER_COLUMNS = {
    "bikes_allowed", "cars_allowed", "cemv_support", "continuous_drop_off",
    "continuous_pickup", "direction_id", "drop_off_type", "exact_times",
    "exception_type", "friday", "headway_secs", "location_type", "monday",
    "pickup_type", "route_sort_order", "route_type", "saturday", "stop_access",
    "stop_sequence", "sunday", "thursday", "timepoint", "tuesday",
    "wednesday", "wheelchair_accessible", "wheelchair_boarding",
}
FLOAT_COLUMNS = {
    "safe_duration_factor", "safe_duration_offset", "shape_dist_traveled",
    "shape_pt_lat", "shape_pt_lon", "stop_lat", "stop_lon",
}
DATE_COLUMNS = {"date", "end_date", "feed_end_date", "feed_start_date", "start_date"}
DAG_DOC_MD = """
En `transit` replicado, la carga GTFS confirma cada bloque en ambos nodos antes
de publicar el feed; requiere los dos disponibles. Es una política batch
independiente de la confirmación local de los streams. Para publicar una nueva
versión, detener previamente transporte y expediciones.

# Ingestar GTFS Schedule

Descarga el ZIP publicado por la API GTFS, prepara el esquema versionado y carga
una nueva versión en ClickHouse de forma controlada.

```text
crear tablas -----------+
                       +--> cargar versión en ClickHouse --> activar feed
descargar y extraer ZIP +
```

La huella SHA-256 evita insertar dos veces el mismo contenido. Una versión nueva
se activa únicamente después de cargar sus tablas. Antes de publicar, un fallo
revierte las filas incompletas; si la publicación es incierta, se conservan para
revisarlas. Este DAG sí descarga el ZIP porque es
el punto de ingestión; los asignadores de expediciones leen luego las tablas.
"""


def _convert_value(column: str, value: str):
    if value == "" or value is None:
        return None
    if column in INTEGER_COLUMNS:
        return int(value)
    if column in FLOAT_COLUMNS:
        return float(value)
    if column in DATE_COLUMNS:
        return datetime.strptime(value, "%Y%m%d").date()
    return value


def _read_feed_info(extract_dir: str) -> dict:
    path = Path(extract_dir) / "feed_info.txt"
    if not path.exists():
        raise FileNotFoundError("El ZIP GTFS no contiene feed_info.txt")

    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))

    if len(rows) != 1:
        raise ValueError("feed_info.txt debe contener exactamente una fila")
    return rows[0]


@dag(
    dag_id="gtfs_schedule_load",
    description="Descarga el GTFS Schedule y lo carga directamente en ClickHouse",
    start_date=datetime(2026, 1, 1),
    schedule=None,
    catchup=False,
    max_active_runs=1,
    default_args={
        "retries": 2,
        "retry_delay": timedelta(minutes=5),
    },
    tags=["gtfs", "ingestion", "clickhouse"],
    doc_md=DAG_DOC_MD,
)
def gtfs_schedule_load():
    """Define la ingestión manual y versionada del GTFS Schedule."""

    @task()
    def create_tables() -> None:
        """Prepara tablas, vistas de validaciones únicas y estado de expediciones."""
        hook = ClickHouseHook(clickhouse_conn_id=CLICKHOUSE_CONN_ID)
        replicada = hook.get_records(
            "SELECT engine FROM system.databases WHERE name = 'transit'"
        ) == [('Replicated',)]
        ddl_root = Path(CLICKHOUSE_DDL_PATH).parent
        ddl_names = (
            Path(CLICKHOUSE_DDL_PATH).name,
            '003_vistas_operativas.sql',
            '004_vistas_integracion_gtfs.sql',
            '005_expediciones.sql',
            '006_estado_expediciones.sql',
            '007_expediciones_incrementales.sql',
        )
        for name in ddl_names:
            if name == '005_expediciones.sql':
                tipos = hook.get_records(
                    "SELECT type FROM system.columns WHERE database = 'transit' "
                    "AND table = 'service_runs' AND name = 'ended_at'"
                )
                if tipos and not tipos[0][0].startswith('Nullable('):
                    hook.run("ALTER TABLE transit.service_runs DROP CONSTRAINT valid_interval")
                    hook.run(
                        "ALTER TABLE transit.service_runs MODIFY COLUMN ended_at "
                        "Nullable(DateTime64(3, 'UTC'))"
                    )
                    hook.run(
                        "ALTER TABLE transit.service_runs ADD CONSTRAINT valid_interval "
                        "CHECK ended_at IS NULL OR ended_at > started_at"
                    )
                    log.info("Se migró service_runs para admitir expediciones abiertas")
            ddl_path = ddl_root / name
            if not ddl_path.exists():
                raise FileNotFoundError(f"No se encontró el archivo DDL: {ddl_path}")
            statements = hook.split_sql_string(ddl_path.read_text(encoding='utf-8'), strip_semicolon=True)
            for statement in statements:
                # Replicated propaga DDL; el motor de tabla propaga los datos.
                if replicada:
                    statement = re.sub(r'\bENGINE\s*=\s*(ReplacingMergeTree|MergeTree)\b',
                                       r'ENGINE = Replicated\1', statement)
                hook.run(statement)
            log.info("Se ejecutaron %d sentencias de %s", len(statements), name)

    @task()
    def download_gtfs() -> dict:
        """Descarga y extrae el ZIP, y devuelve su ruta y huella SHA-256."""
        download_dir = Path(DOWNLOAD_DIR)
        zip_path = download_dir / "gtfs-st.zip"

        download_dir.mkdir(parents=True, exist_ok=True)

        log.info("Descargando GTFS desde %s", GTFS_URL)
        with requests.get(GTFS_URL, timeout=30, stream=True) as response:
            response.raise_for_status()
            sha256 = hashlib.sha256()
            with zip_path.open("wb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        file.write(chunk)
                        sha256.update(chunk)

        source_sha256 = sha256.hexdigest()
        extract_dir = Path(EXTRACT_DIR) / source_sha256
        extract_dir.mkdir(parents=True, exist_ok=True)

        with zipfile.ZipFile(zip_path) as archive:
            destination = extract_dir.resolve()
            for member in archive.infolist():
                member_path = (destination / member.filename).resolve()
                if destination not in member_path.parents and member_path != destination:
                    raise ValueError(f"Ruta insegura dentro del ZIP: {member.filename}")
            archive.extractall(extract_dir)
            log.info("Archivos extraídos: %s", sorted(archive.namelist()))

        return {
            "extract_dir": str(extract_dir),
            "source_sha256": source_sha256,
        }

    @task()
    def load_to_clickhouse(gtfs: dict) -> None:
        """Publica GTFS después de confirmar sus tablas en las dos réplicas."""
        hook = ClickHouseHook(clickhouse_conn_id=CLICKHOUSE_CONN_ID)
        replicada = hook.get_records(
            "SELECT engine FROM system.databases WHERE name = 'transit'"
        ) == [('Replicated',)]
        if replicada:
            # Solo la carga batch necesita ambas copias antes de publicar el
            # feed; los streams conservan confirmación local. No cambia el
            # ajuste global del servidor ni se bloquean los flujos en vivo.
            hook = ClickHouseHook(clickhouse_conn_id=CLICKHOUSE_CONN_ID,
                                 session_settings={'insert_quorum': 2, 'insert_quorum_timeout': 30000,
                                                   'async_insert': 0})
        mutation_sync = 2 if replicada else 1
        feed_info = _read_feed_info(gtfs["extract_dir"])
        source_sha256 = gtfs["source_sha256"]
        feed_version = feed_info.get("feed_version") or source_sha256[:16]

        existing_hash = hook.get_records(
            f"SELECT toString(source_sha256) FROM {CLICKHOUSE_DATABASE}.feed_info FINAL "
            "WHERE feed_version = %(feed_version)s LIMIT 1",
            parameters={"feed_version": feed_version},
        )
        if existing_hash:
            if existing_hash[0][0] == source_sha256:
                active = hook.get_records(
                    f"SELECT uniqExact(feed_version) FROM {CLICKHOUSE_DATABASE}.feed_info FINAL WHERE is_active"
                )
                if not active or active[0][0] != 1:
                    raise RuntimeError('Publicación GTFS pendiente de reconciliación: no hay una única versión activa')
                log.info("La versión %s ya fue cargada; no se insertan duplicados", feed_version)
                return
            raise ValueError(
                f"La versión {feed_version!r} ya existe con un contenido diferente"
            )

        # Persistir también la versión calculada cuando falta en el ZIP.
        for job in ('transporte', 'expediciones'):
            profile = Variable.get('spark_streaming_estado_' + job, default={}, deserialize_json=True)
            if profile.get('enabled'):
                raise RuntimeError('Detener transporte y expediciones antes de publicar otro GTFS')
        feed_info["feed_version"] = feed_version
        loaded_tables = []
        publication_attempted = False
        try:
            for table, columns in GTFS_SCHEMA.items():
                filepath = Path(gtfs["extract_dir"]) / f"{table}.txt"
                if not filepath.exists():
                    log.warning("No existe %s; se omite", filepath.name)
                    continue

                inserted_rows = 0
                batch = []
                insert_columns = ["feed_version", *columns]
                loaded_tables.append(table)

                with filepath.open(encoding="utf-8-sig", newline="") as file:
                    reader = csv.DictReader(file)
                    for row in reader:
                        batch.append(
                            tuple(
                                [feed_version]
                                + [_convert_value(column, row.get(column)) for column in columns]
                            )
                        )
                        if len(batch) >= INSERT_BATCH_SIZE:
                            hook.bulk_insert_rows(
                                table=f"{CLICKHOUSE_DATABASE}.{table}",
                                rows=batch,
                                column_names=insert_columns,
                            )
                            inserted_rows += len(batch)
                            batch = []

                if batch:
                    hook.bulk_insert_rows(
                        table=f"{CLICKHOUSE_DATABASE}.{table}",
                        rows=batch,
                        column_names=insert_columns,
                    )
                    inserted_rows += len(batch)

                log.info("Tabla %s: %d filas insertadas", table, inserted_rows)

            feed_row = tuple(
                _convert_value(column, feed_info.get(column))
                for column in FEED_INFO_COLUMNS[:9]
            ) + (source_sha256, datetime.now(timezone.utc), True)

            # Un timeout de publicación no prueba que el INSERT no se aplicó.
            # Desde aquí se conservan las tablas para no dejar un feed visible
            # apuntando a datos eliminados por una limpieza posterior.
            publication_attempted = True
            hook.bulk_insert_rows(
                table=f"{CLICKHOUSE_DATABASE}.feed_info",
                rows=[feed_row],
                column_names=FEED_INFO_COLUMNS,
            )
            hook.run(
                f"ALTER TABLE {CLICKHOUSE_DATABASE}.feed_info "
                "UPDATE is_active = false "
                "WHERE is_active = true AND feed_version != %(feed_version)s "
                f"SETTINGS mutations_sync = {mutation_sync}",
                parameters={"feed_version": feed_version},
            )
            log.info("Versión GTFS %s cargada correctamente", feed_version)
        except Exception:
            if publication_attempted:
                log.exception('Publicación GTFS incierta; datos conservados. Revisar feed_info en ambas réplicas antes de reanudar streams')
                raise
            for table in loaded_tables:
                hook.run(
                    f"ALTER TABLE {CLICKHOUSE_DATABASE}.{table} "
                    "DELETE WHERE feed_version = %(feed_version)s "
                    f"SETTINGS mutations_sync = {mutation_sync}",
                    parameters={"feed_version": feed_version},
                )
            log.exception("Se revirtió la carga incompleta de la versión %s", feed_version)
            raise

    tables_ready = create_tables()
    tables_ready.operator.doc_md = """
Prepara también las columnas y vistas del estado incremental v3, el registro de
GPS tardíos y los respaldos de migración. La migración es aditiva; conserva datos.
Si `transit` ya es una base `Replicated`, las tablas nuevas usan motores
`ReplicatedMergeTree` o `ReplicatedReplacingMergeTree`. Las tablas existentes
se conservan; este task no sustituye la migración inicial de datos.

### Preparar esquema y vistas

Incluye la vista de validaciones únicas por evento Kafka, con posición GPS
recalculada por tiempo del evento, y las vistas operativas que la consumen.

Ejecuta los DDL base, las vistas operativas y de integración GTFS, la tabla de expediciones
y su estado incremental (`service_run_state`), en ese orden. Esto permite
preparar el esquema desde cero sin depender de tablas creadas manualmente.
El DDL de estado agrega `position_context` sin borrar los estados existentes.
Si encuentra un esquema anterior de `service_runs`, migra `ended_at` para admitir
`NULL` antes de aplicar las definiciones actuales. No trunca tablas ni elimina
versiones históricas.
"""
    gtfs = download_gtfs()
    gtfs.operator.doc_md = """
### Descargar y extraer GTFS

Descarga el ZIP desde la API interna, calcula su SHA-256 y lo extrae en un
directorio identificado por esa huella. Antes de extraer valida cada ruta para
impedir que un miembro del ZIP escriba fuera del directorio previsto.

Devuelve la ruta extraída y la huella que identificará el contenido cargado.
"""
    load = load_to_clickhouse(gtfs)
    load.operator.doc_md = """
### Cargar y activar la versión

Lee `feed_info.txt`, rechaza una versión existente con contenido diferente y
omite una repetición con la misma huella. Inserta las tablas GTFS por lotes y,
solo al completar la carga, registra y activa el feed nuevo.

Una versión nueva exige los streams deshabilitados. En una base `Replicated`,
cada bloque se confirma en las dos réplicas (`insert_quorum=2`), con espera de
30 segundos por inserción; la desactivación del feed anterior espera ambas
réplicas. Si falta un nodo, esta carga batch puede fallar y reintentarse; los
streams mantienen su política de confirmación local. No es una transacción
entre tablas y no debe ejecutarse simultáneamente con las pruebas de caída.

Si falla antes de publicar, revierte únicamente las filas de la versión
incompleta. Si falla durante la publicación o activación, conserva los datos:
un timeout no demuestra que el servidor haya descartado la operación. Revisar
`feed_info` en ambas réplicas antes de reanudar los streams.
"""

    tables_ready >> load


gtfs_schedule_load()
