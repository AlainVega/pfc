"""Gestiona consultas fire-and-forget alojadas en Spark Connect."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from pyspark.sql import SparkSession
from pyspark.sql.streaming import StreamingQuery


LOGGER = logging.getLogger(__name__)
SPARK_CONNECT_URL = os.getenv("SPARK_CONNECT_URL", "sc://spark-connect:15002")
ESTADO_VARIABLE_PREFIJO = "spark_streaming_estado_"


def session_id_fijo(nombre_job: str) -> str:
    """Devuelve un UUID estable y versionado para la sesión remota del job."""
    return str(uuid5(NAMESPACE_URL, f"tesis:spark-connect:{nombre_job}:v1"))


def abrir_sesion(session_id: str) -> SparkSession:
    """Abre la sesión fija sin liberarla cuando termine el cliente de Airflow."""
    from pyspark.sql.connect.session import SparkSession as ConnectSparkSession

    separador = "" if SPARK_CONNECT_URL.endswith(";") else "/;"
    url = f"{SPARK_CONNECT_URL.rstrip('/')}{separador}session_id={session_id}"
    sesion = ConnectSparkSession(url)
    # El provider ejecuta stop() sobre su propia sesión. Esta sesión adicional
    # debe sobrevivir al proceso cliente para alojar las consultas remotas.
    sesion.release_session_on_close = False
    return sesion


def abrir_sesion_recuperable(
    nombre_job: str, estado: dict[str, Any],
) -> tuple[SparkSession, dict[str, Any]]:
    """Renueva solo una sesión que Spark confirma cerrada; conserva el checkpoint.

    Los llamadores deben serializar el control mediante spark_stream_control.
    Se persiste el nuevo UUID antes de iniciar consultas, para que un reintento
    no reutilice la sesión cerrada ni cree otra identidad innecesariamente.
    Errores de red, permisos o procesamiento no autorizan renovar la sesión.
    """
    sesion = abrir_sesion(str(estado["session_id"]))
    try:
        consultas_activas(sesion)
    except Exception as exc:
        cerrar_cliente(sesion)
        condicion = getattr(exc, "getCondition", lambda: None)()
        if condicion != "INVALID_HANDLE.SESSION_CLOSED":
            raise
        nuevo = {**estado, "session_id": str(uuid4()), "query_ids": []}
        guardar_estado(nombre_job, nuevo)
        LOGGER.warning("Sesión cerrada de %s; identidad renovada, checkpoints conservados", nombre_job)
        return abrir_sesion(nuevo["session_id"]), nuevo
    return sesion, estado


def cerrar_cliente(sesion: SparkSession) -> None:
    """Cierra solo el canal gRPC, sin enviar ReleaseSession al servidor."""
    sesion.client.close()


def leer_estado(nombre_job: str) -> dict[str, Any]:
    """Lee el estado compartido entre el lanzador, heartbeat y detención."""
    from airflow.sdk import Variable

    return Variable.get(
        f"{ESTADO_VARIABLE_PREFIJO}{nombre_job}",
        default={},
        deserialize_json=True,
    )


def guardar_estado(nombre_job: str, estado: dict[str, Any]) -> None:
    """Persiste coordinación de baja cardinalidad fuera de los checkpoints."""
    from airflow.sdk import Variable

    Variable.set(
        f"{ESTADO_VARIABLE_PREFIJO}{nombre_job}",
        estado,
        serialize_json=True,
    )


def validar_rutas_checkpoint(
    nombre_job: str,
    estado: dict[str, Any],
    rutas_configuradas: dict[str, str],
) -> None:
    """Impide cambiar silenciosamente un checkpoint ya registrado."""
    rutas_registradas = estado.get("checkpoint_paths")
    if rutas_registradas is None:
        return
    if rutas_registradas != rutas_configuradas:
        raise RuntimeError(
            f"Las rutas de checkpoint del job {nombre_job!r} cambiaron. "
            f"Registradas={rutas_registradas!r}; configuradas={rutas_configuradas!r}. "
            "Realice una migración explícita antes de iniciar o recuperar el stream."
        )


def consultas_activas(sesion: SparkSession) -> dict[str, StreamingQuery]:
    """Indexa las consultas activas de la sesión por nombre."""
    return {consulta.name: consulta for consulta in sesion.streams.active}


def asegurar_consultas(
    sesion: SparkSession,
    nombres_esperados: set[str],
    iniciar_faltantes: Callable[[SparkSession, set[str]], dict[str, StreamingQuery]],
) -> dict[str, StreamingQuery]:
    """Reutiliza consultas existentes o inicia únicamente las faltantes."""
    activas = consultas_activas(sesion)
    faltantes = nombres_esperados - activas.keys()
    if faltantes:
        LOGGER.warning("Consultas ausentes; se relanzan desde checkpoint: %s", sorted(faltantes))
        activas.update(iniciar_faltantes(sesion, faltantes))
    else:
        LOGGER.info("Todas las consultas ya estaban activas: %s", sorted(nombres_esperados))
    return {nombre: activas[nombre] for nombre in nombres_esperados}


def detener_consultas(nombre_job: str, nombres_esperados: set[str]) -> list[str]:
    """Detiene por RPC las consultas del job y deshabilita su recuperación."""
    estado = leer_estado(nombre_job)
    session_id = str(estado.get("session_id") or session_id_fijo(nombre_job))
    sesion = abrir_sesion(session_id)
    detenidas: list[str] = []
    try:
        ids = set(estado.get("query_ids", []))
        for consulta in sesion.streams.active:
            if consulta.name in nombres_esperados or str(consulta.id) in ids:
                consulta.stop()
                detenidas.append(str(consulta.id))
        guardar_estado(nombre_job, {**estado, "session_id": session_id, "enabled": False})
    finally:
        cerrar_cliente(sesion)
    return detenidas
