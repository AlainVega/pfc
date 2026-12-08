"""Lee el contrato pequeño de versión GTFS sin lanzar un trabajo Spark."""
from __future__ import annotations

import base64
import json
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, ProxyHandler, build_opener
from reintentos_lectura_clickhouse import leer_con_reintentos


class LectorVersionGTFS:
    """Reutiliza conexión lógica y autenticación, nunca el valor de la versión.

    Cada llamada consulta ClickHouse y exige exactamente una versión activa.
    No conserva resultados ante errores ni imprime credenciales del catálogo.
    """

    def __init__(self, endpoint: str, database: str, usuario: str, clave: str) -> None:
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", database):
            raise ValueError("Base GTFS inválida")
        self._endpoint = endpoint
        self._authorization = "Basic " + base64.b64encode(f"{usuario}:{clave}".encode()).decode()
        self._consulta = (
            f"SELECT DISTINCT feed_version FROM {database}.feed_info "
            "WHERE is_active LIMIT 2 SETTINGS max_execution_time=5 FORMAT JSONEachRow"
        ).encode()
        self._opener = build_opener(ProxyHandler({}))

    @classmethod
    def desde_catalogo(cls, spark: Any, catalogo: str, database: str) -> LectorVersionGTFS:
        """Usa el mismo endpoint HTTP y autenticación del catálogo de Spark."""
        prefix = f"spark.sql.catalog.{catalogo}."
        protocol = spark.conf.get(prefix + "protocol", "http")
        if protocol not in {"http", "https"}:
            raise ValueError("La lectura GTFS requiere un catálogo HTTP o HTTPS")
        host = spark.conf.get(prefix + "host", "localhost")
        port = spark.conf.get(prefix + "http_port", "8123")
        user = spark.conf.get(prefix + "user", "default")
        password = spark.conf.get(prefix + "password", "")
        return cls(f"{protocol}://{host}:{port}/", database, user, password)

    def leer(self) -> str:
        """Consulta en cada lote para detectar activaciones sin una caché obsoleta."""
        request = Request(self._endpoint, data=self._consulta, method="POST", headers={
            "Authorization": self._authorization, "Content-Type": "text/plain; charset=utf-8",
        })
        def consultar() -> bytes:
            """La lectura se puede repetir sin sustituir la versión por un valor viejo."""
            with self._opener.open(request, timeout=10) as response:
                return response.read(65537)
        try:
            content = leer_con_reintentos(consultar, 'version_gtfs')
        except HTTPError as exc:
            raise RuntimeError(f"Consulta de versión GTFS rechazada: HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError):
            raise RuntimeError("No se pudo consultar la versión GTFS activa") from None
        if len(content) > 65536:
            raise RuntimeError("Respuesta de versión GTFS demasiado grande")
        try:
            rows = [json.loads(line) for line in content.decode().splitlines() if line.strip()]
        except (UnicodeDecodeError, ValueError):
            raise RuntimeError("Respuesta de versión GTFS inválida") from None
        if len(rows) != 1:
            raise RuntimeError("Se requiere exactamente una versión GTFS activa")
        value = rows[0].get("feed_version")
        if not isinstance(value, str) or not value:
            raise RuntimeError("La versión GTFS debe ser un texto no vacío")
        return value
